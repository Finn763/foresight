"""Opt-in BLS monthly changes. No enrollment, settings, network or ledger at import time."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from . import calendars
from .common import dumps, instant, iso, key, sha
from .events import Identity
from .rules import Observation, Rule, resolve
from .sources import FRED, NY, Conflict, DataError, Feed, Feeds, Response, _day

if TYPE_CHECKING:
    from .contracts import Proposal
    from .db import Ledger

CPI = "macro:CPI_MOM"
PAYROLLS = "macro:PAYEMS_CHANGE"
CALENDAR_SOURCES = {"CPI_MOM": calendars.CPI, "PAYEMS_CHANGE": calendars.EMPLOYMENT}
_START = "2008-01-01"
_DATES = "https://api.stlouisfed.org/fred/release/dates"
_BLS = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
_DAY = timedelta(days=1)
_MISSING = (None, "", ".")


@dataclass(frozen=True)
class _Spec:
    series: str
    bls: str
    release: int
    title: str
    unit: str
    precision: int
    default: str

    @property
    def source(self) -> str:
        return f"{FRED}?series_id={self.series}&output_type=2"


_SPECS = {
    CPI: _Spec("CPIAUCSL", "CUSR0000SA0", 10, "美国季调 CPI-U 环比", "%", 1, "0.2"),
    PAYROLLS: _Spec("PAYEMS", "CES0000000001", 50, "美国季调非农就业月增减", "人", 0, "100000"),
}


def supports(name: str) -> bool:
    return name in _SPECS


def _date(text: str) -> date:
    day = date.fromisoformat(text)
    if day.isoformat() != text:
        raise DataError("日期不是 YYYY-MM-DD")
    return day


def _next(period: str) -> str:
    return (_date(period).replace(day=28) + 4 * _DAY).replace(day=1).isoformat()


def _previous(period: str) -> str:
    return (_date(period) - _DAY).replace(day=1).isoformat()


def _available(row: dict) -> datetime:
    # A vintage is a date, not an intraday release receipt. Allow the whole day to pass.
    return datetime.combine(_date(row["vintage"]) + _DAY, time(12), UTC)


def _level(spec: _Spec, raw: str) -> Decimal:
    pattern = r"[0-9]{1,9}(?:\.[0-9]{1,3})?" if spec.series == "CPIAUCSL" else r"[0-9]{1,9}"
    if not isinstance(raw, str) or not re.fullmatch(pattern, raw) or Decimal(raw) <= 0:
        raise DataError("季调水平值缺失、非正或精度异常")
    return Decimal(raw)


def _change(spec: _Spec, current: str, previous: str) -> str:
    with localcontext(Context(prec=40, rounding=ROUND_HALF_UP)):
        a, b = _level(spec, current), _level(spec, previous)
        if spec.series == "PAYEMS":
            return str((a - b) * 1000)
        pct = ((a - b) * 100 / b).quantize(Decimal("0.1"))
        return str(pct if pct else Decimal("0.0"))


def _unique(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Conflict("来源包含重复字段或版本列")
    return obj


def _fred(feeds: Feeds, url: str, **params) -> tuple[Response, list[dict]]:
    public = dict(file_type="json", realtime_start=_START, **params)
    response = feeds.request(url, {**public, "api_key": feeds.settings.fred_api_key})
    if response.url != url + "?" + urlencode(public):
        raise Conflict("FRED 查询标识不符")
    data = json.loads(response.data, object_pairs_hook=_unique)
    rows = data["observations" if url == FRED else "release_dates"]
    if (
        data["realtime_start"] != _START
        or data["realtime_end"] != params["realtime_end"]
        or data["offset"] != 0
        or not isinstance(rows, list)
        or not rows
        or data["count"] != len(rows)
    ):
        raise DataError("FRED 日期范围、分页或记录数异常")
    if url == FRED and (
        data["output_type"] != params["output_type"]
        or data["units"] != "lin"
        or data["observation_start"] != _START
        or data["file_type"] != "json"
    ):
        raise Conflict("ALFRED 首发或版本矩阵口径不符")
    return response, rows


def _by_month(rows: list[dict], end: str) -> dict[str, dict]:
    result = {}
    for item in rows:
        p = item["date"]
        if _date(p).day != 1 or not _START <= p <= end or p in result:
            raise DataError("月度观察期重复或越界")
        result[p] = item
    return result


def _archive(
    spec: _Spec, initial: list, matrix: list, dates: list, end: str
) -> tuple[list[dict], bool]:
    releases = set()
    for entry in dates:
        d = entry["date"]
        if entry["release_id"] != spec.release or d in releases or not _START <= d <= end:
            raise Conflict("官方发布日序列不符")
        releases.add(_date(d).isoformat())
    first = _by_month(initial, end)
    levels = _by_month(matrix, end)
    columns = {}
    for obs in levels.values():
        for field in obs.keys() - {"date"} - columns.keys():
            if not re.fullmatch(spec.series + r"_[0-9]{8}", field):
                raise Conflict("ALFRED 版本列不属于预期序列")
            d = date.fromisoformat(field[-8:]).isoformat()
            if not _START <= d <= end:
                raise DataError("ALFRED 版本列越界")
            columns[field] = d
    result = []
    for p, item in sorted(first.items()):
        v = _date(item["realtime_start"])
        vintage = v.isoformat()
        valid_until = _date(item["realtime_end"]).isoformat()
        if not _next(p) <= vintage <= valid_until <= end or (v - _date(p)).days > 120:
            raise DataError("初值版本与观察月不符")
        if item["value"] in _MISSING:
            continue
        # A first print can also be the base of a jointly released next month.
        # Check it even when this month's own change cannot be computed.
        col = f"{spec.series}_{v:%Y%m%d}"
        row = levels.get(p, {})
        current = row.get(col)
        if any(
            columns[k] < vintage and val not in _MISSING for k, val in row.items() if k != "date"
        ):
            raise Conflict(f"{p} 在声明的首版日前已有非空版本")
        if current in _MISSING:
            continue
        if _level(spec, current) != _level(spec, item["value"]):
            raise Conflict(f"{p} 的首发值与同版矩阵 {col} 不符")
        # Only this column can supply the base, including legitimate revisions.
        prior = _previous(p)
        previous = levels.get(prior, {}).get(col)
        if previous in _MISSING or vintage not in releases:
            continue
        if result and vintage < result[-1]["vintage"]:
            raise DataError("首发顺序与参考月倒置")
        result.append(
            dict(
                at=iso(_day(p)),
                period=p,
                vintage=vintage,
                column=col,
                initial=item["value"],
                current=current,
                previous_period=prior,
                previous=previous,
                value=_change(spec, current, previous),
            )
        )
    if not result:
        raise DataError("无可核对的同版月度首发")
    # If a later month is incomplete or either level has since changed, the original
    # pair is still historical evidence. It cannot be certified as the rolling release.
    last = result[-1]
    p = last["period"]
    current_issue = (
        p == max(first) == max(levels)
        and first[p]["realtime_end"] == end
        and all(
            val not in _MISSING and _level(spec, val) == Decimal(last[field])
            for month, field in ((p, "current"), (last["previous_period"], "previous"))
            for col, val in levels[month].items()
            if col != "date" and columns[col] > last["vintage"]
        )
    )
    return result, current_issue


def _actual(response: Response, spec: _Spec, row: dict) -> dict | None:
    """The rolling BLS API can corroborate only the latest pair, never old initial values."""
    data = json.loads(response.data, object_pairs_hook=_unique)
    if data["status"] != "REQUEST_SUCCEEDED":
        return None
    series = data["Results"]["series"]
    if len(series) != 1 or series[0]["seriesID"] != spec.bls or response.url != _BLS + spec.bls:
        raise Conflict("BLS 序列身份不符")
    months = {}
    for item in series[0]["data"]:
        if item["period"] == "M13":
            continue
        if not re.fullmatch(r"M(0[1-9]|1[0-2])", item["period"]):
            raise DataError("BLS 月份编号异常")
        p = _date(f"{item['year']}-{item['period'][1:]}-01").isoformat()
        if p in months:
            raise Conflict("BLS 参考月重复")
        months[p] = item
    p, prev = row["period"], row["previous_period"]
    if (
        max(months, default=None) != p
        or prev not in months
        or [m for m, obs in months.items() if obs.get("latest") == "true"] != [p]
    ):
        return None
    for month, field in ((p, "current"), (prev, "previous")):
        item = months[month]
        notes = [note["code"] for note in item["footnotes"] if note]
        if notes != (["P"] if spec.series == "PAYEMS" else []):
            return None
        if item["value"] in _MISSING or _level(spec, item["value"]) != Decimal(row[field]):
            return None
    return dict(
        series=spec.bls, latest=p, current=months[p]["value"], previous=months[prev]["value"]
    )


def _joint_disagrees(spec: _Spec, prior: dict, row: dict) -> bool:
    """The same observation in the same vintage must agree in either role."""
    return (
        prior["period"] == row["previous_period"]
        and prior["vintage"] == row["vintage"]
        and _level(spec, prior["current"]) != _level(spec, row["previous"])
    )


def _check_previous(feeds: Feeds, spec: _Spec, last: dict, as_of: datetime) -> None:
    """A day-granularity archive can change in place. Do not certify two different first prints."""
    with feeds.db.tx() as t:
        versions = t.all(
            """SELECT id, digest FROM evidence WHERE url=? AND trust='official'
                AND isolation='structured' AND retention='facts' AND fetched_at BETWEEN ? AND ?""",
            [spec.source, iso(_day(_next(last["period"]))), iso(as_of)],
        )
    for doc in versions:
        prior = json.loads(feeds.store.body(doc))[-1]
        if prior["period"] > last["period"]:
            raise Conflict("月变化来源退回到更早的观察月")
        if _joint_disagrees(spec, prior, last):
            raise Conflict(f"同一次发布的上月水平曾出现不同记录，须核查证据 {doc['id']}")
        if prior["period"] == last["period"] and (
            prior["vintage"] != last["vintage"]
            or any(Decimal(prior[k]) != Decimal(last[k]) for k in ("current", "previous"))
        ):
            raise Conflict(f"同一观察月的首版日或两项水平曾出现不同记录，须核查证据 {doc['id']}")


def fetch(feeds: Feeds, name: str, *, end: datetime | None = None) -> Feed:
    """Fetch one sanitized, reproducible projection. A bounded archive cannot certify a live result."""
    if not supports(name) or not feeds.settings.fred_api_key:
        raise DataError("需要受支持的月变化指标及现有 FRED 授权")
    now = instant(feeds.db.clock())
    through = now.astimezone(NY).date()
    if end is not None:
        through = (min(instant(end), now) - timedelta(days=1, hours=12)).date()
    elif now < _day(through.isoformat(), 8, 30):
        through -= _DAY
    spec = _SPECS[name]
    limit = through.isoformat()
    args = dict(series_id=spec.series, observation_start=_START, realtime_end=limit)
    try:
        a, initial = _fred(feeds, FRED, output_type=4, **args)
        b, dates = _fred(feeds, _DATES, release_id=spec.release, realtime_end=limit)
        bls = feeds.request(_BLS + spec.bls) if end is None else None
        r, matrix = _fred(feeds, FRED, output_type=2, **args)
        rows, current_issue = _archive(spec, initial, matrix, dates, limit)
        last = rows[-1]
        refs = [a.url, b.url, r.url]
        if bls is not None:
            refs.append(bls.url)
            actual = _actual(bls, spec, last)
            scheduled = _day(last["vintage"], 8, 30)
            if (
                current_issue
                and actual
                and all(
                    resp.server_at and scheduled <= min(resp.server_at, resp.fetched_at)
                    for resp in (a, b, r, bls)
                )
            ):
                _check_previous(feeds, spec, last, r.fetched_at)
                last["bls"] = actual
    except DataError:
        raise
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
        raise DataError("月变化来源的结构、日期或数值异常") from None
    title = spec.title
    doc = feeds.facts(
        r,
        url=spec.source,
        title=f"ALFRED · {title}首发",
        summary=(
            f"共 {len(rows)} 个同版月变化，末期 {last['period']}，"
            f"版本日 {last['vintage']}，{last['value']} {spec.unit}。"
            + ("BLS 当期两值已核对。" if "bls" in last else "缺少当期复核，仅供历史研究。")
        ),
        payload=rows,
        cites=refs,
    )
    metric = name.removeprefix("macro:")
    return Feed(
        name,
        "macro",
        Identity("bls", metric, title),
        title,
        metric,
        spec.unit,
        spec.source,
        rows,
        [doc],
        r.fetched_at,
        precision=spec.precision,
    )


def _validate(feed: Feed) -> _Spec:
    spec = _SPECS.get(feed.adapter)
    if (
        not spec
        or feed.domain != "macro"
        or feed.adapter != "macro:" + feed.metric
        or feed.entity != Identity("bls", feed.metric, spec.title)
        or (feed.title, feed.unit, feed.precision) != (spec.title, spec.unit, spec.precision)
        or feed.source != spec.source
    ):
        raise Conflict("月变化序列、单位或官方来源不符")
    if feed.revised or not feed.rows or len(feed.evidence) != 1:
        raise DataError("缺少唯一未修订的月变化归档")
    doc = feed.evidence[0]
    if (
        not doc.get("id")
        or doc.get("url") != spec.source
        or doc.get("source") != "api.stlouisfed.org"
        or doc.get("trust") != "official"
        or doc.get("isolation") != "structured"
        or doc.get("retention") != "facts"
        or doc.get("digest") != sha(dumps(feed.rows).encode())
        or instant(doc["available_at"]) > instant(doc["fetched_at"])
        or instant(doc["fetched_at"]) > feed.fetched_at
    ):
        raise Conflict("月变化证据、内容摘要或可得时刻不匹配")
    prior = None
    for row in feed.rows:
        p, v = row["period"], row["vintage"]
        if (
            _date(p).day != 1
            or p < _START
            or (prior is not None and (p <= prior["period"] or v < prior["vintage"]))
            or v < _next(p)
            or (_date(v) - _date(p)).days > 120
            or _day(v) > feed.fetched_at
            or row["at"] != iso(_day(p))
            or row["previous_period"] != _previous(p)
            or row["column"] != f"{spec.series}_{_date(v):%Y%m%d}"
            or _level(spec, row["initial"]) != _level(spec, row["current"])
            or row["value"] != _change(spec, row["current"], row["previous"])
            or (prior is not None and _joint_disagrees(spec, prior, row))
        ):
            raise Conflict("首发、观察期或同版变化无法复算")
        prior = row
    return spec


def _confirmed(feed: Feed, spec: _Spec) -> None:
    row = feed.last
    actual = row.get("bls")
    if not actual:
        raise DataError("BLS 尚未核实当期初值与同版上月值，保持未决")
    if (
        actual["series"] != spec.bls
        or actual["latest"] != row["period"]
        or _level(spec, actual["current"]) != _level(spec, row["current"])
        or _level(spec, actual["previous"]) != _level(spec, row["previous"])
        or instant(feed.evidence[0]["fetched_at"]) < _day(row["vintage"], 8, 30)
    ):
        raise Conflict("BLS 当期两项观测与初版矩阵冲突")


def _fresh(feed: Feed, now: datetime) -> None:
    spec = _validate(feed)
    _confirmed(feed, spec)
    if not timedelta() <= now - feed.fetched_at <= timedelta(minutes=20):
        raise DataError("需要近期月变化快照")
    if now - _day(feed.last["vintage"]) > 62 * _DAY:
        raise DataError("月变化序列过期")


def _calendar_time(period: str, scheduled: datetime) -> None:
    day = scheduled.astimezone(NY).date()
    if (
        _date(period).day != 1
        or day.isoformat() < _next(period)
        or (day - _date(period)).days > 120
        or scheduled != _day(day.isoformat(), 8, 30)
    ):
        raise DataError("参考月与 BLS 美东 08:30 发布时点不符，等待复核")


def _rule(
    feed: Feed, period: str, end: datetime, operator: str = "gt", threshold=None, *, replay=False
) -> Rule:
    from .contracts import LABELS

    if operator not in LABELS or isinstance(threshold, bool):
        raise ValueError("月变化题要求数值阈值和比较运算符")
    try:
        threshold = Decimal(_SPECS[feed.adapter].default if threshold is None else str(threshold))
    except InvalidOperation:
        raise ValueError("月变化题阈值必须是十进制数") from None
    exception = (
        "只用圣路易斯联储 ALFRED 记录的本月首发版本内两个月的季调水平，"
        + (
            "按百分比四舍五入至一位小数。"
            if feed.adapter == CPI
            else "千人差额乘一千，保留正负号。"
        )
        + (
            "历史回放以参考月结束为逻辑边界，版本日次日 UTC 正午才可入样。"
            if replay
            else "核对冻结日历、首版日期及 BLS 当期两值。缺报或滚动后保持未决，改期须复核。"
        )
    )
    return Rule(
        subject=feed.entity.name,
        claim=f"{period[:7]} {feed.title}首发值会{LABELS[operator]} {threshold}{feed.unit} 吗？",
        metric=feed.metric,
        unit=feed.unit,
        source=feed.source,
        region="US",
        period=period,
        event_id=key("period", feed.metric, period),
        measurement="first_release",
        revision_policy="first_release",
        cancel_policy="review",
        exceptions=(exception,),
        timezone="America/New_York",
        window_start=_day(period),
        window_end=end,
        operator=operator,
        threshold=threshold,
        precision=feed.precision,
    )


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
    _calendar: tuple[str, datetime, str] | None = None,
    db: Ledger | None = None,
) -> Proposal:
    """Supply the verified calendar from live_proposal, or a ledger for standalone research."""
    from .contracts import Proposal

    now = instant(now)
    _fresh(feed, now)
    if measurement not in (None, "first_release") or any(
        x is not None for x in (days, steps, until)
    ):
        raise ValueError("月变化题只支持官方下一参考月首发")
    target = _next(feed.last["period"])
    manual = False
    if db is not None:
        with db.tx() as t:
            _calendar, _, manual = calendars.for_enrollment(
                t, _SPECS[feed.adapter].series, target, now
            )
    if not _calendar:
        raise DataError("缺少经核验的 BLS 日历，禁止推测发布日期")
    p, scheduled, url = _calendar
    if p != target or url != CALENDAR_SOURCES[feed.metric]:
        raise Conflict("官方日历与下一参考月或指标不符")
    end = instant(scheduled)
    _calendar_time(p, end)
    deadline = _day(end.astimezone(NY).date().isoformat()) if manual else end - timedelta(minutes=1)
    if deadline <= now + timedelta(minutes=2):
        raise DataError("已过月变化建题期限")
    rule = _rule(feed, p, end, operator, threshold)
    params = dict(instrument=feed.adapter, parser="facts-v1", calendar=url)
    if manual:
        params["calendar_basis"] = "BLS + OMB 2027, date guard"
    topic = "物价" if feed.adapter == CPI else "就业"
    return Proposal(feed, rule, deadline, rule.event_id, ["美国经济", topic], params)


def _check_rule(rule: Rule, feed: Feed) -> None:
    if not rule.period:
        raise Conflict("冻结题缺少观察月")
    _calendar_time(rule.period, rule.window_end)
    expected = _rule(feed, rule.period, rule.window_end, rule.operator, rule.threshold)
    if rule != expected:
        raise Conflict("冻结题的身份、日历、版本或判据不符")


def _inputs(rule: Rule, rows: list[dict]) -> dict:
    if rule.period != _next(rows[-1]["period"]):
        raise DataError("目标已公布或与最后一期不相邻")
    segments = [[]]
    for i, row in enumerate(rows):
        if i and (
            rows[i - 1]["period"] != row["previous_period"]
            or _available(rows[i - 1]) >= _day(_next(row["period"]))
            or _available(rows[i - 1]) >= _day(row["vintage"])
        ):
            segments.append([])
        segments[-1].append(row["value"])
    return dict(
        domain="macro",
        metric=rule.metric,
        operator=rule.operator,
        threshold=str(rule.threshold),
        measurement="first_release",
        precision=rule.precision,
        horizon_steps=1,
        history=segments[-1],
        prior_segments=segments[:-1],
    )


def features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    cutoff = instant(cutoff)
    _check_rule(rule, feed)
    _fresh(feed, cutoff)
    if cutoff >= rule.window_end - timedelta(minutes=1):
        raise DataError("已到预测截止时刻")
    return _inputs(rule, feed.rows)


def examples(feed: Feed, rule: Rule, x: dict) -> dict:
    """Observed first-release values against the same threshold, without rebasing levels."""
    from operator import eq, ge, gt, le, lt

    if x != features(rule, feed, cutoff=feed.fetched_at):
        raise Conflict("月变化反例与预测样本不符")
    compare = {"gt": gt, "ge": ge, "lt": lt, "le": le, "eq": eq}[rule.operator]
    hits, misses = [], []
    for row in feed.rows:
        group = hits if compare(Decimal(row["value"]), rule.threshold) else misses
        group.append(dict(period=row["period"], vintage=row["vintage"], observed=row["value"]))
    return dict(
        rule="逐月用同版首发增减与冻结阈值直接比较，缺失月份不计入分母",
        hit_count=len(hits),
        miss_count=len(misses),
        hit_examples=hits[-2:],
        miss_examples=misses[-2:],
    )


def reported(rule: Rule, feed: Feed, doc: dict) -> tuple[Decimal, datetime, datetime, None]:
    """Return only a due, still-current and independently corroborated observation."""
    _check_rule(rule, feed)
    if feed.fetched_at < rule.window_end:
        raise DataError("尚未到达冻结的 BLS 发布时间")
    spec = _validate(feed)
    saved = feed.evidence[0]
    if any(doc.get(k) != v for k, v in saved.items()) or (
        "content" in doc and doc["content"] != dumps(feed.rows)
    ):
        raise Conflict("结算归档与月变化证据不符")
    row = feed.last
    if row["period"] != rule.period:
        raise DataError("目标初值缺失或 BLS 已滚动，等待对应首发证据")
    if _day(row["vintage"], 8, 30) != rule.window_end:
        raise Conflict("首版日与冻结日历不一致，须复核实际发布时点")
    _confirmed(feed, spec)
    return Decimal(row["value"]), rule.window_start, rule.window_end, None


def _assess(feed: Feed, rule: Rule, stop: int, cutoff: datetime, end: datetime) -> dict:
    if (
        stop == len(feed.rows)
        or feed.rows[stop]["period"] != rule.period
        or _available(feed.rows[stop]) > end
    ):
        return dict(status="pending", outcome=None, reason="截止前缺少目标月的可用同版初值")
    target = feed.rows[stop]
    if _day(target["vintage"]) <= cutoff:
        return dict(status="excluded", outcome=None, reason="目标已公布或与输入同日发布")
    # The retained projection was retrieved afterwards. Do not backdate its receipt.
    at = feed.fetched_at
    obs = Observation(
        subject=feed.entity.name,
        metric=feed.metric,
        unit=feed.unit,
        source=feed.source,
        region="US",
        period=target["period"],
        event_id=rule.event_id,
        measurement="first_release",
        version="first_release",
        window_start=rule.window_start,
        window_end=rule.window_end,
        evidence_id=feed.ids[0],
        value=target["value"],
        observed_at=instant(target["at"]),
        published_at=at,
        available_at=at,
        retrieved_at=at,
        complete=True,
        exceptions_checked=True,
    )
    return {
        **resolve(rule, [obs], now=at).model_dump(mode="json"),
        "target_slice": [stop, stop + 1],
        "vintage": target["vintage"],
        "label_available_at": iso(_available(target)),
        "observation": obs.model_dump(mode="json"),
    }


def replay(
    feed: Feed, *, start: datetime | None = None, end: datetime | None = None
) -> Iterator[dict]:
    """Walk forward from each known prefix. No database, IO or target-dependent thresholds."""
    from . import engines
    from .replay import HOLDOUT, START

    _validate(feed)
    start = instant(start) if start is not None else START
    end = min(instant(end), feed.fetched_at) if end is not None else feed.fetched_at
    available = [_available(row) for row in feed.rows]
    for stop, cutoff in enumerate(available, 1):
        if not start <= cutoff < end:
            continue
        prefix = feed.rows[:stop]
        period = _next(prefix[-1]["period"])
        # No later release calendar goes into the historical question or forecast.
        boundary = _day(_next(period))
        if boundary > end:
            continue
        rule = _rule(feed, period, boundary, replay=True)
        x = _inputs(rule, prefix)
        arms, refusal = {}, None
        if cutoff >= boundary:
            refusal = "上期初值过晚，参考月已结束，不能生成前瞻样本"
            result = dict(status="excluded", outcome=None, reason=refusal)
        else:
            try:
                arms = engines.predict(**x, cutoff_at=cutoff, available_at=available[:stop])
            except engines.Abstain as exc:
                refusal = str(exc)
            result = _assess(feed, rule, stop, cutoff, end)
        frozen = rule.model_dump(mode="json")
        label_at = instant(result.get("label_available_at", iso(end)))
        stage = "holdout" if cutoff >= HOLDOUT else "boundary" if label_at >= HOLDOUT else "early"
        yield dict(
            sample_id=key("sample", feed.adapter, iso(cutoff), period),
            adapter=feed.adapter,
            series=feed.adapter,
            domain=feed.domain,
            event_id=key("cluster", feed.adapter, rule.event_id),
            cohort="replay",
            production_eligible=False,
            stage=stage,
            cutoff_at=iso(cutoff),
            archive_fetched_at=iso(feed.fetched_at),
            history_count=stop,
            history_slice=[0, stop],
            last_input_at=iso(cutoff),
            history_sha256=sha(dumps(prefix).encode()),
            features_sha256=sha(dumps(x).encode()),
            rule=frozen,
            rule_sha256=sha(dumps(frozen).encode()),
            arms=arms,
            refusal=refusal,
            resolution=result,
        )
