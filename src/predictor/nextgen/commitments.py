"""NVIDIA GAAP gross-margin guidance. Public EDGAR facts only, no I/O on import."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .common import dumps, instant, iso, key, sha
from .events import Identity
from .rules import Observation, Rule, resolve
from .sources import NY, Conflict, DataError, Feed, Feeds, Response

if TYPE_CHECKING:
    from .contracts import Proposal


_CIK = "0001045810"
_ENTITY = Identity("sec-cik", _CIK, "NVIDIA CORP", ("NVDA",))
_TITLE = "NVIDIA 季度 GAAP 毛利率指引兑现"
_METRIC = "nvda_gaap_gross_margin_absolute_error"
_UNIT = "基点"
PACIFIC = ZoneInfo("America/Los_Angeles")
MARGIN = f"corporate:{_CIK}:gaap_margin_guidance"
PANEL = {MARGIN: {"operator": "le"}}
SUBMISSIONS = f"https://data.sec.gov/submissions/CIK{_CIK}.json"
_CONCEPT = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{_CIK}/us-gaap/"
PROFIT = _CONCEPT + "GrossProfit.json"
REVENUE = _CONCEPT + "Revenues.json"
_ARCHIVE = "https://www.sec.gov/Archives/edgar/data/1045810/"
_FRESH = timedelta(minutes=20)
_DAY = timedelta(days=1)
_MIN_HISTORY = 4
# The first 15 complete pairs were independently checked against the issuer's
# releases. A cold start may not silently accept a changed XBRL archive.
_REVIEW_SHA = "5b7af151ca77912c48b266ac956ff28855be8717eacbffbf2e377e1f1e775210"
# Other 7.01/8.01 notices checked through the study date. None states a
# replacement quarterly GAAP range. In particular, a charge is not a margin.
_NOTICES = {
    ("0001045810-23-000217", "2023-10-17", "8.01"),
    ("0001045810-23-000221", "2023-10-24", "8.01"),
    ("0001045810-25-000007", "2025-01-17", "8.01"),
    ("0001045810-25-000082", "2025-04-15", "8.01"),
    ("0001193125-26-275783", "2026-06-18", "8.01,9.01"),
    ("0001045810-26-000069", "2026-08-17", "1.01,2.03,7.01"),
    ("0001045810-26-000078", "2026-09-03", "8.01"),
}

# Reviewed Exhibit 99.1 / Outlook, consecutive TARGET quarters from FY24 Q1.
# EDGAR acceptance UTC, accession suffix, GAAP lower and upper bounds in bp.
# No outcomes here. Do not infer a new promise from another 2.02 or a later 10-Q.
_GUIDES = (
    ("2023-02-22T21:52:26Z", "23-000014", 6360, 6460),
    ("2023-05-24T20:22:18Z", "23-000087", 6810, 6910),
    ("2023-08-23T20:21:42Z", "23-000171", 7100, 7200),
    ("2023-11-21T21:22:00Z", "23-000225", 7400, 7500),
    ("2024-02-21T21:22:09Z", "24-000028", 7580, 7680),
    ("2024-05-22T20:21:29Z", "24-000113", 7430, 7530),
    ("2024-08-28T20:21:16Z", "24-000262", 7390, 7490),
    ("2024-11-20T21:21:20Z", "24-000315", 7250, 7350),
    ("2025-02-26T21:21:32Z", "25-000021", 7010, 7110),
    ("2025-05-28T20:21:30Z", "25-000115", 7130, 7230),
    ("2025-08-27T20:22:14Z", "25-000207", 7280, 7380),
    ("2025-11-19T21:20:44Z", "25-000228", 7430, 7530),
    ("2026-02-25T21:31:25Z", "26-000019", 7440, 7540),
    ("2026-05-20T20:21:19Z", "26-000051", 7440, 7540),
    ("2026-08-26T20:21:19Z", "26-000073", 7350, 7450),
    ("2026-11-17T21:20:51Z", "26-000088", 7100, 7200),
)


def supports(name: str) -> bool:
    return name == MARGIN


def _digest(value: object) -> str:
    return sha(dumps(value).encode())


def _year_end(fy: int) -> date:
    last = date(fy, 1, 31)
    return last - (last.weekday() + 1) % 7 * _DAY


def _midnight(day: date, zone=PACIFIC) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC)


def _guide(i: int) -> dict:
    stamp, suffix, low, high = _GUIDES[i]
    fy, q = 2024 + i // 4, i % 4 + 1
    start = _year_end(fy - 1) + (1 + (q - 1) * 91) * _DAY
    end = start + 90 * _DAY if q < 4 else _year_end(fy)
    accession = f"{_CIK}-{suffix}"
    exhibit = f"q{q - 1 or 4}fy{(fy - (q == 1)) % 100}pr.htm"
    return dict(
        period=f"FY{fy}Q{q}",
        start=str(start),
        end=str(end),
        accession=accession,
        exhibit=_ARCHIVE + accession.replace("-", "") + "/" + exhibit,
        accepted_at=iso(stamp),
        at=iso(_midnight(date.fromisoformat(stamp[:10]) + 2 * _DAY, NY)),
        low_bp=low,
        high_bp=high,
    )


def _deadline(guide: dict) -> datetime:
    # Stop four weeks before the last reporting day, even in a 14-week Q4.
    return _midnight(date.fromisoformat(guide["end"]) - 28 * _DAY, UTC)


class _ReleaseText(HTMLParser):
    """Read the issuer's parallel release for a separate audit, never as a replacement."""

    def __init__(self):
        super().__init__()
        self.text = []

    def handle_data(self, data):
        if self.lasttag not in ("script", "style"):
            self.text.extend(data.split())


def issuer_url(i: int) -> str:
    year = _GUIDES[i][0][:4]
    quarter = ("Fourth-Quarter-and", "First-Quarter", "Second-Quarter", "Third-Quarter")[i % 4]
    return (
        f"https://investor.nvidia.com/news/press-release-details/{year}/"
        f"NVIDIA-Announces-Financial-Results-for-{quarter}-Fiscal-{2024 + (i - 1) // 4}/default.aspx"
    )


def audit_release(feed: Feed, i: int, url: str, body: bytes) -> dict:
    """Re-extract one public issuer HTML copy. No fetch, registration, or evidence write."""
    _validate(feed)
    if not 0 <= i < len(feed.rows) or url != issuer_url(i) or len(body) > 1024**2:
        raise Conflict("发行人复核地址或文件大小异常")
    g = feed.rows[i]
    parser = _ReleaseText()
    parser.feed(body.decode("utf-8-sig"))
    parser.close()
    text = " ".join(parser.text)
    day = date.fromisoformat(g["accepted_at"][:10])
    title = url.split("/")[-2].replace("-", " ")
    month = ("February", "May", "August", "November")[i % 4]
    heading = f"{title} {month} {day.day}, {day.year}"
    quarter = ("first", "second", "third", "fourth")[i % 4]
    outlook = f"NVIDIA’s outlook for the {quarter} quarter of fiscal {g['period'][2:6]}"
    if (date.fromisoformat(g["end"]) - date.fromisoformat(g["start"])).days == 97:
        outlook += ", which includes an additional week,"
    outlook += " is as follows:"
    label = "GAAP and non-GAAP gross margins are expected to be "
    if (
        text.count(heading) != 1
        or text.count(outlook) != 1
        or text.count(label) != 1
        or not text.index(heading)
        < text.index(outlook)
        < text.index(label)
        < text.index(outlook) + 500
    ):
        raise Conflict("财报标题、发布日期、目标财季或指引段落不唯一")
    line = text.split(label)[1]
    band = re.match(r"between (\d{2}\.\d)% and (\d{2}\.\d)%\.", line)
    point = re.match(
        r"(\d{2}\.\d)%(?: and \d{2}\.\d%, respectively)?, plus or minus (\d{2}) basis points"
        r"(?:, inclusive of a 0\.1% impact from stock-based compensation expense)?\.",
        line,
    )
    if band:
        low, high = (int(s.replace(".", "")) * 10 for s in band.groups())
    elif point:
        center, width = int(point[1].replace(".", "")) * 10, int(point[2])
        low, high = center - width, center + width
    else:
        raise DataError("无法逐字确认发行人的 GAAP 指引格式")
    if (low, high) != (g["low_bp"], g["high_bp"]):
        raise Conflict("发行人披露与 SEC 原指引不一致")
    q, fy = (i - 1) % 4 + 1, 2024 + (i - 1) // 4
    summary = re.findall(
        rf"Q{q} Fiscal {fy} Summary GAAP \(\$ in (?:m|b)illions, except earnings per share\) "
        rf"Q{q} FY{fy % 100} [^()]+? Revenue [^()]+? Gross margin (\d{{2}}\.\d) ?%",
        text[text.index(heading) : text.index(outlook)],
    )
    if len(summary) != 1:
        raise DataError("缺少本季 GAAP 汇总表的首列毛利率")
    actual = int(summary[0].replace(".", "")) * 10
    if i and actual != feed.rows[i - 1]["actual"]["margin_bp"]:
        raise Conflict("发行人 GAAP 实绩与 XBRL 核算值不符")
    return dict(period=g["period"], low_bp=low, high_bp=high, prior_margin_bp=actual)


def _directory(data: dict, as_of: datetime) -> tuple[list[dict], dict]:
    if (data["cik"], data["name"], data["fiscalYearEnd"]) != (_CIK, _ENTITY.name, "0131"):
        raise Conflict("SEC 发行人或财年口径变化")
    recent = data["filings"]["recent"]
    fields = (
        "accessionNumber",
        "form",
        "items",
        "acceptanceDateTime",
        "filingDate",
        "reportDate",
        "primaryDocument",
        "isInlineXBRL",
    )
    issues, reports, identifiers = {}, {}, set()
    first = _GUIDES[0][0][:10]
    for acc, form, items, stamp, filed, period, document, inline in zip(
        *(recent[k] for k in fields), strict=True
    ):
        if not isinstance(stamp, str) or not stamp.endswith("Z") or instant(stamp) > as_of:
            raise DataError("SEC 目录接收时间异常")
        if instant(stamp).date().isoformat() < first:
            continue
        if acc in identifiers:
            raise Conflict("SEC 目录申报编号重复")
        identifiers.add(acc)
        codes = items.split(",")
        if form in ("10-Q/A", "10-K/A", "8-K/A") or "4.02" in codes:
            raise Conflict("发现修订或不再可信通知，需人工核查")
        if form == "8-K" and not re.fullmatch(r"[0-9]\.[0-9]{2}(?:,[0-9]\.[0-9]{2})*", items):
            raise DataError("无法核对 8-K 条目编号")
        if form == "8-K" and "2.02" not in codes:
            if {"7.01", "8.01"}.intersection(codes) and (acc, filed, items) not in _NOTICES:
                raise Conflict("新披露可能涉及指引变化，需复核")
            continue
        if form not in ("8-K", "10-Q", "10-K"):
            continue
        filing_day = date.fromisoformat(filed)
        accepted = instant(stamp).astimezone(NY).date()
        if (
            not re.fullmatch(_CIK + r"-[0-9]{2}-[0-9]{6}", acc)
            or document != "nvda-" + period.replace("-", "") + ".htm"
            or type(inline) is not int
            or inline != 1
            or not accepted <= filing_day <= accepted + 7 * _DAY
            or _midnight(filing_day, NY) > as_of
        ):
            raise Conflict("SEC 原件编号、日期或文件类型不符")
        if form == "8-K":
            if period != filed or "9.01" not in codes:
                raise Conflict("业绩 8-K 日期不符或缺少附件")
            issues[acc] = (iso(stamp), filed)
        elif period >= _guide(0)["end"]:
            if period in reports or date.fromisoformat(period) >= accepted:
                raise Conflict("同一期间存在多份财报或时序异常")
            reports[period] = dict(
                accession=acc,
                form=form,
                accepted_at=iso(stamp),
                filed=filed,
                at=iso(_midnight(filing_day + 2 * _DAY, NY)),
            )

    guides = []
    for i in range(len(_GUIDES)):
        g = _guide(i)
        if instant(g["accepted_at"]) > as_of:
            break
        if issues.pop(g["accession"], None) != (g["accepted_at"], g["accepted_at"][:10]):
            raise Conflict(f"{g['period']} 指引与已核验的 8-K 不符或目录缺期")
        guides.append(g)
    if not guides or instant(guides[-1]["at"]) > as_of:
        raise DataError("尚无可用的已核验指引")
    # One subsequent earnings release may cover the final target. It cannot create a guide.
    if issues and (
        len(issues) != 1
        or len(guides) != len(_GUIDES)
        or next(iter(issues.values()))[1] <= guides[-1]["end"]
    ):
        raise Conflict("未复核的额外业绩公告，可能为预告、修订或跨期")
    if reports.keys() - {g["end"] for g in guides}:
        raise Conflict("财报超出已核验的指引序列")
    return guides, reports


def _concept(data: dict, tag: str) -> list[dict]:
    if (
        (data["cik"], data["entityName"], data["taxonomy"], data["tag"])
        != (int(_CIK), _ENTITY.name, "us-gaap", tag)
        or set(data["units"]) != {"USD"}
        or not isinstance(data["units"]["USD"], list)
    ):
        raise Conflict("XBRL 主体、概念或货币不符")
    return data["units"]["USD"]


def _amount(facts: list[dict], guide: dict, filing: dict, start: str) -> int:
    # A later comparative can veto a changed value but cannot supply a missing original.
    same = [f for f in facts if f["start"] == start and f["end"] == guide["end"]]
    originals = [f for f in same if f["accn"] == filing["accession"]]
    if not originals:
        raise DataError("尚无对应原申报的 XBRL 数值")
    item = originals[0]
    fp = guide["period"][-2:]
    if (
        len(originals) != 1
        or item["fy"] != int(guide["period"][2:6])
        or item["fp"] != ("FY" if fp == "Q4" else fp)
        or item["filed"] != filing["filed"]
        or item["form"] != filing["form"]
        or any(
            type(x["val"]) is not int
            or x["val"] != item["val"]
            or x["form"] not in ("10-Q", "10-K")
            or x["filed"] < filing["filed"]
            for x in same
        )
        or not 0 < item["val"] < 10**14
        or item["val"] % 1_000_000
    ):
        raise Conflict("XBRL 原申报、金额精度或后报比较数冲突")
    return item["val"]


def _margin(profit: int, revenue: int) -> int:
    # Percent at one decimal, nearest with ties up. All comparisons use integer bp.
    return ((2000 * profit + revenue) // (2 * revenue)) * 10


def _starts(guide: dict) -> list[str]:
    """Exact XBRL duration starts for a single quarter, nine months, or fiscal year."""
    quarter = int(guide["period"][-1])
    first = str(_year_end(int(guide["period"][2:6]) - 1) + _DAY)
    if quarter == 4:
        return [first]
    return [guide["start"], first] if quarter == 3 else [guide["start"]]


def _actual(rows: list[dict], guide: dict, filing: dict, facts: list[dict]) -> dict:
    quarter = int(guide["period"][-1])
    full = quarter == 4
    day = date.fromisoformat(filing["filed"])
    accepted = instant(filing["accepted_at"]).astimezone(NY).date()
    if (
        filing["form"] != ("10-K" if full else "10-Q")
        or not re.fullmatch(_CIK + r"-[0-9]{2}-[0-9]{6}", filing["accession"])
        or not date.fromisoformat(guide["end"]) < accepted <= day <= accepted + 7 * _DAY
        or filing["at"] != iso(_midnight(day + 2 * _DAY, NY))
        or [f["start"] for f in facts] != _starts(guide)
        or rows
        and filing["at"] <= rows[-1]["actual"]["at"]
    ):
        raise Conflict("实际财报的期间、编号或公布时间异常")
    for fact in facts:
        if (
            set(fact) != {"start", "GrossProfit", "Revenues"}
            or any(
                type(n) is not int or n % 1_000_000 for n in (fact["GrossProfit"], fact["Revenues"])
            )
            or not 0 < fact["GrossProfit"] < fact["Revenues"] < 10**14
        ):
            raise Conflict("GAAP 金额或精度异常")
    values = {}
    for tag in ("GrossProfit", "Revenues"):
        n = facts[0][tag]
        if quarter == 3:
            # The statements round each column independently to USD millions.
            # Only allow the differences actually checked in the nine-month statements.
            delta = facts[1][tag] - n - sum(r["actual"][tag] for r in rows[-2:])
            reviewed = {
                ("FY2025Q3", "GrossProfit"): -1_000_000,
                ("FY2027Q3", "GrossProfit"): 1_000_000,
                ("FY2027Q3", "Revenues"): 1_000_000,
            }
            if delta != reviewed.get((guide["period"], tag), 0):
                raise Conflict("前三季单季合计与原始九个月累计值冲突")
        if full:
            n -= rows[-1]["actual"]["facts"][1][tag]
        values[tag] = n
    profit, revenue = values["GrossProfit"], values["Revenues"]
    if not 0 < profit < revenue:
        raise Conflict("单季毛利或收入不合理")
    # A reported million has a half-million rounding envelope, doubled for FY minus 9M.
    error = 1_000_000 if full else 500_000
    low, high = guide["low_bp"], guide["high_bp"]
    left, right = _margin(profit - error, revenue + error), _margin(profit + error, revenue - error)
    if left < low <= right or left <= high < right:
        raise Conflict("披露舍入误差可能改变区间判定，需查原件")
    return dict(
        **values, margin_bp=_margin(profit, revenue), filing=filing, facts=facts, at=filing["at"]
    )


def _rows(index: Response, profit: Response, revenue: Response) -> list[dict]:
    as_of = min(min(r.fetched_at, r.server_at) for r in (index, profit, revenue))
    guides, reports = _directory(index.json(), as_of)
    series = {
        "GrossProfit": _concept(profit.json(), "GrossProfit"),
        "Revenues": _concept(revenue.json(), "Revenues"),
    }
    ends = {g["end"] for g in guides}
    for records in series.values():
        for fact in records:
            if fact["end"] not in ends:
                continue
            if fact["end"] not in reports:
                raise DataError("XBRL 与申报目录不同步，等待原件登记")
            if _midnight(date.fromisoformat(fact["filed"]), NY) > as_of:
                raise DataError("XBRL 含未来申报日期")
            if fact["form"].endswith("/A"):
                raise Conflict("XBRL 存在修订财报，需要核验原始版本")
    rows = []
    for i, g in enumerate(guides):
        report = reports.get(g["end"])
        actual = None
        if report is None:
            if i < len(guides) - 1:
                raise DataError("缺少往季原始财报，不补录后期比较列")
        else:
            if instant(report["at"]) > as_of:
                raise DataError("财报仍在公布缓冲期内")
            facts = [
                {"start": start, **{k: _amount(v, g, report, start) for k, v in series.items()}}
                for start in _starts(g)
            ]
            actual = _actual(rows, g, report, facts)
            if report["form"] == "10-K":
                for tag, records in series.items():
                    if any(
                        f["start"] == g["start"]
                        and f["end"] == g["end"]
                        and (f["val"] != actual[tag] or f["form"].endswith("/A"))
                        for f in records
                    ):
                        raise Conflict("另列的第四季数字与全年减九个月不符")
        rows.append(dict(g, actual=actual))
    return rows


def _projection(rows: list[dict], tag: str) -> list[dict]:
    return [
        dict(**r["actual"]["filing"], start=f["start"], end=r["end"], usd=f[tag])
        for r in rows
        if r["actual"]
        for f in r["actual"]["facts"]
    ]


def _receipts(rows: list[dict]) -> list[tuple[str, str, list]]:
    return [
        (SUBMISSIONS, _TITLE, rows),
        (PROFIT, "SEC · NVIDIA GrossProfit", _projection(rows, "GrossProfit")),
        (REVENUE, "SEC · NVIDIA Revenues", _projection(rows, "Revenues")),
    ]


def _clock(checked: datetime, server: datetime | None) -> None:
    if not server or not -timedelta(minutes=3) <= checked - server <= timedelta(minutes=15):
        raise DataError("SEC 缺少近期 HTTP Date")


def _check_archive(rows: list[dict]) -> None:
    if len(rows) >= 15 and rows[14]["actual"] and _digest(rows[:15]) != _REVIEW_SHA:
        raise Conflict("历史财报与已逐期复核的发行人实绩不一致")


def _validate(feed: Feed) -> None:
    try:
        if (
            (feed.adapter, feed.domain, feed.title, feed.metric, feed.unit, feed.source)
            != (MARGIN, "corporate", _TITLE, _METRIC, _UNIT, SUBMISSIONS)
            or (
                feed.entity.namespace,
                feed.entity.external_id,
                feed.entity.name,
                tuple(feed.entity.aliases),
            )
            != ("sec-cik", _CIK, _ENTITY.name, _ENTITY.aliases)
            or feed.precision != 0
            or feed.revised
            or not 1 <= len(feed.rows) <= len(_GUIDES)
            or len(feed.evidence) != 3
            or len(set(feed.ids)) != 3
        ):
            raise Conflict("指引主体、指标、期数、版本或证据不符")
        _check_archive(feed.rows)
        latest = instant(feed.rows[-1]["at"])
        last_report = None
        accessions = set()
        for i, row in enumerate(feed.rows):
            g = _guide(i)
            a = row["actual"]
            if a is None:
                if i != len(feed.rows) - 1:
                    raise DataError("历史实绩缺失")
                expected = None
            else:
                filing = a["filing"]
                if filing["accession"] in accessions or set(filing) != {
                    "form",
                    "accession",
                    "filed",
                    "accepted_at",
                    "at",
                }:
                    raise Conflict("财报编号重复或字段不符")
                accessions.add(filing["accession"])
                expected = _actual(feed.rows[:i], g, filing, a["facts"])
                latest = max(latest, instant(expected["at"]))
                last_report = instant(expected["at"])
            if dumps(row) != dumps(dict(g, actual=expected)):
                raise Conflict("指引、实际财报或计算口径发生变化")
        for doc, (url, title, payload) in zip(feed.evidence, _receipts(feed.rows), strict=True):
            checked, server = instant(doc["checked_at"]), instant(doc["server_at"])
            _clock(checked, server)
            if (
                not doc["id"]
                or doc["url"] != url
                or doc["title"] != title
                or doc["source"] != "data.sec.gov"
                or doc["trust"] != "official"
                or doc["retention"] != "facts"
                or doc["isolation"] != "structured"
                or doc["digest"] != _digest(payload)
                or doc["published_at"] is not None
                or doc["id"]
                != key("src", url, doc["version"], json.loads(doc["metadata"])["signature"])
                or not instant(doc["available_at"]) == instant(doc["fetched_at"]) <= checked
                or last_report
                and instant(doc["available_at"]) < last_report
                or not timedelta() <= feed.fetched_at - checked <= _FRESH
                or min(checked, server) < latest
                or url == SUBMISSIONS
                and (checked != feed.fetched_at or instant(doc["available_at"]) < latest)
            ):
                raise Conflict("SEC 归档证据、时钟或结构化摘要不符")
    except DataError:
        raise
    except (KeyError, ValueError, TypeError, IndexError, OverflowError, AttributeError):
        raise DataError("无法核验季度指引档案") from None


def _matches(receipt: dict, doc: dict) -> bool:
    # Re-fetches can reuse an existing immutable body with a new HTTP check.
    return all(doc.get(k) == v for k, v in receipt.items() if k not in ("checked_at", "server_at"))


def verify_document(feed: Feed, doc: dict) -> None:
    """Bind a strict EvidenceStore.read result to its own retained projection."""
    _validate(feed)
    for receipt, (_, _, payload) in zip(feed.evidence, _receipts(feed.rows), strict=True):
        if _matches(receipt, doc) and doc.get("content") == dumps(payload):
            return
    raise Conflict("季度证据与已留存的事实不符")


def _check_prior(feeds: Feeds, rows: list[dict], at: datetime) -> None:
    # The corporate filing-event adapter shares SUBMISSIONS. Compare only this projection.
    with feeds.db.tx() as t:
        prev = t.one(
            "SELECT * FROM evidence WHERE url=? AND title=? AND fetched_at<=? "
            "AND isolation='structured' ORDER BY version DESC LIMIT 1",
            [SUBMISSIONS, _TITLE, iso(at)],
        )
    if not prev:
        return
    old = json.loads(feeds.store.body(prev))
    prefix = rows[: len(old)]
    if old and old[-1]["actual"] is None and len(prefix) == len(old):
        prefix[-1] = dict(prefix[-1], actual=None)
    if dumps(prefix) != dumps(old):
        raise Conflict(f"已有指引或实绩被修订、回退，需核查 {prev['id']}")


def fetch(feeds: Feeds, name: str, *, end: datetime | None = None) -> Feed:
    """Read the three live SEC feeds. Never manufacture a past receipt by truncating at end."""
    if not supports(name):
        raise DataError("未登记的企业指引")
    responses = {}
    try:
        for url in (PROFIT, REVENUE, SUBMISSIONS):
            r = feeds.request(url)
            if r.url != url or len(r.data) > 1024**2:
                raise Conflict("SEC 来源地址或大小异常")
            _clock(r.fetched_at, r.server_at)
            responses[url] = r
        checked = [r.fetched_at for r in responses.values()]
        if (
            checked != sorted(checked)
            or checked[-1] - checked[0] > _FRESH
            or checked[-1] > feeds.db.clock()
        ):
            raise DataError("SEC 核验跨时或超时")
        rows = _rows(responses[SUBMISSIONS], responses[PROFIT], responses[REVENUE])
        _check_archive(rows)
        _check_prior(feeds, rows, checked[-1])
    except DataError:
        raise
    except (KeyError, ValueError, TypeError, IndexError, OverflowError, AttributeError):
        raise DataError("SEC 结构、数值或时间异常") from None
    last = rows[-1]
    refs = [PROFIT, REVENUE, *(g["exhibit"] for g in rows)]
    for row in rows:
        if row["actual"]:
            accession = row["actual"]["filing"]["accession"].replace("-", "")
            refs.append(f"{_ARCHIVE}{accession}/nvda-{row['end'].replace('-', '')}.htm")
    summary = (
        f"{len(rows)} 份已核对的 8-K 指引，{sum(bool(r['actual']) for r in rows)} 期有财报。"
        f"{last['period']} GAAP 毛利率指引 {last['low_bp'] / 100:.1f}% 至 "
        f"{last['high_bp'] / 100:.1f}%，按原 10-Q/10-K 核算。"
    )
    evidence = []
    for url, title, payload in _receipts(rows):
        r = responses[url]
        primary = url == SUBMISSIONS
        doc = feeds.facts(
            r,
            title=title,
            payload=payload,
            cites=refs if primary else (),
            summary=summary if primary else f"{title}，取 {len(payload)} 项原申报美元金额。",
        )
        evidence.append(dict(doc, checked_at=iso(r.fetched_at), server_at=iso(r.server_at)))
    feed = Feed(
        name, "corporate", _ENTITY, _TITLE, _METRIC, _UNIT, SUBMISSIONS, rows, evidence, checked[-1]
    )
    _validate(feed)
    return feed


def _fresh(feed: Feed, at: datetime) -> None:
    _validate(feed)
    if not timedelta() <= at - feed.fetched_at <= _FRESH:
        raise DataError("需要截止前 20 分钟内核验的指引快照")


def _bounds(g: dict) -> tuple[int, int]:
    return (g["low_bp"] + g["high_bp"]) // 2, (g["high_bp"] - g["low_bp"]) // 2


def _error(row: dict) -> int:
    return row["actual"]["margin_bp"] - _bounds(row)[0]


def _rule(history: list[dict], guide: dict, *, replay=False) -> Rule:
    # guide contains only ex-ante fields, even in a retrieved archive.
    center, radius = _bounds(guide)
    period = guide["period"]
    return Rule(
        subject=_ENTITY.name,
        metric=_METRIC,
        unit=_UNIT,
        region="US",
        period=period,
        source=SUBMISSIONS,
        measurement="value",
        precision=0,
        claim=(
            f"NVIDIA {period} 单季 GAAP 毛利率按一位小数披露精度，"
            f"会落在原指引 {guide['low_bp'] / 100:.1f}% 至 {guide['high_bp'] / 100:.1f}%（含两端）吗？"
        ),
        operator="le",
        threshold=Decimal(radius),
        window_start=_midnight(date.fromisoformat(guide["start"])),
        window_end=_midnight(date.fromisoformat(guide["end"]) + _DAY),
        timezone=PACIFIC.key,
        event_id=key("period", _CIK, _METRIC, period),
        revision_policy="exact",
        cancel_policy="review",
        version="retrieved_snapshot" if replay else "nvda_gaap_v1_" + _digest([history, guide]),
        exceptions=(
            f"锁定原始 8-K {guide['accession']} 附件 99.1，按与 {center} 基点的绝对差判定。",
            "仅用原始合并财报，第四季取全年减九个月。缺报等待，修订、撤回或舍入影响结论需复核。",
        ),
    )


def propose(
    feed: Feed,
    *,
    now: datetime,
    days: int | None = None,
    steps: int | None = None,
    operator: str = "le",
    threshold: float | str | None = None,
    measurement: str | None = None,
    until: datetime | None = None,
) -> Proposal:
    from .contracts import Proposal

    now = instant(now)
    _fresh(feed, now)
    if (
        operator != "le"
        or measurement not in (None, "value")
        or any(v is not None for v in (days, steps, threshold, until))
    ):
        raise ValueError("仅支持公告原区间、财季及绝对偏差上限")
    g = _guide(len(feed.rows) - 1)
    deadline = _deadline(g)
    if feed.last["actual"] is not None or now + timedelta(minutes=2) >= deadline:
        raise DataError("原指引已截止或已有实绩，等待核验新指引")
    rule = _rule(feed.rows[:-1], g)
    return Proposal(
        feed,
        rule,
        deadline,
        rule.event_id,
        ["企业运营", "业绩指引", "毛利率"],
        {"instrument": MARGIN, "parser": "facts-v1", "guidance": g["exhibit"]},
    )


def _inputs(history: list[dict], guide: dict, cutoff: datetime) -> dict:
    if not instant(guide["at"]) <= cutoff < _deadline(guide) or any(
        not h["actual"] or instant(h["actual"]["at"]) > cutoff for h in history
    ):
        raise DataError("指引或历史财报尚不可得，或已过预测截止")
    return dict(
        domain="corporate",
        metric=_METRIC,
        measurement="value",
        operator="le",
        threshold=_bounds(guide)[1],
        precision=0,
        horizon_steps=1,
        history=[abs(_error(h)) for h in history],
        period=guide["period"],
        guide_at=guide["at"],
        deadline=iso(_deadline(guide)),
        history_at=[h["actual"]["at"] for h in history],
    )


def features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    cutoff = instant(cutoff)
    _fresh(feed, cutoff)
    history, g = feed.rows[:-1], _guide(len(feed.rows) - 1)
    if feed.last["actual"] is not None or rule != _rule(history, g):
        raise Conflict("目标实绩已知或冻结的指引与历史不符")
    return _inputs(history, g, cutoff)


def predict(
    *,
    domain: str,
    metric: str,
    measurement: str,
    operator: str,
    threshold: int,
    precision: int,
    horizon_steps: int,
    history: list[int],
    period: str,
    guide_at: str,
    deadline: str,
    history_at: list[str],
    cutoff_at: datetime,
    available_at: list[datetime] | None = None,
) -> dict:
    """Only the prefix of completed absolute errors is admissible. No price or filing cadence."""
    from .engines import Abstain

    n = len(history)
    if not _MIN_HISTORY <= n < len(_GUIDES):
        raise Abstain("至少需要四期且不得包含待预测季度")
    g = _guide(n)
    cutoff = instant(cutoff_at)
    if (
        (domain, metric, measurement, operator, precision, horizon_steps)
        != ("corporate", _METRIC, "value", "le", 0, 1)
        or period != g["period"]
        or threshold != _bounds(g)[1]
        or guide_at != g["at"]
        or deadline != iso(_deadline(g))
        or not instant(guide_at) <= cutoff < instant(deadline)
        or len(history_at) != n
        or any(type(x) is not int or x < 0 or x > 10000 or x % 10 for x in history)
        or any(
            not _midnight(date.fromisoformat(_guide(i)["end"]) + _DAY) < instant(stamp) <= cutoff
            for i, stamp in enumerate(history_at)
        )
        or history_at != sorted(history_at)
        or available_at is not None
        and (
            len(available_at) != n
            or any(
                not instant(h) <= instant(receipt) <= cutoff
                for h, receipt in zip(history_at, available_at, strict=True)
            )
        )
    ):
        raise Abstain("指引、时间或已完结样本不匹配")
    hits = [err <= threshold for err in history]

    def arm(weights, method, reason):
        total = sum(weights)
        success = sum(w for w, hit in zip(weights, hits, strict=True) if hit)
        return dict(
            probability=(1 + success) / (2 + total),
            method=method,
            version="gaap-margin-v1",
            parameters=dict(
                n_obs=n,
                hits=sum(hits),
                weighted_hits=success,
                weight_sum=total,
                prior=[1, 1],
                cutoff_at=iso(cutoff),
                history_sha256=_digest([history, history_at]),
                threshold_bp=threshold,
            ),
            rationale=reason,
        )

    return {
        "baseline": arm([1] * n, "guidance_frequency", "完整历史按本期容差重算，采用加一平滑。"),
        "specialist": arm(
            [0.5 ** (lag / 4) for lag in reversed(range(n))],
            "guidance_decay_4q",
            "同口径偏差按四季半衰期加权，采用加一平滑。",
        ),
    }


def examples(feed: Feed, rule: Rule, x: dict) -> dict:
    if x != features(rule, feed, cutoff=feed.fetched_at):
        raise Conflict("样例与预测输入不符")
    hits, misses = [], []
    for row in feed.rows[:-1]:
        error = _error(row)
        group = hits if abs(error) <= x["threshold"] else misses
        group.append(
            dict(
                period=row["period"],
                low_bp=row["low_bp"],
                high_bp=row["high_bp"],
                actual_bp=row["actual"]["margin_bp"],
                signed_error_bp=error,
                exhibit=row["exhibit"],
            )
        )
    return dict(
        rule="比较历史单季 GAAP 毛利率与各自原指引中点的绝对差，沿用本期容差",
        hit_count=len(hits),
        miss_count=len(misses),
        hit_examples=hits[-2:],
        miss_examples=misses[-2:],
    )


def reported(rule: Rule, feed: Feed, doc: dict) -> tuple[Decimal, datetime, datetime, None]:
    """Resolve only the original 10-Q/K, independently of when it was submitted."""
    _validate(feed)
    if not _matches(feed.evidence[0], doc) or (
        "content" in doc and doc["content"] != dumps(feed.rows)
    ):
        raise Conflict("指引与实绩归档不对应")
    for i, row in enumerate(feed.rows):
        if row["period"] != rule.period:
            continue
        if rule != _rule(feed.rows[:i], _guide(i)):
            raise Conflict("冻结的原指引、历史或判据已变化")
        if not row["actual"] or feed.fetched_at < rule.window_end:
            raise DataError("尚无目标期已核验的原始财报")
        # The period boundary is a conservative scoring guard. Acceptance of the
        # 10-Q/K may lag a public earnings release by weeks.
        return Decimal(abs(_error(row))), rule.window_end, rule.window_end, None
    raise DataError("档案没有对应的目标期")


def _resolve(feed: Feed, rule: Rule, stop: int) -> dict:
    row = feed.rows[stop]
    actual = row["actual"]
    error = _error(row)
    observation = Observation(
        subject=rule.subject,
        region=rule.region,
        metric=rule.metric,
        unit=rule.unit,
        measurement="value",
        source=rule.source,
        period=row["period"],
        event_id=rule.event_id,
        window_start=rule.window_start,
        window_end=rule.window_end,
        version=rule.expected_version,
        value=abs(error),
        evidence_id=feed.ids[0],
        observed_at=rule.window_end,
        published_at=feed.fetched_at,
        available_at=feed.fetched_at,
        retrieved_at=feed.fetched_at,
        complete=True,
        exceptions_checked=True,
    )
    result = resolve(rule, [observation], now=feed.fetched_at)
    return dict(
        **result.model_dump(mode="json"),
        target_slice=[stop, stop + 1],
        observation=observation.model_dump(mode="json"),
        actual_bp=actual["margin_bp"],
        signed_error_bp=error,
        direction="inside" if result.outcome else "above" if error > 0 else "below",
        filing=actual["filing"],
    )


def replay(
    feed: Feed, *, start: datetime | None = None, end: datetime | None = None
) -> Iterator[dict]:
    """Retrieved archive only. Do not backdate ledger receipts or enroll a past forecast."""
    from .engines import Abstain
    from .replay import HOLDOUT, START

    _validate(feed)
    start = instant(start) if start else START
    end = min(instant(end), feed.fetched_at) if end else feed.fetched_at
    for stop in range(len(feed.rows)):
        g = _guide(stop)
        cutoff = _deadline(g) - _DAY
        if not start <= cutoff < end:
            continue
        history = feed.rows[:stop]
        rule = _rule(history, g, replay=True)
        x = _inputs(history, g, cutoff)
        try:
            arms = predict(**x, cutoff_at=cutoff)
            refusal = None
        except Abstain as exc:
            arms, refusal = {}, str(exc)
        frozen = rule.model_dump(mode="json")
        # No target value or target release metadata enters either prediction.
        target = feed.rows[stop]["actual"]
        if target is None or instant(target["at"]) > end:
            continue
        stage = (
            "holdout"
            if cutoff >= HOLDOUT
            else "boundary"
            if instant(target["at"]) > HOLDOUT
            else "early"
        )
        yield dict(
            sample_id=key("sample", MARGIN, iso(cutoff), rule.period),
            adapter=MARGIN,
            series=MARGIN,
            domain=feed.domain,
            event_id=key("cluster", MARGIN, rule.event_id),
            cohort="replay",
            stage=stage,
            production_eligible=False,
            cutoff_at=iso(cutoff),
            archive_fetched_at=iso(feed.fetched_at),
            history_count=stop,
            history_slice=[0, stop],
            last_input_at=max([g["at"], *x["history_at"]]),
            history_sha256=_digest(history),
            features_sha256=_digest(x),
            guidance=g,
            rule=frozen,
            rule_sha256=_digest(frozen),
            arms=arms,
            refusal=refusal,
            resolution=_resolve(feed, rule, stop),
        )
