"""STB EP 787. Two representations of one weekly BNSF delivery measure."""

from __future__ import annotations

import csv
import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, DecimalException
from io import StringIO
from itertools import islice
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from .common import dumps, instant, iso, key, sha
from .events import Identity
from .rules import Rule
from .sources import NY, Conflict, DataError, Feed, Feeds, IndexPending, Response, _day

if TYPE_CHECKING:
    from .contracts import Proposal

BNSF = "supply:stb:bnsf_oeta"
HOST = "opendata.stb.gov"
_DATASET = "ep-787-rail-service-data-public"
SOURCE = f"https://{HOST}/explore/assets/{_DATASET}/"
_API = f"https://{HOST}/api/explore/v2.1/catalog/datasets/{_DATASET}"
RECORDS = _API + "/records"
CSV = _API + "/exports/csv"
_CITES = (
    SOURCE,
    "https://www.stb.gov/reports-data/rail-service-data/",
    "https://www.stb.gov/wp-content/uploads/STB-1251-Methodology-BNSF-2026-07-08.pdf",
)
_MEASURE = "percentage_manifest_delivered_24_hours"
_WHERE = f"railroad_aar_reporting_mark='BNSF' AND measure_name_analytics='{_MEASURE}'"
_END = "report_period_end_date_analytics"
_ENTITY = Identity("stb", "BNSF", "BNSF Railway")
_TITLE = "BNSF 美国境内普通编组货运 OETA 24 小时内交付率"
_METRIC = "stb_ep787_bnsf_" + _MEASURE
_DAY = timedelta(days=1)
_WEEK = 7 * _DAY
_FRESH = timedelta(minutes=20)
_LIMIT = 100
_FIRST = date(2026, 7, 3)
_SCOPE = dict(
    railroad_aar_reporting_mark="BNSF",
    railroad_name="BNSF RAILWAY",
    measure_name_full="Percentage of Shipments in Manifest Service, Delivered within 24 hrs of OETA",
    measure_name_analytics=_MEASURE,
    measure_name_abbreviation=_MEASURE,
    sub_measure="System",
    sub_measure_analytics="SYSTEM",
    agency_name_abbreviation="STB",
    omb_control_number="2140-0046",
    report_regulation="49_CFR_1251",
    report_office_abbreviation="OE",
    report_name_full="WEEKLY RAILROAD SERVICE DATA REPORTING",
    report_name_abbreviation="wkly_railroad_service_data_reporting",
    report_collection_frequency="weekly",
    measure_confidentiality="Public",
    measure_data_type="decimal(18,5)",
)
_FIELDS = _SCOPE.keys() | {
    "fact_value",
    "fact_value_analytics",
    "report_period_start_date",
    "report_period_start_date_analytics",
    "report_period_end_date",
    _END,
    "report_line_number",
    "measure_scale",
    "measure_units",
    "report_amended_boolean",
}


def supports(name: str) -> bool:
    return name == BNSF


def _close(friday: date) -> datetime:
    """Exclusive Saturday boundary. Date arithmetic precedes conversion to UTC."""
    return _day((friday + _DAY).isoformat())


def _deadline(friday: date) -> datetime:
    return _day((friday - _WEEK).isoformat())


def _target(now: datetime) -> date:
    earliest = now + _WEEK + timedelta(hours=2)
    local = earliest.astimezone(NY).date()
    friday = local + (4 - local.weekday()) % 7 * _DAY
    if _day(friday.isoformat()) < earliest:
        friday += _WEEK
    return friday + _WEEK


def _params(endpoint: str, through: date | None) -> dict:
    where = _WHERE
    if through is not None:
        where += f" AND {_END} <= date'{through}'"
    params = dict(where=where, order_by=f"{_END} DESC", limit=_LIMIT)
    if endpoint == CSV:
        params["delimiter"] = ","
    return params


def _url(endpoint: str, through: date | None) -> str:
    return endpoint + "?" + urlencode(_params(endpoint, through))


def _through(end: datetime | None) -> date | None:
    if end is None:
        return None
    try:
        stamp = instant(end)
        friday = stamp.astimezone(NY).date() - _DAY
        if friday >= _FIRST and friday.weekday() == 4 and stamp == _close(friday):
            return friday
    except (ValueError, TypeError, AttributeError, OverflowError):
        pass
    raise DataError("BNSF 核验截止须为完整报告周结束后的美东周六零点")


def fact_urls(*, end: datetime | None = None) -> tuple[str, str]:
    """Return the exact public ledger URLs for a live or date-capped read, JSON first."""
    through = _through(end)
    return _url(RECORDS, through), _url(CSV, through)


RECORDS_URL, CSV_URL = fact_urls()


def _level(value: object) -> Decimal:
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,2})(?:\.[0-9]{1,3})?", str(value)):
        raise DataError("交付率阈值须用百分数，最多三位小数")
    level = Decimal(str(value))
    if level > 100:
        raise DataError("交付率须在 0% 至 100% 之间")
    return Decimal(f"{level:.3f}")


def _week(start: str, period: str, ratio: object, amended: object) -> dict:
    """Scale a proportion to thousandths of a percentage point without rounding."""
    friday = date.fromisoformat(period)
    if (
        friday.weekday() != 4
        or friday < _FIRST
        or period != friday.isoformat()
        or start != (friday - 6 * _DAY).isoformat()
    ):
        raise Conflict("STB 报告周须完整覆盖周六至周五")
    if str(amended) not in ("0", "1"):
        raise DataError("STB 修订标记缺失或无效")
    if not re.fullmatch(r"(?:0(?:\.[0-9]{1,5}0*)?|1(?:\.0+)?)", str(ratio)):
        raise DataError("STB 交付比须为 0 至 1 且精度不超过五位小数")
    whole, _, fraction = str(ratio).partition(".")
    milli = int(whole + fraction[:5].ljust(5, "0"))
    return dict(
        start=start,
        period=period,
        at=iso(_close(friday)),
        value=f"{milli // 1000}.{milli % 1000:03d}",
        amended=int(amended),
    )


def _project(item: dict, *, exported: bool) -> dict:
    """Only an aggregate BNSF percentage can enter the weekly series."""
    # EP 787 publishes the system proportion itself, with no counts or unit conversion.
    if not isinstance(item, dict) or item.keys() != _FIELDS:
        raise Conflict("STB 铁路周报字段变化，需核对维度、分子分母及计量方式")
    if any(item[k] != expected for k, expected in _SCOPE.items()):
        raise Conflict("STB 铁路公司、指标、系统维度或报告口径不符")
    one = "1" if exported else 1
    if (
        item["measure_units"] != ("" if exported else None)
        or any(
            type(item[k]) is not type(one) or item[k] != one
            for k in ("report_line_number", "measure_scale")
        )
        or type(item["report_amended_boolean"]) is not type(one)
    ):
        raise Conflict("STB 报告行、标度、计量单位或修订标记不符")
    if not exported and any(
        type(item[k]) not in (int, Decimal) for k in ("fact_value", "fact_value_analytics")
    ):
        raise DataError("STB JSON 交付比必须为数值")
    row = _week(
        item["report_period_start_date"],
        item["report_period_end_date"],
        item["fact_value"],
        item["report_amended_boolean"],
    )
    analytics = _week(
        item["report_period_start_date_analytics"],
        item[_END],
        item["fact_value_analytics"],
        item["report_amended_boolean"],
    )
    if row != analytics:
        raise Conflict("STB 原报和分析字段的日期或交付比不一致")
    return row


def _unique(items: list[tuple]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise Conflict("STB JSON 字段重复")
    return result


def _parse(endpoint: str, data: bytes) -> list[dict]:
    text = data.decode("utf-8-sig")
    if endpoint == RECORDS:
        page = json.loads(text, object_pairs_hook=_unique, parse_float=Decimal)
        count, items = page["total_count"], page["results"]
        if type(count) is not int or count <= 0 or not isinstance(items, list):
            raise DataError("STB 记录总数无效或暂缺")
        if len(items) != min(count, _LIMIT):
            raise DataError("STB 返回的记录数与声明不符")
    else:
        table = csv.DictReader(StringIO(text, newline=""), strict=True)
        fields = table.fieldnames
        if not fields or not all(fields) or len(fields) != len(set(fields)):
            raise Conflict("STB CSV 缺少表头或存在重复列名")
        items = list(islice(table, _LIMIT + 1))
        if not 1 <= len(items) <= _LIMIT or any(
            None in item or None in item.values() for item in items
        ):
            raise DataError("STB CSV 为空或列数不一致")
    rows = [_project(item, exported=endpoint == CSV) for item in reversed(items)]
    if (
        endpoint == RECORDS
        and count != (date.fromisoformat(rows[-1]["period"]) - _FIRST) // _WEEK + 1
    ):
        raise Conflict("STB EP 787 周次和累计记录数不一致")
    return rows


def _coverage(rows: list[dict], through: date | None) -> datetime:
    if not isinstance(rows, list) or not 1 <= len(rows) <= _LIMIT:
        raise DataError("BNSF 周报缺失或超过窗口上限")
    last = date.fromisoformat(rows[-1]["period"])
    if last.weekday() != 4 or last < _FIRST or (through and last > through):
        raise Conflict("BNSF 结束日超出指定报告期")
    if len(rows) != min(_LIMIT, (last - _FIRST) // _WEEK + 1):
        raise DataError("BNSF 周报覆盖不足")
    for i, row in enumerate(reversed(rows)):
        friday = last - i * _WEEK
        if (
            type(row["amended"]) is not int
            or row["amended"] not in (0, 1)
            or row
            != dict(
                start=(friday - 6 * _DAY).isoformat(),
                period=friday.isoformat(),
                at=iso(_close(friday)),
                value=str(_level(row["value"])),
                amended=row["amended"],
            )
        ):
            raise Conflict("BNSF 归档存在重复、缺周、周界错位或数值异常")
    return _close(last)


def _clock(checked: datetime, server: datetime | None, closed: datetime) -> None:
    if (
        server is None
        or not -timedelta(seconds=3) <= checked - server <= timedelta(minutes=15)
        or min(server, checked) < closed
    ):
        raise DataError("STB 缺少有效的近期 HTTP 日期，或观察周尚未结束")


def _details(endpoint: str, rows: list[dict]) -> dict:
    last = rows[-1]
    view = "JSON" if endpoint == RECORDS else "CSV"
    return dict(
        title=f"STB EP 787 · {_TITLE} · {view}",
        summary=(
            f"{last['period']} 报告周，{_TITLE} {last['value']}%，"
            f"共 {len(rows)} 周，其中 {sum(row['amended'] for row in rows)} 周有修订。"
            "JSON 与 CSV 来自同一份 STB 数据。"
        ),
    )


def _check_prior(feeds: Feeds, rows: list[dict], through: date | None, now: datetime) -> None:
    """A fresh HTTP Date cannot certify a withdrawn week or a silent rewrite."""
    # A rolling report and many different dated queries can contain the same fact.
    # Looking at the latest document per URL loses revisions once a week rolls out.
    with feeds.db.tx() as t:
        prior = t.all(
            """SELECT DISTINCT digest FROM evidence
               WHERE source=? AND url LIKE ? AND title=? AND fetched_at BETWEEN ? AND ?
                 AND isolation='structured' AND trust='official' AND retention='facts'""",
            [HOST, RECORDS + "?%", _details(RECORDS, rows)["title"], rows[0]["at"], iso(now)],
        )
    by_week = {row["period"]: row for row in rows}
    latest = rows[-1]["period"]
    for doc in prior:
        old = json.loads(feeds.store.body(doc))
        _coverage(old, None)
        if old[-1]["period"] > latest and (through is None or latest < through.isoformat()):
            raise Conflict("STB 已有报告周消失，需复核")
        for row in old:
            new = by_week.get(row["period"])
            if new and new != row and not new["amended"]:
                raise Conflict(f"STB {row['period']} 数值或修订标记与已留存证据冲突")


def _receipt(
    feeds: Feeds, response: Response, endpoint: str, rows: list[dict], through: date | None
) -> dict:
    from .polls import source_receipt

    doc = feeds.facts(response, payload=rows, cites=_CITES, **_details(endpoint, rows))
    checked = iso(response.fetched_at)
    with feeds.db.tx() as t:
        saved, check = source_receipt(t, doc["id"], checked)
    if (
        saved != doc
        or check["checked_at"] != checked
        or check["source_date"] != iso(response.server_at)
    ):
        raise Conflict("STB 证据与本次 HTTP 收据不一致")
    return dict(
        doc,
        checked_at=checked,
        server_at=check["source_date"],
        through=through.isoformat() if through else None,
    )


def fetch(feeds: Feeds, name: str, *, end: datetime | None = None) -> Feed:
    """Read a bounded current window, or the same window capped at a closed target."""
    if not supports(name):
        raise DataError("未登记的 STB 铁路指标")
    now = instant(feeds.db.clock())
    through = _through(end)
    if through and _close(through) > now:
        raise DataError("BNSF 目标周尚未结束")
    try:
        # Read the primary last so its real receipt is also the joint check time.
        export = feeds.request(CSV, _params(CSV, through))
        records = feeds.request(RECORDS, _params(RECORDS, through))
        if (
            not now <= export.fetched_at <= records.fetched_at <= instant(feeds.db.clock())
            or records.fetched_at - now > _FRESH
        ):
            raise DataError("STB 两次读取超时或时钟倒退")
        rows = _parse(RECORDS, records.data)
        closed = _coverage(rows, through)
        for response, endpoint in ((records, RECORDS), (export, CSV)):
            if response.url != _url(endpoint, through):
                raise Conflict("STB 地址或筛选范围不一致")
            _clock(response.fetched_at, response.server_at, _close(through) if through else closed)
        if _parse(CSV, export.data) != rows:
            raise Conflict("STB JSON 与 CSV 的单周数据或修订标记冲突")
        if through is None and records.fetched_at - closed >= 2 * _WEEK:
            raise DataError("BNSF 最新报告周已过期")
        _check_prior(feeds, rows, through, records.fetched_at)
    except DataError:
        raise
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        IndexError,
        OverflowError,
        RecursionError,
        DecimalException,
        csv.Error,
    ):
        raise DataError("STB 铁路报告字段、日期或格式无效") from None
    evidence = [
        _receipt(feeds, records, RECORDS, rows, through),
        _receipt(feeds, export, CSV, rows, through),
    ]
    feed = Feed(
        name,
        "supply",
        _ENTITY,
        _TITLE,
        _METRIC,
        "%",
        SOURCE,
        rows,
        evidence,
        records.fetched_at,
        precision=3,
    )
    _validate(feed)
    return feed


def _validate(feed: Feed) -> None:
    """Recheck the same projection after archive recovery and at each consumer."""
    if (
        (feed.adapter, feed.domain, feed.title, feed.metric, feed.unit, feed.source)
        != (BNSF, "supply", _TITLE, _METRIC, "%", SOURCE)
        or not isinstance(feed.entity, Identity)
        or feed.entity.aliases not in ((), [])
        or (feed.entity.namespace, feed.entity.external_id, feed.entity.name)
        != (_ENTITY.namespace, _ENTITY.external_id, _ENTITY.name)
        or type(feed.precision) is not int
        or feed.precision != 3
        or feed.revised is not False
        or feed.next_release is not None
        or type(feed.granularity) is not int
        or feed.granularity != 0
        or feed.coverage_start is not None
    ):
        raise Conflict("BNSF 主体、指标、单位、版本或日历不符")
    try:
        if len(feed.evidence) != 2 or len(set(feed.ids)) != 2:
            raise Conflict("须有 STB 同一数据集的 JSON 和 CSV 两份不同收据")
        primary, secondary = feed.evidence
        through = primary["through"]
        cap = None if through is None else date.fromisoformat(through)
        if cap and (cap.weekday() != 4 or cap.isoformat() != through):
            raise Conflict("BNSF 核验周界不符")
        closed = _coverage(feed.rows, cap)
        earliest = _close(cap) if cap else closed
        digest = sha(dumps(feed.rows).encode())
        if primary["checked_at"] != iso(feed.fetched_at) or secondary["through"] != through:
            raise Conflict("BNSF 收据范围或时钟不一致")
        for doc, endpoint in zip(feed.evidence, (RECORDS, CSV), strict=True):
            checked = instant(doc["checked_at"])
            server = instant(doc["server_at"])
            _clock(checked, server, earliest)
            url = _url(endpoint, cap)
            attrs = dict(
                **_details(endpoint, feed.rows),
                url=url,
                source=HOST,
                metadata={"parser": "facts-v1"},
                cites=sorted(_CITES),
                published_at=None,
            )
            signature = sha(dumps([attrs, digest, "official", "facts", "structured"]).encode())
            if (
                doc["url"] != url
                or doc["source"] != HOST
                or doc["title"] != attrs["title"]
                or doc["summary"] != attrs["summary"]
                or doc["published_at"] is not None
                or doc["trust"] != "official"
                or doc["retention"] != "facts"
                or doc["isolation"] != "structured"
                or doc["digest"] != digest
                or doc["fingerprint"] != digest
                or type(doc["version"]) is not int
                or doc["version"] < 1
                or doc["id"] != key("src", url, doc["version"], signature)
                or json.loads(doc["metadata"])
                != dict(parser="facts-v1", signature=signature, previous_projection=doc["prior_id"])
                or not earliest
                <= instant(doc["available_at"])
                == instant(doc["fetched_at"])
                <= checked
                or not timedelta() <= feed.fetched_at - checked <= _FRESH
            ):
                raise Conflict("BNSF 归档证据、内容摘要或可得时间不符")
    except DataError:
        raise
    except (
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        IndexError,
        OverflowError,
        RecursionError,
    ):
        raise DataError("STB 证据结构或时钟异常") from None


def verify_document(feed: Feed, doc: dict) -> None:
    """Compare a strict store read, including its body, to its own receipt."""
    _validate(feed)
    for receipt in feed.evidence:
        stored = {
            k: v for k, v in receipt.items() if k not in ("checked_at", "server_at", "through")
        }
        if doc == {**stored, "content": dumps(feed.rows)}:
            return
    raise Conflict("STB 持久化证据与铁路周报收据不符")


def _rule(friday: date, operator: str, threshold: object) -> Rule:
    from .contracts import LABELS

    if friday.weekday() != 4 or friday < _FIRST or operator not in LABELS:
        raise DataError("需要 EP 787 报告周的周五和有效的数值比较")
    level = _level(threshold)
    start = friday - 6 * _DAY
    period = friday.isoformat()
    return Rule(
        subject=_ENTITY.name,
        metric=_METRIC,
        unit="%",
        measurement="value",
        precision=3,
        source=SOURCE,
        period=period,
        event_id=key("period", _METRIC, period),
        claim=f"{start} 至 {friday}，{_TITLE}会{LABELS[operator]} {level}% 吗？",
        operator=operator,
        threshold=level,
        window_start=_day(start.isoformat()),
        window_end=_close(friday),
        timezone=NY.key,
        region="US",
        revision_policy="exact",
        version="stb_ep787_bnsf_oeta_unamended_v1",
        cancel_policy="review",
        exceptions=(
            "按 STB EP 787 的 BNSF 单周原预计到达时间（OETA）24 小时内交付比例，"
            "限美国境内普通编组货运，排除联运、汽车、单元列车和跨境运输。",
            "周六至周五，前一日周五美东零点停止出报。缺报待定，目标周修订或两种格式冲突送复核。",
        ),
    )


def _check_rule(rule: Rule) -> date:
    try:
        friday = date.fromisoformat(rule.period)
        expected = _rule(friday, rule.operator, rule.threshold)
    except (ValueError, TypeError, OverflowError) as exc:
        raise Conflict("BNSF 冻结规则的周次或比较口径无效") from exc
    if rule != expected:
        raise Conflict("BNSF 冻结规则的主体、指标、比较、窗口或版本不符")
    return friday


def _fresh(feed: Feed, cutoff: datetime) -> None:
    _validate(feed)
    if feed.evidence[0]["through"] is not None:
        raise DataError("限定目标周的核验快照不能用于预测")
    if any(
        not timedelta() <= cutoff - instant(doc["checked_at"]) <= _FRESH for doc in feed.evidence
    ):
        raise DataError("需使用截止前 20 分钟内核验的 BNSF 周报")
    if cutoff - instant(feed.last["at"]) >= 2 * _WEEK:
        raise DataError("BNSF 最新报告周已过期")
    if len(feed.rows) < 25:
        raise DataError("BNSF 需要至少 25 个完整的连续报告周")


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
        raise DataError("BNSF 只预测满足提前量的首个完整报告周交付率")
    friday = _target(now)
    rule = _rule(friday, operator, 80 if threshold is None else threshold)
    return Proposal(
        feed,
        rule,
        _deadline(friday),
        rule.event_id,
        ["供应链", "铁路货运", "交付时效"],
        dict(instrument=BNSF, parser="facts-v1", measurement="value"),
    )


def features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    cutoff = instant(cutoff)
    _fresh(feed, cutoff)
    friday = _check_rule(rule)
    if cutoff >= _deadline(friday) or friday > _target(cutoff):
        raise DataError("BNSF 预测已截止或目标超出可建题范围")
    return dict(
        domain="supply",
        metric=_METRIC,
        operator=rule.operator,
        threshold=str(rule.threshold),
        measurement="value",
        precision=3,
        horizon_steps=(friday - date.fromisoformat(feed.last["period"])) // _WEEK,
        season_steps=None,
        history=[row["value"] for row in feed.rows],
    )


def reported(rule: Rule, feed: Feed, doc: dict) -> tuple[Decimal, datetime, datetime, None]:
    """Only an authenticated, unamended observation can reach the deterministic resolver."""
    friday = _check_rule(rule)
    verify_document(feed, doc)
    if doc["id"] != feed.ids[0] or feed.evidence[0]["through"] not in (None, rule.period):
        raise Conflict("BNSF 核验主凭据或指定报告周不符")
    if feed.fetched_at < rule.window_end:
        raise DataError("BNSF 观察周尚未结束")
    if friday > date.fromisoformat(feed.last["period"]):
        if feed.fetched_at - rule.window_end < 2 * _WEEK:
            raise IndexPending("等待 STB 列出 BNSF 目标周")
        raise DataError("STB 目标周长期缺报，保持未决")
    matches = [row for row in feed.rows if row["period"] == rule.period]
    if len(matches) != 1:
        raise DataError("BNSF 快照未覆盖目标周")
    if matches[0]["amended"]:
        raise Conflict("BNSF 目标周存在修订，需复核")
    # No publication timestamp is supplied. Do not award lead time for publication lag.
    return Decimal(matches[0]["value"]), rule.window_end, rule.window_end, None
