"""EIA weekly physical crude receipts. No configuration, registration or I/O at import."""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from typing import TYPE_CHECKING
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from defusedxml import ElementTree

from .common import dumps, instant, iso, key, sha
from .events import Identity
from .rules import Observation, Rule, resolve
from .sources import NY, Conflict, DataError, Feed, Feeds, Response, _day

if TYPE_CHECKING:
    from .contracts import Proposal

IMPORTS = "supply:eia:crude_imports"
PANEL = {IMPORTS: {}}
WORKBOOK = "https://ir.eia.gov/wpsr/psw01.2.xlsx"
TABLE = "https://ir.eia.gov/wpsr/psw02.2.csv"
CLOCK = "https://ir.eia.gov/wpsr/psw00.json"
CALENDAR = "https://www.eia.gov/petroleum/supply/weekly/schedule.php"
ARCHIVE = "https://www.eia.gov/petroleum/supply/weekly/archive/"
_TITLE = "美国原油日均进口量（含战略储备进口）"
_METRIC = "WCRIMUS2"
_ENTITY = Identity("eia", _METRIC, _TITLE)
_UNIT = "千桶/日"
_UNITS = "thousand barrels per day"
_LABEL = f"Weekly U.S. Imports of Crude Oil  ({_UNITS})"
_FIELDS = [
    "Release_Date",
    "Date",
    "Description",
    "Sourcekey",
    "Frequency",
    "Value",
    "Units",
    "Suppression_Flag",
]
_WEEK = timedelta(days=7)
_DAY = timedelta(days=1)
_FRESH = timedelta(minutes=20)
_FIRST = date(2023, 12, 29)
_WARMUP = 104
# SHA-256 of [period, issue date, WCRIMUS2] triples from individual Table 1 issues.
# Never bless the rolling workbook as its own independent historical reference.
_ARCHIVE_SHA = {
    154: "141be3385501a1427a291f5fb3d4c3502e9a3a89d1109d0298e8393429934c85",
    155: "24156806bc06ffccbf114bfdf06b41ead83c3dcb51057c42bc1486a6c85bb451",
    156: "632cbe81e1c9de70ca92ad6734b29c71ba3314e966d3e32a979623ca07e99d7f",
}
_AUDITED = max(_ARCHIVE_SHA)
# Actual exceptions in the 2024–25 archive, keyed by the ordinary Wednesday.
_THURSDAYS = {
    "2024-01-03",
    "2024-01-17",
    "2024-02-21",
    "2024-05-29",
    "2024-06-19",
    "2024-09-04",
    "2024-10-16",
    "2024-11-13",
    "2025-01-01",
    "2025-01-22",
    "2025-02-19",
    "2025-05-28",
    "2025-09-03",
    "2025-10-15",
    "2025-11-12",
}
_CHRISTMAS = {
    date(2024, 12, 25): date(2024, 12, 27),
    date(2025, 12, 24): date(2025, 12, 29),
}


def supports(name: str) -> bool:
    return name == IMPORTS


def _schedule(week: date) -> datetime:
    from .expansion import _schedule as wpsr_schedule

    stamp = wpsr_schedule(week)
    if week.weekday() != 4 or stamp is None:
        raise DataError("EIA 调查周无已核验的发布日历")
    return stamp


def _issue(week: date) -> date:
    if week.year >= 2026:
        return _schedule(week).astimezone(NY).date()
    wed = week + 5 * _DAY
    if wed.isoformat() in _THURSDAYS:
        return wed + _DAY
    return _CHRISTMAS.get(wed, wed)


def _volume(value: object) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,6}(?:\.0+)?", str(value)):
        raise DataError("需要正整数千桶/日，不能缺报或自行舍入")
    return int(Decimal(str(value)))


def _row(week: date, value: object) -> dict:
    period = week.isoformat()
    # EIA-804 closes at 07:00 ET. This is not an information-availability clock.
    return dict(
        period=period,
        at=iso(_day(period, 7)),
        value=_volume(value),
        release_date=_issue(week).isoformat(),
    )


def _csv_row(data: bytes) -> dict:
    table = csv.DictReader(data.decode("utf-8-sig").splitlines(), strict=True)
    if table.fieldnames != _FIELDS:
        raise Conflict("EIA CSV 表头变化，需复核单位和修订标记")
    found = []
    for item in table:
        if item["Sourcekey"] != _METRIC and item["Description"] != _LABEL:
            continue
        if (
            None in item
            or item["Sourcekey"] != _METRIC
            or item["Description"] != _LABEL
            or item["Units"] != _UNITS
            or item["Frequency"] not in ("Weekly", "4-Week", "Change from Prior Week")
        ):
            raise Conflict("EIA 原油进口范围、频率或单位冲突")
        if item["Frequency"] != "Weekly":
            continue
        week = date.fromisoformat(item["Date"])
        row = _row(week, item["Value"])
        if (
            item["Suppression_Flag"] != ""
            or item["Date"] != row["period"]
            or item["Release_Date"] != row["release_date"]
        ):
            raise Conflict("EIA 当周被抑制或发布日期与周历不符")
        found.append(row)
    if len(found) != 1:
        raise DataError("缺少唯一的 WCRIMUS2 单周数值")
    return found[0]


def _workbook(data: bytes, week: date) -> list[dict]:
    """Read only the fixed Contents and weekly Data 2 layout, without evaluating formulas."""
    with ZipFile(BytesIO(data)) as book:

        def xml(member: str):
            name = f"xl/{member}.xml"
            if book.namelist().count(name) != 1 or book.getinfo(name).file_size > 4 * 1024**2:
                raise DataError("EIA 工作簿组件缺失、重复或过大")
            if book.getinfo(name).flag_bits & 1:
                raise DataError("EIA 工作簿组件不应加密")
            return ElementTree.fromstring(book.read(name), forbid_dtd=True)

        strings = [s.findtext("{*}t") for s in xml("sharedStrings")]
        contents = xml("worksheets/sheet1").find("{*}sheetData")
        sheet = xml("worksheets/sheet3").find("{*}sheetData")

    def cells(rows, *, numeric=False):
        result = {}
        for row in rows:
            for cell in row:
                ref = cell.attrib["r"]
                if numeric and not re.fullmatch(r"[AF][0-9]+", ref):
                    continue
                if ref in result or cell.find("{*}f") is not None:
                    raise Conflict("工作簿含重复位置或公式")
                value = cell.findtext("{*}v")
                kind = cell.get("t", "n")
                if kind == "s" and not numeric and value.isascii() and value.isdigit():
                    value = strings[int(value)]
                elif kind != "n":
                    raise DataError("工作簿单元格类型不符")
                result[ref] = value
        return result

    meta, header = cells(contents), cells(sheet[:3])
    if (
        meta["B3"] != "U.S. Petroleum Balance Sheet"
        or meta["B8"] != "Data 2"
        or meta["C8"] != "Petroleum Supply"
        or meta["E8"] != "Weekly"
        or meta["B11"] != "Release Date:"
        or meta["B12"] != "Next Release Date:"
        or meta["C16"] != "Energy Information Administration"
        or header["B1"] != "Data 2: Petroleum Supply"
        or header["A2"] != "Sourcekey"
        or header["A3"] != "Date"
        or header["F2"] != _METRIC
        or header["F3"] != _LABEL
        or list(header.values()).count(_METRIC) != 1
    ):
        raise Conflict("EIA 工作簿表名、字段或单位不符")
    for ref, expected in (("F8", week), ("C11", _issue(week)), ("C12", _issue(week + _WEEK))):
        if datetime.strptime(meta[ref], "%m/%d/%Y").date() != expected:
            raise Conflict("工作簿调查周、本期或下期发布日期与官方周历冲突")
    count = (week - _FIRST) // _WEEK + 1
    if count < min(_ARCHIVE_SHA) or len(sheet) < count + 3:
        raise DataError("EIA 周报缺少已核验历史")
    tail = cells(sheet[-count:], numeric=True)
    rows = []
    for i, record in enumerate(sheet[-count:]):
        number = record.attrib["r"]
        expected = _FIRST + i * _WEEK
        if tail["A" + number] != str((expected - date(1899, 12, 30)).days):
            raise Conflict("工作簿周次有缺口、重复或错位")
        rows.append(_row(expected, tail["F" + number]))
    return rows


def _digest(data: object) -> str:
    return sha(dumps(data).encode())


def _check_history(rows: list[dict]) -> None:
    if len(rows) < min(_ARCHIVE_SHA):
        raise DataError("EIA 周报历史不足")
    for i, row in enumerate(rows):
        if type(row["value"]) is not int or row != _row(_FIRST + i * _WEEK, row["value"]):
            raise Conflict("EIA 历史数值、周次或可得日期有误")
    audited = [[x["period"], x["release_date"], x["value"]] for x in rows[:_AUDITED]]
    if _digest(audited) != _ARCHIVE_SHA.get(len(audited)):
        raise Conflict("历史与逐期 EIA 周报不符，禁止将修订值引入样本")


def _archive_url(row: dict) -> str:
    stamp = row["release_date"].replace("-", "_")
    if stamp < "2026_10_21":
        file = "csv/table1.csv"
    elif stamp < "2026_12_09":
        file = "download/table1.csv"
    else:
        file = "download/psw01.2.csv"
    return f"{ARCHIVE}{stamp[:4]}/{stamp}/{file}"


def _request(feeds: Feeds, url: str) -> Response:
    r = feeds.request(url)
    if r.url != url:
        raise Conflict("EIA 返回地址不符")
    # CDN Date is second-resolution and can lead the receipt clock slightly. It
    # never advances the observation clock or authorizes a future publication.
    if not r.server_at:
        raise DataError("EIA 缺少 HTTP 日期")
    age = r.fetched_at - r.server_at
    if not -timedelta(seconds=3) <= age <= timedelta(minutes=15):
        raise DataError("EIA 缺少近期可信的 HTTP 日期")
    return r


def _check_prior(feeds: Feeds, rows: list[dict], at: datetime) -> None:
    """Each post-audit week needs its own current receipt or its dated Table 1 edition."""
    known = _AUDITED
    for doc in feeds.store.as_of([WORKBOOK], at, strict=True):
        prior = json.loads(doc["content"])
        if rows[: len(prior)] != prior:
            raise Conflict(f"EIA 已留存的进口量有更改或回退，需复核 {doc['id']}")
        known = max(known, len(prior))
    # The regular weekly path only needs ir.eia.gov. Never override the host allowlist
    # for a cold start or a missed edition. Nor may a backfill settle a rolled target.
    for row in rows[known:-1]:
        issue = _request(feeds, _archive_url(row))
        if not at <= issue.fetched_at <= feeds.db.clock():
            raise DataError("EIA 归档补查时间倒退或来自未来")
        if _csv_row(issue.data) != row:
            raise Conflict("EIA 补查的当期周报与工作簿历史不符")
        at = issue.fetched_at


def _published(clock: Response, row: dict) -> datetime:
    from .expansion import _wpsr_revised

    # Only the common WPSR header supplies the publication clock. No stock value is read.
    document = clock.json()
    meta = document["metadata"]
    stamp = _schedule(date.fromisoformat(row["period"]))
    if (
        meta["source"] != "U.S. Energy Information Administration"
        or meta["release_name"] != "Weekly Petroleum Status Report"
        or meta["periodicity"] != "Weekly"
        or meta["time_period"]["end_date"] != row["period"]
        or meta["release_date"] != row["release_date"]
        or datetime.strptime(meta["release_time"], "%I:%M %p").time() != stamp.astimezone(NY).time()
        or _wpsr_revised(document)
    ):
        raise Conflict("EIA 当期周报时间、版本与冻结日历冲突")
    return stamp


def fetch(feeds: Feeds, name: str, *, end: datetime | None = None) -> Feed:
    """Always read the current issue. An old settlement boundary cannot rewind a release."""
    if not supports(name):
        raise DataError("未登记的运输指标")
    try:
        table = _request(feeds, TABLE)
        current = _csv_row(table.data)
        week = date.fromisoformat(current["period"])
        clock = _request(feeds, CLOCK)
        published = _published(clock, current)
        next_release = _schedule(week + _WEEK)
        book = _request(feeds, WORKBOOK)
        if (
            not published <= table.fetched_at <= clock.fetched_at <= book.fetched_at < next_release
            or any(r.server_at < published for r in (table, clock, book))
        ):
            raise DataError("EIA 周报尚未发布、已过期或获取时钟异常")
        rows = _workbook(book.data, week)
        if current != rows[-1]:
            raise Conflict("EIA 全国进口量与表 2 当期单周值冲突")
        _check_history(rows)
        _check_prior(feeds, rows, book.fetched_at)
        fetched = feeds.db.clock()
        if not book.fetched_at <= fetched < next_release or fetched - table.fetched_at > _FRESH:
            raise DataError("EIA 周报核验期间跨期或用时过长")
    except DataError:
        raise
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        IndexError,
        OverflowError,
        csv.Error,
        BadZipFile,
        ZlibError,
        NotImplementedError,
        ElementTree.ParseError,
    ):
        raise DataError("EIA 原油进口工作簿、CSV 或发布元数据格式异常") from None

    note = (
        f"U.S. Energy Information Administration（{current['release_date']}），"
        f"截至 {week} 当周进口原油日均 {current['value']} 千桶。"
    )
    evidence = [
        feeds.facts(
            book,
            title=f"EIA · {_TITLE} · 表 1",
            payload=rows,
            summary=note + f"下期 {iso(next_release)}，共 {len(rows)} 周。",
            published_at=published,
            cites=[
                CLOCK,
                CALENDAR,
                ARCHIVE,
                _archive_url(current),
                *(_archive_url(row) for row in rows[_AUDITED:-1]),
            ],
        ),
        feeds.facts(
            table,
            title=f"EIA · {_TITLE} · 表 2",
            payload=current,
            summary=note,
            published_at=published,
            cites=[CLOCK],
        ),
    ]
    feed = Feed(
        IMPORTS,
        "supply",
        _ENTITY,
        _TITLE,
        _METRIC,
        _UNIT,
        WORKBOOK,
        rows,
        evidence,
        fetched,
        next_release=next_release,
    )
    _validate(feed)
    return feed


def _validate(feed: Feed) -> None:
    if (
        (feed.adapter, feed.domain, feed.entity, feed.title, feed.metric, feed.unit, feed.source)
        != (IMPORTS, "supply", _ENTITY, _TITLE, _METRIC, _UNIT, WORKBOOK)
        or feed.precision != 0
        or feed.revised is not False
    ):
        raise Conflict("EIA 运输主体、指标、单位、来源或版本不符")
    if not feed.rows or len(feed.evidence) != 2:
        raise DataError("需要 EIA 工作簿和当期表 2 两份官方证据")
    try:
        _check_history(feed.rows)
        week = date.fromisoformat(feed.last["period"])
        published = _schedule(week)
        if (
            feed.next_release != _schedule(week + _WEEK)
            or not published <= feed.fetched_at < feed.next_release
        ):
            raise DataError("EIA 归档时钟或下期发布日期不符")
        for doc, url, payload in zip(
            feed.evidence, (WORKBOOK, TABLE), (feed.rows, feed.last), strict=True
        ):
            available, received = instant(doc["available_at"]), instant(doc["fetched_at"])
            if (
                not doc["id"]
                or doc["url"] != url
                or doc["source"] != "ir.eia.gov"
                or doc["trust"] != "official"
                or doc["retention"] != "facts"
                or doc["isolation"] != "structured"
                or doc["digest"] != _digest(payload)
                or doc["published_at"] != iso(published)
                or not published <= available <= received <= feed.fetched_at
            ):
                raise Conflict("EIA 进口量双表的证据、内容摘要或获取时间不符")
        if feed.ids[0] == feed.ids[1]:
            raise Conflict("EIA 交叉核对证据重复")
    except DataError:
        raise
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise DataError("EIA 运输归档结构或时间无效") from None


def _fresh(feed: Feed, cutoff: datetime) -> None:
    _validate(feed)
    if not timedelta() <= cutoff - feed.fetched_at <= _FRESH:
        raise DataError("需要截止前 20 分钟内获取的进口周报")


def _after_issue(day: str) -> datetime:
    """Date-only historical tables become usable at the next Eastern midnight."""
    return _day((date.fromisoformat(day) + _DAY).isoformat())


def _rule(history: list[dict], *, operator="gt", threshold=None, archive=False) -> Rule:
    from .contracts import LABELS

    if operator not in LABELS or len(history) < _WARMUP:
        raise DataError("进口量需要数值比较与至少两年连续周报")
    threshold = _volume(history[-1]["value"] if threshold is None else threshold)
    target = date.fromisoformat(history[-1]["period"]) + _WEEK
    period = target.isoformat()
    if archive:
        end = _after_issue(_issue(target).isoformat())
        version = "wpsr_imports_archive_v1_"
        policy = "逐期核对周报归档，仅作历史回放，按美东发布日次日零点可用。"
    else:
        end = _schedule(target)
        version = "wpsr_imports_current_v1_"
        policy = (
            "仅核验目标周仍为当期时的 WPSR 表 1 与表 2，按 WCRIMUS2 单周总进口日均值。"
            "排除净进口、四周均值与库存，已滚动不补判，修订或冲突送复核。"
        )
    return Rule(
        subject=_TITLE,
        metric=_METRIC,
        unit=_UNIT,
        source=WORKBOOK,
        period=period,
        claim=f"截至 {period} 当周，{_TITLE}会{LABELS[operator]} {threshold} {_UNIT}吗？",
        operator=operator,
        threshold=threshold,
        precision=0,
        measurement="value",
        window_start=_day(period, 7),
        window_end=end,
        timezone="America/New_York",
        region="US",
        event_id=key("period", _METRIC, period),
        cancel_policy="review",
        revision_policy="exact",
        version=version + _digest(history),
        exceptions=(policy,),
    )


def _deadline(rule: Rule) -> datetime:
    return _day(rule.window_end.astimezone(NY).date().isoformat())


def propose(
    feed: Feed,
    *,
    now: datetime,
    days: int | None = None,
    steps: int | None = None,
    operator: str = "gt",
    threshold: float | str | None = None,
    measurement: str | None = None,
    until: datetime | None = None,
) -> Proposal:
    from .contracts import Proposal

    now = instant(now)
    _fresh(feed, now)
    if measurement not in (None, "value") or any(x is not None for x in (days, steps, until)):
        raise ValueError("原油进口量只预测下一次官方周报")
    rule = _rule(feed.rows, operator=operator, threshold=threshold)
    # The settlement workbook must also have a checkable Next Release Date.
    _schedule(date.fromisoformat(rule.period) + _WEEK)
    deadline = _deadline(rule)
    if deadline <= now + timedelta(minutes=2):
        raise DataError("已过进口量周报建题截止时间")
    return Proposal(
        feed,
        rule,
        deadline,
        rule.event_id,
        ["供应链", "能源运输", "原油进口"],
        {"instrument": IMPORTS, "parser": "facts-v1", "calendar": CALENDAR},
    )


def _check_rule(rule: Rule, history: list[dict]) -> None:
    if rule != _rule(history, operator=rule.operator, threshold=rule.threshold):
        raise Conflict("冻结的进口量规则、目标周或历史版本已改变")


def _inputs(rule: Rule, history: list[dict]) -> dict:
    return dict(
        domain="supply",
        metric=_METRIC,
        operator=rule.operator,
        threshold=str(rule.threshold),
        measurement="value",
        precision=0,
        horizon_steps=1,
        season_steps=52,
        history=[row["value"] for row in history],
    )


def features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    cutoff = instant(cutoff)
    _fresh(feed, cutoff)
    _check_rule(rule, feed.rows)
    if cutoff >= _deadline(rule):
        raise DataError("已到美东发布日，停止预测")
    return _inputs(rule, feed.rows)


def reported(rule: Rule, feed: Feed, doc: dict) -> tuple[Decimal, datetime, datetime, None]:
    """Settlement passes the ledger's strict read of the primary evidence."""
    _validate(feed)
    if any(doc.get(k) != value for k, value in feed.evidence[0].items()):
        raise Conflict("揭晓证据与 EIA 工作簿不符")
    if "content" in doc and doc["content"] != dumps(feed.rows):
        raise Conflict("揭晓证据与 EIA 工作簿不符")
    if feed.fetched_at < rule.window_end or feed.last["period"] != rule.period:
        raise DataError("目标周尚未公布或已经滚动，禁止从历史补判")
    _check_rule(rule, feed.rows[:-1])
    return Decimal(feed.last["value"]), rule.window_start, instant(doc["published_at"]), None


def _result(feed: Feed, stop: int, rule: Rule) -> dict:
    row = feed.rows[stop]
    if row["period"] != rule.period or _after_issue(row["release_date"]) != rule.window_end:
        raise Conflict("进口量回放的目标周或发布日期错位")
    observed = Observation(
        subject=_TITLE,
        metric=_METRIC,
        unit=_UNIT,
        region="US",
        source=WORKBOOK,
        event_id=rule.event_id,
        period=row["period"],
        window_start=instant(row["at"]),
        window_end=rule.window_end,
        measurement="value",
        version=rule.expected_version,
        evidence_id=feed.ids[0],
        observed_at=instant(row["at"]),
        value=row["value"],
        published_at=rule.window_end,
        available_at=feed.fetched_at,
        retrieved_at=feed.fetched_at,
        complete=True,
        exceptions_checked=True,
    )
    return {
        **resolve(rule, [observed], now=feed.fetched_at).model_dump(mode="json"),
        "target_slice": [stop, stop + 1],
        "issue_url": _archive_url(row),
        "observation": observed.model_dump(mode="json"),
    }


def replay(
    feed: Feed, *, start: datetime | None = None, end: datetime | None = None
) -> Iterator[dict]:
    """Expanding one-week forecasts. Only the resolver receives the target observation."""
    from . import engines
    from .replay import HOLDOUT, START

    _validate(feed)
    start = instant(start) if start else START
    end = min(instant(end), feed.fetched_at) if end else feed.fetched_at
    for stop in range(_WARMUP, len(feed.rows)):
        history = feed.rows[:stop]
        available = [_after_issue(row["release_date"]) for row in history]
        cutoff = available[-1]
        rule = _rule(history, archive=True)
        if cutoff < start or rule.window_end > end:
            continue
        if cutoff >= _day(_issue(date.fromisoformat(rule.period)).isoformat()):
            raise DataError("前期周报尚不可得，禁止同日回放")
        x = _inputs(rule, history)
        try:
            arms = engines.predict(**x, cutoff_at=cutoff, available_at=available)
            refusal = None
        except engines.Abstain as exc:
            arms, refusal = {}, str(exc)
        frozen = rule.model_dump(mode="json")
        stage = (
            "holdout"
            if cutoff >= HOLDOUT
            else "boundary"
            if rule.window_end >= HOLDOUT
            else "early"
        )
        yield dict(
            sample_id=key("sample", IMPORTS, iso(cutoff), rule.period),
            adapter=IMPORTS,
            series=IMPORTS,
            domain="supply",
            event_id=key("cluster", IMPORTS, rule.event_id),
            cohort="replay",
            stage=stage,
            production_eligible=False,
            cutoff_at=iso(cutoff),
            archive_fetched_at=iso(feed.fetched_at),
            history_count=stop,
            history_slice=[0, stop],
            last_input_at=iso(available[-1]),
            history_sha256=_digest(history),
            features_sha256=_digest(x),
            rule=frozen,
            rule_sha256=_digest(frozen),
            arms=arms,
            refusal=refusal,
            resolution=_result(feed, stop, rule),
        )
