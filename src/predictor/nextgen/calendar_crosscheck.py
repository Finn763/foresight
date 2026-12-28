"""Independent FRED day-level checks. Never a BLS calendar, enrollment or adjudication."""

from __future__ import annotations

import json
import logging
import re
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from threading import get_ident
from urllib.parse import parse_qs, urlencode

import httpx

from . import calendars
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .evidence import EvidenceStore, Source, readable
from .sources import FRED, NY, DataError, Feeds, RateLimited, Response

_IDENTITY = "https://api.stlouisfed.org/fred/series/release"
_DATES = "https://api.stlouisfed.org/fred/release/dates"
_START = "2008-01-01"
_END = "9999-12-31"
_LAST = _END + "T23:59:59.999999Z"
_KIND = "calendar_crosscheck"
_PARSER = "fred-calendar-v1"
_RELEASE = {"UNRATE": 50, "PAYEMS": 50, "CPIAUCSL": 10}
_NAMES = {50: "Employment Situation", 10: "Consumer Price Index"}
_SERIES = {**{s: s for s in _RELEASE}, "PAYEMS_CHANGE": "PAYEMS", "CPI_MOM": "CPIAUCSL"}
MAX_AGE = timedelta(days=1)
_CONFLICTS = frozenset(
    {
        "earlier",
        "later",
        "early_visibility",
        "vintage_changed",
        "employment_conflict",
        "unconfirmed_vintage",
    }
)


def _day(text: str) -> date:
    d = date.fromisoformat(text)
    if d.isoformat() != text:
        raise DataError("日期格式异常")
    return d


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise DataError("重复字段")
    return result


def _request(feeds: Feeds, url: str, **params) -> tuple[Response, dict]:
    # httpx logs the complete request URL at INFO. Silence just this synchronous call.
    logger = logging.getLogger("httpx")
    thread = get_ident()

    def other_threads(_record):
        return get_ident() != thread

    public = dict(file_type="json", **params)
    started = instant(feeds.db.clock())
    logger.addFilter(other_threads)
    try:
        r = feeds.request(url, {**public, "api_key": feeds.settings.fred_api_key})
    finally:
        logger.removeFilter(other_threads)
    now = instant(feeds.db.clock())
    fetched = instant(r.fetched_at)
    if (
        r.url != url + "?" + urlencode(public)
        or not 0 < len(r.data) <= 2 * 1024**2
        or fetched < started
        or not timedelta() <= now - fetched <= timedelta(minutes=15)
        or (r.server_at and not -timedelta(minutes=3) <= fetched - instant(r.server_at) <= MAX_AGE)
    ):
        raise DataError("查询身份或响应时间异常")
    body = json.loads(r.data, object_pairs_hook=_unique)
    if any(body[k] != public[k] for k in ("realtime_start", "realtime_end")):
        raise DataError("查询区间不符")
    return r, body


def _rows(body: dict, field: str) -> list[dict]:
    rows = body[field]
    if (
        not isinstance(rows, list)
        or type(body["count"]) is not int
        or body["count"] != len(rows)
        or type(body["offset"]) is not int
        or body["offset"] != 0
        or body["sort_order"] != "asc"
    ):
        raise DataError("返回分页或排序异常")
    return rows


def _identity(feeds: Feeds, series: str, today: str) -> tuple[Response, dict]:
    r, body = _request(feeds, _IDENTITY, series_id=series, realtime_start=today, realtime_end=today)
    (row,) = body["releases"]
    if (
        type(row["id"]) is not int
        or not 0 < row["id"] < 10**9
        or row["realtime_start"] != today
        or row["realtime_end"] != today
    ):
        raise DataError("系列所属发布信息无效")
    return r, dict(
        series=series,
        release_id=row["id"],
        name_matches=row["name"] == _NAMES[_RELEASE[series]],
        press_release=row["press_release"] is True,
    )


def _verified(facts: dict, release: int) -> bool:
    return bool(
        facts
        and facts["release_id"] == release
        and facts["name_matches"]
        and facts["press_release"]
    )


def _dates(feeds: Feeds, release: int) -> tuple[Response, list[str]]:
    r, body = _request(
        feeds,
        _DATES,
        release_id=release,
        realtime_start=_START,
        realtime_end=_END,
        include_release_dates_with_no_data="true",
    )
    days = []
    for row in _rows(body, "release_dates"):
        day = _day(row["date"]).isoformat()
        if (
            type(row["release_id"]) is not int
            or row["release_id"] != release
            or day < _START
            or (days and day <= days[-1])
        ):
            raise DataError("发布编号、日期或顺序异常")
        days.append(day)
    return r, days


def _initial(feeds: Feeds, series: str, today: str) -> tuple[Response, dict[str, str]]:
    r, body = _request(
        feeds,
        FRED,
        series_id=series,
        output_type=4,
        observation_start=_START,
        realtime_start=_START,
        realtime_end=today,
    )
    if (
        body["output_type"] != 4
        or body["units"] != "lin"
        or body["file_type"] != "json"
        or body["observation_start"] != _START
    ):
        raise DataError("初值口径不符")
    through = _day(today)
    result = {}
    last = ""
    for row in _rows(body, "observations"):
        period = _day(row["date"])
        vintage = _day(row["realtime_start"])
        end = _day(row["realtime_end"])
        if (
            period.day != 1
            or not _START <= row["date"] <= today
            or row["date"] <= last
            or period >= vintage.replace(day=1)
            or (vintage - period).days > 120
            or not vintage <= end <= through
        ):
            raise DataError("参考月或初值版本区间异常")
        last = row["date"]
        value = row["value"]
        if value in ("", ".", None):
            continue
        if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", value):
            raise DataError("初值无效")
        result[last] = vintage.isoformat()
    return r, result


def _series_url(series: str) -> str:
    # Stable public identifier for the combined projection. API paths are cited separately.
    return "https://fred.stlouisfed.org/series/" + series


def _save(db: Ledger, facts: dict, responses: list[Response]) -> dict:
    series = facts["series"]
    fetched = max(r.fetched_at for r in responses)
    oldest = min(r.fetched_at for r in responses)
    server = min((r.server_at for r in responses if r.server_at), default=None)
    paths = [_IDENTITY]
    if "dates" in facts:
        paths.append(_DATES)
    if "initial" in facts:
        paths.append(FRED)
    doc = EvidenceStore(db).collect(
        Source(
            url=_series_url(series),
            title=f"FRED · {series} 发布日核对",
            source="api.stlouisfed.org",
            summary=f"核验 {series} 所属报告，保留 {len(paths)} 项接口的结构化事实。仅供日期复核。",
            fetched_at=fetched,
            source_date=server,
            trust="official",
            retention="facts",
            metadata={"parser": _PARSER},
            content=dumps(facts),
            cites=tuple(paths),
        ),
        structured=True,
    )
    return dict(
        evidence_id=doc["id"],
        checked_at=iso(fetched),
        observed_from=iso(min(oldest, server) if server else oldest),
    )


def _failure(exc: Exception, stage: str) -> dict:
    # Neither exception text, request parameters nor untrusted response text leave this layer.
    if isinstance(exc, RateLimited):
        return dict(error="rate_limited", stage=stage, retry_at=exc.retry_at)
    code = None
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
    elif isinstance(exc, DataError):
        match = re.fullmatch(r"api\.stlouisfed\.org HTTP ([0-9]{3})", str(exc))
        if match:
            code = int(match[1])
    if code:
        return dict(error="http_error", stage=stage, http_status=code)
    if isinstance(exc, (OSError, httpx.HTTPError)):
        return dict(error="unavailable", stage=stage)
    return dict(error="invalid_response", stage=stage)


def _pause(t: Tx, now: str) -> str | None:
    prefix = key("throttle", "api.stlouisfed.org") + "."
    row = t.one(
        """SELECT detail FROM artifacts WHERE kind='source_pause' AND id>? AND id<=?
           AND created_at<=? ORDER BY id DESC LIMIT 1""",
        [prefix + now, prefix + _LAST, now],
    )
    return iso(json.loads(row["detail"])["until"]) if row else None


def _collect(db: Ledger, feeds: Feeds | None, start: str) -> dict:
    if db.config.offline:
        return {s: dict(error="offline") for s in _RELEASE}
    with db.tx() as t:
        pause = _pause(t, start)
    if pause:
        return {s: dict(error="rate_limited", retry_at=pause) for s in _RELEASE}
    try:
        feeds = feeds if feeds is not None else Feeds(db)
    except ValueError:
        return {s: dict(error="settings_error") for s in _RELEASE}
    if feeds.db is not db:
        raise ValueError("FRED 客户端与账本不一致")
    if not feeds.settings.fred_api_key:
        return {s: dict(error="missing_key") for s in _RELEASE}

    today = instant(start).astimezone(NY).date().isoformat()
    result = {}
    dates = {}
    date_errors = {}
    stopped = None
    for series, release in _RELEASE.items():
        if stopped:
            result[series] = stopped.copy()
            continue
        stage = "identity"
        state = {"error": None}
        responses = []
        try:
            r, facts = _identity(feeds, series, today)
            responses.append(r)
            if not _verified(facts, release):
                state.update(error="identity_mismatch", stage=stage)
            elif release in date_errors:
                state.update(date_errors[release])
            else:
                stage = "dates"
                if release not in dates:
                    dates[release] = _dates(feeds, release)
                r, facts["dates"] = dates[release]
                responses.append(r)
                stage = "initial"
                r, facts["initial"] = _initial(feeds, series, today)
                responses.append(r)
                if not facts["dates"] or not facts["initial"]:
                    state.update(
                        error="empty_history", stage="initial" if facts["dates"] else "dates"
                    )
        except (
            OSError,
            httpx.HTTPError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
        ) as exc:
            state = _failure(exc, stage)
            if stage == "dates":
                date_errors[release] = state.copy()
            if state["error"] == "rate_limited" or state.get("http_status") in (401, 403, 429):
                stopped = dict(error="skipped", stage="skipped", blocked_by=series)
                if "retry_at" in state:
                    stopped["retry_at"] = state["retry_at"]
        if responses:
            state.update(_save(db, facts, responses))
        result[series] = state
    return result


def _head(t: Tx, cutoff: str) -> dict | None:
    head = t.one(
        """SELECT id,created_at,detail FROM artifacts WHERE kind=? AND id BETWEEN ? AND ?
           AND created_at<=? ORDER BY id DESC LIMIT 1""",
        [_KIND, _KIND + ".", _KIND + "." + "9" * 12 + "." + "f" * 64, cutoff],
    )
    if head and not head["id"].endswith("." + sha(head["detail"].encode())):
        raise InvalidLedger("日历核对索引摘要不符")
    return head


def _with_previous(states: dict, head: dict | None) -> str:
    # Keep the previous distinct complete observation through retries and outages.
    # It can warn about a withdrawal, but can never substitute for current evidence.
    if head:
        old = json.loads(head["detail"])
        for series, state in states.items():
            prior = old[series]
            if not prior["error"] and prior["evidence_id"] != state.get("evidence_id"):
                state["previous"] = {k: prior[k] for k in ("evidence_id", "checked_at")}
            elif "previous" in prior and prior["previous"]["evidence_id"] != state.get(
                "evidence_id"
            ):
                state["previous"] = prior["previous"]
    return dumps(states)


def refresh(db: Ledger, *, feeds: Feeds | None = None) -> dict:
    """Observe only FRED, append an independent receipt, then apply the read-only rules."""
    start = db.now()
    with db.tx() as t:
        previous = _head(t, _LAST)
    if previous and previous["created_at"] > start:
        raise InvalidLedger("账本时钟早于最近一次日历核对，未发起请求")
    detail = _with_previous(_collect(db, feeds, start), previous)
    with db.tx(write=True) as t:
        now = db.now()
        if now < start:
            raise InvalidLedger("日历核对期间账本时钟回退")
        # Fence a slow concurrent refresh, including ties on a frozen clock.
        head = _head(t, _LAST)
        if head == previous and (not head or head["detail"] != detail):
            seq = int(head["id"].split(".")[1]) + 1 if head else 1
            t.insert(
                "artifacts",
                id=f"{_KIND}.{seq:012d}." + sha(detail.encode()),
                kind=_KIND,
                detail=detail,
                created_at=now,
            )
    return status(db)


def _read(
    store: EvidenceStore,
    t: Tx,
    doc_id: str,
    cutoff: datetime,
    url: str,
    parser: str,
    checked: str | None = None,
) -> tuple[dict, str]:
    try:
        doc = readable(t, doc_id, cutoff, strict=True)
        facts = json.loads(store.body(doc))
    except (OSError, ValueError):
        raise InvalidLedger("日历核对凭据缺失、不可用或格式异常") from None
    if checked is None:
        checked = doc["fetched_at"]
    meta = json.loads(doc["metadata"])
    if (
        doc["url"] != url
        or doc["trust"] != "official"
        or doc["retention"] != "facts"
        or meta.get("parser") != parser
        or not doc["fetched_at"] <= checked <= iso(cutoff)
        or not t.one(
            "SELECT id FROM checks WHERE evidence_id=? AND checked_at=? AND snapshot=?",
            [doc_id, checked, meta["signature"]],
        )
    ):
        raise InvalidLedger("日历核对证据或核验签名不符")
    return facts, doc["fetched_at"]


def _reference(store: EvidenceStore, t: Tx, now: datetime) -> tuple[str | None, dict]:
    row = t.one(
        """SELECT a.detail,a.created_at FROM artifacts a WHERE a.id='calendar-reference-2027'
           AND a.kind='calendar_reference' AND a.created_at<=?""",
        [iso(now)],
    )
    if not row:
        return None, {}
    manual = json.loads(row["detail"])
    doc_id = manual["evidence_id"]
    entries, _ = _read(
        store,
        t,
        doc_id,
        instant(row["created_at"]),
        calendars.OMB_2027,
        "reviewed-calendar-2027",
    )
    if (
        entries != manual["entries"]
        or set(entries) != {calendars.CPI, calendars.EMPLOYMENT}
        or any(len(rows) != 12 for rows in entries.values())
    ):
        raise InvalidLedger("人工核对表与归档不符")
    return doc_id, entries


_REASONS = {
    "never_checked": "尚未核对 FRED。",
    "offline": "离线，未向 FRED 发起请求。",
    "missing_key": "缺少 FRED 授权。",
    "skipped": "同一服务已拒绝或限制本批请求，未继续访问。",
    "binding_conflict": "冻结规则的来源系列或登记日历与指标不符。",
    "settings_error": "无法读取现有授权设置。",
    "rate_limited": "FRED 限流，等待指定时间后复核。",
    "http_error": "FRED 请求失败，请核对响应状态和失败阶段。",
    "unavailable": "FRED 暂时不可用。",
    "invalid_response": "FRED 查询身份、时钟、分页或返回字段未通过校验。",
    "empty_history": "未取得发布日或非空初值历史，无法核对。",
    "identity_mismatch": "系列所属报告的编号、名称或新闻稿标记不符。",
    "stale": "核对凭据已过期，需刷新。",
    "unlisted": "尚未列出该月的发布日，无法判断未来安排。",
    "listed_only": "FRED 列有计划日，未找到该参考月的非空初值。",
    "other_dates": "同一发布月出现其他日期，需确认对应参考月及是否改期。",
    "listing_removed": "上次列出的计划日已不在本次列表中，不能据此认定取消。",
    "vintage_changed": "此前记录的非空初值版本日发生变化或消失，需查阅两版凭据。",
    "employment_conflict": "同一参考月的失业率与非农初值版本日不一致，需核实就业报告日期。",
    "due_unverified": "已到冻结时点，尚无该参考月的非空初值，需核查收录滞后或改期。",
    "unconfirmed_vintage": "该月初值版本日未获报告发布日列表印证。",
    "early_visibility": "在计划时刻前已经看到同日初值，需核实首次公开时刻。",
    "earlier": "该参考月初值版本日与发布日相互印证，早于计划日。",
    "later": "该参考月初值版本日与发布日相互印证，晚于计划日。",
    "date_match": "该参考月初值版本日与发布日均为计划日，仅核对到日。",
}


def _sources(store: EvidenceStore, t: Tx, now: datetime, head: dict | None) -> tuple[dict, dict]:
    states = json.loads(head["detail"]) if head else {}
    sources, payloads = {}, {}
    today = now.astimezone(NY).date().isoformat()
    for series, release in _RELEASE.items():
        state = states[series] if head else dict(error="never_checked")
        facts = {}
        if state.get("evidence_id"):
            facts, state["first_seen_at"] = _read(
                store,
                t,
                state["evidence_id"],
                instant(head["created_at"]),
                _series_url(series),
                _PARSER,
                state["checked_at"],
            )
            if facts["series"] != series or (
                not state["error"]
                and (
                    not _verified(facts, release) or "dates" not in facts or "initial" not in facts
                )
            ):
                raise InvalidLedger("发布日凭据与系列不符")
            if not state["error"] and now - instant(state["observed_from"]) > MAX_AGE:
                state["error"] = "stale"
            if not state["error"] and (prior := state.get("previous")):
                facts["previous"], facts["previous_seen_at"] = _read(
                    store,
                    t,
                    prior["evidence_id"],
                    instant(head["created_at"]),
                    _series_url(series),
                    _PARSER,
                    prior["checked_at"],
                )
        elif not state["error"]:
            raise InvalidLedger("日历核对索引缺失凭据")
        bls = calendars._head(t, calendars.SOURCES[series], iso(now))
        days = facts.get("dates", [])
        sources[series] = dict(
            **state,
            release_id=release,
            observed_release_id=facts.get("release_id"),
            identity_verified=_verified(facts, release),
            bls_http_status=json.loads(bls["detail"]).get("http_status") if bls else None,
            latest_date=max((d for d in days if d <= today), default=None),
            future_dates=[d for d in days if d > today],
            latest_period=max(facts.get("initial", {}), default=None),
            detail=_REASONS.get(state["error"]),
        )
        payloads[series] = facts
    for series, peer in (("PAYEMS", "UNRATE"), ("UNRATE", "PAYEMS")):
        if not sources[peer]["error"]:
            payloads[series]["peer_initial"] = payloads[peer]["initial"]
            sources[series]["peer_evidence_id"] = sources[peer]["evidence_id"]
    return sources, payloads


def _compare(
    series: str, period: str, scheduled: str, now: datetime, source: dict, facts: dict
) -> dict:
    if _day(period).day != 1:
        raise InvalidLedger("无效的登记参考月")
    at = instant(scheduled)
    expected = at.astimezone(NY).date().isoformat()
    days = facts.get("dates", [])
    candidates = [d for d in days if d[:7] == expected[:7]]
    vintage = facts.get("initial", {}).get(period)
    previous = facts.get("previous", {})
    old_vintage = previous.get("initial", {}).get(period)
    peer = facts.get("peer_initial", {}).get(period)
    actual = match = None
    if source["error"]:
        reason = source["error"]
    elif old_vintage and old_vintage != vintage:
        reason = "vintage_changed"
    elif vintage:
        if vintage not in days:
            reason = "unconfirmed_vintage"
        elif vintage == expected and peer and peer != vintage:
            reason = "employment_conflict"
        elif vintage == expected and (
            instant(source["first_seen_at"]) < at
            or (old_vintage == vintage and instant(facts["previous_seen_at"]) < at)
        ):
            reason = "early_visibility"
        else:
            actual = vintage
            match = actual == expected
            reason = "date_match" if match else "earlier" if actual < expected else "later"
    elif expected in previous.get("dates", []) and expected not in days:
        reason = "listing_removed"
    elif any(d != expected for d in candidates):
        reason = "other_dates"
    elif now >= at:
        reason = "due_unverified"
    else:
        reason = "listed_only" if expected in candidates else "unlisted"
    return dict(
        series=series,
        release_id=_RELEASE[series],
        period=period,
        scheduled_at=iso(at),
        expected_date=expected,
        candidate_dates=candidates,
        vintage=vintage,
        previous_vintage=old_vintage,
        peer_vintage=peer,
        actual_date=actual,
        match=match,
        reason=reason,
        detail=_REASONS[reason],
        review=reason not in ("unlisted", "listed_only", "date_match"),
        evidence_id=source.get("evidence_id"),
        previous_evidence_id=source.get("previous", {}).get("evidence_id"),
    )


def status(db: Ledger, *, tx: Tx | None = None, as_of: str | None = None) -> dict:
    """Read at the ledger clock, including newly enrolled and overdue unresolved questions."""
    store = EvidenceStore(db)
    with nullcontext(tx) if tx is not None else db.tx() as t:
        now = instant(as_of) if as_of is not None else instant(db.clock())
        cutoff = iso(now)
        head = _head(t, cutoff)
        sources, facts = _sources(store, t, now, head)
        reference_id, entries = _reference(store, t, now)
        reference = {}
        for series in _RELEASE:
            reference[series] = {
                period: _compare(series, period, at, now, sources[series], facts[series])
                for period, at in entries.get(calendars.SOURCES[series], {}).items()
            }
        adapters = ["macro:" + metric for metric in _SERIES]
        questions = {}
        for q in t.all(
            f"""SELECT q.id,q.adapter,q.rule_json,q.rule_hash,q.params FROM questions q
                WHERE q.adapter IN ({",".join("?" for _ in adapters)}) AND q.created_at<=?
                AND NOT EXISTS (SELECT 1 FROM resolutions r WHERE r.question_id=q.id
                                AND r.verified_at<=?) ORDER BY q.id""",
            [*adapters, cutoff, cutoff],
        ):
            if sha(q["rule_json"].encode()) != q["rule_hash"]:
                raise InvalidLedger("冻结规则摘要不符")
            rule = json.loads(q["rule_json"])
            if rule["measurement"] != "first_release":
                continue
            metric = q["adapter"].removeprefix("macro:")
            if rule["metric"] != metric:
                raise InvalidLedger("冻结指标与适配器不符")
            series = _SERIES[metric]
            url, _, query = rule["source"].partition("?")
            calendar = json.loads(q["params"]).get("calendar", calendars.SOURCES[metric])
            source = sources[series]
            if (
                url != FRED
                or parse_qs(query, keep_blank_values=True).get("series_id") != [series]
                or calendar != calendars.SOURCES[metric]
            ):
                source = {**source, "error": "binding_conflict"}
            item = _compare(series, rule["period"], rule["window_end"], now, source, facts[series])
            baseline = reference[series].get(rule["period"])
            reference_at = baseline["scheduled_at"] if baseline else None
            conflict = bool(reference_at and reference_at != item["scheduled_at"])
            if conflict:
                item.update(review=True, detail=item["detail"] + " 登记时刻与人工参考表不同。")
            questions[q["id"]] = dict(
                **item,
                metric=metric,
                rule_hash=q["rule_hash"],
                reference_at=reference_at,
                reference_conflict=conflict,
            )
    rows = [row for periods in reference.values() for row in periods.values()]
    return dict(
        checked_at=head["created_at"] if head else None,
        precision="date",
        reference_id=reference_id,
        reference_summary=dict(
            entries=sum(len(periods) for periods in entries.values()),
            checks=len(rows),
            unknown=sum(row["match"] is None for row in rows),
            mismatches=sum(row["match"] is False for row in rows),
            review=sum(row["review"] for row in rows),
        ),
        reference=reference,
        sources=sources,
        questions=questions,
        errors=sum(bool(s["error"]) for s in sources.values()),
        mismatches=sum(q["match"] is False for q in questions.values()),
        unknown=sum(q["match"] is None for q in questions.values()),
        review_questions=[qid for qid, q in questions.items() if q["review"]],
    )


def reconcile(db: Ledger, *, feeds: Feeds | None = None, lease=None) -> dict:
    """Append notices and evidence-backed safety holds. Never change a rule or an outcome."""
    from .events import timeline

    report = refresh(db, feeds=feeds)
    notified = blocked = 0
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        stamp = db.now()
        current = _head(t, stamp)
        if not current or current["created_at"] != report["checked_at"]:
            raise InvalidLedger("日程核对快照已更新，需重读")
        for qid in report["review_questions"]:
            item = report["questions"][qid]
            q = t.one(
                """SELECT event_id,rule_hash FROM questions WHERE id=?
                        AND NOT EXISTS (SELECT 1 FROM resolutions r WHERE r.question_id=?)""",
                [qid, qid],
            )
            if not q:
                continue
            if item["rule_hash"] != q["rule_hash"]:
                raise InvalidLedger("核对后题目规则摘要改变")
            cause = item["reason"]
            eid = item["evidence_id"]
            if not eid:
                # Transport and identity failures are monitored at the source level.
                continue
            readable(t, eid, instant(stamp), strict=True)
            if item["match"] is False or cause in _CONFLICTS:
                record = dict(
                    question_id=qid,
                    rule_hash=q["rule_hash"],
                    evidence_id=eid,
                    reason=cause,
                    expected_date=item["expected_date"],
                    vintage=item["vintage"],
                )
                blocked += t.insert(
                    "artifacts",
                    kind="calendar_hold",
                    id=key("hold", qid),
                    ignore=True,
                    created_at=stamp,
                    detail=dumps(record),
                )
            elif cause not in ("other_dates", "listing_removed") and not item["reference_conflict"]:
                # Index lag or an unlisted future day is not evidence of a schedule change.
                continue
            message = f"{item['metric']} {item['period']} 预定于 {item['expected_date']}。{item['detail']}"
            aid = key(
                "calendar-check",
                qid,
                cause,
                item["candidate_dates"],
                item["vintage"],
                item["reference_conflict"],
            )
            if t.insert(
                "alerts",
                id=aid,
                level="review",
                question_id=qid,
                created_at=stamp,
                ignore=True,
                title="首发日期需复核",
                detail=message,
            ):
                notified += 1
                timeline(t, q["event_id"], stamp, "calendar_change", message, eid, unique=aid)
    return dict(
        checked_at=report["checked_at"],
        errors=report["errors"],
        precision="date",
        unknown=report["unknown"],
        checked=len(report["questions"]),
        mismatches=report["mismatches"],
        review_questions=report["review_questions"],
        new_holds=blocked,
        alerts=notified,
        reference_summary=report["reference_summary"],
    )
