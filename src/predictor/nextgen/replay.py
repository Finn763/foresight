"""五领域只读历史回放。归档获取时间与逻辑预测时间永远分开。"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import fmean
from types import ModuleType
from urllib.parse import parse_qs, urlsplit

from . import contracts, db, engines, metrics, rules, series, sources
from .common import Config, atomic, dumps, instant, iso, key, sha, write_json
from .db import Ledger
from .events import Identity
from .evidence import clean_url, object_path
from .rules import Observation, Rule
from .sources import GAS, NY, DataError, Feed, Feeds

ROOT = Path("data/nextgen/replay")
START = datetime(2017, 1, 1, tzinfo=UTC)
HOLDOUT = datetime(2024, 1, 1, tzinfo=UTC)
END = datetime(2026, 12, 27, tzinfo=UTC)
DAY = timedelta(days=1)
PRICE = "price:BTC-USD:86400"
PRICE_HISTORY = 349
EVENTS = {
    "tech:transformers": 14,
    "tech:vllm": 14,
    "corporate:0000051143:2.02": 35,
    "supply:bis": 10,
}
MACRO = ("macro:UNRATE", "macro:CPIAUCSL", "macro:PAYEMS")
ADAPTERS = (*EVENTS, *MACRO, "supply:gas", PRICE)
ARMS = ("baseline", "specialist")
VERSION = "rolling-v1"
LIMIT = {
    "tech": "当前未撤回文件的首次上传，未保留当时完整 PyPI 快照，有存活偏差。",
    "corporate": "仅当前 SEC recent 可查的业绩披露，接收时刻不等于公众首次知情时刻。",
    "macro": "ALFRED 初版只有 vintage 日期，无当时抓取日志和完整历史发布日历。",
    "supply:bis": "公报刊登日可早于或晚于社会知情时间，非生效或实际影响。",
    "supply:gas": "EIA 原始公布档案，按常规周历近似时点，未重建当时逐周历史修订。",
    "price": "抓取日可查的完整日线，无当时快照，收盘与触及为同一行情的不同目标。",
}


def _ny(d: date, hour: int = 0, minute: int = 0) -> datetime:
    return datetime.combine(d, time(hour, minute), NY).astimezone(UTC)


def _month(d: date) -> date:
    return (d.replace(day=28) + 4 * DAY).replace(day=1)


def _digest(data: object) -> str:
    return sha(dumps(data).encode())


def _code_sha256(*extra: str) -> dict[str, str]:
    """Fingerprint the replay path and the production dispatch it is compared with."""
    root = Path(__file__).parent
    # A specialist can change routing by claiming a previously generic adapter.
    # Include every supports() implementation, even for partial or empty archives.
    files = (
        "__init__.py",
        "common.py",
        "package_identity.py",
        "event_identity.py",
        "db.py",
        "events.py",
        "evidence.py",
        "sources.py",
        "contracts.py",
        "engines.py",
        "metrics.py",
        "rules.py",
        "calendars.py",
        "series.py",
        # Compare live estimator selection and adjudication without importing the agent.
        "research.py",
        "settlement.py",
        "retained_truth.py",
        "observed_events.py",
        "peer_release.py",
        "intraday.py",
    )
    paths = [
        Path(__file__),
        *(Path(path) for path in extra),
        root.parent / "config.py",
        *(root / name for name in files),
        *(root / f"{name}.sql" for name in db.MIGRATIONS),
    ]
    paths.extend(
        Path(module.__file__)
        for module in vars(series).values()
        if isinstance(module, ModuleType) and module.__package__ == series.__package__
    )
    return {path.name: sha(path.read_bytes()) for path in paths}


class _CodeChanged(ValueError):
    """Safe CLI diagnostic. Only local source names may appear in the message."""


def _check_code(previous: dict, current: dict, *, during_run: bool = False) -> None:
    if previous == current:
        return
    if not isinstance(previous, dict):
        raise _CodeChanged("无法复算，原摘要缺少源码指纹")
    changed = sorted(name for name in current if current[name] != previous.get(name))
    detail = "、".join(changed) or "依赖清单"
    reason = "复算期间源码发生变化" if during_run else "复算源码与原摘要不一致"
    raise _CodeChanged(f"{reason}（{detail}），未写入样本或摘要")


def _local(path: Path) -> Path:
    if path.resolve() != path.absolute() or (path.is_file() and path.stat().st_nlink != 1):
        raise ValueError("回放路径不得重定向或共享文件")
    return path


class _SQLite(Config):
    def dsn(self) -> None:
        # Never probe the user's fallback configuration, even during collection.
        return None


class _Capture(Feeds):
    """只持久化白名单解析器输出的结构化事实。另记原响应指纹，不记录请求头或鉴权参数。"""

    def __init__(self, db: Ledger, *, transport=None, settings=None):
        super().__init__(db, transport=transport, settings=settings)
        self.receipts = []

    def request(self, url, params=None):
        response = super().request(url, params)
        self.receipts.append(
            dict(
                url=clean_url(response.url),
                sha256=sha(response.data),
                bytes=len(response.data),
                fetched_at=iso(response.fetched_at),
                server_at=iso(response.server_at) if response.server_at else None,
            )
        )
        return response

    def facts(self, response, *, payload, **kwargs):
        _local(object_path(self.db.home, _digest(payload)))
        return super().facts(response, payload=payload, **kwargs)


def _scratch_ledger(root: Path) -> Ledger:
    home = _local(root / "scratch")
    if home.is_dir() and any(child.name.casefold() == "private" for child in home.iterdir()):
        raise ValueError("回放只允许使用独立的本地 SQLite 账本")
    for suffix in ("", "-wal", "-shm", "-journal"):
        _local(home / ("ledger.sqlite3" + suffix))
    _local(home / "objects")
    config = _SQLite.model_construct(
        home=home,
        database_url=None,
        model_enabled=False,
        provider="none",
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    db = Ledger(config)
    if db.pg or db.home != home.absolute():
        raise ValueError("回放禁止访问外部数据库")
    db.init()
    return db


def _ledger() -> Ledger:
    return _scratch_ledger(ROOT)


def _original_gas(feeds: Feeds, current: Feed) -> Feed:
    """当前表只用于核对。用 EIA 自行发布的 original_data 还原历史首版及其覆盖边界。"""
    import xlrd

    url = GAS + "revisions.xls"
    response = feeds.request(url)
    book = xlrd.open_workbook(file_contents=response.data)
    sheet = book.sheet_by_name("original_data")
    if sheet.cell_value(1, 0) != "Week ending" or sheet.cell_value(1, 9) != "Total Lower 48":
        raise DataError("EIA 首版档案列名或地区不符")
    revised = {row["period"]: row["value"] for row in current.rows}
    originals = []
    for i in range(2, sheet.nrows):
        if sheet.cell_value(i, 1) != "EIA-912":
            continue
        d = xlrd.xldate_as_datetime(sheet.cell_value(i, 0), book.datemode).date()
        if d < date(2015, 11, 1):
            continue
        v = sheet.cell_value(i, 9)
        if d.weekday() != 4 or d.isoformat() not in revised or not v > 0 or v != int(v):
            raise DataError("EIA 首版日期、调查范围或数量不符")
        originals.append(dict(at=iso(_ny(d)), period=d.isoformat(), value=int(v)))
    if not originals:
        raise DataError("EIA 首版档案为空")
    doc = feeds.facts(
        response,
        title="EIA · Lower 48 原始库存",
        summary=f"{len(originals)} 个原始调查周",
        payload=originals,
    )
    return replace(
        current,
        source=url,
        rows=originals,
        evidence=[doc, *current.evidence],
        fetched_at=response.fetched_at,
        revised=False,
        next_release=None,
    )


def _candles(feeds: Feeds) -> Feed:
    """按接口上限向前分页。仅接受完整相邻的日线，不能借拼页掩盖停牌或漏根。"""
    end = END
    start = START - (PRICE_HISTORY - 1) * DAY
    pages = []
    while end >= start:
        page = feeds.fetch(PRICE, end=end)
        if instant(page.last["at"]) != end or page.granularity != 86400:
            raise DataError("行情分页未覆盖所需终点")
        pages.append(page)
        end = instant(page.rows[0]["at"]) - DAY
    rows = [x for page in reversed(pages) for x in page.rows if instant(x["at"]) >= start]
    if len(rows) != (END - start).days + 1:
        raise DataError("行情分页存在缺口")
    return replace(
        pages[0],
        rows=rows,
        evidence=[p.evidence[0] for p in reversed(pages)],
        coverage_start=start - DAY,
        fetched_at=max(p.fetched_at for p in pages),
    )


def _collect() -> dict:
    feeds = _Capture(_ledger())
    datasets, errors = {}, {}
    for name in ADAPTERS:
        feeds.receipts.clear()
        try:
            feed = (
                _candles(feeds)
                if name == PRICE
                else feeds.bis(inspections=True)
                if name == "supply:bis"
                else feeds.fetch(name)
            )
            if name == "supply:gas":
                feed = _original_gas(feeds, feed)
            if name in EVENTS:
                server = feeds.receipts[-1]["server_at"]
                if not server or instant(server) < feed.fetched_at - DAY:
                    raise DataError("过期目录不能证明事件未发生")
            _validate(feed)
            if feed.adapter != name or any(d["isolation"] != "structured" for d in feed.evidence):
                raise DataError("归档来源或证据隔离不合格")
            datasets[name] = {"feed": asdict(feed), "receipts": list(feeds.receipts)}
        except Exception as exc:
            # 外部错误可能含密钥、原始响应或 URL。故障只影响本数据源。
            errors[name] = f"官方数据获取或校验失败（{type(exc).__name__}）"
    return dict(version=VERSION, datasets=datasets, errors=errors)


def _restore_feed(dataset: dict) -> Feed:
    raw = dataset["feed"].copy()
    identity = raw["entity"]
    raw["entity"] = Identity(**{**identity, "aliases": tuple(identity["aliases"])})
    for field in ("fetched_at", "coverage_start", "next_release"):
        if raw[field] is not None:
            raw[field] = instant(raw[field])
    feed = Feed(**raw)
    if (
        not feed.rows
        or not feed.evidence
        or not all(feed.ids)
        or len(set(feed.ids)) != len(feed.evidence)
    ):
        raise DataError("归档历史为空或证据编号无效")
    return feed


def _check_requests(
    feed: Feed,
    receipts: list[dict],
    *,
    max_age: timedelta | None,
    finalized_after_requests: bool = False,
    skew: timedelta = timedelta(minutes=3),
    published: datetime | None = None,
) -> None:
    """Check raw HTTP receipts in request order, before matching retained projections."""
    prior = None
    for receipt in receipts:
        url = receipt["url"]
        fetched = instant(receipt["fetched_at"])
        server = instant(receipt["server_at"]) if receipt["server_at"] is not None else None
        if (
            clean_url(url) != url
            or urlsplit(url).hostname not in sources.HOSTS
            or not url.startswith("https://")
            or not re.fullmatch("[0-9a-f]{64}", receipt["sha256"])
            or type(receipt["bytes"]) is not int
            or not 0 < receipt["bytes"] <= 12 * 1024**2
            or (server and server > fetched + skew)
            or (max_age and (not server or fetched - server > max_age))
            or (published and (not server or min(fetched, server) < published))
            or fetched > feed.fetched_at
            or (prior is not None and fetched < prior)
        ):
            raise DataError("官方请求回执不完整或时钟异常")
        prior = fetched
    if not prior or (not finalized_after_requests and prior != feed.fetched_at):
        raise DataError("归档时间与最后一次请求不一致")


def _read_fact(root: Path, doc: dict, url: str, checked: datetime) -> bytes:
    # Reused evidence keeps its first acquisition time, which can precede the current check.
    fetched = instant(doc["fetched_at"])
    available = instant(doc["available_at"])
    metadata = json.loads(doc["metadata"])
    if (
        doc["url"] != url
        or doc["source"] != urlsplit(url).hostname
        or metadata["parser"] != "facts-v1"
        or not re.fullmatch("[0-9a-f]{64}", metadata["signature"])
        or type(doc["version"]) is not int
        or doc["version"] <= 0
        or doc["id"] != key("src", url, doc["version"], metadata["signature"])
        or not re.fullmatch("[0-9a-f]{64}", doc["digest"])
        or doc["isolation"] != "structured"
        or doc["trust"] != "official"
        or doc["retention"] != "facts"
        or not available <= fetched <= checked
        or (doc.get("published_at") and instant(doc["published_at"]) > available)
    ):
        raise DataError("留存事实、来源或证据时钟与回执不符")
    data = _local(object_path(root / "scratch", doc["digest"])).read_bytes()
    if sha(data) != doc["digest"]:
        raise DataError("留存事实被改动")
    return data


def _check_source(feed: Feed) -> None:
    """A feed's own source string cannot certify the identity of its adapter."""
    name = feed.adapter
    if name.startswith("tech:"):
        pkg = name.split(":")[1]
        expected = (
            "pypi",
            pkg,
            pkg,
            "stable_release",
            "次",
            f"https://pypi.org/pypi/{pkg}/json",
            0,
        )
    elif name.startswith("corporate:"):
        _, cik, item = name.split(":")
        title = feed.evidence[0]["title"]
        if title != f"SEC EDGAR · {feed.entity.name} · 8-K Item {item}":
            raise DataError("SEC 申报主体与留存证据不符")
        expected = (
            "sec-cik",
            cik,
            feed.entity.name,
            f"SEC 8-K Item {item}",
            "次",
            f"https://data.sec.gov/submissions/CIK{cik}.json",
            0,
        )
    elif name in MACRO:
        metric = name.split(":")[1]
        subject, unit, _, precision = sources.SERIES[metric]
        expected = (
            "fred",
            metric,
            subject,
            metric,
            unit,
            f"{sources.FRED}?series_id={metric}&output_type=4",
            precision,
        )
    elif name == "supply:gas":
        expected = (
            "eia",
            "png.nw2_epg0_swo_r48_bcf.w",
            "美国本土 48 州天然气库存",
            "working_gas_lower48",
            "Bcf",
            GAS + "revisions.xls",
            0,
        )
    elif name == "supply:bis":
        query = parse_qs(urlsplit(feed.source).query)
        if feed.source.partition("?")[0] != sources.FR or query != {
            "conditions[agencies][]": ["industry-and-security-bureau"],
            "conditions[type][]": ["RULE"],
            "per_page": ["100"],
            "order": ["newest"],
        }:
            raise DataError("BIS 官方目录查询不符")
        expected = (
            "agency",
            "BIS",
            "美国工业与安全局",
            "Federal Register BIS Rule",
            "次",
            feed.source,
            0,
        )
    elif name == PRICE:
        expected = (
            "coinbase",
            "BTC-USD",
            "BTC-USD",
            "BTC-USD 86400s",
            "USD",
            "https://api.exchange.coinbase.com/products/BTC-USD/candles",
            2,
        )
    else:
        raise DataError("未知回放系列")
    if (
        feed.entity.namespace,
        feed.entity.external_id,
        feed.entity.name,
        feed.metric,
        feed.unit,
        feed.source,
        feed.precision,
    ) != expected:
        raise DataError("归档主体、指标、单位、来源或精度与生产适配器不符")


def _inspect_bis(rows: list[dict], batches: list[list[dict]], receipts: list[dict]) -> None:
    numbers = sorted(n for row in rows for n in row["numbers"])
    if len(numbers) != len(set(numbers)) or len(batches) != (len(numbers) + 9) // 10:
        raise DataError("公报文号重复或预公开批次不完整")
    inspected = {}
    for i, (facts, receipt) in enumerate(zip(batches, receipts, strict=True)):
        part = numbers[10 * i : 10 * (i + 1)]
        url = sources.FR.removesuffix("documents.json") + "public-inspection-documents/"
        if (
            receipt["url"] != url + ",".join(part) + ".json"
            or sorted(x["document_number"] for x in facts) != part
        ):
            raise DataError("公报预公开批次与文号不匹配")
        for item in facts:
            filed = instant(item["filed_at"])
            day = date.fromisoformat(item["publication_date"])
            if filed > instant(receipt["fetched_at"]) or filed.astimezone(NY).date() > day:
                raise DataError("公报预公开时间异常")
            inspected[item["document_number"]] = (_ny(day), filed)
    for row in rows:
        times = [inspected[n] for n in row["numbers"]]
        if (
            not times
            or any(d != instant(row["at"]) for d, _ in times)
            or iso(min(t for _, t in times)) != row.get("first_public")
        ):
            raise DataError("公报刊登日或最早预公开时刻无法由逐件事实复现")


def _projections(feed: Feed, receipts: list[dict]) -> tuple[list[dict], dict]:
    """Bind retained facts to the original request order, including multi-request feeds."""
    urls = [r["url"] for r in receipts]
    docs = feed.evidence
    if feed.adapter == PRICE:
        # Pages were requested backwards and retained in chronological order.
        start = START - (PRICE_HISTORY - 1) * DAY
        end = END
        pages = []
        for doc, receipt in zip(reversed(docs), receipts, strict=True):
            url = receipt["url"]
            page = json.loads(_read_fact(ROOT, doc, url, instant(receipt["fetched_at"])))
            if (
                url.partition("?")[0] != feed.source
                or parse_qs(urlsplit(url).query)
                != {"granularity": ["86400"], "start": [iso(end - 295 * DAY)], "end": [iso(end)]}
                or end < start
                or not page
                or instant(page[-1]["at"]) != end
                or (receipt["server_at"] and instant(receipt["server_at"]) < end)
            ):
                raise DataError("行情分页端点或回执不符")
            pages.append(page)
            end = instant(page[0]["at"]) - DAY
        if end >= start or feed.coverage_start != start - DAY:
            raise DataError("行情分页未覆盖完整建模区间")
        return [x for page in reversed(pages) for x in page if instant(x["at"]) >= start], {}
    if feed.adapter == "supply:gas":
        expected = [GAS + p for p in ("wngsr.json", "wngsr.csv", "ngshistory.xls", "revisions.xls")]
        if urls != expected:
            raise DataError("天然气首版或修订对照回执不完整")
        current, csv, revised, originals = [
            json.loads(_read_fact(ROOT, doc, r["url"], instant(r["fetched_at"])))
            for doc, r in zip([*docs[1:], docs[0]], receipts, strict=True)
        ]
        latest = {x["period"]: x["value"] for x in revised}
        if (
            not revised
            or len(latest) != len(revised)
            or any(x["period"] not in latest for x in originals)
            or any(x[k] != revised[-1][k] for x in (current, csv) for k in ("period", "value"))
        ):
            raise DataError("天然气周报和修订对照表不一致")
        return originals, latest
    if feed.adapter == "supply:bis":
        if urls[0] != feed.source:
            raise DataError("公报目录回执不匹配")
        # The catalogue projection is created after checking all inspection batches.
        rows = json.loads(_read_fact(ROOT, docs[0], feed.source, feed.fetched_at))
        batches = [
            json.loads(_read_fact(ROOT, doc, r["url"], instant(r["fetched_at"])))
            for doc, r in zip(docs[1:], receipts[1:], strict=True)
        ]
        _inspect_bis(rows, batches, receipts[1:])
        return rows, {}
    if feed.adapter in MACRO:
        query = parse_qs(urlsplit(urls[0]).query)
        if (
            len(urls) != 1
            or urls[0].partition("?")[0] != sources.FRED
            or query.get("series_id") != [feed.metric]
            or query.get("output_type") != ["4"]
        ):
            raise DataError("ALFRED 初版回执不匹配")
    elif urls != [feed.source]:
        raise DataError("目录回执缺失或来源不符")
    return json.loads(_read_fact(ROOT, docs[0], feed.source, feed.fetched_at)), {}


def _load_feed(dataset: dict) -> tuple[Feed, dict]:
    try:
        feed = _restore_feed(dataset)
        _check_source(feed)
        receipts = dataset["receipts"]
        _check_requests(
            feed,
            receipts,
            max_age=DAY if feed.adapter in EVENTS else None,
            finalized_after_requests=feed.adapter == "supply:bis",
        )
        if len(receipts) != len(feed.evidence):
            raise DataError("归档请求与证据数量不一致")
        facts, latest = _projections(feed, receipts)
        if not facts or _digest(facts) != _digest(feed.rows):
            raise DataError("归档历史与留存的结构化事实不一致")
        return feed, latest
    except DataError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        raise DataError("归档事实或请求回执格式无效") from None


def _validate(feed: Feed) -> list[datetime]:
    metrics.check_utc(feed.fetched_at)
    if feed.adapter not in ADAPTERS or feed.domain != feed.adapter.split(":")[0] or not feed.ids:
        raise DataError("回放数据源不符或缺少证据")
    if series.specialist(feed.adapter) is not None:
        raise DataError("主回放与生产序列分派不一致")
    if feed.domain == "macro":
        query = parse_qs(urlsplit(feed.source).query)
        if (
            query.get("output_type") != ["4"]
            or query.get("series_id") != [feed.metric]
            or feed.adapter != "macro:" + feed.metric
            or feed.revised
        ):
            raise DataError("宏观回放必须指定相同序列的 ALFRED 初版")
    if feed.adapter == "supply:gas" and (feed.source != GAS + "revisions.xls" or feed.revised):
        raise DataError("周度历史表不提供初版证明")
    dates = [instant(x["at"]) for x in feed.rows]
    if not dates or dates != sorted(set(dates)) or dates[-1] > feed.fetched_at:
        raise DataError("历史记录为空、乱序、重复或含未来观测")
    if feed.adapter in EVENTS:
        if feed.coverage_start is None or feed.coverage_start > dates[0]:
            raise DataError("事件快照无覆盖起点")
    if feed.domain == "price":
        if (
            feed.granularity != 86400
            or any(t.time() != time() for t in dates)
            or any(b - a != DAY for a, b in zip(dates, dates[1:]))
        ):
            raise DataError("行情必须是连续的完整 UTC 日线")
    if feed.domain == "macro" or feed.adapter == "supply:gas":
        previous = None
        for row, stamp in zip(feed.rows, dates, strict=True):
            period = date.fromisoformat(row["period"])
            if stamp != _ny(period):
                raise DataError("调查期与日期不一致")
            if feed.domain == "macro":
                vintage = date.fromisoformat(row["vintage"])
                if (
                    period.day != 1
                    or vintage < _month(period)
                    or _ny(vintage) > feed.fetched_at
                    or previous
                    and vintage < previous
                ):
                    raise DataError("首版时间与月份冲突")
                previous = vintage
            else:
                if period.weekday() != 4 or (previous and period - previous != 7 * DAY):
                    raise DataError("周度序列存在缺口")
                previous = period
    return dates


def _origins(feed: Feed, dates: list[datetime]) -> Iterator[tuple[datetime, int, int, str]]:
    """生成逻辑截面与历史的左闭右开行号。不能用下一次事件或下期实际发布时间选择起点。"""
    limit = min(END, feed.fetched_at)
    if feed.adapter in EVENTS:
        span = EVENTS[feed.adapter]
        bis = feed.adapter == "supply:bis"
        d = START.date()
        while d < limit.date():
            start = _ny(d) if bis else datetime.combine(d, time(), UTC)
            cutoff = start - timedelta(minutes=1)
            stop = bisect_right(dates, cutoff)
            if stop and cutoff >= START:
                yield cutoff, 0, stop, "event"
            d += span * DAY
    elif feed.domain == "price":
        for stop in range(PRICE_HISTORY, len(dates) + 1):
            t = dates[stop - 1]
            if t >= START and (t - START).days % 8 == 0:
                for mode in ("close", "touch"):
                    yield t + timedelta(minutes=2), stop - PRICE_HISTORY, stop, mode
    else:
        begin = 0
        for stop, row in enumerate(feed.rows, 1):
            period = date.fromisoformat(row["period"])
            if feed.domain == "macro":
                if stop > 1 and _month(date.fromisoformat(feed.rows[stop - 2]["period"])) != period:
                    begin = stop - 1
                # Vintage 为日粒度。留到次日 UTC 正午，覆盖美东和中部两个时区。
                cutoff = datetime.combine(date.fromisoformat(row["vintage"]) + DAY, time(12), UTC)
            else:
                if stop < 261:  # 生产阈值使用之前五个 52 周同期增量。
                    continue
                cutoff = max(
                    _ny(period + 8 * DAY), sources.gas_release(period) + timedelta(minutes=5)
                )
            if START <= cutoff < limit:
                yield cutoff, begin, stop, "first_release"


def _macro_rule(prefix: Feed) -> Rule:
    # 不把事后得知的发布日期倒填到题面。历史统计月的结束界限与正式日历不同。
    target = _month(date.fromisoformat(prefix.last["period"]))
    return Rule(
        subject=prefix.entity.name,
        metric=prefix.metric,
        unit=prefix.unit,
        source=prefix.source,
        region="US",
        period=target.isoformat(),
        event_id=key("period", prefix.metric, target.isoformat()),
        claim=f"{target:%Y-%m} {prefix.title}首次公布值会高于上期初值 {prefix.last['value']} {prefix.unit} 吗？",
        window_start=_ny(target),
        window_end=_ny(_month(target)),
        timezone="America/New_York",
        measurement="first_release",
        revision_policy="first_release",
        operator="gt",
        threshold=prefix.last["value"],
        precision=prefix.precision,
        cancel_policy="review",
        exceptions=("仅按 ALFRED 初次收录版本，观察月结束后等待公布",),
    )


def _rule(prefix: Feed, cutoff: datetime, mode: str) -> Rule:
    if prefix.domain == "macro":
        return _macro_rule(prefix)
    rule = contracts.propose(
        prefix,
        now=cutoff,
        measurement=mode,
        days=EVENTS.get(prefix.adapter),
        steps=8 if prefix.domain == "price" else None,
    ).rule
    if prefix.adapter == "supply:gas":
        return Rule.model_validate(
            {
                **rule.model_dump(),
                "exceptions": ("仅接受 EIA original_data 对应调查周原始值，常规周历为近似",),
            }
        )
    # 当年的首次到期快照不可补造。固定判定范围为本次归档，不能满足实盘版本策略。
    return Rule.model_validate(
        {
            **rule.model_dump(),
            "version": "retrieved_snapshot",
            "revision_policy": "exact",
            "exceptions": ("按本次归档的结构化记录判定，不声称已经取得当时的快照",),
        }
    )


def _forecast(prefix: Feed, cutoff: datetime, rule: Rule) -> dict:
    x = contracts.features(rule, prefix, cutoff=cutoff)
    # 真实证据在事后取得，不向生产模型伪称有逐行首次可得证明。
    try:
        arms = engines.predict(**x, cutoff_at=cutoff)
        return {"features_sha256": _digest(x), "arms": arms, "refusal": None}
    except engines.Abstain as e:
        return {"features_sha256": _digest(x), "arms": {}, "refusal": str(e)}


def _assess(feed: Feed, dates: list[datetime], stop: int, cutoff: datetime, rule: Rule) -> dict:
    """独立重建归档事实。只接收冻结规则和源记录，不读模型判断。"""
    end = rule.window_end
    observed = None
    stat = None
    known_day = None
    at = feed.fetched_at
    if rule.measurement == "event":
        if not feed.coverage_start <= rule.window_start or end > at - 2 * DAY:
            return {"status": "pending", "reason": "缺少覆盖整个窗口的归档"}
        first = bisect_left(dates, rule.window_start)
        last = bisect_left(dates, end)
        value = first < last
        observed = dates[first] if value else end
        if feed.adapter == "supply:bis" and not all(row.get("first_public") for row in feed.rows):
            return {"status": "pending", "reason": "公报归档缺少完整预公开时钟，整组不计分"}
        if feed.adapter == "supply:bis" and value:
            public = [row.get("first_public") for row in feed.rows[first:last]]
            if not all(public) or min(map(instant, public)) <= cutoff:
                return {"status": "pending", "reason": "缺少可验证的预公开时刻或预测时目标已公开"}
        version = "retrieved_snapshot"
        evidence = feed.ids[0]
    elif feed.domain == "price":
        first, last = bisect_right(dates, rule.window_start), bisect_right(dates, end)
        if (
            last - first != (end - rule.window_start) // DAY
            or not last
            or dates[last - 1] != end
            or at < end + timedelta(minutes=2)
        ):
            return {"status": "pending", "reason": "缺少已完整收盘的目标行情"}
        if rule.measurement == "touch":
            stat = "high" if rule.operator in ("gt", "ge") else "low"
            extreme = max if stat == "high" else min
            value = extreme(Decimal(x[stat]) for x in feed.rows[first:last])
        else:
            value = Decimal(feed.rows[last - 1]["value"])
        observed, version = end, "retrieved_snapshot"
        # 页间相邻，目标多根 K 线可能跨页。区间及全部页指纹由归档索引覆盖。
        evidence = key("pages", feed.ids)
    else:
        if stop >= len(dates) or feed.rows[stop]["period"] != rule.period:
            return {"status": "pending", "reason": "缺少目标期初版，不能用下一期或修订值代替"}
        row = feed.rows[stop]
        first, last = stop, stop + 1
        if feed.domain == "macro":
            known_day = row["vintage"]
            day = _ny(date.fromisoformat(known_day))
            if day <= cutoff:
                return {"status": "excluded", "reason": "目标首版同日或此前已知，无法形成提前预测"}
            if end <= cutoff:
                return {"status": "excluded", "reason": "前一期公布太晚，逻辑窗口已经结束"}
            if day >= END:
                return {"status": "pending", "reason": "目标初版晚于研究终点"}
        value, version, evidence = Decimal(str(row["value"])), "first_release", feed.ids[0]
    if first < stop:
        raise DataError("目标进入预测历史")
    # published_at 是本次归档快照的保守时间上界。真实 vintage 日期另存，不猜测发布时分秒。
    obs = Observation(
        subject=feed.entity.name,
        metric=feed.metric,
        unit=feed.unit,
        region="US" if feed.domain in ("supply", "corporate", "macro") else "global",
        source=feed.source,
        measurement=rule.measurement,
        period=rule.period,
        event_id=rule.event_id,
        window_start=rule.window_start,
        window_end=end,
        evidence_id=evidence,
        version=version,
        value=value,
        observed_at=observed,
        statistic=stat,
        published_at=at,
        available_at=at,
        retrieved_at=at,
        complete=True,
        exceptions_checked=True,
    )
    result = rules.resolve(rule, [obs], now=at)
    return {
        **result.model_dump(mode="json"),
        "target_slice": [first, last],
        "vintage": known_day,
        "observation": obs.model_dump(mode="json"),
    }


def _stage(cutoff: datetime, ready: datetime) -> str:
    """A pre-split origin belongs to early only if its label also matured before the split."""
    if cutoff >= HOLDOUT:
        return "holdout"
    return "boundary" if ready >= HOLDOUT else "early"


def replay(feed: Feed) -> Iterator[dict]:
    """按单个已校验的 Feed 逐个生成描述性样本，无网络、无写入。"""
    dates = _validate(feed)
    for cutoff, begin, stop, mode in _origins(feed, dates):
        if cutoff >= min(END, feed.fetched_at):
            continue
        history = feed.rows[begin:stop]
        if dates[stop - 1] > cutoff:
            raise DataError("历史越过逻辑截止")
        next_release = None
        if feed.adapter == "supply:gas":
            next_release = sources.gas_release(date.fromisoformat(history[-1]["period"]) + 7 * DAY)
        # 临时视图仅用于生产函数的逻辑时钟。绝不传递含最新值的摘要、修订标记或未来日历。
        prefix = replace(
            feed,
            rows=history,
            evidence=[],
            fetched_at=cutoff,
            revised=False,
            coverage_start=dates[begin] - (DAY if feed.domain == "price" else timedelta()),
            next_release=next_release,
        )
        rule = _rule(prefix, cutoff, mode)
        if rule.window_end > min(END, feed.fetched_at):
            continue
        if rule.measurement == "event" and rule.window_end > feed.fetched_at - 2 * DAY:
            continue
        joint = feed.adapter == "supply:gas" and rule.period == "2023-11-10"
        if joint or rule.window_end <= cutoff:
            forecast = {"arms": {}, "refusal": None, "features_sha256": None}
        else:
            model_feed = (
                replace(prefix, rows=feed.rows[:stop])
                if feed.domain == "macro" and begin
                else prefix
            )
            forecast = _forecast(model_feed, cutoff, rule)
        frozen = rule.model_dump(mode="json")
        if joint:
            outcome = dict(
                status="excluded",
                reason="2023-11-16 同时公布两周天然气库存，禁止使用同批数据提前预测",
                source="https://www.eia.gov/pressroom/releases/press545.php",
            )
        else:
            outcome = _assess(feed, dates, stop, cutoff, Rule.model_validate(frozen))
        ready = rule.window_end
        if rule.measurement == "event":
            ready += 2 * DAY
        elif feed.domain == "price":
            ready += timedelta(minutes=2)
        elif outcome.get("vintage"):
            ready = max(ready, _ny(date.fromisoformat(outcome["vintage"]) + DAY))
        if ready > END and outcome["status"] == "verified":
            outcome = dict(status="pending", reason="研究终点尚未覆盖完整判定等待期")
        series = feed.adapter if feed.domain != "price" else f"{feed.adapter}:{mode}"
        yield dict(
            sample_id=key("sample", series, iso(cutoff), rule.period),
            adapter=feed.adapter,
            series=series,
            domain=feed.domain,
            event_id=key("cluster", feed.adapter, rule.event_id),
            cohort="replay",
            stage=_stage(cutoff, ready),
            production_eligible=False,
            cutoff_at=iso(cutoff),
            archive_fetched_at=iso(feed.fetched_at),
            history_slice=[begin, stop],
            model_history_slice=[0 if feed.domain == "macro" else begin, stop],
            model_history_sha256=_digest(feed.rows[:stop] if feed.domain == "macro" else history),
            last_input_at=iso(dates[stop - 1]),
            history_sha256=_digest(history),
            rule=frozen,
            rule_sha256=_digest(frozen),
            **forecast,
            resolution=outcome,
        )


def _uncertainty(pairs: list[dict]) -> dict:
    """同一等待周期保留在首个计分季度。整体抽取时间块，增益仍按配对题数加权。"""
    blocks = defaultdict(list)
    clusters = {}
    years = defaultdict(list)
    gains = []
    for row in pairs:
        when = instant(row["cutoff_at"])
        quarter = f"{when.year}Q{(when.month - 1) // 3 + 1}"
        event = row["event_id"]
        obs = row["resolution"]["outcome"]
        baseline, specialist = [row["arms"][k]["probability"] for k in ARMS]
        delta = (baseline - obs) ** 2 - (specialist - obs) ** 2
        gains.append((event, delta))
        years[when.year].append((baseline, specialist, obs, delta))
        blocks[clusters.setdefault(event, quarter)].append(delta)
    event_test = metrics.clustered_test(gains, min_gain=0)
    grouped = [(sum(g), len(g)) for g in blocks.values()]
    n = len(grouped)
    interval = None
    if n >= 8:
        rng = random.Random(0)
        draws = []
        for _ in range(5000):
            picked = rng.choices(grouped, k=n)
            draws.append(sum(g[0] for g in picked) / sum(g[1] for g in picked))
        draws.sort()
        interval = [draws[124], draws[4874]]
    return dict(
        events=event_test["events"],
        event_gain=event_test["gain"],
        event_bound95=event_test["ci"],
        quarters=n,
        quarter_bootstrap95=interval,
        by_quarter={k: {"n": len(v), "gain": fmean(v)} for k, v in blocks.items()},
        by_year={
            str(year): dict(
                n=len(group),
                baseline_mean=fmean(p for p, _, _, _ in group),
                specialist_mean=fmean(p for _, p, _, _ in group),
                positive_rate=fmean(y for _, _, y, _ in group),
                gain=fmean(g for _, _, _, g in group),
            )
            for year, group in years.items()
        },
    )


def summarize(rows: list[dict]) -> dict:
    """只在已判定样本上配对。拒答计入服务覆盖率和服务分数，不能变成实际作答。"""
    if len({r["sample_id"] for r in rows}) != len(rows):
        raise ValueError("同一回放目标重复入样")
    if len({r.get("series") for r in rows}) > 1:
        raise ValueError("不同回放系列不能合并计分")
    if any(r["arms"] and (set(r["arms"]) != set(ARMS) or r["refusal"]) for r in rows):
        raise ValueError("比较必须是同题两臂")
    rows = sorted(rows, key=lambda r: r["cutoff_at"])
    labels = [r for r in rows if r["resolution"]["status"] == "verified"]
    if any(not r["arms"] and not r["refusal"] for r in labels):
        raise ValueError("已判定窗口没有预测或明确拒答")
    pairs = [r for r in labels if r["arms"]]
    result = {}
    for arm in ARMS:
        result[arm] = metrics.score(
            (r["arms"][arm]["probability"], r["resolution"]["outcome"]) for r in pairs
        )
        service = metrics.score(
            (r["arms"][arm]["probability"] if r["arms"] else 0.5, r["resolution"]["outcome"])
            for r in labels
        )
        result[arm]["service_brier"] = service["brier"]
        result[arm]["service_log_loss"] = service["log_loss"]
    ref, model = (result[arm]["brier"] for arm in ARMS)
    gain = ref - model if pairs else None
    return dict(
        scheduled=len(rows),
        labels=len(labels),
        paired=len(pairs),
        refused=len(labels) - len(pairs),
        coverage=len(pairs) / len(labels) if labels else None,
        status=dict(Counter(r["resolution"]["status"] for r in rows)),
        refusals=dict(Counter(r["refusal"] for r in labels if r["refusal"])),
        first_cutoff=pairs[0]["cutoff_at"] if pairs else None,
        last_cutoff=pairs[-1]["cutoff_at"] if pairs else None,
        positive_rate=fmean(r["resolution"]["outcome"] for r in pairs) if pairs else None,
        gain=gain,
        brier_skill=(1 - model / ref) if ref else None,
        gain_vs_half=(0.25 - model) if pairs else None,
        **result,
        **_uncertainty(pairs),
    )


def _splits(rows: list[dict]) -> dict:
    earlier = {r["event_id"] for r in rows if r["stage"] != "holdout"}
    holdout = [r for r in rows if r["stage"] == "holdout"]
    return dict(
        full=summarize(rows),
        early=summarize([r for r in rows if r["stage"] == "early"]),
        holdout=summarize(holdout),
        holdout_new_events=summarize([r for r in holdout if r["event_id"] not in earlier]),
        boundary=sum(r["stage"] == "boundary" for r in rows),
    )


def _analysis(rows: list[dict], feed: Feed, latest: dict) -> dict:
    if latest:
        for row in rows:
            verdict = row["resolution"]
            if verdict["status"] != "verified":
                continue
            # 对照修订表只在冻结并判定后做，不重训、不重算阈值、不替换原标签。
            rule = row["rule"]
            final = latest[rule["period"]]
            initial = Decimal(verdict["observation"]["value"])
            row["revision_audit"] = dict(
                latest=final,
                changed=final != initial,
                flips_label=int(final > Decimal(rule["threshold"])) != verdict["outcome"],
            )
    result = dict(
        domain=feed.domain,
        source=feed.source,
        limitation=LIMIT.get(feed.adapter) or LIMIT.get(feed.domain),
        methods={
            arm: sorted({r["arms"][arm]["method"] for r in rows if r["arms"]}) for arm in ARMS
        },
        unscored=dict(
            Counter(
                r["resolution"]["reason"] for r in rows if r["resolution"]["status"] != "verified"
            )
        ),
        **_splits(rows),
    )
    if latest:
        result["revision_audit"] = dict(
            original_weeks=len(feed.rows),
            last_original=feed.last["period"],
            uncovered_tail=sum(period > feed.last["period"] for period in latest),
            differences=sum(x["value"] != latest[x["period"]] for x in feed.rows),
            changed_targets=sum(r.get("revision_audit", {}).get("changed", False) for r in rows),
            flipped_targets=sum(
                r.get("revision_audit", {}).get("flips_label", False) for r in rows
            ),
        )
    return result


def _check_manifest(archive: dict, version: str, adapters: tuple[str, ...]) -> None:
    datasets, errors = archive.get("datasets"), archive.get("errors")
    if (
        archive.get("version") != version
        or not isinstance(datasets, dict)
        or not isinstance(errors, dict)
        or any(not isinstance(reason, str) or not reason.strip() for reason in errors.values())
        or set(datasets) | set(errors) != set(adapters)
        or set(datasets) & set(errors)
    ):
        raise ValueError("回放归档版本或数据源清单不匹配")


def _totals(series: dict) -> dict:
    return {
        split: {
            field: sum(s[split][field] for s in series.values())
            for field in ("scheduled", "labels", "paired", "refused")
        }
        for split in ("full", "early", "holdout", "holdout_new_events")
    }


def _build(archive: dict) -> tuple[dict, bytes]:
    _check_manifest(archive, VERSION, ADAPTERS)
    series, sources_used = {}, {}
    samples = []
    for name in ADAPTERS:
        if name in archive["errors"]:
            continue
        dataset = archive["datasets"][name]
        feed, latest = _load_feed(dataset)
        if feed.adapter != name or feed.domain != name.split(":")[0]:
            raise ValueError("回放数据源错配")
        sources_used[name] = dict(
            rows=len(feed.rows),
            first=feed.rows[0]["at"],
            last=feed.last["at"],
            fetched_at=iso(feed.fetched_at),
            evidence_ids=feed.ids,
            receipts=len(dataset["receipts"]),
            observation_id=key("pages", feed.ids) if feed.domain == "price" else feed.ids[0],
        )
        grouped = defaultdict(list)
        for row in replay(feed):
            grouped[row["series"]].append(row)
            samples.append(row)
        for tag, rows in grouped.items():
            series[tag] = _analysis(rows, feed, latest)
    samples.sort(key=lambda r: (r["cutoff_at"], r["series"]))
    body = b"".join((dumps(row) + "\n").encode() for row in samples)
    totals = _totals(series)
    paired = totals["full"]["paired"]
    domains = {d: [k for k, v in series.items() if v["domain"] == d] for d in metrics.DOMAINS}
    complete = len(series) == len(ADAPTERS) + 1 and all(
        s["full"]["paired"] for s in series.values()
    )
    report = dict(
        status="ok" if complete else "partial" if paired else "no_sample",
        cohort="replay",
        descriptive_only=True,
        can_claim=False,
        production_eligible=False,
        notice="基线 Brier 减专业 Brier，正值为专业较优。历史快照不能证明当时可得，禁止据此晋升。",
        protocol=VERSION,
        engine_version=engines.VERSION,
        event_days=EVENTS,
        price_steps=8,
        python=sys.version.split()[0],
        code_sha256=_code_sha256(),
        start=iso(START),
        holdout_start=iso(HOLDOUT),
        end=iso(END),
        price_history=PRICE_HISTORY,
        bootstrap=dict(
            block="calendar_quarter_by_first_paired_cycle", repetitions=5000, seed=0, min_blocks=8
        ),
        samples=len(samples),
        paired=paired,
        totals=totals,
        boundary=sum(s["boundary"] for s in series.values()),
        resolutions=dict(Counter(r["resolution"]["status"] for r in samples)),
        archive_sha256=_digest(archive),
        samples_sha256=sha(body),
        sources=sources_used,
        errors=archive["errors"],
        domains=domains,
        series=series,
    )
    return report, body


def _path(kind: str, digest: str) -> Path:
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("归档摘要格式无效")
    suffix = {"archive": "json", "samples": "jsonl"}[kind]
    return _local(ROOT / f"{kind}-{digest}.{suffix}")


def _read_archive(path: Path, digest: str) -> dict:
    raw = path.read_bytes()
    archive = json.loads(raw)
    canonical = dumps(archive).encode()
    # Decoding alone silently collapses duplicate keys.
    if sha(canonical) != digest or raw not in (canonical, canonical + b"\n"):
        raise ValueError("归档指纹或规范格式不符，拒绝复算")
    return archive


def read_summary() -> dict:
    """只读已完成发布的摘要，不访问任何业务账本。"""
    return json.loads(_local(ROOT / "summary.json").read_bytes())


def run(*, archive_sha256: str | None = None, verify: bool = False) -> dict:
    """默认联网采集。指定归档时离线重算，verify 只读并严格比对上次报告。"""
    summary = _local(ROOT / "summary.json")
    before = _code_sha256()
    if verify:
        if archive_sha256 is not None:
            raise ValueError("验证与指定归档不能同时使用")
        previous = read_summary()
        archive_sha256 = previous["archive_sha256"]
        if not isinstance(archive_sha256, str):
            raise ValueError("摘要缺少可复算归档")
        _check_code(previous.get("code_sha256"), before)
    if archive_sha256 is None:
        archive = _collect()
        archive_sha256 = _digest(archive)
        path = _path("archive", archive_sha256)
        if not path.exists():
            write_json(path, archive)
    archive = _read_archive(_path("archive", archive_sha256), archive_sha256)
    report, body = _build(archive)
    _check_code(before, report["code_sha256"], during_run=True)
    target = _path("samples", report["samples_sha256"])
    if verify:
        if summary.read_bytes() != (dumps(report) + "\n").encode() or target.read_bytes() != body:
            raise ValueError("离线复算不一致，请检查方法版本、报告和逐样本证据")
    else:
        atomic(target, body)
        if report["status"] != "ok" and summary.is_file() and read_summary().get("status") == "ok":
            return {**report, "previous_preserved": True}
        write_json(summary, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument(
        "--verify", action="store_true", help="不联网、不写入，验证上次完整归档与复算结果"
    )
    options.add_argument(
        "--archive", dest="archive_sha256", help="指定已有归档 SHA-256，离线重算并发布"
    )
    try:
        report = run(**vars(parser.parse_args(argv)))
    except _CodeChanged as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(
            f"回放未完成，请检查本地归档、数据覆盖和代码版本（{type(exc).__name__}）",
            file=sys.stderr,
        )
        return 1
    print(
        dumps(
            dict(
                status=report["status"],
                report=None if report.get("previous_preserved") else str(ROOT / "summary.json"),
                previous_preserved=report.get("previous_preserved", False),
                archive_sha256=report["archive_sha256"],
                paired=report["paired"],
                errors=report["errors"],
                sha256=report["samples_sha256"],
            )
        )
    )
    return {"ok": 0, "partial": 1, "no_sample": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
