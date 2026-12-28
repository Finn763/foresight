"""SHFE silver daily settlements for local, non-commercial research. No I/O on import."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .common import dumps, instant, iso, key, sha
from .events import Identity
from .rules import Observation, Rule, resolve
from .sources import Conflict, DataError, Feed, Feeds, Response

if TYPE_CHECKING:
    from .contracts import Proposal

AG2706 = "price:shfe:ag2706:settlement"
_STEPS = 2
PANEL = {AG2706: {"measurement": "settlement", "steps": _STEPS}}
HOST = "www.shfe.com.cn"
SOURCE = f"https://{HOST}/reports/businessdata/prmsummary/"
SETTLEMENT = f"https://{HOST}/data/busiparamdata/future/Settlement"
DAILY = f"https://{HOST}/data/tradedata/future/dailydata/kx"
_SYMBOL = "ag2706"
_ENTITY = Identity("shfe", _SYMBOL, "上海期货交易所白银期货 ag2706")
_TITLE = f"{_ENTITY.name} 每日结算价"
_DAILY_TITLE = "上期所日交易快讯 · ag2706 结算核对"
_METRIC = "shfe_ag2706_daily_settlement"
_UNIT = "元/千克"
_ZONE = ZoneInfo("Asia/Shanghai")
_DAY = timedelta(days=1)
_FRESH = timedelta(minutes=20)
_BUFFER = timedelta(minutes=2)
_HISTORY = 25  # 24 complete settlement-to-settlement returns
_WINDOW = 40

# SHFE holiday schedules 〔2025〕157 and 〔2026〕302. Stop before the delivery month.
_FIRST = date(2026, 10, 8)
_LAST = date(2027, 5, 31)
_CLOSED = {
    date(2027, 1, 1),
    *(date(2027, 2, i) for i in range(5, 14)),
    date(2027, 4, 5),
    *(date(2027, 5, i) for i in range(1, 6)),
}
_SESSIONS = tuple(
    day
    for day in (_FIRST + i * _DAY for i in range((_LAST - _FIRST).days + 1))
    if day.weekday() < 5 and day not in _CLOSED
)
# 2026-10-08 Daily Express. Each scheduled session must advance both exchange counters.
_FIRST_ISSUE = 8246
_FIRST_TRADE_DAY = 8254
_FIRST_2027 = _SESSIONS.index(date(2027, 1, 4))


def supports(name: str) -> bool:
    return name == AG2706


def _stamp(day: date, hour=15, minute=0) -> datetime:
    return datetime.combine(day, time(hour, minute), _ZONE).astimezone(UTC)


def _index(day: date) -> int:
    if day not in _SESSIONS:
        raise DataError("不在已核验的上期所 ag2706 交易日历内")
    return _SESSIONS.index(day)


def _latest(now: datetime) -> date:
    if now.astimezone(_ZONE).date() > _LAST:
        raise DataError("ag2706 已进入交割月，禁止自动换月")
    for day in reversed(_SESSIONS):
        if _stamp(day) <= now:
            return day
    raise DataError("上期所交易日历尚未覆盖当前日期")


def _window(day: date) -> tuple[date, ...]:
    stop = _index(day) + 1
    if stop < _WINDOW:
        raise DataError("已核验日历内的连续交易日不足")
    return _SESSIONS[stop - _WINDOW : stop]


def _url(day: date, base=SETTLEMENT) -> str:
    return f"{base}{day:%Y%m%d}.dat"


def _price(value: object) -> int:
    # ag is quoted in whole CNY/kg. Never round a report or threshold onto the grid.
    if not re.fullmatch(r"[1-9][0-9]{0,8}(?:\.0+)?", str(value)):
        raise DataError("白银结算价和阈值必须为正整数元/千克")
    return int(Decimal(str(value)))


def _digest(payload: object) -> str:
    return sha(dumps(payload).encode())


def _unique(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Conflict("上期所报告含重复字段")
    return obj


def _check_clock(server: datetime | None, checked: datetime, updated: datetime, day: date) -> None:
    if (
        not server
        or not -timedelta(seconds=3) <= checked - server <= timedelta(minutes=15)
        or not _stamp(day) < updated < _stamp(day + _DAY, 0)
        or min(server, checked) < updated + _BUFFER
    ):
        raise DataError("上期所报告未结算、未稳定或 HTTP 时钟异常")


def _request(feeds: Feeds, day: date, base: str) -> tuple[Response, dict, datetime]:
    url = _url(day, base)
    r = feeds.request(url)
    if r.url != url or len(r.data) > 1024**2:
        raise Conflict("上期所日档来源或大小异常")
    data = json.loads(r.data.decode("utf-8-sig"), object_pairs_hook=_unique, parse_float=str)
    if data["report_date"] != day.strftime("%Y%m%d"):
        raise Conflict("上期所日档与指定交易日不符")
    updated = datetime.strptime(data["update_date"], "%Y%m%d %H:%M:%S").replace(tzinfo=_ZONE)
    if updated.strftime("%Y%m%d %H:%M:%S") != data["update_date"]:
        raise DataError("上期所日档更新时间格式异常")
    _check_clock(r.server_at, r.fetched_at, updated, day)
    if r.fetched_at > feeds.db.clock():
        raise DataError("上期所回执来自未来")
    return r, data, updated


def _one(data: dict, table: str, **identity) -> dict:
    records = data[table]
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        raise DataError("上期所日档缺少合约列表")
    matches = [row for row in records if all(row[k] == v for k, v in identity.items())]
    if not matches:
        raise DataError("无指定合约的正式结算记录")
    if len(matches) != 1:
        raise Conflict("上期所同日同合约重复")
    row = matches[0]
    for obj in (data, row):
        if obj.get("status") in ("revised", "corrected") or any(
            obj.get(k) not in (None, False, "", "false") for k in ("revised", "revision_flag")
        ):
            raise Conflict("上期所日档带有修订标记")
        if (
            obj.get("status", "settled") not in ("final", "settled")
            or obj.get("settled", True) is not True
            or obj.get("is_final", True) is not True
        ):
            raise DataError("上期所日档状态未确认结算完成")
    return row


def _settlement(feeds: Feeds, day: date) -> tuple[Response, dict]:
    r, data, updated = _request(feeds, day, SETTLEMENT)
    row = _one(data, "Settlement", INSTRUMENTID=_SYMBOL)
    if row["TRADINGDAY"] != data["report_date"]:
        raise Conflict("结算参数合约交易日错位")
    return r, dict(
        period=day.isoformat(),
        contract=_SYMBOL,
        measurement="settlement",
        at=iso(_stamp(day)),
        updated_at=iso(updated),
        value=_price(row["SETTLEMENTPRICE"]),
    )


def _daily(feeds: Feeds, day: date) -> tuple[Response, dict]:
    """An issue number signifies post-settlement. This table can veto, never supply a price."""
    r, data, updated = _request(feeds, day, DAILY)
    if data["o_code"] != "0000" or any(
        not re.fullmatch(r"[1-9][0-9]{0,7}", str(data.get(k)))
        for k in ("o_year_num", "o_total_num", "o_trade_day")
    ):
        raise DataError("日交易快讯未出正式结算期号")
    index = _index(day)
    if (
        (data["o_year"], data["o_month"], data["o_day"]) != (f"{day:%Y}", f"{day:%m}", f"{day:%d}")
        or int(data["o_total_num"]) != _FIRST_ISSUE + index
        or int(data["o_trade_day"]) != _FIRST_TRADE_DAY + index
        or int(data["o_year_num"]) != (182 + index if day.year == 2026 else index - _FIRST_2027 + 1)
    ):
        raise Conflict("日交易快讯日期、期号或累计交易日与冻结日历冲突")
    row = _one(data, "o_curinstrument", PRODUCTID="ag_f", DELIVERYMONTH="2706")
    if (row["PRODUCTCLASS"], row["PRODUCTGROUPID"], row["PRODUCTNAME"]) != ("1", "ag", "白银"):
        raise Conflict("日交易快讯白银期货品种冲突")
    price = _price(row["SETTLEMENTPRICE"])
    previous = _price(row["PRESETTLEMENTPRICE"])
    if str(row["ZD2_CHG"]) != str(price - previous):
        raise Conflict("日交易快讯结算涨跌额与前结算价不符")
    return r, dict(
        period=day.isoformat(),
        contract=_SYMBOL,
        updated_at=iso(updated),
        issue=int(data["o_total_num"]),
        value=price,
        previous=previous,
    )


def _rows(rows: list[dict], day: date, as_of: datetime) -> None:
    if not isinstance(rows, list) or len(rows) != _WINDOW:
        raise DataError("上期所结算历史不完整")
    for row, session in zip(rows, _window(day), strict=True):
        updated = instant(row["updated_at"])
        if (
            type(row["value"]) is not int
            or row
            != dict(
                period=session.isoformat(),
                at=iso(_stamp(session)),
                contract=_SYMBOL,
                measurement="settlement",
                value=_price(row["value"]),
                updated_at=iso(updated),
            )
            or not _stamp(session) < updated < _stamp(session + _DAY, 0)
            or updated + _BUFFER > as_of
        ):
            raise Conflict("上期所结算历史有缺口、重复、时间或合约错位")


def _prior(feeds: Feeds, day: date, now: datetime) -> dict[str, dict]:
    """Overlapping dated snapshots also cover late verification of an older question."""
    index = _index(day)
    overlap = _SESSIONS[max(_WINDOW - 1, index - _WINDOW + 1) : index + _WINDOW]
    prior = {}
    for doc in feeds.store.as_of([_url(d) for d in overlap if _stamp(d) <= now], now, strict=True):
        rows = json.loads(doc["content"])
        last = date.fromisoformat(rows[-1]["period"])
        if (
            doc["url"] != _url(last)
            or doc["source"] != HOST
            or doc["title"] != _TITLE
            or doc["trust"] != "official"
            or doc["retention"] != "facts"
            or _digest(rows) != doc["digest"]
        ):
            raise Conflict("上期所既有证据不匹配")
        _rows(rows, last, instant(doc["available_at"]))
        for row in rows:
            if prior.setdefault(row["period"], row) != row:
                raise Conflict("既有上期所同日结算记录存在冲突")
    return prior


def fetch(feeds: Feeds, name: str, *, end: datetime | None = None) -> Feed:
    """Only the public, dated reports. An explicit end must be the exact session boundary."""
    if not supports(name):
        raise DataError("未登记的结算价合约")
    now = instant(feeds.db.clock())
    day = _latest(now) if end is None else instant(end).astimezone(_ZONE).date()
    days = _window(day)
    if (end is not None and instant(end) != _stamp(day)) or now < _stamp(day) + _BUFFER:
        raise DataError("未到指定交易日结算时间或窗口错位")
    try:
        bulletin, proof = _daily(feeds, day)
        if bulletin.fetched_at < now:
            raise DataError("上期所日交易快讯回执早于请求")
        prior = _prior(feeds, day, now)
        reuse = end is None and day.isoformat() in prior
        rows = []
        checked = bulletin.fetched_at
        for session in days:
            saved = prior.get(session.isoformat())
            # Recheck the entire window on each new trading day and on every resolution.
            if reuse and saved and session < days[-2]:
                rows.append(saved)
                continue
            report, row = _settlement(feeds, session)
            if report.fetched_at < checked:
                raise DataError("上期所回执时间倒退")
            checked = report.fetched_at
            if saved and saved != row:
                raise Conflict(f"ag2706 {session} 已留存结算记录发生修订")
            rows.append(row)
        _rows(rows, day, checked)
        if (proof["previous"], proof["value"]) != (rows[-2]["value"], rows[-1]["value"]):
            raise Conflict("上期所结算参数与日交易快讯的前结算或当日结算不符")
        for doc in feeds.store.as_of([bulletin.url], checked, strict=True):
            if doc["digest"] != _digest(proof):
                raise Conflict("上期所当期日交易快讯发生修订")
        if checked - now > _FRESH or (end is None and _latest(checked) != day):
            raise DataError("上期所查询跨交易日或超时")
    except DataError:
        raise
    except (
        KeyError,
        ValueError,
        IndexError,
        AttributeError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        raise DataError("上期所结算报告缺少字段或结构、日期、数值异常") from None

    note = f"{day} ag2706 每日结算价 {rows[-1]['value']} {_UNIT}。上海期货交易所，限非商业研究。"
    primary = feeds.facts(
        report,
        title=_TITLE,
        summary=note,
        payload=rows,
        cites=[SOURCE, bulletin.url, *(_url(d) for d in days[:-1])],
    )
    secondary = feeds.facts(
        bulletin,
        title=_DAILY_TITLE,
        summary=note,
        payload=proof,
    )
    evidence = [
        dict(primary, checked_at=iso(checked), server_at=iso(report.server_at)),
        dict(
            secondary,
            checked_at=iso(bulletin.fetched_at),
            server_at=iso(bulletin.server_at),
            proof=proof,
        ),
    ]
    feed = Feed(
        name, "price", _ENTITY, _TITLE, _METRIC, _UNIT, SOURCE, rows, evidence, checked, precision=0
    )
    _validate(feed)
    return feed


def _validate(feed: Feed) -> None:
    """Validate the two projections again on deserialization and at every consumer."""
    if (
        (feed.adapter, feed.domain, feed.title, feed.metric, feed.unit, feed.source)
        != (AG2706, "price", _TITLE, _METRIC, _UNIT, SOURCE)
        or not isinstance(feed.entity, Identity)
        or feed.entity.aliases
        or (feed.entity.namespace, feed.entity.external_id, feed.entity.name)
        != (_ENTITY.namespace, _SYMBOL, _ENTITY.name)
        or feed.revised is not False
        or type(feed.precision) is not int
        or feed.precision != 0
        or feed.granularity != 0
        or feed.next_release is not None
        or feed.coverage_start is not None
    ):
        raise Conflict("上期所结算价主体、单位、来源、精度或版本不符")
    try:
        if not feed.rows or not feed.evidence or len(feed.evidence) != 2:
            raise DataError("须有结算历史和两份上期所证据")
        day = date.fromisoformat(feed.last["period"])
        _rows(feed.rows, day, feed.fetched_at)
        primary, secondary = feed.evidence
        proof = secondary["proof"]
        if (
            primary["checked_at"] != iso(feed.fetched_at)
            or feed.ids[0] == feed.ids[1]
            or type(proof["issue"]) is not int
            or proof["issue"] != _FIRST_ISSUE + _index(day)
            or type(proof["value"]) is not int
            or type(proof["previous"]) is not int
            or proof
            != dict(
                period=day.isoformat(),
                contract=_SYMBOL,
                updated_at=iso(proof["updated_at"]),
                issue=proof["issue"],
                value=feed.last["value"],
                previous=feed.rows[-2]["value"],
            )
        ):
            raise Conflict("结算价与上期所日交易快讯或快照时钟不符")
        for doc, url, title, payload, updated in (
            (primary, _url(day), _TITLE, feed.rows, feed.last["updated_at"]),
            (secondary, _url(day, DAILY), _DAILY_TITLE, proof, proof["updated_at"]),
        ):
            checked, server = instant(doc["checked_at"]), instant(doc["server_at"])
            _check_clock(server, checked, instant(updated), day)
            if (
                doc["id"]
                != key("src", url, doc["version"], json.loads(doc["metadata"])["signature"])
                or doc["url"] != url
                or doc["title"] != title
                or doc["source"] != HOST
                or doc["trust"] != "official"
                or doc["retention"] != "facts"
                or doc["isolation"] != "structured"
                or doc["digest"] != _digest(payload)
                or doc["published_at"] is not None
                or not instant(updated) + _BUFFER
                <= instant(doc["available_at"])
                == instant(doc["fetched_at"])
                <= checked
                or not timedelta() <= feed.fetched_at - checked <= _FRESH
            ):
                raise Conflict("上期所结构化证据、摘要或可得时间不符")
    except DataError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
        raise DataError("上期所结算归档结构或时钟异常") from None


def _matches(receipt: dict, doc: dict) -> bool:
    # The latest HTTP clocks and decoded bulletin are not columns in the evidence ledger.
    return all(
        k in doc and doc[k] == value
        for k, value in receipt.items()
        if k not in ("checked_at", "server_at", "proof")
    )


def verify_document(feed: Feed, doc: dict) -> None:
    """Bind one strict EvidenceStore.read result to its own immutable projection."""
    _validate(feed)
    primary, secondary = feed.evidence
    for receipt, payload in ((primary, feed.rows), (secondary, secondary["proof"])):
        if _matches(receipt, doc) and doc.get("content") == dumps(payload):
            return
    raise Conflict("上期所持久化证据与结算历史或日交易快讯不匹配")


def _fresh(feed: Feed, cutoff: datetime) -> None:
    _validate(feed)
    if (
        not timedelta() <= cutoff - feed.fetched_at <= _FRESH
        or feed.last["period"] != _latest(cutoff).isoformat()
    ):
        raise DataError("须使用截止前 20 分钟内核验的最近已结交易日，禁止倒推预测")


def _rule(history: list[dict], *, operator="gt", threshold=None, replay=False) -> Rule:
    from .contracts import LABELS

    if len(history) < _HISTORY or operator not in LABELS:
        raise DataError("须有 25 期连续结算价和有效数值比较")
    index = _index(date.fromisoformat(history[-1]["period"]))
    if index + _STEPS >= len(_SESSIONS):
        raise DataError("目标超出核验日历或已进入交割月")
    prior, target = _SESSIONS[index + 1 : index + 1 + _STEPS]
    period = target.isoformat()
    level = _price(history[-1]["value"] if threshold is None else threshold)
    prefix = "shfe_replay_v1_" if replay else "shfe_ag2706_v1_"
    policy = (
        "按抓取日归档的指定交易日 ag2706 业务结算参数回放，可能含事后修订，未逐日复查快讯。"
        if replay
        else "只认指定交易日 ag2706 业务结算参数，缺报待定，日历、修订或快讯冲突送复核。"
    )
    return Rule(
        subject=_ENTITY.name,
        metric=_METRIC,
        unit=_UNIT,
        source=SOURCE,
        period=period,
        event_id=key("period", _METRIC, period),
        claim=f"{period} 交易日，{_TITLE}会{LABELS[operator]} {level} {_UNIT}吗？",
        operator=operator,
        threshold=Decimal(level),
        precision=0,
        measurement="settlement",
        # The preceding business evening is a conservative boundary even on no-night holidays.
        window_start=_stamp(prior, 20, 55),
        window_end=_stamp(target),
        timezone=_ZONE.key,
        region="CN",
        revision_policy="exact",
        version=prefix + _digest(history[-_HISTORY:]),
        cancel_policy="review",
        exceptions=(policy + "排除收盘、盘中触及、指数和交割结算，不换月。",),
    )


def _deadline(rule: Rule) -> datetime:
    return _stamp(rule.window_start.astimezone(_ZONE).date(), 14, 55)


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
    if (
        measurement not in (None, "settlement")
        or days is not None
        or until is not None
        or (steps is not None and (type(steps) is not int or steps != _STEPS))
    ):
        raise ValueError("只支持第二个交易日 ag2706 的每日结算价")
    rule = _rule(feed.rows, operator=operator, threshold=threshold)
    deadline = _deadline(rule)
    if now + _BUFFER >= deadline:
        raise DataError("已过结算题建题期限")
    return Proposal(
        feed,
        rule,
        deadline,
        rule.event_id,
        ["价格", "贵金属", "白银期货"],
        dict(instrument=AG2706, parser="facts-v1", measurement="settlement", steps=_STEPS),
    )


def _check_rule(rule: Rule, history: list[dict]) -> None:
    try:
        expected = _rule(history, operator=rule.operator, threshold=rule.threshold)
    except ValueError as exc:
        raise Conflict("冻结的结算规则无效") from exc
    if rule != expected:
        raise Conflict("冻结合约、结算口径、观察窗口或历史版本改变")


def _inputs(rule: Rule, history: list[dict]) -> dict:
    # Count sessions to the frozen target. Never move that target with the head of a new feed.
    try:
        remaining = _index(date.fromisoformat(rule.period)) - _index(
            date.fromisoformat(history[-1]["period"])
        )
    except (ValueError, TypeError) as exc:
        raise Conflict("冻结的结算交易日无效") from exc
    if not 1 <= remaining <= _STEPS:
        raise DataError("目标结算已知或历史不在冻结预测区间内")
    return dict(
        domain="price",
        metric=_METRIC,
        operator=rule.operator,
        threshold=str(rule.threshold),
        measurement="settlement",
        history_measurement="settlement",
        precision=0,
        horizon_steps=remaining,
        history=[row["value"] for row in history[-_HISTORY:]],
    )


def features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    cutoff = instant(cutoff)
    _fresh(feed, cutoff)
    if cutoff >= _deadline(rule):
        raise DataError("已达结算题预测截止时间")
    x = _inputs(rule, feed.rows)
    # Authenticate exactly the 25 inputs at creation, even if a subsequent session has elapsed.
    stop = len(feed.rows) - (_STEPS - x["horizon_steps"])
    _check_rule(rule, feed.rows[:stop])
    return x


def reported(rule: Rule, feed: Feed, doc: dict) -> tuple[Decimal, datetime, datetime, None]:
    _validate(feed)
    if not _matches(feed.evidence[0], doc) or (
        "content" in doc and doc["content"] != dumps(feed.rows)
    ):
        raise Conflict("揭晓证据与上期所结算参数不匹配")
    if rule.period != feed.last["period"] or feed.fetched_at < rule.window_end:
        raise DataError("尚无指定交易日已结算的报告")
    _check_rule(rule, feed.rows[:-_STEPS])
    # Use session end to guard scoring. The exchange reports an update, not a first-public time.
    return Decimal(feed.last["value"]), rule.window_end, rule.window_end, None


def _result(feed: Feed, rule: Rule, index: int) -> dict:
    row = feed.rows[index]
    if row["period"] != rule.period or instant(row["at"]) != rule.window_end:
        raise Conflict("回放结算日与冻结目标错位")
    at = feed.fetched_at
    obs = Observation(
        subject=_ENTITY.name,
        metric=_METRIC,
        unit=_UNIT,
        source=SOURCE,
        region="CN",
        event_id=rule.event_id,
        period=row["period"],
        measurement="settlement",
        window_start=rule.window_start,
        window_end=rule.window_end,
        observed_at=instant(row["at"]),
        value=row["value"],
        version=rule.expected_version,
        evidence_id=feed.ids[0],
        published_at=instant(row["updated_at"]),
        available_at=at,
        retrieved_at=at,
        complete=True,
        exceptions_checked=True,
    )
    return {
        **resolve(rule, [obs], now=at).model_dump(mode="json"),
        "target_slice": [index, index + 1],
        "issue_url": _url(date.fromisoformat(row["period"])),
        "observation": obs.model_dump(mode="json"),
    }


def replay(
    feed: Feed, *, start: datetime | None = None, end: datetime | None = None
) -> Iterator[dict]:
    """A retrieved-vintage simulation only. Historical inputs mature at local midnight or later."""
    from . import engines
    from .replay import HOLDOUT, START

    _validate(feed)
    start = instant(start) if start else START
    end = min(instant(end), feed.fetched_at) if end else feed.fetched_at
    for stop in range(_HISTORY, len(feed.rows) - _STEPS + 1):
        begin = stop - _HISTORY
        history = feed.rows[begin:stop]
        available = [
            max(
                _stamp(date.fromisoformat(r["period"]) + _DAY, 0),
                instant(r["updated_at"]) + _BUFFER,
            )
            for r in history
        ]
        cutoff = available[-1]
        rule = _rule(history, replay=True)
        if cutoff < start or cutoff >= _deadline(rule) or rule.window_end > end:
            continue
        x = _inputs(rule, history)
        frozen = rule.model_dump(mode="json")
        try:
            arms = engines.predict(**x, cutoff_at=cutoff, available_at=available)
            refusal = None
        except engines.Abstain as exc:
            arms, refusal = {}, str(exc)
        target = stop + _STEPS - 1
        if instant(feed.rows[target]["updated_at"]) + _BUFFER > end:
            continue
        yield dict(
            sample_id=key("sample", AG2706, iso(cutoff), rule.period),
            adapter=AG2706,
            series=AG2706,
            domain="price",
            event_id=key("cluster", AG2706, rule.event_id),
            cohort="replay",
            production_eligible=False,
            stage="holdout"
            if cutoff >= HOLDOUT
            else "boundary"
            if rule.window_end >= HOLDOUT
            else "early",
            cutoff_at=iso(cutoff),
            archive_fetched_at=iso(feed.fetched_at),
            history_count=len(history),
            history_slice=[begin, stop],
            history=[dict(row) for row in history],
            last_input_at=iso(cutoff),
            history_sha256=_digest(history),
            features_sha256=_digest(x),
            available_at=[iso(t) for t in available],
            features=x,
            rule=frozen,
            rule_sha256=_digest(frozen),
            arms=arms,
            refusal=refusal,
            resolution=_result(feed, rule, target),
        )
