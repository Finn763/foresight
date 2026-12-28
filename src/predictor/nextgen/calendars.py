"""Official release schedules. Only immutable, as-observed facts may set a new deadline."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from predictor.config import Settings

from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .events import timeline
from .evidence import EvidenceStore, Source, readable
from .sources import NY, DataError, Feeds, Response

EMPLOYMENT = "https://www.bls.gov/schedule/news_release/empsit.htm"
CPI = "https://www.bls.gov/schedule/news_release/cpi.htm"
FOMC = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
SOURCES = {
    "UNRATE": EMPLOYMENT,
    "PAYEMS": EMPLOYMENT,
    "CPIAUCSL": CPI,
    "DFEDTARU": FOMC,
    "CPI_MOM": CPI,
    "PAYEMS_CHANGE": EMPLOYMENT,
}
_NAMES = {EMPLOYMENT: "BLS 就业", CPI: "BLS CPI", FOMC: "Fed FOMC"}
_TITLES = {EMPLOYMENT: "Employment Situation", CPI: "Consumer Price Index"}
_MONTHS = "January February March April May June July August September October November December"
_MONTH = {s: i for i, m in enumerate(_MONTHS.split(), 1) for s in (m, m[:3])}
_DAY = timedelta(days=1)
MAX_AGE = timedelta(days=7)
_PARSER = "calendar-v2"


def _text(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


def _date(year: str, month: str, day: str = "1") -> date:
    if month not in _MONTH:
        raise DataError("未知月份")
    return date(int(year), _MONTH[month], int(day))


def _at(day: date, hour: int, minute: int = 0) -> str:
    local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=NY)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise DataError("美东时间处于夏令时跳变区间")
    return iso(local)


class _BLS(HTMLParser):
    """The release list is nested in a layout table. Match the heading and all three columns."""

    def __init__(self, url: str):
        super().__init__()
        self.heading = "Schedule of Releases for the " + _TITLES[url]
        self.matched = self.inside = self.complete = False
        self.rows: list[list[str]] = []
        self.row: list[str] | None = None
        self.field = ""
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "table" and "release-list" in (dict(attrs).get("class") or "").split():
            if not self.matched or self.inside or self.complete:
                raise DataError("BLS 表格与标题不匹配或重复")
            self.inside = True
        elif not self.inside:
            if tag == "h2":
                self.field, self.parts = tag, []
        elif tag == "tr" and self.row is None:
            self.row = []
        elif tag in ("th", "td") and self.row is not None and not self.field:
            self.field, self.parts = tag, []
        elif tag not in ("thead", "tbody", "span", "strong", "b", "a", "br"):
            raise DataError("BLS 表格结构异常")

    def handle_data(self, data):
        if self.field:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == self.field:
            if tag == "h2":
                self.matched = _text(self.parts) == self.heading
            else:
                self.row.append(_text(self.parts))
            self.field = ""
        elif self.inside and tag == "tr":
            if self.field or self.row is None or len(self.row) != 3:
                raise DataError("BLS 发布栏位缺失")
            self.rows.append(self.row)
            self.row = None
        elif self.inside and tag == "table":
            if self.row is not None:
                raise DataError("BLS 发布行不完整")
            self.complete, self.inside = True, False

    def schedule(self) -> dict[str, str | None]:
        if (
            not self.complete
            or not 2 <= len(self.rows) <= 61
            or self.rows[0] != ["Reference Month", "Release Date", "Release Time"]
        ):
            raise DataError("BLS 发布日历为空、截断或表头变化")
        entries = {}
        last_period = last_at = ""
        unknown = {
            "",
            "-",
            "TBD",
            "TBA",
            "CANCELED",
            "CANCELLED",
            "POSTPONED",
            "TO BE ANNOUNCED",
            "TO BE DETERMINED",
        }
        for month, day, clock in self.rows[1:]:
            ref = re.fullmatch(r"([A-Za-z]+) ([0-9]{4})", month)
            if not ref:
                raise DataError("BLS 参考月无效")
            period = _date(ref[2], ref[1])
            if period.isoformat() <= last_period:
                raise DataError("BLS 参考月重复或乱序")
            last_period = period.isoformat()
            if day.upper() in unknown or clock.upper() in unknown:
                entries[last_period] = None
                continue
            release = re.fullmatch(r"([A-Za-z]+)\.? ([0-9]{1,2}), ([0-9]{4})", day)
            time = re.fullmatch(r"(0?[1-9]|1[0-2]):([0-5][0-9]) (AM|PM)", clock)
            if not release or not time:
                raise DataError("BLS 日期或时刻无效")
            published = _date(release[3], release[1], release[2])
            if published.replace(day=1) <= period or (published - period).days > 120:
                raise DataError("BLS 发布日与参考月不符")
            stamp = _at(published, int(time[1]) % 12 + 12 * (time[3] == "PM"), int(time[2]))
            if stamp <= last_at:
                raise DataError("BLS 发布时间重复或乱序")
            entries[last_period] = last_at = stamp
        return entries


class _Fed(HTMLParser):
    """Bind month, day range and meeting type to one row within its own year."""

    def __init__(self, fetched: datetime):
        super().__init__()
        self.fetched = iso(fetched)
        self.year = ""
        self.heading: list[str] | None = None
        self.counts: dict[str, int] = {}
        self.last_end: date | None = None
        self.entries: dict[str, str | None] = {}
        self.depth = 0
        self.cells: dict[str, list[str]] = {}
        self.field = ""

    def handle_starttag(self, tag, attrs):
        if tag == "h4":
            self.heading = []
        if tag != "div":
            return
        classes = (dict(attrs).get("class") or "").split()
        if "fomc-meeting" in classes:
            if self.depth or not self.year:
                raise DataError("FOMC 会议缺失年度或行嵌套")
            self.cells = {"notes": []}
            self.depth = 1
        elif self.depth:
            self.depth += 1
            if self.depth == 2:
                self.field = "notes"
                for field in ("month", "date"):
                    if "fomc-meeting__" + field in classes:
                        if field in self.cells or self.field != "notes":
                            raise DataError("FOMC 日期栏重复")
                        self.cells[field] = []
                        self.field = field
        elif "panel-footer" in classes:
            self.year = ""

    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)
        elif self.depth:
            self.cells[self.field or "notes"].append(data)

    def handle_endtag(self, tag):
        if tag == "h4" and self.heading is not None:
            heading = re.fullmatch(r"([0-9]{4}) FOMC Meetings", _text(self.heading))
            self.heading = None
            self.year = heading[1] if heading else ""
            self.last_end = None
            if self.year:
                if self.year in self.counts:
                    raise DataError("FOMC 年度重复")
                self.counts[self.year] = 0
        elif tag == "div" and self.depth:
            self.depth -= 1
            if self.depth == 1:
                self.field = ""
            if not self.depth:
                self._meeting(*(_text(self.cells.get(k, [])) for k in ("month", "date", "notes")))

    def _meeting(self, month: str, days: str, notes: str):
        if re.fullmatch(r"[0-9]{1,2} \((notation vote|unscheduled|conference call)\)", days, re.I):
            return
        pair = re.fullmatch(r"([0-9]{1,2})\s*[-–]\s*([0-9]{1,2})\*?", days)
        months = month.split("/")
        if not pair or len(months) > 2:
            raise DataError("FOMC 会议日期范围无效")
        start = _date(self.year, months[0], pair[1])
        end = _date(self.year, months[-1], pair[2])
        if end - start != _DAY:
            raise DataError("FOMC 非连续两日例会")
        # This is the existing contract's observation key, not an announcement of effectiveness.
        period = (end + _DAY).isoformat()
        if period in self.entries or (self.last_end and start <= self.last_end):
            raise DataError("FOMC 会议重复或乱序")
        self.last_end = end
        strategy = notes == "Monetary Policy Strategy Meeting"
        decision = _at(end, 14)
        if decision > self.fetched and notes and not strategy:
            raise DataError("FOMC 未来会议有未识别的附注")
        self.entries[period] = None if strategy else decision
        self.counts[self.year] += 1

    def schedule(self) -> dict[str, str | None]:
        # The Board lists eight regular meetings, including strategy-only meetings.
        if self.depth or not self.counts or any(n != 8 for n in self.counts.values()):
            raise DataError("FOMC 年度会议列表不完整")
        return dict(sorted(self.entries.items()))


def _parse(url: str, response: Response, now: datetime) -> dict[str, str | None]:
    if response.url != url or not 0 < len(response.data) <= 2 * 1024**2:
        raise DataError("日历地址或大小异常")
    fetched = instant(response.fetched_at)
    if not timedelta() <= now - fetched <= timedelta(minutes=15):
        raise DataError("抓取时间异常")
    if (
        response.server_at
        and not -timedelta(minutes=3) <= fetched - instant(response.server_at) <= _DAY
    ):
        raise DataError("来源时钟异常或缓存过旧")
    today = fetched.astimezone(NY).date()
    parser = _Fed(fetched) if url == FOMC else _BLS(url)
    try:
        parser.feed(response.data.decode("utf-8-sig"))
        parser.close()
    except AssertionError as exc:
        # HTMLParser raises AssertionError on malformed marked sections.
        raise DataError("日历 HTML 结构无效") from exc
    entries = parser.schedule()
    if any(date.fromisoformat(p).year > today.year + 3 for p in entries):
        raise DataError("发布年度超出可核验范围")
    return entries


def _head(t: Tx, url: str, cutoff: str = "9999-12-31T23:59:59.999999Z") -> dict | None:
    # A monotone per-source suffix disambiguates transitions sharing a clock tick.
    prefix = key("cal", url) + "."
    return t.one(
        """SELECT id, detail, created_at FROM artifacts WHERE kind='calendar_v2'
                    AND id BETWEEN ? AND ? AND created_at<=? ORDER BY id DESC LIMIT 1""",
        [prefix + "0" * 12, prefix + "9" * 12, cutoff],
    )


def _latest_check(t: Tx, url: str) -> dict | None:
    return t.one(
        """SELECT c.checked_at, e.id FROM evidence e JOIN checks c ON c.evidence_id=e.id
                    WHERE e.url=? AND e.trust='official' AND e.isolation='structured'
                    ORDER BY c.checked_at DESC, e.version DESC LIMIT 1""",
        [url],
    )


def lookup(
    t: Tx, metric: str, period: str | date | None, now: datetime
) -> tuple[str, datetime, str]:
    """BLS expects the target reference month (YYYY-MM-01). Fed accepts None for next decision."""
    url = SOURCES.get(metric)
    if not url:
        raise DataError("未支持的官方发布日历")
    now = instant(now)
    cutoff = iso(now)
    head = _head(t, url, cutoff)
    if not head:
        raise DataError("官方日历未获取")
    state = json.loads(head["detail"])
    if "error" in state:
        raise DataError("官方日历未获取或最近更新失败")
    evidence = readable(t, state["evidence_id"], now, strict=True)
    entries = state["entries"]
    metadata = json.loads(evidence["metadata"])
    if (
        state["url"] != url
        or evidence["url"] != url
        or evidence["trust"] != "official"
        or evidence["retention"] != "facts"
        or metadata.get("parser") != _PARSER
        or evidence["digest"] != sha(dumps(entries).encode())
    ):
        raise InvalidLedger("日历索引与官方证据不符")
    checked = t.scalar(
        """SELECT MAX(checked_at) FROM checks WHERE evidence_id=? AND checked_at<=?
                          AND snapshot=?""",
        [evidence["id"], cutoff, metadata["signature"]],
    )
    latest = t.scalar(
        """SELECT id FROM evidence WHERE url=? AND trust='official'
                         AND isolation='structured' AND fetched_at<=? ORDER BY version DESC LIMIT 1""",
        [url, cutoff],
    )
    if latest != evidence["id"]:
        raise DataError("日历新版本尚未完成核验")
    if not checked or now - instant(checked) > MAX_AGE:
        raise DataError("官方日历已过期，需重新核验")
    if period is None and url == FOMC:
        period = next((p for p, at in sorted(entries.items()) if at and at > cutoff), None)
    if isinstance(period, date):
        period = period.isoformat()
    stamp = entries.get(period)
    if not stamp or stamp <= cutoff:
        raise DataError("该期无可用的未来官方发布时间")
    return period, instant(stamp), url


def _compare(t: Tx, url: str, now: str, state: dict, version: str) -> tuple[int, int]:
    """Compare even after the forecast deadline, until the frozen question is resolved."""
    alerts = mismatches = 0
    adapters = ["macro:" + metric for metric, source in SOURCES.items() if source == url]
    placeholders = ",".join("?" for _ in adapters)
    for q in t.all(
        f"""SELECT q.id, q.event_id, q.adapter, q.rule_json, q.rule_hash FROM questions q
                       WHERE q.adapter IN ({placeholders}) AND q.created_at<=? AND NOT EXISTS
                       (SELECT 1 FROM resolutions r WHERE r.question_id=q.id)""",
        [*adapters, now],
    ):
        metric = q["adapter"].removeprefix("macro:")
        if sha(q["rule_json"].encode()) != q["rule_hash"]:
            raise InvalidLedger("冻结规则摘要不符")
        rule = json.loads(q["rule_json"])
        if rule["measurement"] != "first_release" or rule["metric"] != metric:
            continue
        period = rule["period"]
        old = iso(rule["window_start" if url == FOMC else "window_end"])
        current = state["entries"].get(period)
        # Track transitions per question, not per page. Other periods roll off every month.
        prefix = key("calq", q["id"]) + "."
        last = t.one(
            """SELECT detail FROM artifacts WHERE kind='calendar_review'
                        AND id BETWEEN ? AND ? ORDER BY id DESC LIMIT 1""",
            [prefix + "0" * 12, prefix + "9" * 12],
        )
        value = state["entries"].get(period, "missing")
        previous = json.loads(last["detail"])["value"] if last else old
        if previous == value:
            mismatches += old != current
            continue
        t.insert(
            "artifacts",
            kind="calendar_review",
            created_at=now,
            id=prefix + version.rsplit(".", 1)[-1],
            detail=dumps(dict(question_id=q["id"], value=value, evidence_id=state["evidence_id"])),
        )
        if old == current:
            timeline(
                t,
                q["event_id"],
                now,
                "calendar_restored",
                f"{metric} {period} 官网日程恢复至冻结发布时间 {old}。",
                state["evidence_id"],
                unique=q["id"],
            )
            continue
        mismatches += 1
        reason = "缺少该期日程"
        if current:
            reason = ("提前至 " if current < old else "推迟至 ") + current
        elif period in state["entries"]:
            reason = "仅讨论政策策略，无例行利率决议" if url == FOMC else "发布时间未定"
        detail = f"{metric} {period} 冻结发布时间 {old}，官网{reason}。保留原题时间，需人工核验。"
        aid = key("alert", "calendar", q["id"], version)
        if t.insert(
            "alerts",
            id=aid,
            ignore=True,
            level="review",
            question_id=q["id"],
            title="官方日历与冻结题不符",
            detail=detail,
            created_at=now,
        ):
            timeline(
                t, q["event_id"], now, "calendar_change", detail, state["evidence_id"], unique=aid
            )
            alerts += 1
    return mismatches, alerts


def _record(db: Ledger, url: str, state: dict, observed: str) -> dict:
    with db.tx(write=True) as t:
        stamp = db.now()
        head = _head(t, url)
        latest = _latest_check(t, url)
        # Another worker can publish between evidence collection and indexing. Never roll back.
        superseded = head and head["created_at"] > min(stamp, observed)
        newer_check = latest and latest["checked_at"] > observed
        different_version = "evidence_id" in state and (
            not latest or latest["id"] != state["evidence_id"]
        )
        if superseded or newer_check or different_version:
            return dict(
                url=url,
                changed=False,
                error="较早响应已忽略",
                evidence_id=None,
                rows=0,
                future=0,
                next_at=None,
                mismatches=0,
                alerts=0,
                http_status=None,
                retryable=False,
            )
        detail = dumps(state)
        changed = not head or head["detail"] != detail
        if changed:
            seq = int(head["id"].split(".")[-1]) + 1 if head else 1
            version = f"{key('cal', url)}.{seq:012d}"
            t.insert("artifacts", id=version, kind="calendar_v2", detail=detail, created_at=stamp)
        else:
            version = head["id"]
        alerts = mismatches = 0
        entries = state.get("entries", {})
        future = [v for v in entries.values() if v and v > stamp]
        error = state.get("error")
        if not error:
            mismatches, alerts = _compare(t, url, stamp, state, version)
        warning = None
        if url != FOMC and entries and not mismatches:
            periods = [date.fromisoformat(p) for p in entries]
            if any(v is None for v in entries.values()) or any(
                (b - a).days > 31 for a, b in zip(periods, periods[1:])
            ):
                warning = "官网参考月不连续或有未定时刻，缺期不可建题。"
        if error or not future or warning:
            alerts += t.insert(
                "alerts",
                id=key("alert", version),
                ignore=True,
                level="important",
                title=_NAMES[url] + " 日历需复核",
                question_id=None,
                created_at=stamp,
                detail=error or warning or "官网未列出下一次可用的发布时间，请复核。",
            )
        return dict(
            url=url,
            evidence_id=state.get("evidence_id"),
            changed=changed,
            error=error,
            rows=len(entries),
            future=len(future),
            next_at=min(future, default=None),
            mismatches=mismatches,
            alerts=alerts,
            http_status=state.get("http_status", 200),
            retryable=state.get("retryable", False),
        )


OMB_2027 = "https://www.whitehouse.gov/wp-content/uploads/2026/10/FY2027-PFEI.pdf"


def install_reference(db: Ledger) -> str:
    """Owner-imported BLS tables checked against OMB p.4. Never a successful HTTP probe."""
    from .contracts import CPI_2027, EMPLOYMENT_2027

    if db.clock().date() < date(2026, 12, 27):
        raise DataError("截至该时点尚未核查该日历")
    payload = {}
    for url, days in ((CPI, CPI_2027), (EMPLOYMENT, EMPLOYMENT_2027)):
        payload[url] = {}
        for month, day in enumerate(days, 1):
            ref = (date(2027, month, 1) - _DAY).replace(day=1)
            payload[url][ref.isoformat()] = _at(date(2027, month, day), 8, 30)
    doc = EvidenceStore(db).collect(
        Source(
            url=OMB_2027,
            title="2027 年 BLS 就业与 CPI 公布计划（人工核对版）",
            summary="2026-12-27 对照 OMB 第四页与 BLS 两张公布表，共 24 期。仅用于预先停报，不能证明实际首发时刻。",
            source="BLS / OMB",
            fetched_at=db.clock(),
            trust="official",
            retention="facts",
            content=dumps(payload),
            cites=(EMPLOYMENT, CPI),
            metadata={
                "parser": "reviewed-calendar-2027",
                "ingestion": "manual_public_schedule",
                "release_time_source": "BLS",
            },
        ),
        structured=True,
    )
    with db.tx(write=True) as t:
        reference = dumps({"entries": payload, "evidence_id": doc["id"]})
        if not t.insert(
            "artifacts",
            id="calendar-reference-2027",
            kind="calendar_reference",
            created_at=db.now(),
            detail=reference,
            ignore=True,
        ):
            if (
                t.scalar("SELECT detail FROM artifacts WHERE id='calendar-reference-2027'")
                != reference
            ):
                raise InvalidLedger("已存核对版日历不同，禁止覆盖")
    return doc["id"]


def for_enrollment(
    t: Tx, metric: str, target, now: datetime
) -> tuple[tuple[str, datetime, str], str, bool]:
    """Bridge an explicit 403 only. Never override a changed, missing or expired row from a live table."""
    url = SOURCES[metric]
    stamp = iso(now)
    head = _head(t, url, stamp)
    if not head:
        raise DataError("缺少官网日历")
    state = json.loads(head["detail"])
    if "error" not in state or url == FOMC or state.get("http_status") != 403:
        return lookup(t, metric, target, now), state["evidence_id"], False
    record = t.one(
        """SELECT detail FROM artifacts WHERE id='calendar-reference-2027'
                  AND kind='calendar_reference' AND created_at<=?""",
        [stamp],
    )
    if not record:
        raise DataError("日历拒绝访问且未导入已核对的参考表")
    manual = json.loads(record["detail"])
    doc = readable(t, manual["evidence_id"], now, strict=True)
    if (
        doc["url"] != OMB_2027
        or doc["trust"] != "official"
        or doc["digest"] != sha(dumps(manual["entries"]).encode())
    ):
        raise InvalidLedger("参考日历指纹不一致")
    period = str(target)
    scheduled = manual["entries"][url].get(period)
    if not scheduled or scheduled <= stamp:
        raise DataError("参考日历缺少未来观察期，禁止推测日期")
    prefix = key("cal", url) + "."
    for row in t.all(
        """SELECT detail FROM artifacts WHERE kind='calendar_v2'
              AND id BETWEEN ? AND ? AND created_at<=?""",
        [prefix + "0" * 12, prefix + "9" * 12, stamp],
    ):
        prior = json.loads(row["detail"])
        if "error" not in prior and prior["entries"].get(period) != scheduled:
            raise DataError("官网日历曾改期，参考表不能替代")
    return (period, instant(scheduled), url), doc["id"], True


def _failure(url: str, exc: Exception, *, offline: bool) -> dict:
    # Never echo untrusted HTML, exception strings or request parameters.
    status = re.fullmatch(r"[a-z.]+ HTTP ([0-9]{3})", str(exc))
    code = int(status[1]) if status else None
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
    transient = code in (408, 429, 500, 502, 503, 504) or isinstance(
        exc, (ConnectionError, TimeoutError, httpx.TransportError)
    )
    reason = "离线" if offline else f"HTTP {code}" if code else type(exc).__name__
    return dict(
        url=url,
        error=f"日历抓取或校验失败（{reason}）",
        http_status=code,
        retryable=transient and not offline,
    )


def refresh(db: Ledger, *, feeds: Feeds | None = None) -> dict:
    """Reconcile each public source independently. No model, private settings or API keys."""
    if feeds is None:
        feeds = Feeds(db, settings=Settings.model_construct())
    results = {}
    store = EvidenceStore(db)
    for url, name in _NAMES.items():
        observed = db.now()
        try:
            if db.config.offline:
                raise ConnectionError("offline")
            response = feeds.request(url)
            now = instant(db.clock())
            if instant(response.fetched_at) <= now:
                observed = iso(response.fetched_at)
            entries = _parse(url, response, now)
            with db.tx() as t:
                head = _head(t, url)
                latest = _latest_check(t, url)
                if (head and head["created_at"] > observed) or (
                    latest and latest["checked_at"] > observed
                ):
                    raise DataError("响应早于上次核验")
            doc = store.collect(
                Source(
                    url=url,
                    title=name + " 发布日历",
                    source=urlsplit(url).hostname,
                    summary=f"官方年历共 {len(entries)} 条，时间按美东时区转换为 UTC。",
                    fetched_at=response.fetched_at,
                    source_date=response.server_at,
                    trust="official",
                    retention="facts",
                    content=dumps(entries),
                    metadata={"parser": _PARSER},
                ),
                structured=True,
            )
            state = {"url": url, "evidence_id": doc["id"], "entries": entries}
        except (OSError, ValueError, OverflowError, httpx.HTTPError, KeyError) as exc:
            state = _failure(url, exc, offline=db.config.offline)
        results[url] = _record(db, url, state, observed)
    return dict(
        sources=results,
        errors=sum(bool(r["error"]) for r in results.values()),
        retryable_errors=sum(r["retryable"] for r in results.values()),
        alerts=sum(r["alerts"] for r in results.values()),
        mismatches=sum(r["mismatches"] for r in results.values()),
    )
