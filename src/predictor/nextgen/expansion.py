"""Opt-in fixed series. Fetch public facts, freeze a rule and read an independent result.

No configuration, clients, panel registration or database connections at import time.
"""

from __future__ import annotations

import csv
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from .common import dumps, instant, iso, key, sha
from .events import Identity
from .rules import Observation, Rule, resolve
from .sources import NY, Conflict, DataError, Feed, Feeds, IndexPending, Response, _day

if TYPE_CHECKING:
    from .contracts import Proposal

DAY = timedelta(days=1)
GITHUB = "tech:github:"
FDA = "corporate:fda:pma"
FDIC = "corporate:fdic:mergers"
CRUDE = "supply:eia:crude"
_WPSR = "https://ir.eia.gov/wpsr/psw00."
_SCHEDULE = "https://www.eia.gov/petroleum/supply/weekly/schedule.php"
# Week ending dates. On these holidays EIA moves Wednesday 10:30 ET to Thursday noon.
_THURSDAY = {
    "2026-01-16",
    "2026-02-13",
    "2026-05-22",
    "2026-09-04",
    "2026-10-09",
    "2026-11-06",
    "2027-01-15",
    "2027-02-12",
    "2027-05-28",
    "2027-07-02",
    "2027-09-03",
    "2027-10-08",
    "2028-01-14",
}
_FDA_URL = "https://api.fda.gov/device/pma.json"
_FDA_QUERY = {
    "search": 'decision_code:APPR AND supplement_number:"" AND decision_date:[2010-01-01 TO 2100-01-01]',
    "sort": "decision_date:desc",
    "limit": 1000,
}
_FDIC_URL = "https://api.fdic.gov/banks/history"
_FDIC_QUERY = {
    "filters": "CHANGECODE:223 AND ACQ_BRANCHES:[10 TO *] AND EFFDATE:[2015-01-01 TO *]",
    "fields": "CHANGECODE,REPORT_TYPE,CHANGECODE_DESC,TRANSNUM,EFFDATE,PROCDATE,ACQ_CERT,OUT_CERT,SUR_CERT,ACQ_BRANCHES",
    "limit": 5000,
    "sort_by": "EFFDATE",
    "sort_order": "DESC",
}
_LAG = {FDA: 45, FDIC: 60}
_DECISIONS = {
    FDA: (
        "FDA 医疗器械上市前审批",
        "fda_original_pma_approval",
        "至少一项原始 PMA 申请获批",
        "只计 decision_code 为 APPR 的 P 字头原始申请，以 decision_date 为准，排除补充申请",
    ),
    FDIC: (
        "FDIC 美国银行合并",
        "fdic_unassisted_merger_10_branches",
        "至少一笔涉及 ≥10 家网点的无援助银行合并生效",
        "只计 CHANGECODE 223、ACQ_BRANCHES ≥ 10 的不同交易，以 EFFDATE 为准，排除公告、失败处置和内部重组",
    ),
}
# Repository allowlist and forecast horizons are fixed before the next observations.
_REPOS = {
    "duckdb/duckdb": 30,
    "rust-lang/rust": 21,
    "microsoft/onnxruntime": 30,
    "grafana/loki": 14,
    "scikit-learn/scikit-learn": 45,
}
PANEL = {GITHUB + repo: {"days": days} for repo, days in _REPOS.items()}
PANEL.update({FDA: {"days": 14}, FDIC: {"days": 14}, CRUDE: {}})
_TAG = re.compile(r"v?(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
_GH_EXCEPTION = (
    "按到期后完整 GitHub Releases 目录的 published_at，须有对应源码归档链接，"
    "只计可选 v 前缀的三段数字版，排除草稿和预发布。同标签同刻只计一次，"
    "无命中须等一小时。未按期发布不推断项目取消或违反承诺。"
)


def supports(name: str) -> bool:
    return (
        name == CRUDE
        or name in _DECISIONS
        or name.startswith(GITHUB)
        and name[len(GITHUB) :] in _REPOS
    )


def _check_binding(feed: Feed) -> None:
    """Reconstruct the public contract identity independently of the supplied Feed."""
    name = feed.adapter
    if name == CRUDE:
        entity = ("eia", "WCESTUS1")
        expected = ("美国商业原油库存（不含战略储备）", "WCESTUS1", "千桶", _WPSR + "json")
    elif name in _DECISIONS:
        title, metric, _, _ = _DECISIONS[name]
        entity = ("openfda" if name == FDA else "fdic", metric)
        url, query = (_FDA_URL, _FDA_QUERY) if name == FDA else (_FDIC_URL, _FDIC_QUERY)
        expected = (title, metric, "次", url + "?" + urlencode(query))
    elif supports(name):
        repo = name[len(GITHUB) :]
        entity = ("github", repo)
        expected = (
            repo,
            "github_stable_release",
            "次",
            f"https://api.github.com/repos/{repo}/releases?per_page=100&page=1",
        )
    else:
        raise DataError("未登记的扩展数据源")
    if (
        feed.domain != name.split(":")[0]
        or (feed.entity.namespace, feed.entity.external_id) != entity
        or (feed.entity.name, feed.metric, feed.unit, feed.source) != expected
    ):
        raise Conflict("面板主体、指标、单位或官方查询不匹配")


def _positive_id(n: object) -> int:
    if type(n) is not int or n <= 0:
        raise DataError("无效的官方记录编号")
    return n


def _fresh(response: Response) -> None:
    if not response.server_at or response.fetched_at - response.server_at > timedelta(minutes=15):
        raise DataError("官方目录缺少近期来源时间")


def _github(feeds: Feeds, name: str) -> Feed:
    repo = name[len(GITHUB) :]
    root = f"https://api.github.com/repos/{repo}"
    url = root + "/releases"

    def page(number: int):
        result = feeds.request(url, {"per_page": 100, "page": number})
        _fresh(result)
        data = result.json()
        if not isinstance(data, list) or len(data) > 100:
            raise DataError("GitHub 分页格式异常")
        return result, data

    first, items = page(1)
    pages = [items]
    references = []
    seen = set()

    def check_page(batch):
        for item in batch:
            rid = _positive_id(item["id"])
            if rid in seen or item["url"] != f"{url}/{rid}":
                raise Conflict("GitHub 仓库不符或分页重复")
            seen.add(rid)

    check_page(items)
    # The API does not promise ordering by published_at. A full first page
    # cannot certify absence, even when it contains much older releases.
    while len(pages[-1]) == 100:
        if len(pages) >= 4:
            raise DataError("GitHub 历史未完整覆盖，禁止截断判定")
        response, more = page(len(pages) + 1)
        check_page(more)
        pages.append(more)
        references.append(response.url)
    if len(pages) > 1:
        # Ignore volatile counters, but reject shifts in membership/eligibility.
        first, check = page(1)
        fields = (
            "id",
            "tag_name",
            "published_at",
            "draft",
            "prerelease",
            "url",
            "zipball_url",
            "html_url",
        )
        if [[x.get(k) for k in fields] for x in items] != [
            [x.get(k) for k in fields] for x in check
        ]:
            raise Conflict("GitHub 翻页时发布目录变动")
    versions = {}
    slots = defaultdict(lambda: defaultdict(list))
    for batch in pages:
        for item in batch:
            rid = item["id"]
            if type(item["draft"]) is not bool or type(item["prerelease"]) is not bool:
                raise DataError("GitHub 发布状态不明")
            if item["draft"] or item["prerelease"]:
                continue
            tag = item["tag_name"]
            if not isinstance(tag, str) or not tag.strip():
                raise DataError("缺少发行标签")
            if not _TAG.fullmatch(tag):
                continue
            if (
                item["zipball_url"] != f"{root}/zipball/{tag}"
                or item["html_url"] != f"https://github.com/{repo}/releases/tag/{tag}"
            ):
                raise Conflict("GitHub 标签、发布页或源码归档不符")
            stamp = instant(item["published_at"])
            if stamp > first.fetched_at:
                raise DataError("GitHub 发布来自未来")
            # Rust imported many years of tags in seconds on 2020-09-10.
            if repo == "rust-lang/rust" and stamp.year < 2021:
                continue
            at = iso(stamp)
            if versions.setdefault(tag, at) != at:
                raise Conflict("同一 GitHub 标签出现不同发布时间")
            slots[at][tag].append(rid)
    rows = [
        dict(
            at=at,
            version=",".join(sorted(tags)),
            ids=sorted(i for group in tags.values() for i in group),
        )
        for at, tags in sorted(slots.items())
    ]
    if not rows:
        raise DataError("没有可核验的 GitHub 正式发行")
    title = f"{repo} · GitHub 正式发行"
    doc = feeds.facts(
        first,
        title=title,
        summary=f"共 {len(versions)} 个正式标签，最近为 {rows[-1]['version']}，公开于 {rows[-1]['at']}。",
        payload=rows,
        published_at=instant(rows[-1]["at"]),
        cites=references,
    )
    return Feed(
        name,
        "tech",
        Identity("github", repo, repo),
        title,
        "github_stable_release",
        "次",
        first.url,
        rows,
        [doc],
        first.fetched_at,
        coverage_start=instant(rows[0]["at"]),
    )


def _date(text: str) -> date:
    value = date.fromisoformat(text)
    if value.isoformat() != text:
        raise DataError("预期 ISO 日历日期")
    return value


def _registry(feeds: Feeds, name: str) -> Feed:
    """One closed query per registry. A truncated query can never prove absence."""
    is_fda = name == FDA
    url, query = (_FDA_URL, _FDA_QUERY) if is_fda else (_FDIC_URL, _FDIC_QUERY)
    r = feeds.request(url, query)
    _fresh(r)
    data = r.json()
    meta = data["meta"]
    if is_fda:
        records = data["results"]
        pagination = meta["results"]
        if pagination["skip"] != 0 or pagination["limit"] != query["limit"]:
            raise DataError("FDA 结果集偏移或上限异常")
        total = pagination["total"]
        updated = _date(meta["last_updated"])
        published = None  # Date-only metadata cannot certify an intraday publication.
        start = date(2010, 1, 1)
    else:
        records = [record["data"] for record in data["data"]]
        if meta["parameters"]["filters"] != query["filters"] or not re.fullmatch(
            r"history_[0-9]+", meta["index"]["name"]
        ):
            raise Conflict("FDIC 索引或筛选条件不符")
        total = meta["total"]
        published = instant(meta["index"]["createTimestamp"])
        if published > r.fetched_at:
            raise DataError("FDIC 索引尚未公布")
        updated = published.astimezone(NY).date()
        start = date(2015, 1, 1)
    if (
        not isinstance(records, list)
        or _positive_id(total) != len(records)
        or total > query["limit"]
    ):
        raise DataError("监管目录为空或被截断")
    age = (r.fetched_at.astimezone(NY).date() - updated).days
    if not 0 <= age <= (62 if is_fda else 21):
        raise DataError("监管数据库版本过期或来自未来")
    grouped, seen = defaultdict(list), set()
    for item in records:
        if is_fda:
            reference = item["pma_number"]
            if (
                item["decision_code"] != "APPR"
                or item["supplement_number"] != ""
                or item["supplement_type"] != ""
                or not re.fullmatch(r"P[0-9]{6}", reference)
            ):
                raise Conflict("FDA 决定不是原始 PMA 获批")
            effective = _date(item["decision_date"])
            if _date(item["date_received"]) > effective:
                raise Conflict("FDA 决定早于申请")
            fact = reference
        else:
            reference = _positive_id(item["TRANSNUM"])
            branches = _positive_id(item["ACQ_BRANCHES"])
            out, acquirer = _positive_id(item["OUT_CERT"]), _positive_id(item["ACQ_CERT"])
            if (
                item["CHANGECODE"] != 223
                or item["REPORT_TYPE"] != 223
                or item["CHANGECODE_DESC"] != "Merger -Without Assistance"
                or item["SUR_CERT"] != acquirer
                or acquirer == out
                or branches < 10
            ):
                raise Conflict("FDIC 交易类型、主体或网点数不符")
            effective = _date(item["EFFDATE"].removesuffix("T00:00:00"))
            processed = _date(item["PROCDATE"].removesuffix("T00:00:00"))
            if not effective <= processed <= updated:
                raise Conflict("FDIC 生效、处理与索引日期矛盾")
            fact = dict(
                id=reference,
                out=out,
                acquirer=acquirer,
                branches=branches,
                processed=processed.isoformat(),
            )
        if reference in seen or not start <= effective <= updated:
            raise Conflict("监管目录含重复编号或越界日期")
        seen.add(reference)
        grouped[effective].append(fact)
    rows = []
    for day, group in sorted(grouped.items()):
        row = {"at": iso(_day(day.isoformat())), "count": len(group)}
        if is_fda:
            row["ids"] = sorted(group)
        else:
            row["deals"] = sorted(group, key=lambda x: x["id"])
        rows.append(row)
    # This date belongs to the catalog, not to any individual decision.
    rows[-1]["index_date"] = updated.isoformat()
    title, metric, _, _ = _DECISIONS[name]
    doc = feeds.facts(
        r,
        title=title,
        summary=f"截至索引日 {updated}，{total} 笔符合条件，共 {len(rows)} 个事件日，最近为 {max(grouped)}。",
        payload=rows,
        published_at=published,
    )
    return Feed(
        name,
        "corporate",
        Identity("openfda" if is_fda else "fdic", metric, title),
        title,
        metric,
        "次",
        r.url,
        rows,
        [doc],
        r.fetched_at,
        coverage_start=_day(start.isoformat()),
    )


def _barrels(value) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,8}(?:\.0+)?", str(value)):
        raise DataError("原油库存必须为正整数千桶")
    return int(Decimal(str(value)))


def _schedule(week: date) -> datetime | None:
    if not date(2026, 1, 1) <= week <= date(2028, 1, 14):
        return None
    if week.isoformat() in _THURSDAY:
        return _day((week + 6 * DAY).isoformat(), 12)
    return _day((week + 5 * DAY).isoformat(), 10, 30)


def _wpsr_revised(document: dict, *current_records: dict) -> bool:
    """Check the common issue header and only the current metric records supplied by the caller."""
    meta = document["metadata"]
    return any(
        record.get(key) not in (None, False, "false", "")
        for record in (document, meta, meta["time_period"], *current_records)
        for key in ("revision_flag", "revised")
    )


def _crude(feeds: Feeds) -> Feed:
    table = feeds.request(_WPSR + "csv")
    r = feeds.request(_WPSR + "json")
    _fresh(table)
    _fresh(r)
    data = r.json()
    meta, series = data["metadata"], data["data"]["U.S."]
    if (
        meta["source"] != "U.S. Energy Information Administration"
        or meta["release_name"] != "Weekly Petroleum Status Report"
        or meta["data_description"] != "Commercial Crude Oil Stocks (Excluding SPR)"
        or meta["periodicity"] != "Weekly"
        or series["units"] != "thousand barrels"
        or series["sourcekey"] != "WCESTUS1"
    ):
        raise Conflict("EIA 周报范围、指标或单位不符")
    released = _date(meta["release_date"])
    clock = datetime.strptime(meta["release_time"], "%I:%M %p")
    published = _day(released.isoformat(), clock.hour, clock.minute)
    if published > min(table.fetched_at, r.fetched_at):
        raise DataError("EIA 尚未公布")
    start = _date(meta["time_period"]["start_date"])
    current = _date(meta["time_period"]["end_date"])
    if not 1 <= (released - current).days <= 10:
        raise Conflict("EIA 发布日期与调查周矛盾")
    rows = []
    prior = None
    for point in series["time_series"]:
        week = _date(point["date"])
        if (
            week.weekday() != 4
            or point["suppression_flag"] is not None
            or (prior is None and not 0 <= (week - start).days < 7)
            or (prior is not None and week - prior != 7 * DAY)
        ):
            raise DataError("EIA 调查周存在缺口、重复或未公布值")
        rows.append(
            dict(at=iso(_day(point["date"])), period=point["date"], value=_barrels(point["value"]))
        )
        prior = week
    if prior != current:
        raise Conflict("EIA 当期与序列末周不一致")
    if _wpsr_revised(data, series, series["time_series"][-1]):
        raise Conflict("EIA 当期带修订标记，需人工复核")
    # Reconstruct the entire national series from the separately delivered CSV.
    corroboration = []
    for x in csv.DictReader(table.data.decode("utf-8-sig").splitlines()):
        if x["Region"] != "U.S." and x["Sourcekey"] != "WCESTUS1":
            continue
        if (
            x["Region"] != "U.S."
            or x["Sourcekey"] != "WCESTUS1"
            or x["Release_Date"] != meta["release_date"]
            or x["Suppression_Flag"] != ""
        ):
            raise Conflict("EIA CSV 指标或发布版本不符")
        corroboration.append(
            dict(at=iso(_day(x["Date"])), period=x["Date"], value=_barrels(x["Value"]))
        )
    if rows != corroboration:
        raise Conflict("EIA JSON 与 CSV 的周度库存不一致")
    title = "美国商业原油库存（不含战略储备）"
    summary = f"{current} 当周 {rows[-1]['value']} 千桶，{released} 发布，共 {len(rows)} 周，历史值可能含修订。"
    docs = [
        feeds.facts(
            resp,
            title=f"EIA · {title} · {fmt}",
            summary=summary,
            payload=facts,
            published_at=published,
        )
        for resp, fmt, facts in ((r, "JSON", rows), (table, "CSV", corroboration))
    ]
    return Feed(
        CRUDE,
        "supply",
        Identity("eia", "WCESTUS1", title),
        title,
        "WCESTUS1",
        "千桶",
        r.url,
        rows,
        docs,
        r.fetched_at,
        next_release=_schedule(current + 7 * DAY),
    )


def fetch(feeds: Feeds, name: str, *, end: datetime | None = None) -> Feed:
    """Always retrieve a current snapshot. Never truncate at the requested settlement boundary."""
    if not supports(name):
        raise DataError("未登记的扩展数据源")
    try:
        if name == CRUDE:
            return _crude(feeds)
        if name in _DECISIONS:
            return _registry(feeds, name)
        return _github(feeds, name)
    except DataError:
        raise
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, OverflowError, csv.Error):
        raise DataError("官方数据格式、编号或时间不符合约定") from None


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
    from .contracts import LABELS, Proposal

    now = instant(now)
    _archive_dates(feed)
    if not timedelta() <= now - feed.fetched_at <= timedelta(minutes=20):
        raise DataError("扩展建题需要最新的官方快照")
    if feed.adapter == CRUDE:
        if (
            measurement not in (None, "value")
            or operator not in LABELS
            or any(x is not None for x in (days, steps, until))
        ):
            raise ValueError("原油库存仅支持按官方周历公布的下一期")
        period = (_date(feed.last["period"]) + 7 * DAY).isoformat()
        end = feed.next_release
        if not end or end != _schedule(_date(period)) or feed.revised:
            raise DataError("EIA 日历已过期或缺少未修订周报")
        deadline = _day(end.astimezone(NY).date().isoformat())
        if deadline <= now + timedelta(minutes=2):
            raise DataError("too late for weekly release")
        threshold = _barrels(feed.last["value"] if threshold is None else threshold)
        cluster = key("period", feed.metric, period)
        rule = Rule(
            subject=feed.entity.name,
            claim=f"截至 {period} 当周，{feed.title}周报值会{LABELS[operator]} {threshold} 千桶吗？",
            metric=feed.metric,
            unit=feed.unit,
            operator=operator,
            threshold=threshold,
            precision=0,
            source=feed.source,
            window_start=_day(period),
            window_end=end,
            timezone="America/New_York",
            period=period,
            region="US",
            event_id=cluster,
            measurement="value",
            cancel_policy="review",
            revision_policy="exact",
            version="wpsr_current_week",
            exceptions=(
                "仅用目标周仍为当期时首次核验的 EIA WPSR 快照，要求全国 WCESTUS1 的 JSON 与 CSV 相符。"
                "提前发布、明确修订须复核，若周报已滚动则保持未决。",
            ),
        )
        params = {"instrument": feed.adapter, "parser": "facts-v1", "calendar": _SCHEDULE}
        return Proposal(feed, rule, deadline, cluster, ["能源", "原油库存"], params)
    if (
        steps is not None
        or threshold is not None
        or measurement not in (None, "event")
        or operator not in ("gt", "occurs")
        or days is not None
        and until is not None
    ):
        raise ValueError("事件只接受一种窗口长度")
    span = PANEL[feed.adapter]["days"] if days is None else days
    if type(span) is not int or not 1 <= span <= 365:
        raise ValueError("无效的事件窗口")
    return _event_proposal(feed, now, span, until)


def _event_proposal(feed: Feed, now: datetime, span: int, until: datetime | None) -> Proposal:
    """Share calendar and identity logic with the evidence-free historical input view."""
    from .contracts import Proposal

    params = {"instrument": feed.adapter, "parser": "facts-v1"}
    if feed.adapter in _DECISIONS:
        _, _, target, condition = _DECISIONS[feed.adapter]
        begin = now.astimezone(NY).date() + DAY
        start = _day(begin.isoformat())
        end = instant(until) if until else _day((begin + span * DAY).isoformat())
        finish = end.astimezone(NY).date()
        if end != _day(finish.isoformat()) or not 1 <= (finish - begin).days <= 365:
            raise ValueError("监管事件窗口必须覆盖完整美东日")
        claim = f"{feed.entity.name} 在美东日期 {begin} 至 {finish}（不含）是否有{target}？"
        exception = (
            f"{condition}。窗口结束后若未见记录，须等官方索引日至少晚 {_LAG[feed.adapter]} 天，"
            "以首份合格完整目录为准，之后补录不重写结果。"
        )
        timezone, region = "America/New_York", "US"
        topics = ["监管", "医疗器械"] if feed.adapter == FDA else ["企业并购", "银行"]
    else:
        start = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        end = instant(until) if until else start + span * DAY
        if end > start + 365 * DAY or end.second or end.microsecond:
            raise ValueError("GitHub 窗口按整分钟设置且不超过一年")
        claim = (
            f"{feed.entity.name} 在 {start:%Y-%m-%d %H:%M UTC} 至 {end:%Y-%m-%d %H:%M UTC}"
            "（不含）会在 GitHub Releases 公开至少一个三段数字正式版吗？"
        )
        timezone, region, exception, topics = (
            "UTC",
            "global",
            _GH_EXCEPTION,
            ["软件交付", "开源软件"],
        )
    if end <= now + timedelta(minutes=2):
        raise DataError("too late or invalid event window")
    cluster = key("cycle", feed.adapter, feed.last["at"])
    rule = Rule(
        subject=feed.entity.name,
        claim=claim,
        metric=feed.metric,
        operator="occurs",
        unit=feed.unit,
        source=feed.source,
        window_start=start,
        window_end=end,
        measurement="event",
        exceptions=(exception,),
        event_id=cluster,
        timezone=timezone,
        region=region,
        revision_policy="final",
        cancel_policy="review",
    )
    return Proposal(feed, rule, end, cluster, topics, params)


def _registry_windows(rule: Rule, feed: Feed) -> Iterator[tuple[date, date, float, str]]:
    """Mature, non-overlapping civil-day windows aligned backwards from the frozen start."""
    _check_binding(feed)
    if (
        feed.adapter not in _DECISIONS
        or not feed.rows
        or not feed.coverage_start
        or rule.measurement != "event"
        or rule.region != "US"
        or rule.timezone != "America/New_York"
        or (feed.entity.name, feed.source, feed.metric, feed.unit)
        != (rule.subject, rule.source, rule.metric, rule.unit)
    ):
        raise DataError("监管比较窗口缺少完整覆盖或主体不匹配")
    if not feed.last.get("index_date"):
        raise DataError("缺少登记库索引日")
    index = _date(feed.last["index_date"])
    if index > feed.fetched_at.astimezone(NY).date():
        raise DataError("不能使用未来的登记库索引")
    start = rule.window_start.astimezone(NY).date()
    end = rule.window_end.astimezone(NY).date()
    span = end - start
    if (
        span < DAY
        or _day(start.isoformat()) != rule.window_start
        or _day(end.isoformat()) != rule.window_end
    ):
        raise DataError("监管事件仅支持完整美东日")
    dates = [instant(row["at"]).astimezone(NY).date() for row in feed.rows]
    if dates != sorted(set(dates)) or dates[-1] > index:
        raise DataError("登记库存在越界或重复事件日")
    if any(start <= d < end for d in dates):
        raise DataError("监管事件已见，停止后续预测")
    begin = max(feed.coverage_start.astimezone(NY).date(), dates[0])
    begin += (start - begin) % span
    mature = min(start, index - _LAG[feed.adapter] * DAY)
    while begin + span <= mature:
        stop = begin + span
        i = bisect_left(dates, begin)
        if i < len(dates) and dates[i] < stop:
            # A day is an interval, not a zero-duration event at its left endpoint.
            yield begin, stop, (dates[i] - begin).days + 0.5, "event"
        else:
            yield begin, stop, float(span.days), "censored"
        begin = stop


def registry_features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    """An unpublished period conveys no survival information, including during re-forecasts."""
    cutoff = instant(cutoff)
    if (
        not timedelta() <= cutoff - feed.fetched_at <= timedelta(minutes=20)
        or cutoff >= rule.window_end
    ):
        raise DataError("登记库快照过期或观察窗口结束")
    windows = list(_registry_windows(rule, feed))
    span = (rule.window_end.astimezone(NY).date() - rule.window_start.astimezone(NY).date()).days
    return dict(
        domain="corporate",
        metric=rule.metric,
        operator="occurs",
        threshold=None,
        measurement="event",
        precision=None,
        history=[w[2] for w in windows],
        statuses=[w[3] for w in windows],
        age_steps=0,
        horizon_steps=span,
        time_unit="days",
    )


def registry_examples(feed: Feed, rule: Rule, x: dict) -> dict:
    """Project the actual training windows, not adjacent record dates, into research."""
    hits, misses = [], []
    for (begin, end, duration, status), length, state in zip(
        _registry_windows(rule, feed), x["history"], x["statuses"], strict=True
    ):
        if duration != length or status != state:
            raise Conflict("登记库反例和预测样本不匹配")
        item = dict(start=begin.isoformat(), end=end.isoformat())
        if status == "event":
            item["first"] = (begin + int(duration) * DAY).isoformat()
            hits.append(item)
        else:
            misses.append(item)
    return dict(
        rule="与目标等长的非重叠美东日历窗口，末日不含，未过收录等待期的窗口不入样",
        hit_count=len(hits),
        miss_count=len(misses),
        hit_examples=hits[-2:],
        miss_examples=misses[-2:],
    )


def comparable_snapshot(rule: Rule, prior: list[dict]) -> bool:
    """A registry with no match and an immature index is not a prior negative observation."""
    for adapter, (_, metric, _, _) in _DECISIONS.items():
        if rule.metric == metric:
            if any(rule.window_start <= instant(x["at"]) < rule.window_end for x in prior):
                return True
            end = rule.window_end.astimezone(NY).date()
            return bool(prior) and _date(prior[-1]["index_date"]) >= end + _LAG[adapter] * DAY
    return True


def reported(rule: Rule, feed: Feed, doc: dict) -> tuple[object, datetime, datetime, str | None]:
    """Read only validated source facts. Settlement checks their digest and the HTTP receipt."""
    dates = _archive_dates(feed)
    if (
        doc["id"] != feed.ids[0]
        or doc["digest"] != feed.evidence[0]["digest"]
        or rule.region != ("global" if feed.domain == "tech" else "US")
        or (feed.entity.name, feed.source, feed.metric, feed.unit)
        != (rule.subject, rule.source, rule.metric, rule.unit)
        or doc["url"] != feed.source
    ):
        raise Conflict("扩展观测与冻结的主体、来源、指标或单位不符")
    if feed.fetched_at < rule.window_end:
        raise DataError("尚未取得到期快照")
    if feed.adapter == CRUDE:
        if (
            rule.measurement != "value"
            or rule.expected_version != "wpsr_current_week"
            or feed.revised
        ):
            raise Conflict("原油周报版本或测量口径不符")
        if feed.last["period"] != rule.period or not doc.get("published_at"):
            raise DataError("目标周未公布或已滚动，不能以历史修订代替当期周报")
        published = instant(doc["published_at"])
        if published < rule.window_end or published > feed.fetched_at:
            raise Conflict("EIA 周报时间与冻结日历冲突")
        if (
            len(feed.evidence) != 2
            or feed.evidence[1]["url"] != _WPSR + "csv"
            or feed.evidence[1]["digest"] != doc["digest"]
            or feed.evidence[1]["published_at"] != doc["published_at"]
        ):
            raise Conflict("EIA 缺少同版 CSV 交叉核对")
        return Decimal(feed.last["value"]), rule.window_start, published, None
    if rule.measurement != "event" or rule.revision_policy != "final":
        raise Conflict("事件口径或版本不符")
    first = next((at for at in dates if rule.window_start <= at < rule.window_end), None)
    if first:
        return True, first, first, None
    if not feed.coverage_start or feed.coverage_start > rule.window_start:
        raise DataError("没有完整的窗口覆盖证明")
    if not comparable_snapshot(rule, feed.rows):
        if (
            feed.adapter in _LAG
            and feed.fetched_at.astimezone(NY).date()
            < rule.window_end.astimezone(NY).date() + _LAG[feed.adapter] * DAY
        ):
            raise IndexPending("等待完整监管索引，不能用下载时间代替入库进度")
        raise DataError("等待完整监管索引，不能用下载时间代替入库进度")
    if feed.fetched_at < rule.window_end + timedelta(hours=1):
        raise IndexPending("等待目录完成收录")
    return False, rule.window_end, rule.window_end, None


def delivery_timing(rule: Rule, feed: Feed) -> dict:
    """Attach follow-up timing to a closed GitHub window without rewriting its outcome."""
    if not feed.adapter.startswith(GITHUB) or not feed.evidence:
        raise DataError("交付延迟需要 GitHub 发布目录")
    reported(rule, feed, feed.evidence[0])
    row = next((x for x in feed.rows if instant(x["at"]) >= rule.window_start), None)
    at = instant(row["at"]) if row else None
    status = "not_yet_observed" if not at else "on_time" if at < rule.window_end else "late"
    return dict(
        status=status,
        as_of=iso(feed.fetched_at),
        evidence_id=feed.ids[0],
        version=row["version"] if row else None,
        ids=row["ids"] if row else [],
        published_at=iso(at) if at else None,
        delay_seconds=max(0, (at - rule.window_end).total_seconds()) if at else None,
    )


def _archive_dates(feed: Feed) -> list[datetime]:
    _check_binding(feed)
    if not feed.rows or not feed.evidence or feed.evidence[0]["url"] != feed.source:
        raise DataError("缺少可核验的面板归档")
    digest = sha(dumps(feed.rows).encode())
    for doc in feed.evidence:
        if (
            doc["trust"] != "official"
            or doc["isolation"] != "structured"
            or doc["retention"] != "facts"
            or doc["digest"] != digest
            or instant(doc["fetched_at"]) > feed.fetched_at
        ):
            raise DataError("归档内容、来源或获取时钟不符")
    dates = [instant(row["at"]) for row in feed.rows]
    if dates != sorted(set(dates)) or dates[-1] > feed.fetched_at:
        raise DataError("归档存在重复、乱序或未来观测")
    if feed.adapter == CRUDE:
        if len(feed.evidence) != 2 or feed.evidence[1]["url"] != _WPSR + "csv":
            raise DataError("缺少 EIA 双格式核验")
        for i, (row, at) in enumerate(zip(feed.rows, dates, strict=True)):
            if (
                at != _day(row["period"])
                or i
                and _date(row["period"]) - _date(feed.rows[i - 1]["period"]) != 7 * DAY
            ):
                raise DataError("原油库存归档周不相邻")
    elif feed.adapter in _DECISIONS:
        expected = _day("2010-01-01" if feed.adapter == FDA else "2015-01-01")
        if (
            feed.coverage_start != expected
            or dates[0] < expected
            or not feed.last.get("index_date")
        ):
            raise DataError("登记库归档缺少正确的覆盖边界")
    elif feed.coverage_start != dates[0]:
        raise DataError("GitHub 归档覆盖起点与目录不符")
    return dates


def _concurrent_issue(rule: Rule) -> bool:
    # EIA press545. The two WPSR weeks were released together on Nov 15, 2023.
    return rule.metric == "WCESTUS1" and rule.period == "2023-11-10"


def _weekly_samples(feed: Feed):
    # A rolling WPSR archive does not establish the first vintage for every week.
    # Use archived levels, and a fixed cutoff after the previous week's release.
    from .transport import _after_issue, _issue

    for stop in range(104, len(feed.rows)):
        history = feed.rows[:stop]
        previous = history[-1]
        target = _date(previous["period"]) + 7 * DAY
        start = _day(target.isoformat())
        available = _after_issue(_issue(_date(previous["period"])).isoformat())
        cutoff = max(start, available)
        end = _schedule(target) or _day(_issue(target).isoformat(), 10, 30)
        if cutoff >= end:
            raise DataError("WPSR 发布日历未留出可用的前瞻窗口")
        period = target.isoformat()
        rule = Rule(
            subject=feed.entity.name,
            metric=feed.metric,
            unit=feed.unit,
            region="US",
            source=feed.source,
            event_id=key("period", feed.metric, period),
            period=period,
            claim=f"{period} 当周{feed.title}的归档值是否高于上周 {previous['value']} 千桶？",
            operator="gt",
            threshold=previous["value"],
            precision=0,
            window_start=start,
            window_end=end,
            timezone="America/New_York",
            measurement="value",
            revision_policy="exact",
            version="retrieved_snapshot",
            exceptions=("仅按本次 WPSR 归档的周度值比较，可能含修订，历史公布时点为近似。",),
        )
        prefix = replace(
            feed, rows=history, evidence=[], fetched_at=cutoff, next_release=None, revised=False
        )
        yield cutoff, prefix, rule, stop


def _event_samples(feed: Feed, dates: list[datetime], start: datetime, end: datetime):
    from .replay import START

    name = feed.adapter
    span = PANEL[name]["days"]
    # Precompute a conservative availability proxy. Eligibility is per event day.
    # Several deals on one day may have very different recording delays.
    if name == FDA:
        visible = [at + 31 * DAY for at in dates]
    elif name == FDIC:
        visible = [
            min(_day(item["processed"]) for item in row["deals"]) + 7 * DAY for row in feed.rows
        ]
    else:
        visible = dates
    day = START.date()
    while day <= end.date():
        opening = (
            _day(day.isoformat()) if name in _DECISIONS else datetime.combine(day, time(), UTC)
        )
        day += span * DAY
        cutoff = opening - timedelta(minutes=1)
        if cutoff < start or cutoff >= end:
            continue
        stop = bisect_right(dates, cutoff)
        # A simple prefix would leak backfilled decisions and future processing metadata.
        history = [{"at": feed.rows[i]["at"]} for i in range(stop) if visible[i] <= cutoff]
        if not history:
            continue
        if name in _DECISIONS:
            # Synthetic observation boundary only. Do not copy the present-day index date.
            history[-1]["index_date"] = cutoff.astimezone(NY).date().isoformat()
        prefix = replace(
            feed,
            rows=history,
            evidence=[],
            fetched_at=cutoff,
            coverage_start=instant(history[0]["at"]),
        )
        live_rule = _event_proposal(prefix, cutoff, span, None).rule
        if live_rule.window_end > end:
            continue
        rule = Rule.model_validate(
            {
                **live_rule.model_dump(),
                "version": "retrieved_snapshot",
                "revision_policy": "exact",
                "exceptions": (*live_rule.exceptions, "历史回放仅按本次归档的记录判定。"),
            }
        )
        yield cutoff, prefix, rule, stop


def _archive_result(
    feed: Feed, dates: list[datetime], stop: int, cutoff: datetime, rule: Rule
) -> dict:
    from .replay import _assess

    if feed.adapter in _DECISIONS:
        end = rule.window_end.astimezone(NY).date()
        if _date(feed.last["index_date"]) < end + _LAG[feed.adapter] * DAY:
            return {"status": "pending", "reason": "监管目录尚未覆盖完整等待期"}
    if feed.adapter != CRUDE:
        return _assess(feed, dates, stop, cutoff, rule)
    target = feed.rows[stop]
    if target["period"] != rule.period or dates[stop] != rule.window_start:
        raise DataError("原油回放目标周错位")
    at = feed.fetched_at
    obs = Observation(
        subject=feed.entity.name,
        metric=feed.metric,
        unit=feed.unit,
        region="US",
        source=feed.source,
        period=target["period"],
        event_id=rule.event_id,
        window_start=dates[stop],
        window_end=rule.window_end,
        measurement="value",
        evidence_id=feed.ids[0],
        version="retrieved_snapshot",
        value=target["value"],
        observed_at=dates[stop],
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
    """Pure descriptive walk-forward replay. Accepts a validated snapshot, never opens a ledger."""
    from .replay import HOLDOUT, START, _forecast

    dates = _archive_dates(feed)
    start = instant(start) if start else START
    end = min(instant(end), feed.fetched_at) if end else feed.fetched_at
    samples = (
        _weekly_samples(feed) if feed.adapter == CRUDE else _event_samples(feed, dates, start, end)
    )
    for cutoff, prefix, rule, stop in samples:
        if cutoff < start or rule.window_end > end:
            continue
        if _concurrent_issue(rule):
            from .contracts import features

            reason = "2023-11-15 同时公布相邻两周库存，上一周数据无法作为前瞻输入"
            forecast = dict(
                arms={},
                refusal=reason,
                features_sha256=sha(dumps(features(rule, prefix, cutoff=cutoff)).encode()),
            )
            result = dict(
                status="excluded",
                reason=reason,
                input_issue="2023-11-15",
                source="https://www.eia.gov/pressroom/releases/press545.php",
            )
        else:
            forecast = _forecast(prefix, cutoff, rule)
            result = _archive_result(feed, dates, stop, cutoff, rule)
        frozen = rule.model_dump(mode="json")
        # An early observation window can still require post-split registry updates.
        label_boundary = rule.window_end
        if feed.adapter in _DECISIONS:
            day = rule.window_end.astimezone(NY).date() + _LAG[feed.adapter] * DAY
            label_boundary = _day(day.isoformat())
        elif feed.domain == "tech":
            label_boundary += 2 * DAY  # same archive grace as replay._assess
        stage = (
            "holdout" if cutoff >= HOLDOUT else "boundary" if label_boundary >= HOLDOUT else "early"
        )
        yield dict(
            sample_id=key("sample", feed.adapter, iso(cutoff), rule.period),
            adapter=feed.adapter,
            series=feed.adapter,
            domain=feed.domain,
            event_id=key("cluster", feed.adapter, rule.event_id),
            cohort="replay",
            stage=stage,
            production_eligible=False,
            cutoff_at=iso(cutoff),
            archive_fetched_at=iso(feed.fetched_at),
            history_count=len(prefix.rows),
            last_input_at=prefix.last["at"],
            history_sha256=sha(dumps(prefix.rows).encode()),
            rule=frozen,
            rule_sha256=sha(dumps(frozen).encode()),
            **forecast,
            resolution=result,
        )
