"""TOP500 HPL supply in the observable ranked sample. No registration or I/O on import."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING

from .common import dumps, instant, iso, key, sha
from .events import Identity
from .rules import Observation, Rule, resolve
from .sources import Conflict, DataError, Feed, Feeds, Response

if TYPE_CHECKING:
    from .contracts import Proposal

TOP500 = "tech:top500:hpl"
PANEL = {TOP500: {}}
CHART = "https://www.top500.org/statistics/perfdevel/"
LISTS = "https://www.top500.org/lists/top500/"
_ENTITY = Identity("top500", "hpl-sum", "TOP500 上榜 500 台系统")
_TITLE = "TOP500 上榜系统 HPL Rmax 总和"
_METRIC = "top500_hpl_rmax_sum"
_UNIT = "EFlop/s"
# The chart gives GFlop/s to two decimal places. Preserve every digit.
_GRID = Decimal("0.00000000001")
_HISTORY = 12
_BUFFER = timedelta(days=2)
_FRESH = timedelta(minutes=20)


def supports(name: str) -> bool:
    return name == TOP500


def _edition(index: int) -> datetime:
    """Zero-based index in the official twice-yearly series, not a publication date."""
    return datetime(1993 + index // 2, 11 if index % 2 else 6, 1, tzinfo=UTC)


def _period(date: datetime) -> str:
    return date.date().isoformat()


def _entry(index: int, pub: datetime) -> dict:
    edition = _edition(index)
    # The November 1995 edition was published on 4 December.
    if index == 5:
        if _period(pub) != "1995-12-04":
            raise Conflict("TOP500 第 6 期归档日期不符")
    elif pub.year != edition.year or pub.month not in (edition.month - 1, edition.month):
        raise Conflict("TOP500 公布日期超出约定月份，需复核")
    return dict(period=_period(edition), published=_period(pub), at=iso(pub + _BUFFER))


def _index(text: str) -> list[dict]:
    sections = re.findall(r'<ul id="squarelist"[^>]*>(.*?)</ul>', text, re.S)
    if len(sections) != 1:
        raise DataError("缺少唯一的 TOP500 发布目录")
    items = sections[0].split("<li>")
    if items[0].strip() or len(items) < 2:
        raise DataError("TOP500 发布目录为空或格式改变")
    dates = []
    for i, item in enumerate(reversed(items[1:])):
        expected = _edition(i)
        m = re.fullmatch(
            r'\s*<a href="([0-9]{4}/[0-9]{2})">\s*<h3>(June|November) ([0-9]{4})</h3>\s*'
            r"<p>The\s+([0-9]+)(?:st|nd|rd|th) TOP500 List\s+was published "
            r"(May|June|Oct\.|Nov\.|Dec\.) ([0-9]{1,2}), ([0-9]{4})\s+[^<]*</p>\s*</a>\s*</li>\s*",
            item,
        )
        if not m:
            raise DataError("TOP500 缺少期号或公布日")
        link, title, year, number, month, day, pub_year = m.groups()
        # Edition 6 is titled November 1995 but actually linked and released in December.
        path = "1995/12" if i == 5 else expected.strftime("%Y/%m")
        if (
            link != path
            or title != ("June" if expected.month == 6 else "November")
            or int(year) != expected.year
            or int(number) != i + 1
        ):
            raise Conflict("TOP500 目录期号、顺序或链接冲突")
        month_num = {"May": 5, "June": 6, "Oct.": 10, "Nov.": 11, "Dec.": 12}[month]
        pub = datetime(int(pub_year), month_num, int(day), tzinfo=UTC)
        dates.append(_entry(i, pub))
    return dates


# Parse only the declared table grammar. Never run scripts or search surrounding text for values.
_CELL = r'([0-9]{1,16}\.[0-9]{2}),\s*"([^"]{1,64})"'
_ROW = re.compile(
    r"\s*\[\s*new Date\(([0-9]{4}),\s*(5|10),\s*1\),\s*"
    + r",\s*".join([_CELL] * 3)
    + r"\s*\]\s*(?:,|$)"
)


def _chart(text: str, dates: list[dict]) -> list[dict]:
    columns = re.findall(r"dataTable\.addColumn\(([^;]+)\);", text)
    tip = "{type: 'string', role: 'tooltip'}"
    if (
        columns
        != [
            "'date', 'List'",
            "'number', 'Sum'",
            tip,
            "'number', '#1'",
            tip,
            "'number', '#500'",
            tip,
        ]
        or "f:'1 GFlop/s'" not in text
        or text.count("dataTable.addRows(") != 1
    ):
        raise DataError("TOP500 图表列名、计量单位或结构改变")
    current = re.findall(r'title="Current List" href="/lists/top500/([0-9]{4}/[0-9]{2})/?"', text)
    if current != [dates[-1]["period"][:7].replace("-", "/")]:
        raise Conflict("TOP500 图表当前榜期与目录不符")
    data, close, _ = text.split("dataTable.addRows(", 1)[1].partition(");")
    if not close or not data.strip().startswith("[") or not data.strip().endswith("]"):
        raise DataError("TOP500 图表截断")
    body = data.strip()[1:-1]
    rows = []
    offset = 0
    for i, entry in enumerate(dates):
        match = _ROW.match(body, offset)
        if not match:
            raise DataError("TOP500 缺少完整的榜单数值")
        offset = match.end()
        year, month, *cells = match.groups()
        edition = _edition(i)
        if (int(year), int(month) + 1) != (edition.year, edition.month):
            raise Conflict("TOP500 期次缺失、重复或错位")
        total, first, last = map(Decimal, cells[::2])
        if not 0 < last <= first or not first + 499 * last <= total <= 499 * first + last:
            raise Conflict("TOP500 总和与首尾名次不相容")
        for label, value, tooltip in zip(
            ("Sum", "#1", "#500"), (total, first, last), cells[1::2], strict=True
        ):
            hint = re.fullmatch(
                r"([0-9]{2}/[0-9]{4}): (Sum|#1|#500) = ([0-9]+\.[0-9]) ([GTPE])Flop/s", tooltip
            )
            if not hint or hint[1] != edition.strftime("%m/%Y") or hint[2] != label:
                raise Conflict("TOP500 提示标签与日期或列名冲突")
            scale = 1000 ** "GTPE".index(hint[4])
            if abs(value / scale - Decimal(hint[3])) > Decimal("0.05"):
                raise Conflict("TOP500 数值与四舍五入提示冲突")
        rows.append({**entry, "value": format(total.scaleb(-9), "f")})
    if body[offset:].strip():
        raise Conflict("TOP500 图表与目录期数不符")
    return rows


def _page(response: Response, url: str) -> str:
    if response.url != url:
        raise Conflict("TOP500 来源与预定地址不符")
    if not response.server_at or not -timedelta(
        minutes=3
    ) <= response.fetched_at - response.server_at <= timedelta(minutes=15):
        raise DataError("TOP500 页面缺少近期 HTTP 日期")
    if len(response.data) > 256 * 1024:
        raise DataError("TOP500 页面超出预期大小")
    return response.data.decode("utf-8-sig")


def fetch(feeds: Feeds, name: str, *, end: datetime | None = None) -> Feed:
    """Fetch the current archive even at settlement. Never truncate to manufacture a prior view."""
    if not supports(name):
        raise DataError("未登记的算力序列")
    try:
        index = feeds.request(LISTS)
        dates = _index(_page(index, LISTS))
        chart = feeds.request(CHART)
        rows = _chart(_page(chart, CHART), dates)
        if not timedelta() <= chart.fetched_at - index.fetched_at <= _FRESH:
            raise DataError("TOP500 两次查询时钟不一致")
        if instant(rows[-1]["at"]) > min(index.fetched_at, index.server_at, chart.server_at):
            raise DataError("等待 TOP500 目录公布日及跨时区缓冲结束")
    except DataError:
        raise
    except (ValueError, TypeError, OverflowError, IndexError, KeyError):
        raise DataError("TOP500 页面结构、数字或日期异常") from None

    # A refreshed HTTP Date cannot turn a correction or a rolled-back list into a new result.
    for previous in feeds.store.as_of([CHART], chart.fetched_at, strict=True):
        prior = json.loads(previous["content"])
        if rows[: len(prior)] != prior:
            raise Conflict(f"TOP500 已留存期次有更改或回退，需复核 {previous['id']}")
    last = rows[-1]
    calendar = feeds.facts(
        index,
        title="TOP500 历届榜单目录",
        payload=dates,
        summary=f"共 {len(dates)} 期，最近一期目录公布日 {last['published']}。",
    )
    fact = feeds.facts(
        chart,
        title=_TITLE,
        payload=rows,
        cites=[LISTS],
        summary=f"{last['period'][:7]} 榜 500 台系统合计 {last['value']} {_UNIT}，"
        "仅代表该榜 HPL 样本，不能推断全球或可租算力。",
    )
    receipts = [
        dict(doc, checked_at=iso(r.fetched_at), server_at=iso(r.server_at))
        for doc, r in ((fact, chart), (calendar, index))
    ]
    return Feed(
        name,
        "tech",
        _ENTITY,
        _TITLE,
        _METRIC,
        _UNIT,
        CHART,
        rows,
        receipts,
        chart.fetched_at,
        precision=11,
    )


def _digest(data: object) -> str:
    return sha(dumps(data).encode())


def _validate(feed: Feed) -> None:
    """Re-bind both retained projections before using any live or historical values."""
    # JSON archives restore an empty alias tuple as a list.
    if (
        not isinstance(feed.entity, Identity)
        or feed.entity.aliases
        or (feed.entity.namespace, feed.entity.external_id, feed.entity.name)
        != (_ENTITY.namespace, _ENTITY.external_id, _ENTITY.name)
        or (
            feed.adapter,
            feed.domain,
            feed.title,
            feed.metric,
            feed.unit,
            feed.source,
            feed.precision,
        )
        != (TOP500, "tech", _TITLE, _METRIC, _UNIT, CHART, 11)
        or feed.revised
    ):
        raise Conflict("TOP500 主体、指标、精度、来源或版本不符")
    if not feed.rows or not feed.evidence or len(feed.evidence) != 2:
        raise DataError("缺少 TOP500 榜单或发布目录证据")
    try:
        dates = [{k: row[k] for k in ("period", "published", "at")} for row in feed.rows]
        if feed.evidence[0]["checked_at"] != iso(feed.fetched_at) or feed.ids[0] == feed.ids[1]:
            raise Conflict("TOP500 快照时钟或证据编号不符")
        for doc, url, payload in zip(
            feed.evidence, (CHART, LISTS), (feed.rows, dates), strict=True
        ):
            checked, server = instant(doc["checked_at"]), instant(doc["server_at"])
            if (
                not doc["id"]
                or doc["url"] != url
                or doc["source"] != "www.top500.org"
                or doc["trust"] != "official"
                or doc["retention"] != "facts"
                or doc["isolation"] != "structured"
                or doc["digest"] != _digest(payload)
                or not -timedelta(minutes=3) <= checked - server <= timedelta(minutes=15)
                or not timedelta() <= feed.fetched_at - checked <= _FRESH
                or not instant(feed.last["at"])
                <= instant(doc["available_at"])
                <= instant(doc["fetched_at"])
                <= checked
            ):
                raise Conflict("TOP500 归档证据、内容摘要或可得时间不符")
        for i, row in enumerate(feed.rows):
            pub = datetime.fromisoformat(row["published"]).replace(tzinfo=UTC)
            if (
                row != {**_entry(i, pub), "value": row["value"]}
                or not re.fullmatch(r"[0-9]{1,7}\.[0-9]{11}", row["value"])
                or Decimal(row["value"]) <= 0
            ):
                raise DataError("TOP500 归档期次、时间或数值不合法")
    except DataError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError):
        raise DataError("无法验证 TOP500 结构化事实") from None


def _fresh(feed: Feed, cutoff: datetime) -> None:
    _validate(feed)
    if not timedelta() <= cutoff - feed.fetched_at <= _FRESH:
        raise DataError("需要截止前 20 分钟内获取的 TOP500 快照")


def _deadline(target: datetime) -> datetime:
    # A June edition can be public in May (including 2022 and 2023).
    return target.replace(month=target.month - 2)


def _rule(history: list[dict], *, operator="gt", threshold=None, replay=False) -> Rule:
    from .contracts import LABELS

    if len(history) < _HISTORY:
        raise DataError("TOP500 需要至少 12 期连续历史")
    if operator not in LABELS:
        raise ValueError("不支持的数值比较")
    if threshold is None:
        threshold = (Decimal(history[-1]["value"]) * Decimal("1.15")).quantize(
            _GRID, rounding=ROUND_HALF_UP
        )
    value = format(threshold, "f") if isinstance(threshold, Decimal) else str(threshold)
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,11})?", value) or Decimal(value) <= 0:
        raise ValueError("阈值须为正的 EFlop/s 数值，最多 11 位小数")
    threshold = Decimal(value)
    target = _edition(len(history))
    period = _period(target)
    start = target.replace(month=target.month - 1)
    end = target.replace(month=target.month + 1) + _BUFFER
    version = (
        "retrieved_snapshot" if replay else "top500_current_v1_" + _digest(history[-_HISTORY:])
    )
    policy = (
        "仅按本次归档的榜期合计值回放，可能含事后修订。"
        if replay
        else "只认目标榜仍为当期时核验的官方图表 Sum 和发布目录，缺失、已滚动待定，修订或冲突送复核。"
    )
    return Rule(
        subject=_ENTITY.name,
        metric=_METRIC,
        unit=_UNIT,
        source=CHART,
        period=period,
        claim=f"{period[:7]} 榜的 {_TITLE}会{LABELS[operator]} {threshold:f} {_UNIT} 吗？",
        operator=operator,
        threshold=threshold,
        precision=11,
        measurement="value",
        window_start=start,
        window_end=end,
        event_id=key("period", _METRIC, period),
        timezone="UTC",
        region="global",
        revision_policy="exact",
        version=version,
        cancel_policy="review",
        exceptions=(policy + "只衡量上榜样本，不代表全球算力或可租容量。",),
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
) -> Proposal:
    from .contracts import Proposal

    now = instant(now)
    _fresh(feed, now)
    if measurement not in (None, "value") or any(x is not None for x in (days, steps, until)):
        raise ValueError("TOP500 只预测下一期上榜样本的合计值")
    rule = _rule(feed.rows, operator=operator, threshold=threshold)
    deadline = _deadline(_edition(len(feed.rows)))
    if now + timedelta(minutes=2) >= deadline:
        raise DataError("超过提前建题期限，等待下一期 TOP500 公开")
    return Proposal(
        feed,
        rule,
        deadline,
        rule.event_id,
        ["科技与 AI", "算力供应", "高性能计算"],
        {"instrument": TOP500, "parser": "facts-v1", "calendar": LISTS},
    )


def _check_rule(rule: Rule, history: list[dict]) -> None:
    try:
        expected = _rule(history, operator=rule.operator, threshold=rule.threshold)
    except ValueError as exc:
        raise Conflict("TOP500 冻结规则口径异常") from exc
    if rule != expected:
        raise Conflict("TOP500 冻结的目标、比较口径或历史基准已改变")


def _inputs(rule: Rule, history: list[dict], cutoff: datetime) -> dict:
    if cutoff >= _deadline(_edition(len(history))) or instant(history[-1]["at"]) > cutoff:
        raise DataError("TOP500 输入尚不可得或预测已截止")
    # Keep the panel in tech. The supply engine consumes numeric, equally spaced editions.
    return dict(
        domain="supply",
        metric=rule.metric,
        operator=rule.operator,
        threshold=str(rule.threshold),
        measurement="value",
        precision=rule.precision,
        horizon_steps=1,
        season_steps=2,
        history=[x["value"] for x in history[-_HISTORY:]],
    )


def features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    cutoff = instant(cutoff)
    _fresh(feed, cutoff)
    _check_rule(rule, feed.rows)
    return _inputs(rule, feed.rows, cutoff)


def examples(feed: Feed, rule: Rule, x: dict) -> dict:
    """Use exactly the one-edition changes in the baseline, with no floating point comparisons."""
    from operator import eq, ge, gt, le, lt

    if x != features(rule, feed, cutoff=feed.fetched_at):
        raise Conflict("TOP500 反例与预测特征不对应")
    compare = {"gt": gt, "ge": ge, "lt": lt, "le": le, "eq": eq}[rule.operator]
    hits, misses = [], []
    rows = feed.rows[-_HISTORY:]
    for before, after in zip(rows, rows[1:]):
        delta = Decimal(after["value"]) - Decimal(before["value"])
        level = Decimal(rows[-1]["value"]) + delta
        group = hits if compare(level, rule.threshold) else misses
        group.append(
            dict(
                period=after["period"],
                previous=before["value"],
                observed=after["value"],
                change=str(delta),
                rebased=str(level),
            )
        )
    return dict(
        rule="将最近 12 期的逐榜绝对增量加到本期 HPL 总和，按冻结阈值比较",
        hit_count=len(hits),
        miss_count=len(misses),
        hit_examples=hits[-2:],
        miss_examples=misses[-2:],
    )


def reported(rule: Rule, feed: Feed, doc: dict) -> tuple[Decimal, datetime, datetime, None]:
    _validate(feed)
    if (
        any(
            doc.get(k) != feed.evidence[0][k]
            for k in (
                "id",
                "url",
                "source",
                "digest",
                "trust",
                "retention",
                "isolation",
                "fetched_at",
                "available_at",
            )
        )
        or "content" in doc
        and doc["content"] != dumps(feed.rows)
    ):
        raise Conflict("TOP500 揭晓证据与官方图表不符")
    if feed.last["period"] != rule.period or any(
        min(instant(d["checked_at"]), instant(d["server_at"])) < rule.window_end
        for d in feed.evidence
    ):
        raise DataError("未到核验日、尚未公布或目标榜已滚动")
    _check_rule(rule, feed.rows[:-1])
    observed = instant(feed.last["at"])
    if not rule.window_start <= observed <= rule.window_end:
        raise Conflict("TOP500 公布时点超出冻结窗口")
    # The index supplies a date, not a first-public instant. Guard scoring from the start
    # of the possible publication window. The actual forecast deadline precedes it.
    return Decimal(feed.last["value"]), observed, rule.window_start, None


def _resolve_target(feed: Feed, rule: Rule, stop: int) -> dict:
    """Expose the next row only to the resolver, after the two arms have been frozen."""
    row = feed.rows[stop]
    if (
        row["period"] != rule.period
        or not rule.window_start <= instant(row["at"]) <= rule.window_end
    ):
        raise Conflict("TOP500 回放目标期次或时间不符")
    at = feed.fetched_at
    obs = Observation(
        subject=_ENTITY.name,
        metric=_METRIC,
        unit=_UNIT,
        source=CHART,
        period=row["period"],
        event_id=rule.event_id,
        window_start=rule.window_start,
        window_end=rule.window_end,
        measurement="value",
        version="retrieved_snapshot",
        value=row["value"],
        evidence_id=feed.ids[0],
        observed_at=instant(row["at"]),
        published_at=at,
        available_at=at,
        retrieved_at=at,
        complete=True,
        exceptions_checked=True,
    )
    return {
        **resolve(rule, [obs], now=at).model_dump(mode="json"),
        "target_slice": [stop, stop + 1],
        "observation": obs.model_dump(mode="json"),
    }


def replay(
    feed: Feed, *, start: datetime | None = None, end: datetime | None = None
) -> Iterator[dict]:
    """Pure walk-forward replay of retrieved facts. No I/O, enrollment or synthetic live receipts."""
    from . import engines
    from .replay import HOLDOUT, START

    _validate(feed)
    start = instant(start) if start else START
    end = min(instant(end), feed.fetched_at) if end else feed.fetched_at
    for stop in range(_HISTORY, len(feed.rows)):
        cutoff = _deadline(_edition(stop)) - timedelta(days=1)
        if cutoff < start or cutoff >= end:
            continue
        prefix = feed.rows[:stop]
        rule = _rule(prefix, replay=True)
        if rule.window_end > end:
            continue
        x = _inputs(rule, prefix, cutoff)
        try:
            arms = engines.predict(**x, cutoff_at=cutoff)
            refusal = None
        except engines.Abstain as exc:
            arms, refusal = {}, str(exc)
        frozen = rule.model_dump(mode="json")
        stage = (
            "holdout" if cutoff >= HOLDOUT else "boundary" if rule.window_end > HOLDOUT else "early"
        )
        yield dict(
            sample_id=key("sample", TOP500, iso(cutoff), rule.period),
            adapter=TOP500,
            series=TOP500,
            domain=feed.domain,
            event_id=key("cluster", TOP500, rule.event_id),
            cohort="replay",
            stage=stage,
            production_eligible=False,
            cutoff_at=iso(cutoff),
            archive_fetched_at=iso(feed.fetched_at),
            history_count=_HISTORY,
            history_slice=[stop - _HISTORY, stop],
            last_input_at=prefix[-1]["at"],
            history_sha256=_digest(prefix[-_HISTORY:]),
            features_sha256=_digest(x),
            rule=frozen,
            rule_sha256=_digest(frozen),
            arms=arms,
            refusal=refusal,
            resolution=_resolve_target(feed, rule, stop),
        )
