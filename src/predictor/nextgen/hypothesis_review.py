"""Independent verification of registered conditions using official facts only."""

from __future__ import annotations

import csv
import json
import os
import re
import statistics
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from . import (
    compute,
    driver_contracts,
    energy_conditions,
    expansion,
    financial_drivers,
    peer_release,
    rail,
    rail_condition,
    transport,
)
from .common import dumps, instant, iso, key, sha, utcnow
from .db import InvalidLedger, Ledger, Tx
from .evidence import EvidenceStore, readable
from .rules import Rule
from .sources import FR, FRED, GAS, NY, SERIES, Feeds, _day, gas_release

KIND = "hypothesis_verification"
VERSION = "official-drivers-v1"
_MACRO = {
    "labor": ("PAYEMS", "美国下一期季调非农就业人数初值高于上一期初值", "gt"),
    "prices": ("CPIAUCSL", "下一期季调 CPI-U 指数初值高于上一期初值", "gt"),
    "jobs": ("UNRATE", "下一期美国季调失业率初值低于上一期初值", "lt"),
}


class _Uncertain(ValueError):
    """Only fixed, public diagnostics are copied to the evidence ledger."""

    def __init__(self, reason, retry_at=None):
        super().__init__(reason)
        self.retry_at = retry_at


def _wait_until(db, when, reason):
    if db.clock() < when:
        raise _Uncertain(reason, when)


def _source_clock(db, server):
    # HTTP Date may lead the local clock slightly. Wait outside transactions, never
    # move an evidence timestamp forward or use a server clock to advance a cutoff.
    remaining = (server - db.clock()).total_seconds()
    if db.clock is utcnow and 0 < remaining <= 2:
        time.sleep(remaining)
    if server > db.clock():
        raise _Uncertain("官方响应时间晚于本地时钟", db.clock() + timedelta(hours=1))


def _require(condition, reason="官方证据的主体、口径、版本或时间不符"):
    if not condition:
        raise _Uncertain(reason)


def _number(value, precision=12):
    _require(type(value) in (str, int) and len(str(value)) <= 32)
    n = Decimal(value)
    _require(n.is_finite() and -precision <= n.as_tuple().exponent and n.adjusted() < 14)
    return n


def _document(db, eid, url, as_of, *, checked=None):
    """Authenticate the stored bytes, not just fields on an injected Feed."""
    with db.tx() as t:
        doc = readable(t, eid, as_of, strict=True)
        meta = json.loads(doc["metadata"])
        _require(
            doc["url"] == url
            and doc["source"] == urlsplit(url).hostname
            and doc["trust"] == "official"
            and doc["retention"] == "facts"
            and meta.get("parser") == "facts-v1"
        )
        if checked is not None:
            receipt = t.one(
                "SELECT source_date FROM checks WHERE evidence_id=? AND checked_at=? AND snapshot=?",
                [eid, iso(checked), meta["signature"]],
            )
            _require(receipt)
    if checked is not None and receipt["source_date"]:
        _source_clock(db, instant(receipt["source_date"]))
        _require(
            not doc["published_at"] or receipt["source_date"] >= doc["published_at"],
            "官方响应早于所引报告的发布时间",
        )
    return doc, json.loads(EvidenceStore(db).body(doc))


def _snapshot(db, feed, adapter, url, *, end=None):
    _require(
        feed.adapter == adapter
        and feed.domain == adapter.split(":")[0]
        and feed.revised is False
        and feed.rows
        and feed.fetched_at <= db.clock()
        and (end is None or feed.fetched_at >= end)
    )
    doc, data = _document(db, feed.ids[0], url, feed.fetched_at, checked=feed.fetched_at)
    _require(
        doc["digest"] == feed.evidence[0]["digest"] and dumps(data) == dumps(feed.rows),
        "返回观测与留存的官方快照不同",
    )
    for row in data:
        _require(
            instant(row["at"]) <= feed.fetched_at
            and not any(
                row.get(k) not in (None, False, "false") for k in ("revision_flag", "revised")
            ),
            "观测来自未来或带修订标记",
        )
    return doc


def _comparison(metric, unit, previous, current, op, ids):
    a, b = _number(previous["value"]), _number(current["value"])
    result = b > a if op == "gt" else b < a
    observations = dict(metric=metric, unit=unit, previous=previous, current=current, operator=op)
    reason = f"{metric} 从 {a} 变为 {b} {unit}，严格{'上升' if op == 'gt' else '下降'}条件{'成立' if result else '未成立'}"
    return result, reason, observations, ids


def _macro(db, feeds, row, rule):
    from . import bls_changes

    metric, _, op = _MACRO[row["driver"]]
    change = bls_changes._SPECS.get(row["adapter"])
    target = change.series if change else rule.metric
    _require(
        target in SERIES
        and target != metric
        and row["adapter"] == "macro:" + rule.metric
        and rule.measurement == "first_release"
        and rule.unit == (change.unit if change else SERIES[target][1])
        and rule.subject == (change.title if change else SERIES[target][0])
        and rule.region == "US"
        and rule.source == (change.source if change else f"{FRED}?series_id={target}&output_type=4")
    )
    name, unit, _, precision = SERIES[metric]
    employment = {target, metric} == {"UNRATE", "PAYEMS"}
    if employment:
        _wait_until(db, rule.window_end, "等待冻结日程中的就业报告")
    adapter = "macro:" + metric
    url = f"{FRED}?series_id={metric}&output_type=4"
    feed = feeds.fetch(adapter)
    _require(
        (feed.entity.namespace, feed.entity.external_id, feed.entity.name) == ("fred", metric, name)
        and (feed.metric, feed.unit, feed.source) == (metric, unit, url)
        and len(feed.ids) == 1
        and feed.fetched_at > instant(row["created_at"])
    )
    _snapshot(db, feed, adapter, url)
    # ALFRED has dates, not intraday release timestamps. Never split a vintage day
    # across the research/freeze boundary or substitute the latest available pair.
    started = instant(row["started_at"]).astimezone(NY).date()
    frozen = instant(row["created_at"]).astimezone(NY).date()
    previous = current = None
    last_period = last_vintage = date.min
    for point in feed.rows:
        month = date.fromisoformat(point["period"])
        vintage = date.fromisoformat(point["vintage"])
        _require(
            month.day == 1
            and month > last_period
            and vintage >= last_vintage
            and vintage.replace(day=1) > month
            and instant(point["at"]) == _day(point["period"])
            and _day(point["vintage"], 8, 30) <= feed.fetched_at
        )
        last_period, last_vintage = month, vintage
        if vintage < started:
            previous = point
        elif vintage <= frozen:
            raise _Uncertain("研究与官方初值同日，无法确定先后次序")
        elif current is None:
            current = point
    if previous is None or current is None:
        raise _Uncertain("尚缺跨越研究时点的两期官方初值", db.clock() + timedelta(hours=6))
    month = date.fromisoformat(previous["period"])
    _require(
        (month.replace(day=28) + timedelta(days=4)).replace(day=1).isoformat() == current["period"],
        "初值参考月不相邻，禁止跨缺月比较",
    )
    if employment:
        _require(
            current["period"] == rule.period and _day(current["vintage"], 8, 30) == rule.window_end,
            "同一就业报告的参考月或首发日与冻结日程不符",
        )
    for item in (previous, current):
        # Joint releases elsewhere in the series do not change this pair. A
        # joint release at the boundary leaves "next" or "previous" ambiguous.
        _require(
            sum(x["vintage"] == item["vintage"] for x in feed.rows) == 1,
            "所比较的首发日含多个参考月，无法唯一确定上期或下期",
        )
        value = _number(item["value"], precision)
        _require(0 <= value <= 100 if metric == "UNRATE" else value > 0)
    # A provider may later replace a purported "initial" value. Compare every
    # relevant archived version, even if the directional test would be unchanged.
    ids = list(feed.ids)
    pair = {x["period"]: x for x in (previous, current)}
    with db.tx() as t:
        source_date = t.scalar(
            "SELECT source_date FROM checks WHERE evidence_id=? AND checked_at=?",
            [ids[0], iso(feed.fetched_at)],
        )
        prior_docs = t.all(
            """SELECT id FROM evidence WHERE url=? AND id<>? AND fetched_at BETWEEN ? AND ?
               AND trust='official' AND isolation='structured' AND retention='facts'
               ORDER BY version""",
            [url, ids[0], iso(_day(previous["vintage"])), iso(feed.fetched_at)],
        )
    published = _day(current["vintage"], 8, 30)
    _require(not source_date or instant(source_date) >= published, "官方响应早于初值发布")
    for entry in prior_docs:
        doc, archived = _document(db, entry["id"], url, feed.fetched_at)
        overlap = [x for x in archived if x["period"] in pair]
        for old in overlap:
            point = pair[old["period"]]
            _require(
                old["vintage"] == point["vintage"]
                and _day(old["vintage"], 8, 30) <= instant(doc["fetched_at"])
                and _number(old["value"], precision) == _number(point["value"], precision),
                "同月初值或首次收录日与留存的官方版本冲突",
            )
        if overlap:
            ids.append(entry["id"])
    return _comparison(metric, unit, previous, current, op, ids)


_PRICE = {
    "volatility": "观察期内第一根完整行情的高低差超过此前二十根的中位数",
    "peer": "对照交易对同期末收盘价高于研究时最近完整收盘价",
}
_EXCHANGE = "https://api.exchange.coinbase.com/products/"


def _bar(bar):
    low, high, opening, close, volume = (
        _number(bar[k]) for k in ("low", "high", "open", "value", "volume")
    )
    _require(0 < low <= min(opening, close) <= max(opening, close) <= high and volume > 0)
    return low, high, opening, close


def _price(db, feeds, row, rule):
    _, primary, seconds = row["adapter"].split(":")
    _require(
        re.fullmatch(r"[A-Z0-9]{2,10}-USD", primary)
        and seconds in {"60", "300", "900", "3600", "21600", "86400"}
        and (rule.subject, rule.metric, rule.unit, rule.source)
        == (primary, f"{primary} {seconds}s", "USD", f"{_EXCHANGE}{primary}/candles")
        and rule.measurement in ("touch", "close")
        and rule.revision_policy == "final"
    )
    step = timedelta(seconds=int(seconds))
    peer = row["driver"] == "peer"
    end = rule.window_end if peer else rule.window_start + step
    frozen = instant(row["created_at"])
    _require(
        all(
            not d.microsecond and int(d.timestamp()) % int(seconds) == 0
            for d in (rule.window_start, rule.window_end)
        )
        and end <= rule.window_end
        and frozen < end
        and (peer or frozen <= rule.window_start)
        and (rule.measurement != "close" or rule.window_end - rule.window_start == step),
        "行情窗口不完整或首根行情已开始",
    )
    ready = end + timedelta(minutes=2)
    _wait_until(db, ready, "尚在等待完整收盘和两分钟稳定期")
    # Only original structured readings identify the comparison pair. A later default
    # choice, the target price itself, or a different interval is not a peer.
    with db.tx() as t:
        docs = t.all(
            """SELECT e.id,e.url FROM readings r JOIN evidence e ON e.id=r.evidence_id
               WHERE r.research_id=? AND r.consumer='agent' AND e.isolation='structured'
               AND e.trust='official' AND e.source='api.exchange.coinbase.com'""",
            [row["research_id"]],
        )
    anchors = []
    for doc in docs:
        match = re.fullmatch(
            re.escape(_EXCHANGE) + rf"([A-Z0-9]{{2,10}}-USD)/candles\?granularity={seconds}",
            doc["url"],
        )
        if match and (match[1] != primary) == peer:
            anchors.append((match[1], doc))
    _require(len(anchors) == 1, "研究时没有唯一、同周期的行情基准")
    pair, old = anchors[0]
    cutoff = instant(row["cutoff"])
    saved, history = _document(db, old["id"], old["url"], cutoff)
    anchor = history[-1]
    at = instant(anchor["at"])
    _require(
        saved["published_at"] == iso(at)
        and at <= cutoff < at + step
        and (not peer or at <= instant(row["started_at"]) <= frozen < at + step),
        "研究时最近完整收盘时间不唯一或基准陈旧",
    )
    adapter = f"price:{pair}:{seconds}"
    source = f"{_EXCHANGE}{pair}/candles"
    feed = feeds.fetch(adapter, end=end)
    _require(
        (feed.entity.namespace, feed.entity.external_id, feed.entity.name)
        == ("coinbase", pair, pair)
        and (feed.metric, feed.unit, feed.source, feed.granularity)
        == (f"{pair} {seconds}s", "USD", source, int(seconds))
        and len(feed.ids) == 1
    )
    params = dict(granularity=seconds, start=iso(end - 295 * step), end=iso(end))
    proof = _snapshot(db, feed, adapter, source + "?" + urlencode(params), end=ready)
    _require(proof["published_at"] == iso(end) and instant(feed.last["at"]) == end)
    data = {instant(x["at"]): x for x in feed.rows}
    _require(len(data) == len(feed.rows))
    for item in history:
        timestamp = instant(item["at"])
        _require(timestamp <= at)
        if timestamp in data:
            _require(_bar(item) == _bar(data[timestamp]), "研究时留存的行情与复取结果冲突")
    ids = [old["id"], *feed.ids]
    if peer:
        _require(at in data and (end - at) % step == timedelta())
        return _comparison(feed.metric, "USD", anchor, feed.last, "gt", ids)

    # Do not let a gap shift the measurement forward by one bar.
    spans = []
    for i in range(20, -1, -1):
        stamp = end - i * step
        _require(stamp in data, "缺少首根行情或此前二十根连续行情")
        low, high, *_ = _bar(data[stamp])
        spans.append(dict(at=iso(stamp), value=str(high - low)))
    first = spans.pop()
    median = statistics.median(Decimal(x["value"]) for x in spans)
    previous = dict(at=spans[-1]["at"], value=str(median))
    hit, _, facts, ids = _comparison(feed.metric, "USD", previous, first, "gt", ids)
    reason = f"{pair} 首根高低差 {first['value']} USD，此前二十根中位数 {median} USD"
    return hit, reason, dict(**facts, ranges=spans), ids


_INVENTORY = {
    transport.IMPORTS: "同期 EIA 美国商业原油库存比前周减少",
    "supply:bis": "下一份 EIA 天然气周报全国库存较上周下降",
}
_WEEK = timedelta(days=7)


def _crude(db, feeds, row, rule):
    week = date.fromisoformat(rule.period)
    issued = expansion._schedule(week)
    following = expansion._schedule(week + _WEEK)
    previous_issue = expansion._schedule(week - _WEEK)
    if issued:
        _wait_until(db, issued, "等待目标周 WPSR 发布")
    _require(
        rule.metric == "WCRIMUS2"
        and rule.source == transport.WORKBOOK
        and rule.unit == "千桶/日"
        and rule.measurement == "value"
        and rule.expected_version.startswith("wpsr_imports_current_v1_")
        and week.weekday() == 4
        and rule.window_end == issued
        and previous_issue
        and following
        and previous_issue <= instant(row["started_at"]) < issued <= db.clock() < following,
        "目标周未到、已滚动或缺少同周 WPSR 日程",
    )
    source = transport.CLOCK
    table = source.removesuffix("json") + "csv"

    def read_report(url):
        response = feeds.request(url)
        _require(response.url == url)
        if url == source:
            # The existing WPSR parser checks the current week, then projects
            # away flags for older weeks. Check both before that projection.
            raw = response.json()
            series = raw["data"]["U.S."]
            for item in (raw, raw["metadata"]["time_period"], *series["time_series"][-2:]):
                _require(
                    all(
                        item.get(k) in (None, False, "false", "")
                        for k in ("revision_flag", "revised")
                    ),
                    "WPSR 当前或前周标有修订",
                )
        return response

    feed = expansion.fetch(SimpleNamespace(request=read_report, facts=feeds.facts), expansion.CRUDE)
    expansion._archive_dates(feed)
    doc = _snapshot(db, feed, expansion.CRUDE, source, end=issued)
    proof, facts = _document(db, feed.ids[1], table, feed.fetched_at)
    _require(
        doc["published_at"] == proof["published_at"] == iso(issued)
        and facts == feed.rows
        and feed.last["period"] == rule.period
        and feed.fetched_at < following
        and len(facts) >= 2,
        "缺少当周 WCESTUS1 双表或周次冲突",
    )
    previous, current = facts[-2:]
    # The historical column can be revised. Anchor it to a snapshot actually
    # collected while the previous week was current, before the research cutoff.
    with db.tx() as t:
        prior = t.all(
            """SELECT id,url FROM evidence WHERE url IN (?,?) AND published_at=?
               AND fetched_at<=? AND trust='official' AND isolation='structured'
               AND retention='facts' ORDER BY url,version""",
            [source, table, iso(previous_issue), row["cutoff"]],
        )
    _require({x["url"] for x in prior} == {source, table}, "缺少前一周仍为当期时留存的双表")
    for record in prior:
        _, history = _document(db, record["id"], record["url"], instant(row["cutoff"]))
        _require(history[-1] == previous, "前周库存与原周报不符，可能存在修订")
    _require(all(type(x["value"]) is int and x["value"] > 0 for x in (previous, current)))
    ids = [x["id"] for x in prior] + feed.ids
    return _comparison("WCESTUS1", "千桶", previous, current, "lt", ids)


def _retain(db, feeds, response, url, title, at, facts):
    _require(
        response.url == url
        and response.server_at
        and at <= response.server_at
        and at <= response.fetched_at <= db.clock()
        and response.fetched_at - response.server_at <= timedelta(minutes=15),
        "缺少可信的官方响应时间",
    )
    _source_clock(db, response.server_at)
    doc = feeds.facts(
        response,
        title=title,
        summary=f"{title}，公开于 {iso(at)}。",
        payload=facts,
        published_at=at,
    )
    saved, data = _document(db, doc["id"], url, response.fetched_at, checked=response.fetched_at)
    _require(saved["published_at"] == iso(at) and dumps(data) == dumps(facts))
    return saved["id"]


def _gas(db, feeds, row, rule):
    _require(
        rule.metric == "Federal Register BIS Rule"
        and rule.measurement == "event"
        and rule.source.startswith(FR + "?")
    )
    # The usual gas Feed only retains the revision flag for the current week.
    # Read both flags, two stocks and the simultaneous CSV, never the rolling XLS.
    url = GAS + "wngsr.json"
    response = feeds.request(url)
    data = response.json()
    week = date.fromisoformat(data["current_week"])
    prior = week - _WEEK
    issued = gas_release(week)
    local = issued.astimezone(NY)
    if issued <= instant(row["created_at"]):
        raise _Uncertain(
            "等待下一份天然气周报", max(gas_release(week + _WEEK), db.clock() + timedelta(hours=1))
        )
    _require(
        week.weekday() == 4
        and data["week_ago"] == prior.isoformat()
        and data["release_name"] == "Weekly Natural Gas Storage Report"
        and data["periodicity"] == "weekly"
        and data["release_date"] == local.strftime("%Y-%b-%d 00:00:00")
        and gas_release(prior) <= instant(row["started_at"])
        and instant(row["created_at"]) < issued <= db.clock() < gas_release(week + _WEEK),
        "无法确认这是研究后第一份天然气周报",
    )
    metric = "png.nw2_epg0_swo_r48_bcf.w"
    (item,) = [s for s in data["series"] if s["series_id"] == metric]
    (day, value), (last_day, last_value) = item["data"][:2]
    _require(
        item["name"] == "total lower 48 states"
        and item["unitsshort"] == "bcf"
        and item["units"] == "billion cubic feet"
        and item["source"] == "U.S. Energy Information Administration"
        and [day, last_day] == [week.isoformat(), prior.isoformat()]
        and all(type(n) is int and n > 0 for n in (value, last_value))
        and all(
            item[k][:2] == ["false", "false"] for k in ("revision_flag", "reclassification_flag")
        ),
        "EIA 两周口径不一致、缺报、修订或重分类",
    )
    table = GAS + "wngsr.csv"
    second = feeds.request(table)
    lines = list(csv.reader(second.data.decode("utf-8-sig").splitlines(), strict=True))
    (total,) = [x for x in lines if x and x[0] == "Total"]
    released = local.strftime("%B %d, %Y at %I:%M ") + ("p.m." if local.hour >= 12 else "a.m.")
    _require(
        lines[1] == ["Working Gas in Underground Storage, Lower 48"]
        and lines[2]
        == [f"Released: {released} (eastern time) for the Week Ending {week:%B %d, %Y}"]
        and lines[4][:2] == ["Region", "Stocks in billion (Bcf)"]
        and (lines[6][1], lines[6][4]) == (week.strftime("%d-%b-%y"), prior.strftime("%d-%b-%y"))
        and (total[1], total[4], total[7])
        == (f"{value:,}", f"{last_value:,}", str(value - last_value))
        and second.fetched_at < gas_release(week + _WEEK),
        "天然气周报与 CSV 的时间或库存不一致",
    )
    previous = dict(period=last_day, value=last_value)
    current = dict(period=day, value=value)
    facts = dict(
        metric=metric, unit="Bcf", current=current, previous=previous, released_at=iso(issued)
    )
    ids = [
        _retain(
            db,
            feeds,
            response,
            url,
            "EIA · 两周天然气库存及修订标记",
            issued,
            dict(**facts, revised=False, reclassified=False),
        ),
        _retain(db, feeds, second, table, "EIA · 两周天然气库存交叉核对", issued, facts),
    ]
    return _comparison(metric, "Bcf", previous, current, "lt", ids)


def _github(feeds, adapter, rule):
    repo = adapter.removeprefix(expansion.GITHUB)
    root = f"https://api.github.com/repos/{repo}"
    url = root + "/releases"
    _require(
        expansion.supports(adapter)
        and rule.subject == repo
        and rule.metric == "github_stable_release"
        and rule.source == url + "?per_page=100&page=1"
    )
    response = feeds.request(url, {"per_page": 100, "page": 1})
    for item in response.json():
        if item["draft"] is not False or item["prerelease"] is not True:
            continue
        tag, rid = item["tag_name"], item["id"]
        _require(
            type(rid) is int
            and rid > 0
            and item["url"] == f"{url}/{rid}"
            and re.fullmatch(r"[a-zA-Z0-9._+-]{1,100}", tag)
            and item["html_url"] == f"https://github.com/{repo}/releases/tag/{tag}"
            and item["zipball_url"] == f"{root}/zipball/{tag}"
        )
        at = instant(item["published_at"])
        if instant(item["updated_at"]) == at:
            yield (
                response,
                dict(
                    repo=repo,
                    id=rid,
                    tag=tag,
                    at=iso(at),
                    updated_at=iso(at),
                    prerelease=True,
                    draft=False,
                    url=item["url"],
                ),
            )


def _pypi(feeds, adapter, rule):
    pkg = adapter.removeprefix("tech:")
    _require(
        re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", pkg)
        and rule.subject == pkg
        and rule.metric == "stable_release"
        and rule.source == f"https://pypi.org/pypi/{pkg}/json"
    )
    response = feeds.request(rule.source)
    data = response.json()
    normalized = re.sub("[-_.]+", "-", pkg)
    _require(re.sub("[-_.]+", "-", data["info"]["name"].lower()) == normalized)
    for version, assets in data["releases"].items():
        # Restrict to unambiguous canonical PEP 440 preview forms.
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}(?:a|b|rc)[0-9]+", version):
            continue
        for asset in assets:
            if asset["yanked"] is not False or asset["packagetype"] not in ("sdist", "bdist_wheel"):
                continue
            digest, filename = asset["digests"]["sha256"], asset["filename"]
            location = urlsplit(asset["url"])
            project, separator, suffix = filename.rpartition("-" + version)
            _require(
                type(asset["size"]) is int
                and asset["size"] > 0
                and re.fullmatch("[0-9a-f]{64}", digest)
                and location.scheme == "https"
                and location.netloc == "files.pythonhosted.org"
                and location.path.endswith("/" + filename)
                and re.fullmatch(r"[a-zA-Z0-9._+-]+", filename)
                and separator
                and re.sub("[-_.]+", "-", project.lower()) == normalized
                and (
                    suffix == ".tar.gz"
                    if asset["packagetype"] == "sdist"
                    else re.fullmatch(r"-(?:[0-9][\w.]*-)?[\w.]+-[\w.]+-[\w.]+\.whl", suffix)
                )
            )
            yield (
                response,
                dict(
                    package=pkg,
                    version=version,
                    filename=filename,
                    sha256=digest,
                    yanked=False,
                    size=asset["size"],
                    packagetype=asset["packagetype"],
                    at=iso(asset["upload_time_iso_8601"]),
                ),
            )


def _filings(feeds, adapter, rule):
    _, cik, item = adapter.split(":")
    form = item if item in ("10-Q", "10-K") else "8-K"
    _require(
        re.fullmatch(r"[0-9]{10}", cik)
        and item in {"1.01", "2.01", "2.02", "10-Q", "10-K"}
        and rule.metric == "SEC " + (item if form != "8-K" else "8-K Item " + item)
        and rule.source == f"https://data.sec.gov/submissions/CIK{cik}.json"
    )
    response = feeds.request(rule.source)
    data = response.json()
    _require(str(data["cik"]).zfill(10) == cik and data["name"] == rule.subject)
    recent = data["filings"]["recent"]
    for category, at, number in zip(
        recent["form"], recent["acceptanceDateTime"], recent["accessionNumber"], strict=True
    ):
        if category != form and category in {"8-K", "10-Q", "10-K", "6-K", "20-F", "40-F"}:
            _require(re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", number))
            yield response, dict(cik=cik, form=category, accession=number, at=iso(at))


def _event(db, feeds, row, rule):
    start = rule.window_start
    middle = start + (rule.window_end - start) / 2
    frozen = instant(row["created_at"])
    _require(rule.measurement == "event" and rule.revision_policy == "final" and rule.unit == "次")
    _require(frozen < middle, "登记时已过窗口前半段")
    _wait_until(db, start, "等待发布窗口开始")
    adapter = row["adapter"]
    if adapter.startswith(expansion.GITHUB):
        source, label = _github, "GitHub 预览版"
    elif adapter.startswith("tech:"):
        source, label = _pypi, "PyPI 预发布制品"
    else:
        source, label = _filings, "SEC EDGAR 其他类别申报"
    hits = []
    for response, event in source(feeds, adapter, rule):
        at = instant(event["at"])
        _require(at <= response.fetched_at, "官方目录含未来记录")
        if start <= at < middle:
            # This is an existence condition over the original window. Once true,
            # a second publication cannot turn it into a prospective hypothesis.
            _require(frozen < at, "窗口前半段在冻结时已出现符合条件的公开记录")
            hits.append((response, event))
    if not hits:
        retry = db.clock() + timedelta(hours=6) if db.clock() < middle + timedelta(days=2) else None
        raise _Uncertain("没有可确认的前半段发布，目录缺项不能证明未发生", retry)
    response, event = min(hits, key=lambda pair: pair[1]["at"])
    # A relabelled release, an identical distribution or a reclassified filing
    # already present at research time cannot prove a new publication.
    with db.tx() as t:
        anchors = t.all(
            """SELECT e.id FROM readings r JOIN evidence e ON e.id=r.evidence_id
               WHERE r.research_id=? AND r.consumer='agent' AND e.url=?
               AND e.isolation='structured' AND e.trust='official' ORDER BY e.id""",
            [row["research_id"], rule.source],
        )
    _require(anchors, "没有研究时的同一官方目录可用于排除旧记录")
    for anchor in anchors:
        document, prior = _document(db, anchor["id"], rule.source, instant(row["cutoff"]))
        if source is _pypi and document["title"] == f"PyPI · {rule.subject} 预发行":
            # reading.document retains only (version, first upload) at the
            # same URL as the stable index. No file digests exist in this view.
            _require(
                all(
                    set(x) == {"version", "at"} and instant(x["at"]) <= instant(row["cutoff"])
                    for x in prior
                ),
                "原预发行目录的字段或时间不明",
            )
            known = any(start <= instant(x["at"]) < middle for x in prior)
        elif source is _github:
            known = any(
                event["id"] in x["ids"] or event["tag"] in x["version"].split(",") for x in prior
            )
        else:
            ident = "sha256" if source is _pypi else "accession"
            known = any(event[ident] == x[ident] for x in prior)
        _require(not known, "官方标识在冻结前已出现，不能当作新发布")
    eid = _retain(db, feeds, response, rule.source, label, instant(event["at"]), event)
    facts = dict(window_start=iso(start), window_end=iso(middle), event=event)
    return True, f"{label}，公开于 {event['at']}", facts, [eid, *(a["id"] for a in anchors)]


def _rank_rows(feeds, dates):
    """Validate the complete official chart first, then retain its two numeric rank columns."""
    response = feeds.request(compute.CHART, driver_contracts.RANK_QUERY)
    text = compute._page(response, driver_contracts.RANK_CHART)
    totals = compute._chart(text, dates)
    body = text.split("dataTable.addRows(", 1)[1].partition(");")[0].strip()[1:-1]
    ranks = []
    for i, (match, point) in enumerate(zip(compute._ROW.finditer(body), totals, strict=True), 1):
        _, _, _, _, first, _, last, _ = match.groups()
        ranks.append(
            dict(
                **dates[i - 1],
                edition=i,
                sum=point["value"],
                leader=format(Decimal(first).scaleb(-9), "f"),
                entry=format(Decimal(last).scaleb(-9), "f"),
            )
        )
    _require(
        instant(ranks[-1]["at"]) <= min(response.server_at, response.fetched_at)
        and response.fetched_at <= feeds.db.clock(),
        "榜单尚未过公布缓冲或来自未来",
    )
    _source_clock(feeds.db, response.server_at)
    return response, totals, ranks


def _save_ranks(feeds, response, ranks):
    # A second projection at compute.CHART would break the official Sum archive.
    # RANK_CHART is the actual GET URL, kept separate from that adapter's head.
    for prior in feeds.store.as_of([driver_contracts.RANK_CHART], response.fetched_at, strict=True):
        saved = json.loads(prior["content"])
        _require(
            prior["trust"] == "official" and ranks[: len(saved)] == saved,
            "TOP500 已归档名次有更改或回退",
        )
    last = ranks[-1]
    doc = feeds.facts(
        response,
        title=driver_contracts.RANK_TITLE,
        payload=ranks,
        summary=f"{last['period'][:7]} 榜第 1 名 {last['leader']}、第 500 名 {last['entry']} EFlop/s。",
    )
    proof, body = _document(
        feeds.db,
        doc["id"],
        driver_contracts.RANK_CHART,
        response.fetched_at,
        checked=response.fetched_at,
    )
    _require(body == ranks and proof["digest"] == doc["digest"])
    return proof


def capture_driver_inputs(study, feed, feeds) -> dict:
    """Optional pre-cutoff supplement. Only write a reading after all identity checks."""
    if feed.adapter != compute.TOP500:
        return dict(status="skipped", evidence_ids=[])
    try:
        _require(study.question["adapter"] == compute.TOP500)
        compute._fresh(feed, feeds.db.clock())
        compute._check_rule(study.rule, feed.rows)
        for eid in feed.ids:
            _require((eid, "agent") in study.readings and (eid, "specialist") in study.readings)
        dates = [{k: x[k] for k in ("period", "published", "at")} for x in feed.rows]
        response, totals, ranks = _rank_rows(feeds, dates)
        _require(
            feed.rows == totals
            and feed.fetched_at <= response.fetched_at
            and response.fetched_at - feed.fetched_at <= timedelta(minutes=20)
            and (study.cutoff is None or response.fetched_at <= study.cutoff),
            "名次表与本期冻结前读取的总和或时钟不一致",
        )
        doc = _save_ranks(feeds, response, ranks)
        payload = dict(name=driver_contracts.RANK_TITLE, rows=[ranks[-1]], digest=doc["digest"])
        study.readings[doc["id"], "driver"] = payload
        return dict(status="ready", evidence_ids=[doc["id"]], **payload)
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        InvalidOperation,
        InvalidLedger,
        OSError,
        OverflowError,
    ):
        return dict(
            status="unavailable", evidence_ids=[], missing=["rank_1_snapshot", "rank_500_snapshot"]
        )


def _ranking(db, feeds, row, rule):
    spec = row["spec"]
    index = feeds.request(compute.LISTS, driver_contracts.RANK_QUERY)
    dates = compute._index(compute._page(index, driver_contracts.RANK_INDEX))
    _require(
        rule.window_end <= min(index.server_at, index.fetched_at) and index.fetched_at <= db.clock()
    )
    _source_clock(db, index.server_at)
    if dates[-1]["period"] < rule.period:
        raise _Uncertain("TOP500 尚未公布目标榜", db.clock() + timedelta(days=1))
    _require(
        dates[-1]["period"] == rule.period
        and len(dates) == spec["target_edition"]
        and rule.window_start <= instant(dates[-1]["at"]) <= rule.window_end,
        "TOP500 目标榜已滚动或发布时刻不符",
    )
    response, totals, ranks = _rank_rows(feeds, dates)
    _require(
        rule.window_end <= min(response.server_at, response.fetched_at)
        and timedelta() <= response.fetched_at - index.fetched_at <= timedelta(minutes=20)
        and sha(dumps(ranks[:-1]).encode()) == spec["rank_archive_sha256"],
        "TOP500 同一历史榜期的名次、总和或发布日期已改变",
    )
    compute._check_rule(rule, totals[:-1])
    chart = _save_ranks(feeds, response, ranks)
    cal = feeds.facts(
        index,
        title="TOP500 · 名次核验榜期目录",
        payload=dates,
        summary=f"榜单目录已公布第 {len(dates)} 期，目标榜 {rule.period[:7]}。",
    )
    _, archived = _document(
        db, cal["id"], driver_contracts.RANK_INDEX, index.fetched_at, checked=index.fetched_at
    )
    _require(archived == dates)
    previous, current = [
        dict(
            at=p["at"],
            period=p["period"],
            published=p["published"],
            edition=p["edition"],
            value=p[row["driver"]],
        )
        for p in ranks[-2:]
    ]
    met, reason, facts, ids = _comparison(
        spec["metric"], spec["unit"], previous, current, "gt", [chart["id"], cal["id"]]
    )
    facts["rank"] = spec["rank"]
    return met, reason.replace(spec["metric"], f"TOP500 第 {spec['rank']} 名 HPL Rmax"), facts, ids


def _fdic_unrevised(*records):
    _require(
        all(
            item.get(k) in (None, False, "false", "")
            for item in records
            for k in ("revised", "revision_flag", "correction", "REVISED", "REVISION_FLAG")
        ),
        "FDIC 交易或目录含修订标记",
    )


def _fdic_deals(data, spec, updated):
    seen = set()
    deals = []
    for wrapper in data["data"]:
        item = wrapper["data"]
        _fdic_unrevised(wrapper, item)
        ref, out, acquirer, survivor, branches = (
            expansion._positive_id(item[k])
            for k in ("TRANSNUM", "OUT_CERT", "ACQ_CERT", "SUR_CERT", "ACQ_BRANCHES")
        )
        _require(
            item["CHANGECODE"] == item["REPORT_TYPE"] == 223
            and item["CHANGECODE_DESC"] == "Merger -Without Assistance"
            and acquirer == survivor
            and out != acquirer
            and ref not in seen,
            "FDIC 交易编号重复、机构或合并类别不符",
        )
        effective = expansion._date(item["EFFDATE"].removesuffix("T00:00:00"))
        processed = expansion._date(item["PROCDATE"].removesuffix("T00:00:00"))
        at = iso(_day(effective.isoformat()))
        _require(
            spec["window_start"] <= at < spec["window_end"] and effective <= processed <= updated,
            "FDIC 生效日、处理日或收录进度不符",
        )
        seen.add(ref)
        deals.append(
            dict(
                id=ref,
                at=at,
                processed=processed.isoformat(),
                out=out,
                acquirer=acquirer,
                branches=branches,
                change_code=223,
            )
        )
    return sorted(deals, key=lambda d: (d["at"], d["id"]))


def _small_merger(db, feeds, row):
    spec = row.get("spec")
    _require(
        spec and row["created_at"] < spec["window_start"],
        "必须在 FDIC 生效窗口开始前冻结明确的交易口径",
    )
    query = spec["query"]
    response = feeds.request(expansion._FDIC_URL, query)
    expansion._fresh(response)
    data = response.json()
    meta = data["meta"]
    params, index = meta["parameters"], meta["index"]
    _fdic_unrevised(data, meta, index)
    _require(
        response.url == spec["source"]
        and re.fullmatch(r"history_[0-9]+", index["name"])
        and params["filters"] == query["filters"]
        and params["fields"] == query["fields"]
        and str(params["limit"]) == str(query["limit"])
        and str(params.get("offset", 0)) == "0"
        and type(meta["total"]) is int
        and isinstance(data["data"], list)
        and meta["total"] == len(data["data"]) < query["limit"],
        "FDIC 查询条件、字段或目录覆盖不完整",
    )
    published = instant(index["createTimestamp"])
    updated = published.astimezone(NY).date()
    _require(
        published <= min(response.fetched_at, response.server_at)
        and 0 <= (response.fetched_at.astimezone(NY).date() - updated).days <= 21,
        "FDIC 索引过期或尚不可得",
    )
    if iso(published) < spec["window_end"]:
        raise _Uncertain("等待覆盖窗口末端的 FDIC 官方索引", db.clock() + timedelta(days=1))
    deals = _fdic_deals(data, spec, updated)
    current = {d["id"]: d for d in deals}
    (original,) = _bound_ids(spec)
    _, prior_deals = _document(
        db, original, Rule.model_validate_json(row["rule_json"]).source, instant(spec["cutoff"])
    )
    _require(
        all(
            batch["at"] < spec["window_start"]
            and all(d["branches"] >= 10 and d["id"] not in current for d in batch["deals"])
            for batch in prior_deals
        ),
        "FDIC 冻结前已有交易编号或原始生效窗口发生冲突",
    )
    # A later complete snapshot may add newly indexed transactions but must
    # never make a previously seen transaction disappear or change categories.
    with db.tx() as t:
        prior = t.all(
            """SELECT id FROM evidence WHERE url=? AND trust='official'
                       AND isolation='structured' AND retention='facts' AND fetched_at<=?
                       ORDER BY version""",
            [spec["source"], iso(response.fetched_at)],
        )
    for previous in prior:
        _, old = _document(db, previous["id"], spec["source"], response.fetched_at)
        _require(
            old["published_at"] <= iso(published)
            and all(current.get(d["id"]) == d for d in old["deals"])
            and (old["published_at"] != iso(published) or old["deals"] == deals),
            "FDIC 历次索引中的交易消失或发生修订",
        )
    payload = dict(
        index=index["name"],
        published_at=iso(published),
        deals=deals,
        window_start=spec["window_start"],
        window_end=spec["window_end"],
        total=len(deals),
    )
    eid = _retain(
        db,
        feeds,
        response,
        spec["source"],
        "FDIC · 同窗 223 类合并及 ACQ_BRANCHES",
        published,
        payload,
    )
    hit = next(
        (d for d in deals if spec["branch_min"] <= d["branches"] <= spec["branch_max"]), None
    )
    if not hit and updated.isoformat() < spec["negative_index_date"]:
        raise _Uncertain(
            "未见命中，等待 FDIC 索引覆盖窗口结束后 60 个美东自然日", db.clock() + timedelta(days=1)
        )
    facts = dict(
        metric=spec["metric"],
        unit=spec["unit"],
        operator="exists",
        window_start=spec["window_start"],
        window_end=spec["window_end"],
        index_date=updated.isoformat(),
        published_at=iso(published),
        total=len(deals),
        event=hit,
    )
    reason = (
        f"FDIC 交易 {hit['id']} 的 ACQ_BRANCHES 为 {hit['branches']}，生效日 {hit['at'][:10]}"
        if hit
        else f"FDIC 索引日 {updated}，同窗 {len(deals)} 笔 223 类交易均未命中 1 至 9 的条件"
    )
    return hit is not None, reason, facts, [eid]


def _condition(row, spec=None):
    # Pin the actual registered wording. A future prompt edit cannot reinterpret old rows.
    driver = row["driver"]
    adapter = row["adapter"]
    if financial_drivers.supports(adapter, driver):
        title = financial_drivers.TITLES[driver]
    elif rail_condition.supports(adapter, driver):
        title = rail_condition.TITLE
    elif energy_conditions.supports(adapter, driver):
        title = energy_conditions.TITLES[driver]
    elif driver == peer_release.DRIVER:
        _require(spec and spec.get("entity_id"), "同类项目须在预测时明确登记")
        title = peer_release.title(spec["entity_id"])
    elif adapter == expansion.FDIC and driver == "small":
        title = driver_contracts.FDIC_SMALL_TITLE
    elif adapter == compute.TOP500 and driver in driver_contracts.RANKS:
        title = (
            "下一期 TOP500 单台第一名 HPL 实测性能高于本期"
            if driver == "leader"
            else "下一期 TOP500 第 500 名系统 HPL 性能高于本期"
        )
    elif driver in _MACRO and adapter.startswith("macro:"):
        title = _MACRO[driver][1]
    elif driver in _PRICE and adapter.startswith("price:"):
        title = _PRICE[driver]
    elif driver == "inventory" and adapter in _INVENTORY:
        title = _INVENTORY[adapter]
    elif driver == "preview" and adapter.startswith("tech:"):
        title = (
            "观察窗口前半段该仓库在 GitHub Releases 发布预览版本"
            if adapter.startswith(expansion.GITHUB)
            else "观察期前半段该项目在 PyPI 出现新的预发布制品"
        )
    elif driver == "filing" and re.fullmatch(r"corporate:[0-9]{10}:[^:]+", adapter):
        title = "同一公司在窗口前半段新增其他类别的 EDGAR 公开申报"
    else:
        raise _Uncertain("缺少能唯一确定指标与窗口的冻结口径")
    negation = f"未满足条件「{title}」"
    pair = row["title"], row["falsifier"]
    _require(
        pair in ((title, negation), (negation, title)) and row["alternative"] == row["falsifier"],
        "条件与登记的反证模板不一致",
    )
    return row["title"] == negation


def _measure(db, feeds, row):
    _require(sha(row["rule_json"].encode()) == row["rule_hash"], "冻结规则校验失败")
    rule = Rule.model_validate_json(row["rule_json"])
    if row["driver"] == peer_release.DRIVER:
        _require(row.get("spec"), "缺少冻结的同类项目协议")
        return peer_release.verify(db, feeds, row, rule)
    if financial_drivers.supports(row["adapter"], row["driver"]):
        _require(row.get("spec"), "财务条件缺少已核验的冻结协议")
        return financial_drivers.verify(db, feeds, row, rule)
    if rail_condition.supports(row["adapter"], row["driver"]):
        _require(row.get("spec"), "铁路条件缺少已核验的冻结协议")
        return rail_condition.verify(db, feeds, row, rule)
    if energy_conditions.supports(row["adapter"], row["driver"]):
        _require(row.get("spec"), "区域库存条件缺少已核验的冻结协议")
        return energy_conditions.verify(db, feeds, row, rule)
    if row["adapter"] == compute.TOP500:
        _require(row.get("spec"), "旧登记没有冻结的名次快照")
        return _ranking(db, feeds, row, rule)
    if row["adapter"] == expansion.FDIC and row["driver"] == "small":
        return _small_merger(db, feeds, row)
    if row["driver"] in _PRICE:
        return _price(db, feeds, row, rule)
    if row["driver"] == "inventory":
        return (_gas if row["adapter"] == "supply:bis" else _crude)(db, feeds, row, rule)
    if row["driver"] in ("preview", "filing"):
        return _event(db, feeds, row, rule)
    return _macro(db, feeds, row, rule)


def _json(t, field):
    if t.pg:
        return f"CAST({field} AS jsonb)"
    return f"(CASE WHEN json_valid({field}) THEN {field} ELSE '{{}}' END)"


def _elements(t, field):
    return f"jsonb_array_elements({field})" if t.pg else f"json_each({field})"


def _hash_sql(t, field):
    # Hash opaque bytes inside the query. Never return the other arms, model
    # exchanges, analyst commentary or probabilities to the verifier.
    if t.pg:
        return f"encode(sha256(convert_to({field},'UTF8')),'hex')"
    if not getattr(t, "_driver_sha", False):
        t.connection.create_function("driver_sha256", 1, sha, deterministic=True)
        t._driver_sha = True
    return f"driver_sha256(CAST({field} AS BLOB))"


def _has_contract(t, scenario):
    # Both copies must lack a protocol for the legacy path. Removing the field
    # from one copy, or replacing it with JSON null, must not downgrade the rule.
    entries = _elements(t, f"({_json(t, 'record')} -> 'hypotheses')")
    return f"""(({scenario} -> 'driver_spec') IS NOT NULL OR EXISTS (
              SELECT 1 FROM {entries} rec
              WHERE ((rec.value -> 'scenario') -> 'driver_spec') IS NOT NULL))"""


def _seal(t, hid):
    """Check the issuer's exact canonical bytes and the matching scenario in Study.record."""
    manifest = _json(t, "b.manifest")
    scenario = _json(t, "h.scenario")
    entries = _elements(t, f"({_json(t, 's.record')} -> 'hypotheses')")
    quote = "to_json" if t.pg else "json_quote"
    aggregate = "string_agg" if t.pg else "group_concat"
    # Each payload was already serialized by common.dumps. Preserve that
    # representation (including decimal spellings) in the sorted input hash.
    packed = f"""(SELECT '[' || COALESCE({aggregate}(piece,','),'') || ']' FROM (
           SELECT '[' || CAST({quote}(evidence_id) AS TEXT) || ',' ||
                  CAST({quote}(consumer) AS TEXT) || ',' || payload || ']' AS piece
           FROM readings WHERE research_id=s.id ORDER BY evidence_id,consumer) parts)"""
    seal = t.one(
        f"""
        SELECT h.id,h.research_id,h.question_id,h.created_at,h.title,h.falsifier,s.cutoff,
               q.adapter,q.rule_json,q.rule_hash,b.id AS freeze_id,
               ({scenario} ->> 'driver') AS driver, ({scenario} ->> 'alternative') AS alternative,
               CAST(({scenario} -> 'driver_spec') AS TEXT) AS spec_json,
               ({manifest} ->> 'record_sha256') AS record_sha256,
               CAST(({manifest} -> 'evidence_ids') AS TEXT) AS evidence_json,
               ({_hash_sql(t, "b.manifest")}=b.digest
                AND {_hash_sql(t, "s.record")}=({manifest} ->> 'record_sha256')
                AND {_hash_sql(t, packed)}=({manifest} ->> 'reads_sha256')
                AND ({manifest} ->> 'study')=s.id AND ({manifest} ->> 'cutoff')=s.cutoff
                AND ({manifest} ->> 'rule_hash')=q.rule_hash AND ({manifest} ->> 'question')=q.id
                AND ({manifest} ->> 'frozen_at')=b.frozen_at
                AND 1=(SELECT COUNT(*) FROM {entries} item
                       WHERE (item.value ->> 'title')=h.title
                       AND (item.value ->> 'falsifier')=h.falsifier
                       AND (item.value -> 'scenario')={scenario})) AS matches
        FROM hypotheses h JOIN questions q ON q.id=h.question_id
        JOIN research s ON s.id=h.research_id AND s.question_id=q.id
        JOIN freezes b ON b.research_id=s.id AND b.question_id=q.id
        WHERE h.id=? AND s.strict_blind=1 AND s.decision='forecast'
        AND h.created_at=s.finished_at AND h.created_at=b.frozen_at""",
        [hid],
    )
    _require(
        seal and seal["matches"] and sha(seal["rule_json"].encode()) == seal["rule_hash"],
        "冻结清单、研究记录、读取摘要或登记条件不一致",
    )
    return seal


def _contract(t, hid):
    """Rebuild from a narrow projection of immutable inputs, never from later observations."""
    seal = _seal(t, hid)
    spec = json.loads(seal["spec_json"] or "null")
    _require(
        isinstance(spec, dict)
        and spec.get("spec_version")
        in (driver_contracts.SPEC_VERSION, driver_contracts.RANK_MERGER_VERSION),
        "缺少协议或协议版本未知",
    )
    _require(
        spec.get("spec_sha256")
        == sha(dumps({k: v for k, v in spec.items() if k != "spec_sha256"}).encode()),
        "条件协议摘要不符",
    )
    payload = _json(t, "rr.payload")
    count = f"CAST(({payload} -> 'n') AS TEXT)" if seal["driver"] == peer_release.DRIVER else "NULL"
    inputs = t.all(
        f"""
        SELECT rr.evidence_id,rr.consumer, e.url,e.digest,
            CASE WHEN rr.consumer='agent' THEN {count} END AS reading_count,
            CASE WHEN rr.consumer IN ('agent','driver') THEN ({payload} ->> 'name') END AS name,
            CASE WHEN rr.consumer IN ('agent','driver') THEN CAST(({payload} -> 'rows') AS TEXT) END AS facts,
            CASE WHEN rr.consumer='calendar' THEN CAST(({payload} -> 'entries') AS TEXT) END AS dates,
            CASE WHEN rr.consumer='calendar' THEN ({payload} ->> 'source') END AS calendar_url
        FROM readings rr JOIN evidence e ON rr.evidence_id=e.id
        WHERE rr.research_id=? AND e.trust='official' AND e.isolation='structured'
        AND e.retention='facts' AND e.fetched_at<=? AND e.available_at<=?""",
        [seal["research_id"], seal["cutoff"], seal["cutoff"]],
    )
    _require(
        sorted({x["evidence_id"] for x in inputs}) == sorted(json.loads(seal["evidence_json"])),
        "冻结时读取的官方证据目录不完整",
    )
    readings = {}
    for item in inputs:
        role = item["consumer"]
        fields = {}
        if role in ("agent", "driver"):
            fields = dict(name=item["name"], rows=json.loads(item["facts"] or "[]"))
            if item["reading_count"] is not None:
                fields["n"] = json.loads(item["reading_count"])
            if role == "driver":
                fields["digest"] = item["digest"]
        elif role == "calendar":
            entries = json.loads(item["dates"])
            _require(
                item["url"] == item["calendar_url"]
                and sha(dumps(entries).encode()) == item["digest"]
            )
            fields = dict(source=item["url"], entries=entries)
        readings[item["evidence_id"], role] = fields
    plan = t.all(
        f"""SELECT (p.value ->> 'next') AS next,(p.value ->> 'action') AS action,
                         (p.value ->> 'source') AS source
                     FROM research rr CROSS JOIN {_elements(t, _json(t, "rr.plan"))} p
                     WHERE rr.id=?""",
        [seal["research_id"]],
    )
    study = SimpleNamespace(
        question=dict(id=seal["question_id"], adapter=seal["adapter"], rule_hash=seal["rule_hash"]),
        rule=Rule.model_validate_json(seal["rule_json"]),
        readings=readings,
        plan=plan,
        cutoff=instant(seal["cutoff"]),
    )
    expected = driver_contracts.build_spec(study, seal["driver"], inverse=_condition(seal, spec))
    _require(dumps(spec) == dumps(expected), "协议与冻结口径、原始基准或方向不一致")
    audit = {
        k: spec[k] for k in ("spec_version", "spec_sha256", "earliest_verification_at", "missing")
    }
    audit["record_sha256"] = seal["record_sha256"]
    return spec, audit


def _bound_ids(spec):
    ids = [
        *spec["primary_evidence_ids"],
        *spec.get("baseline", {}).get("evidence_ids", []),
        *spec.get("preview_evidence_ids", []),
    ]
    if spec.get("calendar_evidence_id"):
        ids.append(spec["calendar_evidence_id"])
    return list(dict.fromkeys(ids))


def _anchors(db, row, spec):
    """Compare retained objects with the frozen projection before making a new request."""
    if row["driver"] == peer_release.DRIVER:
        # The peer verifier also needs the full frozen directory to rule out reuploads.
        return _bound_ids(spec)
    if financial_drivers.supports(row["adapter"], row["driver"]):
        return financial_drivers.anchors(db, row, spec)
    if energy_conditions.supports(row["adapter"], row["driver"]):
        return energy_conditions.anchors(db, row, spec)
    rule = Rule.model_validate_json(row["rule_json"])
    primary = {rule.source}
    if rail_condition.supports(row["adapter"], row["driver"]):
        primary = set(rail.fact_urls())
    if row["adapter"].startswith("price:"):
        primary = {rule.source + "?granularity=" + str(spec["granularity"])}
    elif row["adapter"] == transport.IMPORTS:
        primary.add(transport.TABLE)
    elif row["adapter"] == compute.TOP500:
        primary.add(compute.LISTS)
    baseline = spec.get("baseline", {})
    sources = {spec["source"]}
    if "granularity" in spec:
        sources = {spec["source"] + "?granularity=" + str(spec["granularity"])}
    if "corroboration" in spec:
        sources.add(spec["corroboration"])
        if spec["adapter"] == "supply:gas":
            sources.add(GAS + "ngshistory.xls")
    ids = _bound_ids(spec)
    with db.tx() as t:
        docs = {eid: readable(t, eid, instant(spec["cutoff"]), strict=True) for eid in ids}
    _require(
        {docs[eid]["url"] for eid in spec["primary_evidence_ids"]} == primary,
        "冻结的主资料来源不匹配",
    )
    if baseline:
        _require(
            {docs[eid]["url"] for eid in baseline["evidence_ids"]} == sources,
            "冻结的基准资料来源不匹配",
        )
    for eid, doc in docs.items():
        _require(doc["trust"] == "official" and doc["retention"] == "facts")
        data = json.loads(EvidenceStore(db).body(doc))
        if eid == spec.get("calendar_evidence_id"):
            if spec.get("calendar_basis") == "reviewed-calendar-2027":
                from . import calendars

                _require(
                    doc["url"] == calendars.OMB_2027
                    and doc["source"] == "BLS / OMB"
                    and json.loads(doc["metadata"])["parser"] == "reviewed-calendar-2027"
                    and iso(data[spec["calendar_source"]][spec["target_period"]])
                    == spec["scheduled_at"],
                    "留存的双源核对表与冻结日历不一致",
                )
                continue
            _require(
                doc["url"] == spec["calendar_source"]
                and doc["source"] == "www.bls.gov"
                and json.loads(doc["metadata"])["parser"] == "calendar-v2"
                and iso(data[spec["target_period"]]) == spec["scheduled_at"],
                "已存日历与冻结的报告时刻不一致",
            )
            continue
        _require(
            json.loads(doc["metadata"])["parser"] == "facts-v1"
            and doc["source"] == urlsplit(doc["url"]).hostname
        )
        if eid not in baseline.get("evidence_ids", []):
            continue
        last = data[-1] if isinstance(data, list) else data
        if rail_condition.supports(row["adapter"], row["driver"]):
            _require(last["amended"] == 0, "铁路基准周已修订")
        if spec.get("rank"):
            _require(
                doc["digest"] == spec["rank_archive_sha256"]
                and last["edition"] == spec["reference_edition"]
            )
            last = {**last, "value": last[spec["driver_id"]]}
        keys = (
            ("period", "value") if isinstance(data, dict) else ("at", "period", "vintage", "value")
        )
        _require(
            all(last.get(k) == baseline[k] for k in keys if k in baseline)
            and last.get("revised", False) is False,
            "冻结的基准与当时留存的官方事实不一致",
        )
        if spec["adapter"] == "supply:gas" and doc["url"] == spec["corroboration"]:
            _require(
                datetime.strptime(last["next_release_date"], "%B %d, %Y").date()
                == instant(spec["scheduled_at"]).astimezone(NY).date(),
                "原天然气周报的下期日历不符",
            )
    return ids


def _observed(spec, facts, met, refs, stamp):
    """The same frozen bounds gate both publication and historical reads."""
    due = spec["earliest_verification_at"]
    _require(spec["complete"] and due <= stamp and stamp < spec.get("expires_at", "9999"))
    _require(
        set(_bound_ids(spec)) <= {r["id"] for r in refs}
        and all(r["fetched_at"] <= r["checked_at"] <= stamp for r in refs)
        and any(r["checked_at"] >= due for r in refs)
    )
    if spec["driver_id"] == peer_release.DRIVER:
        peer_release.observed(spec, facts, met, refs, stamp)
        return
    if spec["driver_id"] == rail_condition.DRIVER:
        rail_condition.observed(spec, facts, met, refs, stamp)
        return
    if energy_conditions.supports(spec["target_adapter"], spec["driver_id"]):
        energy_conditions.observed(spec, facts, met, refs, stamp)
        return
    if spec["operator"] == "exists":
        event = facts["event"]
        if spec["driver_id"] == "small":
            _require(
                facts["metric"] == spec["metric"]
                and facts["window_start"] == spec["window_start"]
                and facts["window_end"] == spec["window_end"]
                and iso(instant(facts["published_at"])) <= stamp
                and facts["published_at"] >= spec["window_end"]
                and instant(facts["published_at"]).astimezone(NY).date().isoformat()
                == facts["index_date"]
                and any(
                    r["url"] == spec["source"] and r["published_at"] == facts["published_at"]
                    for r in refs
                )
            )
            if event is None:
                _require(met is False and facts["index_date"] >= spec["negative_index_date"])
                return
            _require(
                event["change_code"] == 223
                and spec["branch_min"] <= event["branches"] <= spec["branch_max"]
            )
        _require(
            met is True
            and facts["window_start"] == spec["window_start"]
            and facts["window_end"] == spec["window_end"]
            and spec["window_start"] <= event["at"] < spec["window_end"]
        )
        return
    _require(
        (facts["metric"], facts["unit"], facts["operator"])
        == (spec["metric"], spec["unit"], spec["operator"])
    )
    previous, current = facts["previous"], facts["current"]
    if spec.get("rank"):
        _require(
            facts["rank"] == spec["rank"]
            and (previous["edition"], current["edition"])
            == (spec["reference_edition"], spec["target_edition"])
            and spec["window_start"] <= current["at"] <= spec["window_end"]
            and {spec["source"], spec["calendar_source"]} <= {r["url"] for r in refs}
        )
    if "target_period" in spec:
        _require(
            previous["period"] == spec["reference_period"]
            and current["period"] == spec["target_period"],
            "实际观测期与冻结的比较期不一致",
        )
        if spec["frequency"] == "monthly":
            _require(
                iso(_day(current["vintage"], 8, 30)) == spec["scheduled_at"],
                "实际初值日与冻结的发布日期不一致",
            )
    elif "granularity" in spec:
        _require(current["at"] == spec["window_end"])
        if spec["driver_id"] == "volatility":
            _require(len(facts["ranges"]) == spec["lookback"])
        else:
            _require(previous["at"] == spec["baseline"]["at"])
    if "baseline" in spec and spec["driver_id"] != "volatility":
        _require(
            _number(previous["value"]) == _number(spec["baseline"]["value"]),
            "实际前期值与冻结基准冲突",
        )
    a, b = _number(previous["value"]), _number(current["value"])
    _require(met is (b > a if spec["operator"] == "gt" else b < a))


def _work(t, stamp, limit):
    # Project only the driver and its polarity. In particular, neither the arm
    # probabilities, the model's prior_check nor its reading payload enter this query.
    detail = "CAST(detail AS jsonb)" if t.pg else "detail"
    scenario = _json(t, "h.scenario")
    return t.all(
        f"""WITH reviewed AS (
           SELECT ({detail} ->> 'hypothesis_id') AS hid, MAX(created_at) AS last_at,
               MAX(COALESCE(({detail} ->> 'retry_at'),'9999')) AS due
           FROM artifacts WHERE kind=? AND created_at<=? GROUP BY 1
        )
        SELECT h.id,h.title,h.falsifier,h.created_at,h.question_id,h.research_id,
               ({scenario}) ->> 'driver' AS driver, ({scenario}) ->> 'alternative' AS alternative,
               q.adapter,q.rule_json,q.rule_hash,s.started_at,s.cutoff,b.id AS freeze_id,
               {_has_contract(t, scenario)} AS contracted,
               other.id AS sibling
        FROM hypotheses h JOIN questions q ON h.question_id=q.id
        JOIN research s ON s.id=h.research_id AND s.question_id=q.id
        JOIN freezes b ON b.research_id=s.id AND b.question_id=q.id
        LEFT JOIN hypotheses other ON other.research_id=h.research_id AND other.id<>h.id
            AND other.title=h.falsifier AND other.falsifier=h.title AND other.question_id=h.question_id
        LEFT JOIN reviewed a ON a.hid=h.id
        WHERE s.strict_blind=1 AND s.decision='forecast' AND q.cohort<>'replay'
          AND h.created_at=b.frozen_at AND h.created_at=s.finished_at AND h.created_at<=?
          AND h.created_at<q.deadline AND COALESCE(a.due,'')<=? AND {t.eligible("b.id", strict=True)}
        ORDER BY COALESCE(a.last_at,''), h.created_at,h.research_id,h.id LIMIT ?""",
        [KIND, stamp, stamp, stamp, limit],
    )


def verified_status(t: Tx, hid: str, as_of: datetime | str) -> dict | None:
    """Latest independent assessment as actually recorded by as_of, or None."""
    stamp = iso(as_of)
    prefix = key("hv", hid)
    found = t.one(
        """SELECT id,detail,created_at FROM artifacts
           WHERE kind=? AND id BETWEEN ? AND ? AND created_at<=?
           ORDER BY created_at DESC,id LIMIT 1""",
        [KIND, prefix, prefix + ".z", stamp],
    )
    if not found:
        return None
    data = json.loads(found["detail"])
    if data["hypothesis_id"] != hid or data["version"] != VERSION:
        return None
    detail = "CAST(detail AS jsonb)" if t.pg else "detail"
    if data["freeze_id"] in t.dependent_freezes(stamp) or t.one(
        f"""SELECT id FROM artifacts WHERE kind IN ('blind_exclusion','forecast_exclusion')
            AND created_at<=? AND ({detail} ->> 'freeze_id')=? LIMIT 1""",
        [stamp, data["freeze_id"]],
    ):
        return None
    if data["status"] != "uncertain":
        contracted = t.scalar(
            f"""SELECT {_has_contract(t, _json(t, "h.scenario"))} FROM hypotheses h
                JOIN research s ON s.id=h.research_id WHERE h.id=?""",
            [hid],
        )
        if bool(contracted) != (data.get("contract") is not None) or (
            data.get("driver") == peer_release.DRIVER and not contracted
        ):
            return None
    if data.get("contract") is not None and data["status"] != "uncertain":
        try:
            spec, audit = _contract(t, hid)
            if (
                not spec["complete"]
                or audit != data["contract"]
                or spec["earliest_verification_at"] > found["created_at"]
                or spec["inverse"] != data["inverse"]
            ):
                return None
            met = data["attribution"]["condition_met"]
            if data["status"] != ("supported" if met != spec["inverse"] else "refuted") or data[
                "evidence_ids"
            ] != [r["id"] for r in data["evidence"]]:
                return None
            _observed(spec, data["observations"], met, data["evidence"], found["created_at"])
            if spec["driver_id"] == peer_release.DRIVER:
                peer_release.audit(t, hid, data, found["created_at"])
            elif spec["driver_id"] == rail_condition.DRIVER:
                rail_condition.audit(t, data)
            elif energy_conditions.supports(spec["target_adapter"], spec["driver_id"]):
                energy_conditions.audit(t, hid, data, found["created_at"])
        except (ValueError, KeyError, TypeError, InvalidLedger, InvalidOperation):
            return None
    return {**data, "created_at": found["created_at"], "artifact_id": found["id"]}


def _references(db, row, ids):
    refs = []
    with db.tx() as t:
        now = db.clock()
        for eid in ids:
            doc = readable(t, eid, now, strict=True)
            _require(doc["trust"] == "official" and doc["retention"] == "facts")
            bound = row["cutoff"] if doc["fetched_at"] <= row["cutoff"] else iso(now)
            check = t.one(
                """SELECT checked_at,source_date FROM checks WHERE evidence_id=? AND snapshot=?
                   AND checked_at<=? ORDER BY checked_at DESC LIMIT 1""",
                [eid, json.loads(doc["metadata"])["signature"], bound],
            )
            _require(check)
            ref = {
                k: doc[k] for k in ("id", "url", "digest", "published_at", "version", "fetched_at")
            }
            refs.append({**ref, **check})
    for ref in refs:
        if ref["source_date"]:
            _source_clock(db, instant(ref["source_date"]))
    return refs


def _assessment(db, feeds, row):
    try:
        spec = row.get("spec")
        anchors = _anchors(db, row, spec) if spec else []
        met, reason, facts, ids = _measure(db, feeds, row)
        refs = _references(db, row, list(dict.fromkeys([*ids, *anchors])))
        if spec:
            _observed(spec, facts, met, refs, db.now())
        retry = None
    except _Uncertain as exc:
        met, reason, facts, refs, retry = None, str(exc), {}, [], exc.retry_at
    except (
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        OverflowError,
        InvalidOperation,
        InvalidLedger,
        OSError,
        csv.Error,
    ):
        # Do not publish upstream response text, credentials or local paths.
        met, reason, facts, refs = None, "官方数据不可用或未通过证据校验", {}, []
        retry = db.clock() + timedelta(hours=6)
    return dict(
        reason=reason,
        observations=facts,
        evidence=refs,
        evidence_ids=[x["id"] for x in refs],
        attribution=dict(scope="driver_only", condition_met=met),
        retry_at=iso(retry) if retry else None,
    )


def _paired(t, row, stamp):
    if not row["sibling"]:
        return None
    prior = verified_status(t, row["sibling"], stamp)
    if not prior:
        return None
    # A terminal PyPI conflict must also bind the opposite arm when reviewed in a later batch.
    if prior["status"] == "uncertain" and not (
        row["driver"] == peer_release.DRIVER
        and prior["retry_at"] is None
        and prior["inverse"] is not None
        and prior.get("contract")
    ):
        return None
    if not all(
        prior[k] == row[k]
        for k in ("driver", "research_id", "freeze_id", "question_id", "rule_hash")
    ):
        return None
    return {
        k: prior[k]
        for k in (
            "reason",
            "observations",
            "evidence",
            "evidence_ids",
            "attribution",
            "retry_at",
        )
    }


def review(db: Ledger, *, feeds: Feeds | None = None, limit=40, lease=None) -> dict:
    """Bound work by hypothesis count. Network calls never hold a ledger transaction."""
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a non-negative integer")
    with db.tx() as t:
        if lease:
            lease(t)
        rows = _work(t, db.now(), limit)
    if feeds is None:
        feeds = Feeds(db, settings=SimpleNamespace(fred_api_key=os.getenv("FRED_API_KEY", "")))
    totals = dict(checked=0, supported=0, refuted=0, uncertain=0, written=0)
    measurements = {}
    for row in rows:
        identity = row["research_id"], row["driver"]
        audit = None
        try:
            if row["driver"] != peer_release.DRIVER or not row["contracted"]:
                inverse = _condition(row)
            if row["contracted"]:
                with db.tx() as t:
                    spec, audit = _contract(t, row["id"])
                _require(spec["complete"], "冻结协议缺少必需字段 " + "、".join(spec["missing"]))
                row["spec"] = spec
                inverse = spec["inverse"]  # _contract validated the sealed title and polarity.
                _wait_until(
                    db, instant(spec["earliest_verification_at"]), "尚未达到冻结的最早核验时刻"
                )
                if spec.get("expires_at"):
                    _require(db.now() < spec["expires_at"], "冻结的当期周报已滚动")
        except _Uncertain as exc:
            inverse = None
            assessment = dict(
                reason=str(exc),
                observations={},
                evidence=[],
                evidence_ids=[],
                retry_at=iso(exc.retry_at) if exc.retry_at else None,
                attribution=dict(scope="driver_only", condition_met=None),
            )
        except (ValueError, KeyError, TypeError, InvalidLedger):
            inverse = None
            assessment = dict(
                reason="冻结协议或原始资料不完整",
                observations={},
                evidence=[],
                evidence_ids=[],
                retry_at=None,
                attribution=dict(scope="driver_only", condition_met=None),
            )
        else:
            if identity not in measurements:
                with db.tx() as t:
                    if lease:
                        lease(t)
                    prior = _paired(t, row, db.now())
                measurements[identity] = prior or _assessment(db, feeds, row)
            assessment = measurements[identity]
        with db.tx(write=True) as t:
            if lease:
                lease(t)
            stamp = db.now()
            if not t.one(
                f"SELECT id FROM freezes b WHERE id=? AND {t.eligible('b.id', strict=True)}",
                [row["freeze_id"]],
            ):
                continue
            old = verified_status(t, row["id"], stamp)
            if old and (not old["retry_at"] or old["retry_at"] > stamp):
                continue
            if inverse is not None:
                # Recheck under the writer lock in case the other polarity just committed.
                assessment = _paired(t, row, stamp) or assessment
            met = assessment["attribution"]["condition_met"]
            status = "uncertain" if met is None else "supported" if met != inverse else "refuted"
            detail = dict(
                version=VERSION,
                hypothesis_id=row["id"],
                question_id=row["question_id"],
                research_id=row["research_id"],
                freeze_id=row["freeze_id"],
                rule_hash=row["rule_hash"],
                driver=row["driver"],
                inverse=inverse,
                contract=audit,
                status=status,
                **assessment,
            )
            aid = key("hv", row["id"])
            if status == "uncertain":
                aid += "." + stamp
            totals["written"] += t.insert(
                "artifacts", id=aid, kind=KIND, detail=dumps(detail), created_at=stamp, ignore=True
            )
            totals["checked"] += 1
            totals[status] += 1
    return totals
