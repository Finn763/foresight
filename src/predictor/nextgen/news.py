"""News discovery and counterevidence. Free text cannot participate in strict blind trials."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from time import sleep as _sleep
from urllib.parse import urlencode, urlsplit

import httpx
from defusedxml import ElementTree

from .common import instant, iso, utcnow
from .db import Ledger
from .evidence import EvidenceStore, Source, clean_url, market_text, normal
from .sources import DataError

CHANNELS = {
    "tech": "artificial intelligence release software chips",
    "macro": "US unemployment inflation Federal Reserve",
    "corporate": "merger approval acquisition earnings",
    "supply": "natural gas supply BIS export rules",
    "price": "bitcoin supply exchange",
}
SYNDICATION = (
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "https://www.sec.gov/news/pressreleases.rss",
    "https://www.theguardian.com/business/rss",
)


def _market_item(item) -> bool:
    # Keep URLs and attributes in scope, then check words split by XML or inline HTML.
    if market_text(ElementTree.tostring(item, encoding="unicode")):
        return True
    for field in item:
        if len(field) or "<" in (field.text or ""):
            visible = re.sub(r"</?[a-zA-Z][^<>]{0,256}>", "", "".join(field.itertext()))
            if market_text(visible):
                return True
    return False


def source_clock(raw: str) -> datetime:
    """Reject ambiguous zones, invalid weekdays, trailing data and normalized offsets."""
    try:
        dt = parsedate_to_datetime(raw)
        if raw.endswith((" GMT", " UTC")):
            raw = raw[:-3] + "+0000"
        if raw != format_datetime(dt):
            raise DataError("ambiguous source date")
        return instant(dt)
    except (TypeError, OverflowError, ValueError) as exc:
        raise DataError("ambiguous source date") from exc


def search(
    db: Ledger, query: str, *, url: str | None = None, limit=6, days=10, transport=None
) -> list[dict]:
    """Store the exact title, publication time and citation the model can read, not article bodies."""
    if db.config.offline:
        raise ConnectionError("offline mode")
    if url and url not in SYNDICATION:
        raise ValueError("unapproved RSS channel")
    if market_text(query) or not query.strip():
        raise ValueError("unavailable news query")
    uri = url or (
        "https://news.google.com/rss/search?"
        + urlencode(
            {
                "q": query[:120] + " when:" + str(days) + "d",
                "hl": "en-US",
                "gl": "US",
                "ceid": "US:en",
            }
        )
    )
    start = db.clock()
    with httpx.Client(
        transport=transport, timeout=min(10, db.config.http_timeout), trust_env=False
    ) as c:
        try:
            with c.stream(
                "GET", uri, headers={"User-Agent": "Foresight private research RSS reader"}
            ) as r:
                if r.status_code != 200:
                    raise DataError(f"news HTTP {r.status_code}")
                server = source_clock(r.headers["date"]) if "date" in r.headers else None
                # Some RSS servers lead the receiving machine by a fraction
                # of a second. Never parse a future body or forge its timestamp.
                if server:
                    arrived = db.clock()
                    ahead = (server - arrived).total_seconds()
                    if arrived < start or ahead > 2:
                        raise DataError("新闻目录响应时间无法核实")
                    if ahead > 0:
                        if db.clock is utcnow:
                            _sleep(ahead)
                        if server > db.clock():
                            raise DataError("新闻目录响应时间无法核实")
                raw = bytearray()
                for part in r.iter_bytes(65536):
                    if len(raw) + len(part) > 3 * 1024**2:
                        raise DataError("oversized news response")
                    raw.extend(part)
            root = ElementTree.fromstring(raw)
        except (httpx.HTTPError, ElementTree.ParseError, ValueError) as e:
            raise DataError("news response unavailable or malformed") from e
    now = db.clock()
    if now < start or server and (server > now or server < now - timedelta(days=days)):
        raise DataError("新闻目录响应时间无法核实")
    store = EvidenceStore(db)
    docs = []
    seen = set()
    for item in root.iter("item"):
        try:
            published = source_clock(item.findtext("pubDate") or "")
            if not now - timedelta(days=days) <= published <= (server or now):
                continue
            title = re.sub(r"\s+", " ", item.findtext("title") or "").strip()[:260]
            link = clean_url(item.findtext("link") or "")
        except (ValueError, TypeError, OverflowError):
            continue
        if (
            not title
            or _market_item(item)
            or normal(title) in seen
            or re.search(r"\b(?:hurricane|typhoon|temperature|weather)\b", title, re.I)
        ):
            continue
        seen.add(normal(title))
        source = item.findtext("source") or urlsplit(link).hostname
        # Metadata-only: preserve no paywalled article or arbitrary body. Titles are signals, not truth.
        doc = store.collect(
            Source(
                url=link,
                title=title,
                summary=title,
                source=source,
                fetched_at=now,
                source_date=server,
                published_at=published,
                trust="secondary",
                retention="metadata",
                metadata={"channel": urlsplit(uri).hostname, "publication": iso(published)},
            )
        )
        if doc["isolation"] == "screened":
            docs.append(doc)
        if len(docs) >= limit:
            break
    return docs
