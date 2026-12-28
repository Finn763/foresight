"""Additional primary documents and discovery context. No arbitrary model-supplied URLs."""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal

from .common import instant, iso
from .db import InvalidLedger
from .evidence import market_text
from .news import CHANNELS, search
from .sources import NY, DataError, Feed, Feeds


def options(feed: Feed, *, strict: bool, search_enabled: bool) -> list[str]:
    items = []
    if feed.entity.namespace == "pypi":
        items.append("document:previews")
    elif feed.entity.namespace == "sec-cik":
        items.extend(["document:revenue", "document:cash"])
    if not strict and search_enabled:
        items.extend(["news:recent", "news:risks"])
    return items


def _previews(feeds: Feeds, feed: Feed):
    """Only project identifiers, versions and release clocks from the public index."""
    pkg = feed.entity.external_id
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", pkg):
        raise DataError("包名不明确")
    r = feeds.request(f"https://pypi.org/pypi/{pkg}/json")
    data = r.json()
    if re.sub("[-_.]+", "-", data["info"]["name"].lower()) != re.sub("[-_.]+", "-", pkg):
        raise DataError("预发布项目身份不符")
    rows = []
    for version, files in data["releases"].items():
        if not re.fullmatch(r"\d+\.\d+\.\d+(?:a|b|rc|\.dev)\d+", version):
            continue
        times = [
            instant(f["upload_time_iso_8601"])
            for f in files
            if f.get("yanked") is False
            and str(f.get("url", "")).startswith("https://files.pythonhosted.org/")
            and f.get("packagetype") in ("sdist", "bdist_wheel")
            and f.get("size", 0) > 0
        ]
        if times:
            if max(times) > r.fetched_at:
                raise DataError("含未来预发布")
            rows.append(dict(version=version, at=iso(min(times))))
    if not rows:
        raise DataError("没有可核查的预发布记录，不能据此断言没有交付计划")
    rows.sort(key=lambda x: x["at"])
    # Differentiate this projection from the stable index at the same endpoint.
    return feeds.facts(
        r,
        title="PyPI · " + pkg + " 预发行",
        payload=rows[-12:],
        summary=f"在 {len(rows)} 个可见预发行版本中，最近为 {rows[-1]['version']}，最早上传于 {rows[-1]['at']}。",
        published_at=instant(rows[-1]["at"]),
    )


def _financial(feeds: Feeds, feed: Feed, concept: str):
    cik = feed.entity.external_id
    if not re.fullmatch("[0-9]{10}", cik):
        raise DataError("需要明确的 SEC 披露主体")
    dimensions = {
        "revenue": (
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "客户合同收入（扣除代收税）",
        ),
        "cash": ("CashAndCashEquivalentsAtCarryingValue", "现金及现金等价物账面值"),
    }
    tag, title = dimensions[concept]
    url = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/{tag}.json"
    try:
        r = feeds.request(url)
    except DataError as exc:
        if concept != "revenue" or str(exc) != "data.sec.gov HTTP 404":
            raise
        # Some issuers only report total revenues. Do not splice unlike XBRL tags.
        tag, title = "Revenues", "总收入（Revenues）"
        url = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik}/us-gaap/{tag}.json"
        r = feeds.request(url)
    data = r.json()
    if str(data["cik"]).zfill(10) != cik or data["tag"] != tag or data["taxonomy"] != "us-gaap":
        raise DataError("申报主体或财报标签不符")
    rows = []
    today = r.fetched_at.astimezone(NY).date()
    for fact in data["units"]["USD"]:
        if fact["form"] not in ("10-K", "10-Q"):
            continue
        end = date.fromisoformat(fact["end"])
        filed = date.fromisoformat(fact["filed"])
        if filed < end or filed > today:
            raise DataError("申报日期异常")
        value = Decimal(str(fact["val"]))
        if not value.is_finite() or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", fact["accn"]):
            raise DataError("财报数据或申报编号无效")
        start = None
        if concept == "revenue":
            start = date.fromisoformat(fact["start"])
            if not 70 <= (end - start).days <= 110:
                continue
        rows.append(
            dict(
                end=str(end),
                start=start.isoformat() if start else None,
                filed=str(filed),
                form=fact["form"],
                accession=fact["accn"],
                value=str(value),
                unit="USD",
            )
        )
    if not rows:
        raise DataError("缺少同口径会计期")
    seen = {}
    for row in rows:
        slot = (row["accession"], row["start"], row["end"])
        pair = (row["filed"], row["form"], Decimal(row["value"]))
        if seen.setdefault(slot, pair) != pair:
            raise DataError("同一期同一份 SEC 披露的数值、表单或披露日期冲突")
    # A later filing supersedes only the same duration (or the same cash instant).
    rows.sort(key=lambda x: (x["end"], x["start"], x["filed"], x["accession"], x["value"]))
    periods = {}
    for row in rows:
        periods.setdefault(row["end"], {})[row["start"]] = row
    visible = []
    for end_date, starts in list(periods.items())[-8:]:
        candidates = list(starts.values())
        # Never let downstream readers compare overlapping intervals as successive quarters.
        if len(candidates) > 1:
            visible.append(dict(end=end_date, period_conflict=candidates))
        else:
            visible.append(candidates[0])
    last = visible[-1]
    if "period_conflict" in last:
        summary = f"CIK {cik} 截至 {last['end']} 的{title}有多个起始日，无法确定唯一季度收入。"
    else:
        period = f"{last['start']} 至 {last['end']}" if last["start"] else f"截至 {last['end']}"
        summary = (
            f"CIK {cik} {period} 的{title}为 {last['value']} 美元，"
            f"申报日 {last['filed']}。按本次可见的最新申报，可能含重述。"
        )
    return feeds.facts(r, title="SEC XBRL · " + title, summary=summary, payload=visible)


def document(feeds: Feeds, feed: Feed, action: str) -> tuple[str, dict]:
    if action not in options(feed, strict=True, search_enabled=False):
        raise DataError("未批准的原始资料")
    try:
        doc = (
            _previews(feeds, feed)
            if action == "document:previews"
            else _financial(feeds, feed, action.split(":")[1])
        )
    except (KeyError, IndexError, TypeError, ArithmeticError):
        raise DataError("原始资料字段缺失或口径改变") from None
    record = feeds.store.read(doc["id"], as_of=feeds.db.clock(), strict=True)
    if record["digest"] != doc["digest"] or record["trust"] != "official":
        raise InvalidLedger("补充证据校验失败")
    return doc["id"], dict(
        name=doc["title"], summary=doc["summary"], rows=json.loads(record["content"])
    )


def leads(feeds: Feeds, feed: Feed, action: str) -> list[dict]:
    """Headlines inform the next step only. Never use them as facts or in a matched trial."""
    if action not in ("news:recent", "news:risks") or not feeds.db.config.search_enabled:
        raise DataError("新闻检索未启用")
    topic = CHANNELS[feed.domain]
    if feed.entity.namespace == "sec-cik" and re.fullmatch(
        r"[A-Za-z0-9 &.,'-]{2,68}", feed.entity.name
    ):
        topic = feed.entity.name + " earnings"
    if feed.entity.namespace == "pypi" and re.fullmatch(
        "[a-z0-9_.-]{2,64}", feed.entity.external_id
    ):
        topic = feed.entity.external_id + " package"
    query = topic + (" delay disruption shortage" if action == "news:risks" else " announcement")
    found = search(feeds.db, query, limit=4, transport=feeds.transport)
    return [
        dict(id=r["id"], published=r["published_at"], title=r["title"])
        for r in found
        if r["isolation"] == "screened" and not market_text(r["title"])
    ]
