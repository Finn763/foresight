"""Open, screened discovery. No enrollment, model, settings or network access on import."""

from __future__ import annotations

import html
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from itertools import islice, pairwise
from statistics import median
from urllib.parse import urlsplit

import httpx
from defusedxml import ElementTree

from .common import dumps, instant, iso, key
from .db import Ledger
from .evidence import EvidenceStore, Source, market_text, normal
from .news import SYNDICATION
from .news import source_clock as _source_clock
from .package_identity import project_key
from .sources import DataError, Feeds, Response, UnlistedVersion

_CATALOGS = {
    "tech": "https://pypi.org/rss/updates.xml",
    "corporate": "https://www.sec.gov/files/company_tickers.json",
}
_DAY = timedelta(days=1)
_SECOND = timedelta(seconds=1)
_PARSER = "radar-v2.1"
_CHANNELS = {"news.google.com", *(urlsplit(uri).hostname for uri in SYNDICATION)}
_ISO_CLOCK = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_PACKAGE = r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]{0,62}[a-zA-Z0-9])?"
_RELEASE = re.compile(
    rf"https://pypi\.org/project/({_PACKAGE})/([0-9]{{1,9}}(?:\.[0-9]{{1,9}}){{2}})/"
)
# Only simple, unconditional name or numeric version dependencies. Don't
# interpret extras, URLs or environment markers in untrusted release metadata.
_BOUND = r"(?:[<>]=?|==|!=|~=)\s*[0-9]+(?:\.[0-9]+)*"
_REQUIRES = re.compile(rf"({_PACKAGE})(?:\s*{_BOUND}(?:\s*,\s*{_BOUND})*)?")
_TICKER = r"[A-Z][A-Z0-9-]{0,11}"
_SYMBOL = re.compile(rf"(?:\$|NASDAQ:\s*|NYSE:\s*)({_TICKER})(?![\w-])")
_SOFTWARE = re.compile(r"\b(?:pypi|python|pip|package|library|sdk)\b|软件包", re.I)
_CUE = re.compile(
    r"pypi|python|pip|install|packages?|library|sdk|releases?|updates?|version|"
    r"patch|upgrade|launches|announces|introduces|v?[0-9.]+",
    re.I,
)
_BAD_DATA = (
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
    OverflowError,
    RecursionError,
)


class _Paused(ConnectionError):
    """Returning even a cached lead would prompt the caller to fetch it again."""


def _event_clock(raw: str) -> datetime:
    if not _ISO_CLOCK.fullmatch(raw) or raw.endswith("-00:00"):
        raise DataError("ambiguous event time")
    return instant(raw)


def _package(value: str) -> str:
    if not re.fullmatch(_PACKAGE, value):
        raise DataError("invalid project name")
    return re.sub(r"[-_.]+", "-", value.lower())


def _cik(value) -> str:
    if (
        type(value) not in (int, str)
        or not re.fullmatch(r"[0-9]{1,10}", str(value))
        or not int(value)
    ):
        raise DataError("invalid CIK")
    return str(value).zfill(10)


def _target(domain: str, ident: str) -> tuple[str, str]:
    if market_text(ident):
        raise DataError("screening failed")
    if domain == "tech" and _package(ident) == ident:
        return "tech:" + ident, f"https://pypi.org/pypi/{ident}/json"
    if domain == "corporate" and _cik(ident) == ident:
        return f"corporate:{ident}:2.02", f"https://data.sec.gov/submissions/CIK{ident}.json"
    raise DataError("noncanonical identity")


def _screened_text(value: str) -> bool:
    # A tag between two halves of a market name must not turn it into
    # admissible context. Retain the raw view for attributes and links.
    return not market_text(value) and not market_text(
        re.sub(r"<[^<>]{1,256}>", "", html.unescape(value))
    )


def _projects(response: Response) -> dict:
    root = ElementTree.fromstring(response.data, forbid_dtd=True)
    if root.tag != "rss" or len(root.findall("channel")) != 1:
        raise DataError("unrecognized PyPI feed")
    projects = {}
    for item in root.findall("./channel/item")[:150]:
        try:
            if any(
                len(item.findall(tag)) != 1 or len(item.find(tag))
                for tag in ("title", "link", "pubDate")
            ):
                continue
            match = _RELEASE.fullmatch(item.findtext("link") or "")
            if not match or not _screened_text(ElementTree.tostring(item, encoding="unicode")):
                continue
            if any(not _screened_text("".join(field.itertext())) for field in item):
                continue
            name, version = (item.findtext("title") or "").split()
            ident = _package(name)
            if ident != _package(match[1]) or version != match[2]:
                continue
            at = _source_clock(item.findtext("pubDate") or "")
            if at > response.server_at or not timedelta() <= response.fetched_at - at <= _DAY:
                continue
            if ident not in projects or projects[ident]["at"] < iso(at):
                projects[ident] = {"at": iso(at), "version": version}
        except _BAD_DATA:
            continue
    return projects


def _companies(response: Response) -> dict:
    companies, conflicts = {}, set()
    for row in response.json().values():
        try:
            ident, name, symbol = _cik(row["cik_str"]), row["title"], row["ticker"]
            if (
                not re.fullmatch(_TICKER, symbol)
                or not isinstance(name, str)
                or not 1 <= len(name) <= 140
                or not name.isprintable()
                or not normal(name)
                or market_text(name + " " + symbol)
                or "://" in name
            ):
                continue
            company = companies.setdefault(ident, {"name": name, "tickers": set()})
            if normal(company["name"]) != normal(name):
                conflicts.add(ident)
            company["tickers"].add(symbol)
        except _BAD_DATA:
            continue
    for ident in conflicts:
        companies.pop(ident)
    for company in companies.values():
        company["tickers"] = sorted(company["tickers"])
    return companies


@dataclass(frozen=True)
class _Headline:
    title: str
    publisher: str
    host: str
    times: dict


def _public_host(url: str) -> str | None:
    """Syntactic provenance check only. Never follow a citation or resolve DNS."""
    u = urlsplit(url)
    host = u.hostname or ""
    if (
        u.scheme != "https"
        or u.netloc != host
        or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
        or host.endswith((".local", ".localhost", ".internal", ".invalid", ".onion", ".test"))
    ):
        return None
    return host.removeprefix("www.")


def _headlines(db: Ledger, articles, now: datetime) -> dict[str, _Headline]:
    """A caller can nominate ledger IDs only. Never use caller-supplied text or links."""
    titles = {}
    store = EvidenceStore(db)
    with db.tx() as t:
        for article in islice(articles, 32):
            ref = article.get("id") if isinstance(article, dict) else article
            if not isinstance(ref, str) or not re.fullmatch(r"src_[a-f0-9]{24}", ref):
                continue
            row = t.one(
                """SELECT e.*,c.source_date,c.checked_at,c.snapshot FROM evidence e
                   JOIN checks c ON c.evidence_id=e.id
                   WHERE e.id=? AND e.isolation='screened' AND e.trust='secondary'
                     AND e.retention='metadata' AND e.summary=e.title AND length(e.title)<=260
                     AND e.published_at>=? AND e.published_at<=e.available_at
                     AND e.available_at<=e.fetched_at AND e.fetched_at<=c.checked_at AND c.checked_at<=?
                     AND NOT EXISTS (SELECT 1 FROM evidence newer WHERE newer.url=e.url
                                     AND newer.version>e.version AND newer.fetched_at<=?)
                   ORDER BY c.checked_at DESC LIMIT 1""",
                [ref, iso(now - 10 * _DAY), iso(now), iso(now)],
            )
            if not row:
                continue
            meta = json.loads(row["metadata"])
            host, publisher = _public_host(row["url"]), normal(row["source"])
            if (
                not host
                or not publisher
                or meta.get("signature") != row["snapshot"]
                or not isinstance(meta.get("channel"), str)
                or meta["channel"] not in _CHANNELS
                or meta.get("publication") != row["published_at"]
                or (
                    row["source_date"] is not None
                    and not row["published_at"] <= row["source_date"] <= row["checked_at"]
                )
                or not _screened_text(dumps(row) + store.body(row))
            ):
                continue
            title = re.split(r"\s+[–—|-]\s+", row["title"])[0]
            token = normal(title)
            if token and (
                token not in titles
                or (titles[token].times["source_date"] is None and row["source_date"] is not None)
            ):
                times = {
                    k: row[k]
                    for k in (
                        "id",
                        "published_at",
                        "available_at",
                        "fetched_at",
                        "checked_at",
                        "source_date",
                    )
                }
                titles[token] = _Headline(title, publisher, host, times)
    return {doc.times["id"]: doc for doc in titles.values()}


def _issuer_matches(title: str, names: dict, symbols: dict) -> set[str]:
    if not re.search(
        r"\b(?:earnings|quarterly|revenue|profits?|results|8-K|guidance|EPS)\b|财报|业绩",
        title,
        re.I,
    ):
        return set()
    explicit = set()
    for ticker in _SYMBOL.findall(title):
        if len(ids := symbols.get(ticker, ())) == 1:
            explicit.update(ids)
    words = re.findall(r"[a-z0-9]+", _SYMBOL.sub(" ", title).lower())
    named = set()
    start = 0
    while start < len(words):
        for size in range(min(8, len(words) - start), 0, -1):
            phrase = tuple(words[start : start + size])
            if ids := names.get(phrase):
                if len(ids) == 1 and (size > 1 or len(phrase[0]) >= 5):
                    named.update(ids)
                break
        # Don't also attribute "North Valley Holdings" to "Valley Holdings".
        start += size
    return named & explicit if named and explicit else named | explicit


def _matches(domain: str, catalog: dict, titles: dict[str, _Headline]) -> dict[str, list[str]]:
    hits = defaultdict(list)
    if not titles:
        return hits
    # Resolve aliases before exclusions or sampling. Removing a rival must never
    # turn an ambiguous company name into a unique one.
    names, symbols = defaultdict(set), defaultdict(set)
    if domain == "corporate":
        for ident, company in catalog.items():
            words = tuple(re.findall(r"[a-z0-9]+", company["name"].lower()))
            if words:
                names[words].add(ident)
                if words[-1] in {"inc", "corp", "corporation", "limited", "ltd", "plc", "co"}:
                    names[words[:-1]].add(ident)
            for ticker in company["tickers"]:
                symbols[ticker].add(ident)
    # Keep a missing HTTP Date visible for audit, but never let it displace a
    # timestamped source from the same publisher.
    for ref, doc in sorted(titles.items(), key=lambda x: x[1].times["source_date"] is None):
        title = re.sub(r"https?://\S+", " ", doc.title, flags=re.I)
        matched = set()
        if domain == "tech":
            if not _SOFTWARE.search(title):
                continue
            terms = re.findall(r"[a-zA-Z0-9]+(?:[._-]+[a-zA-Z0-9]+)*", title)
            for i, term in enumerate(terms):
                if not 3 <= len(term) <= 64 or _CUE.fullmatch(term):
                    continue
                before = terms[i - 1] if i else ""
                after = terms[i + 1] if i + 1 < len(terms) else ""
                if (
                    _SOFTWARE.fullmatch(before)
                    or before.lower() == "install"
                    or _CUE.fullmatch(after)
                    or "软件包" + term in title
                ):
                    matched.add(_package(term))
        else:
            matched = _issuer_matches(title, names, symbols)
        for ident in matched.intersection(catalog):
            # Count at most one signal per publisher and direct host per entity.
            # Google News is a syndication endpoint, not the named publisher.
            prior = hits[ident]
            if len(prior) < 2 and all(
                titles[r].publisher != doc.publisher
                and (doc.host == "news.google.com" or titles[r].host != doc.host)
                for r in prior
            ):
                prior.append(ref)
    return hits


def _exclusions(db: Ledger, domain: str, excluded, now: datetime) -> set[str]:
    with db.tx() as t:
        return _blocked(t, domain, excluded, now)


def _blocked(t, domain: str, excluded, now: datetime) -> set[str]:
    if isinstance(excluded, str):
        excluded = (excluded,)
    rows = t.all(
        """SELECT DISTINCT adapter FROM questions WHERE created_at<=?
                  AND (deadline>? OR created_at>=?)""",
        [iso(now), iso(now), iso(now - 7 * _DAY)],
    )
    blocked = set()
    for name in [*excluded, *(row["adapter"] for row in rows)]:
        if not isinstance(name, str):
            continue
        parts = name.split(":")
        if parts[0] != domain:
            continue
        try:
            if domain == "tech" and len(parts) == 2:
                blocked.add(_package(parts[1]))
            elif domain == "corporate" and len(parts) == 3:
                blocked.add(_cik(parts[1]))
        except DataError:
            continue
    return blocked


def confirm(db: Ledger, lead: dict, idea) -> dict:
    """Check the refetched projection, including the actual proposed window and horizon."""
    feed, rule = idea.feed, idea.rule
    ids = lead["evidence_ids"]
    if not ids and not lead.get("metrics"):
        # An unbound hint can prompt independent research of a competing series.
        # It must have neither an impact rating nor enrollment authority.
        return dict(lead, reason="无时间回执，仅供候选比较", verified=False)
    m = lead["metrics"]
    now = instant(db.clock())
    if (
        len(ids) != 2
        or feed.ids != ids[1:]
        or lead["adapter"] != feed.adapter
        or iso(feed.last["at"]) != m["last_at"]
        or rule.measurement != "event"
        or not instant(m["as_of"]) <= feed.fetched_at <= now
        or not instant(m["preview_start"]) <= rule.window_start <= now + timedelta(minutes=1)
        or now - instant(m["as_of"]) > timedelta(minutes=20)
        or rule.window_end - rule.window_start != m["window_days"] * _DAY
    ):
        raise DataError("目录线索与复取的历史快照或实际窗口不一致")
    doc = feed.evidence[0]
    receipt = _receipt(db, doc, now, through=iso(now), ttl=timedelta(minutes=20))
    if not receipt or receipt["checked_at"] != iso(feed.fetched_at):
        raise DataError("缺少目录线索复取时的官方时间收据")
    fresh = _score(
        feed.domain,
        feed.rows,
        rule.window_start - timedelta(minutes=1),
        m["dated_headline_ids"],
        m["cached"],
        m["downstream"],
    )
    if not fresh or any(
        fresh[k] != m[k] for k in ("at_risk", "within_window", "score", "history_intervals")
    ):
        raise DataError("目录候选的实际窗口不再支持原有历史比较")
    return dict(
        lead,
        verified=True,
        confirmed=dict(
            start=iso(rule.window_start),
            end=iso(rule.window_end),
            receipt=receipt,
        ),
    )


def available(t, lead: dict, now: datetime) -> bool:
    """Final check under the same writer lock as enrollment, including all online cohorts."""
    if not lead.get("verified"):
        return False
    adapter = lead["adapter"]
    domain, entity, *_ = adapter.split(":")
    if entity in _blocked(t, domain, (), now):
        return False
    received = instant(lead["confirmed"]["receipt"]["checked_at"])
    if not timedelta() <= now - received <= timedelta(minutes=20):
        return False
    return all(
        t.scalar(
            """SELECT 1 FROM evidence e WHERE e.id=? AND e.available_at<=? AND e.fetched_at<=?
            AND NOT EXISTS(SELECT 1 FROM evidence newer WHERE newer.url=e.url AND newer.title=e.title
              AND newer.version>e.version AND newer.fetched_at<=?)""",
            [eid, iso(now), iso(now), iso(now)],
        )
        for eid in lead["evidence_ids"]
    )


def _duplicates(db: Ledger, domain: str, now: datetime, leads: list[dict]) -> set[str]:
    """Recheck after I/O. No outcome, model rationale or prior choice enters triage."""
    blocked = _exclusions(db, domain, (), now)
    with db.tx() as t:
        previous = defaultdict(list)
        for review in t.all(
            """SELECT candidates FROM discoveries WHERE topic=? AND created_at>? AND created_at<=?
               ORDER BY created_at DESC LIMIT 32""",
            [domain, iso(now - _DAY), iso(now)],
        ):
            try:
                for adapter, item in json.loads(review["candidates"])["open_candidates"].items():
                    previous[adapter].append(item)
            except _BAD_DATA:
                # Historical receipts can predate open-directory discovery.
                continue
        for lead in leads:
            adapter = lead["adapter"]
            ident = adapter.split(":")[1]
            # Same natural event identity as contracts.propose, including the
            # subject: concurrent releases by unrelated entities aren't duplicates.
            namespace, metric = (
                ("pypi", "stable_release") if domain == "tech" else ("sec-cik", "SEC 8-K Item 2.02")
            )
            metrics = lead["metrics"]
            known = t.all(
                """SELECT DISTINCT x.external_id FROM events e JOIN entities x ON e.entity_id=x.id
                   JOIN questions q ON q.event_id=e.id
                   WHERE x.namespace=? AND e.subject_key=? AND q.created_at<=?""",
                [namespace, key("cycle", metric, metrics["last_at"]), iso(now)],
            )
            if any(
                (project_key(r["external_id"]) if domain == "tech" else r["external_id"]) == ident
                for r in known
            ):
                blocked.add(ident)
                continue
            for old in previous[adapter]:
                try:
                    before = old["metrics"]
                    if (
                        old["evidence_ids"][1] == lead["evidence_ids"][1]
                        and set(metrics["headline_keys"]) <= set(before.get("headline_keys", ()))
                        and set(metrics["downstream"]) <= set(before.get("downstream", ()))
                    ):
                        blocked.add(ident)
                        break
                except _BAD_DATA:
                    continue
    return blocked


def _claim(db: Ledger, domain: str, now: datetime, *, until=None) -> bool:
    """One short, append-only reservation across workers, including on upstream failure."""
    kind = "radar_v2_" + domain
    with db.tx(write=True) as t:
        if until is None:
            last = t.scalar(
                "SELECT detail FROM artifacts WHERE kind=? ORDER BY id DESC LIMIT 1", [kind]
            )
            if last and instant(json.loads(last)["until"]) > now:
                return False
            until = now + timedelta(hours=2 if domain == "tech" else 6)
        return t.insert(
            "artifacts",
            id=key("radar", domain) + "." + iso(until),
            kind=kind,
            created_at=iso(now),
            detail=dumps({"until": iso(until)}),
            ignore=True,
        )


def _check_projection(domain: str, entry: dict, rows: list, server: datetime) -> None:
    """Apply the same identity and time tests to freshly parsed and archived facts."""
    if not isinstance(rows, list) or not rows:
        raise DataError("unusable event history")
    stamps = [_event_clock(row["at"]) for row in rows]
    if any(a >= b for a, b in pairwise(stamps)):
        raise DataError("history is not strictly ordered")
    latest = stamps[-1]
    # HTTP Date is whole seconds. No event may postdate the source that reports it.
    if latest >= server + _SECOND:
        raise DataError("observation newer than source")
    if domain == "tech":
        if (
            rows[-1]["version"] != entry["version"]
            or abs(latest - _event_clock(entry["at"])) >= 2 * _SECOND
            or any(
                not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", row["version"])
                or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
                for row in rows
            )
            or len({row["version"] for row in rows}) != len(rows)
        ):
            raise DataError("different PyPI release")
    elif any(
        row["form"] != "8-K"
        or row["item"] != "2.02"
        or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", row["accession"])
        for row in rows
    ) or len({row["accession"] for row in rows}) != len(rows):
        raise DataError("inconsistent SEC filing")


class _Reader(Feeds):
    """Use the existing event parsers with a smaller, redirect-free request budget."""

    def __init__(self, feeds: Feeds, client: httpx.Client, domain: str):
        # Neither event parser needs credentials. Never resolve Settings defaults.
        super().__init__(feeds.db, settings=object())
        self.client = client
        self.domain = domain
        self.allowed = _CATALOGS[domain]
        self.entry = None
        self.requires = set()
        self.previous = 0.0
        self.observed = instant(self.db.clock())

    def request(self, url: str, params=None) -> Response:
        if url != self.allowed or params or self.db.config.offline:
            raise ConnectionError("radar request unavailable")
        if self.domain == "corporate" and self.previous:
            time.sleep(max(0, 0.2 - (time.monotonic() - self.previous)))
        self.previous = time.monotonic()
        limit = 256 * 1024 if url == _CATALOGS["tech"] else 1024**2
        with self.client.stream("GET", url) as response:
            if response.status_code in (401, 403, 429, 503):
                now = self.db.clock()
                raw = response.headers.get("retry-after", "")
                try:
                    until = (
                        now + timedelta(seconds=int(raw))
                        if raw.isdecimal()
                        else instant(parsedate_to_datetime(raw))
                    )
                except (ValueError, TypeError, OverflowError):
                    until = now
                if until > now:
                    _claim(self.db, self.domain, now, until=until)
                raise _Paused("upstream paused")
            if response.status_code in (404, 410):
                raise DataError("no longer available")
            response.raise_for_status()
            if (
                response.status_code != 200
                or int(response.headers.get("content-length", 0)) > limit
                or response.headers.get("content-encoding", "identity") != "identity"
            ):
                raise DataError("unexpected response")
            data = bytearray()
            for part in response.iter_bytes(16384):
                if len(data) + len(part) > limit:
                    raise DataError("metadata too large")
                data.extend(part)
            fetched = instant(self.db.clock())
            if fetched < self.observed:
                raise _Paused("local clock moved backwards")
            self.observed = fetched
            server = _source_clock(response.headers.get("date", ""))
            if not timedelta() <= fetched - server <= _DAY:
                raise DataError("stale or future source clock")
            return Response(url, bytes(data), fetched, server)

    def facts(self, r: Response, *, title: str, summary: str, payload: list, **kwargs) -> dict:
        # Check both views before the inherited parser writes anything to the ledger.
        entry = self.entry
        _check_projection(self.domain, entry, payload, r.server_at)
        data = r.json()
        if self.domain == "tech":
            for row in payload:
                for asset in data["releases"][row["version"]]:
                    if asset.get("yanked") or asset.get("packagetype") not in (
                        "sdist",
                        "bdist_wheel",
                    ):
                        continue
                    location = urlsplit(asset["url"])
                    stamp = _event_clock(asset["upload_time_iso_8601"])
                    if (
                        location.netloc != "files.pythonhosted.org"
                        or not location.path.startswith("/packages/")
                        or location.query
                        or location.fragment
                        or stamp > r.fetched_at
                        or stamp >= r.server_at + _SECOND
                    ):
                        raise DataError("unverified PyPI file")
            info = data["info"]
            requirements = info.get("requires_dist")
            if info.get("version") == entry["version"] and isinstance(requirements, list):
                for requirement in requirements[:256]:
                    if isinstance(requirement, str) and len(requirement) <= 160:
                        if match := _REQUIRES.fullmatch(requirement.strip()):
                            self.requires.add(_package(match[1]))
        else:
            for raw in data["filings"]["recent"]["acceptanceDateTime"]:
                if _event_clock(raw) >= r.server_at + _SECOND:
                    raise DataError("SEC acceptance newer than source")
            if (
                not isinstance(data["tickers"], list)
                or not data["name"].isprintable()
                or normal(data["name"]) != normal(entry["name"])
                or not set(entry["tickers"]).issubset(data["tickers"])
                or market_text(dumps(data["tickers"]))
            ):
                raise DataError("inconsistent SEC identity or filing")
        if market_text(title + " " + summary + " " + dumps(payload)):
            raise DataError("screening failed")
        return super().facts(r, title=title, summary=summary, payload=payload, **kwargs)

    def verify(self, ident: str, entry: dict) -> dict:
        adapter, self.allowed = _target(self.domain, ident)
        self.entry = entry
        self.requires = set()
        feed = self.fetch(adapter)
        if feed.evidence[0]["isolation"] != "structured":
            raise DataError("unusable history")
        return {**entry, "history": feed.ids[0]}


def _scan(reader: _Reader, blocked: set, titles: dict, limit: int) -> tuple[dict, dict, Response]:
    response = reader.request(reader.allowed)
    tech = reader.domain == "tech"
    catalog = _projects(response) if tech else _companies(response)
    hits = _matches(reader.domain, catalog, titles)
    attention = {
        ident: sum(titles[ref].times["source_date"] is not None for ref in refs)
        for ident, refs in hits.items()
    }
    candidates = [ident for ident in catalog if ident not in blocked]
    budget = limit + 3
    if len(candidates) > budget:
        # Neither the order of the update stream nor the digits in a release
        # number measure importance. Rotate through the full directory.
        slot = int(response.fetched_at.timestamp() // ((2 if tech else 6) * 3600))
        boundaries = [i * len(candidates) // budget for i in range(budget + 1)]
        selected = {ident for ident, count in attention.items() if count}
        for i, (lo, hi) in enumerate(pairwise(boundaries)):
            selected.add(candidates[lo + (slot + i) % (hi - lo)])
        candidates = [ident for ident in candidates if ident in selected]

    verified, dependencies, rejected = {}, {}, {}
    candidates.sort(key=lambda ident: -attention.get(ident, 0))
    for ident in candidates[:budget]:
        entry = catalog[ident]
        try:
            verified[ident] = reader.verify(ident, entry)
            dependencies[ident] = reader.requires
        except UnlistedVersion:
            # Preserve the rejection for audit, outside both sides of every
            # dependency. An unverified ID supplies no history or research lead.
            rejected[ident] = {"unavailable": "unlisted_version"}
        except _BAD_DATA:
            continue
        except _Paused:
            raise
        except (ConnectionError, httpx.HTTPError):
            # A newer directory has already been observed. The previous one
            # cannot stand in for it, even if the very first verification fails.
            break
    for ident, names in dependencies.items():
        # Retain only declared edges whose *two* endpoints were checked in this scan.
        if targets := names.intersection(verified) - {ident}:
            verified[ident]["requires"] = sorted(targets)
    return {**verified, **rejected}, hits, response


def _score(
    domain: str, rows: list, now: datetime, refs: list, cached: bool, downstream: list
) -> dict | None:
    """Screen for a researchable question, without estimating or selecting an outcome."""
    tech = domain == "tech"
    horizon = 14 if tech else 35
    lookback = 90 if tech else 400
    now = instant(now)
    stamps = [instant(row["at"]) for row in rows]
    if not stamps or stamps[-1] > now or any(a >= b for a, b in pairwise(stamps)):
        return None
    if now - stamps[-1] > (3 if tech else 130) * _DAY:
        return None
    recent = [at for at in stamps if now - lookback * _DAY <= at]
    dates = sorted({at.date() for at in recent})
    if len(dates) < 2 or recent[-1] - recent[0] < horizon * _DAY:
        return None

    # Mirror contracts.features and engines._event on the *whole* event history.
    # UTC day buckets are useful for display only, never for deciding risk-set membership.
    start = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    age = start - stamps[-1]
    gaps = [b - a for a, b in pairwise(stamps)]
    at_risk = sum(g >= age for g in gaps)
    if len(gaps) < 5 or at_risk < 3:
        return None
    # A launch burst cannot demonstrate recurrence. Count separate historical
    # windows, so splitting an upload across midnight doesn't create support.
    windows = len({(stamps[-1] - at) // (horizon * _DAY) for at in stamps})
    if windows < 3:
        return None
    basis = ["headlines"] if refs else []
    if downstream:
        basis.append("reverse_dependencies")
    if tech and not basis and stamps[-1] - stamps[0] < lookback * _DAY:
        return None
    gap = median((b - a).days for a, b in pairwise(dates[-9:]))
    within = sum(age <= g < age + horizon * _DAY for g in gaps)
    both = 0 < within < at_risk
    # Prefer comparisons supporting both outcomes. For one-sided histories,
    # proximity to the upper boundary is symmetric on either side of it.
    typical = median(g for g in gaps if g >= age)
    near_boundary = abs(typical - (age + horizon * _DAY)) <= horizon * _DAY / 2
    breadth = min(2, len(refs)) + min(2, len(downstream))
    score = 3 * breadth + (2 if both else int(near_boundary))
    return dict(
        score=score,
        impact_basis=basis,
        downstream=downstream,
        exploratory=not basis,
        both_outcomes=both,
        near_boundary=near_boundary,
        as_of=iso(now),
        last_at=iso(stamps[-1]),
        history_intervals=len(gaps),
        at_risk=at_risk,
        within_window=within,
        active_windows=windows,
        active_days=len(dates),
        median_gap_days=gap,
        last_day=str(dates[-1]),
        window_days=horizon,
        preview_start=iso(start),
        preview_end=iso(start + horizon * _DAY),
        dated_headline_ids=refs,
        cached=cached,
    )


def _directory(feeds: Feeds, domain: str, blocked: set, titles: dict, limit: int):
    db = feeds.db
    now = db.clock()
    url = _CATALOGS[domain]
    store = EvidenceStore(db)
    headers = {"User-Agent": db.config.sec_user_agent, "Accept-Encoding": "identity"}
    try:
        with httpx.Client(
            transport=feeds.transport,
            headers=headers,
            trust_env=False,
            follow_redirects=False,
            timeout=min(db.config.http_timeout, 8),
        ) as client:
            reader = _Reader(feeds, client, domain)
            entries, hits, response = _scan(reader, blocked, titles, limit)
    except (_Paused, *_BAD_DATA, ElementTree.ParseError, httpx.HTTPStatusError):
        return None
    except (ConnectionError, httpx.HTTPError):
        cached = True
        # A sampled subset cannot establish name uniqueness. Lose the headline
        # bonus instead of re-matching on an incomplete directory.
        hits = {}
        since = now - (1 if domain == "tech" else 3) * _DAY
        with db.tx() as t:
            record = t.one(
                """SELECT e.* FROM evidence e JOIN checks c ON c.evidence_id=e.id
                           WHERE e.url=? AND e.retention='facts' AND e.trust='official'
                           AND e.isolation='screened' AND c.checked_at BETWEEN ? AND ?
                           ORDER BY c.checked_at DESC,e.version DESC LIMIT 1""",
                [url, iso(since), iso(now)],
            )
        if not record or json.loads(record["metadata"]).get("parser") != _PARSER:
            return None
        try:
            entries = json.loads(store.body(record))
        except _BAD_DATA:
            return None
    else:
        if not entries:
            # An explicit correction (e.g. a withdrawn release) must survive a
            # subsequent outage. Close a previous projection with an empty one.
            with db.tx() as t:
                if not t.scalar("SELECT 1 FROM evidence WHERE url=? LIMIT 1", [url]):
                    return None
        cached = False
        observed = instant(db.clock())
        if observed < reader.observed:
            return None
        record = store.collect(
            Source(
                url=url,
                source=urlsplit(url).hostname,
                title="Radar · " + domain,
                summary=f"经官方事件历史交叉核验的目录标识共 {sum('history' in item for item in entries.values())} 个。",
                fetched_at=observed,
                source_date=response.server_at,
                trust="official",
                retention="facts",
                content=dumps(entries),
                metadata={"parser": _PARSER},
                cites=tuple(_target(domain, ident)[1] for ident in entries),
            )
        )
    if (
        not isinstance(entries, dict)
        or len(entries) > 8
        or record["source"] != urlsplit(url).hostname
        or record["title"] != "Radar · " + domain
        or record["isolation"] != "screened"
        or market_text(dumps(record) + dumps(entries))
    ):
        return None
    return record, entries, hits, cached


def _receipt(db: Ledger, doc: dict, now: datetime, *, through: str, ttl: timedelta) -> dict | None:
    """Bind to the last actual check at scan time. Never promote an old version after revision."""
    with db.tx() as t:
        check = t.one(
            """SELECT c.checked_at,c.source_date,c.snapshot FROM checks c
               WHERE c.evidence_id=? AND c.checked_at BETWEEN ? AND ?
                 AND NOT EXISTS (SELECT 1 FROM evidence e WHERE e.url=? AND e.title=?
                                 AND e.version>? AND e.fetched_at<=?)
               ORDER BY c.checked_at DESC LIMIT 1""",
            [
                doc["id"],
                iso(now - ttl),
                through,
                doc["url"],
                doc["title"],
                doc["version"],
                iso(now),
            ],
        )
    if (
        not check
        or not check["source_date"]
        or check["snapshot"] != json.loads(doc["metadata"])["signature"]
        or not doc["available_at"] <= doc["fetched_at"] <= check["checked_at"] <= iso(now)
        or not iso(now - ttl) <= check["source_date"] <= check["checked_at"]
    ):
        return None
    return dict(
        id=doc["id"],
        fetched_at=doc["fetched_at"],
        checked_at=check["checked_at"],
        source_date=check["source_date"],
    )


def _histories(db: Ledger, domain: str, entries: dict, scan: dict, now: datetime, ttl: timedelta):
    """Discard superseded evidence before computing either side of a dependency."""
    store = EvidenceStore(db)
    for ident, entry in entries.items():
        if isinstance(entry, dict) and "unavailable" in entry:
            continue
        try:
            adapter, source = _target(domain, ident)
            history = store.read(entry["history"], as_of=now, strict=True)
            if (
                history["url"] != source
                or history["source"] != urlsplit(source).hostname
                or history["trust"] != "official"
                or history["retention"] != "facts"
                or json.loads(history["metadata"]).get("parser") != "facts-v1"
                or market_text(dumps(history))
            ):
                continue
            check = _receipt(db, history, now, through=scan["checked_at"], ttl=ttl)
            if not check:
                continue
            rows = json.loads(history["content"])
            _check_projection(domain, entry, rows, instant(check["source_date"]))
            if history["published_at"] != rows[-1]["at"]:
                continue
            if domain == "tech":
                if history["title"] != f"PyPI · {ident} 正式发行":
                    continue
            elif normal(history["title"]) != normal(f"SEC EDGAR · {entry['name']} · 8-K Item 2.02"):
                continue
            yield ident, (adapter, rows, check)
        except _BAD_DATA:
            continue


def suggestions(
    db: Ledger, domain: str, *, feeds: Feeds, articles=(), excluded=(), limit=3
) -> list[dict]:
    """Screened leads only. The caller must independently fetch and decide whether to enroll."""
    if domain not in _CATALOGS or type(limit) is not int or limit <= 0:
        return []
    if feeds.db is not db:
        raise ValueError("radar and feeds must share the same ledger")
    started, limit = instant(db.clock()), min(5, limit)
    if not _claim(db, domain, started):
        return []
    blocked = _exclusions(db, domain, excluded, started)
    titles = _headlines(db, articles, started)
    snapshot = _directory(feeds, domain, blocked, titles, limit)
    if snapshot is None:
        return []
    directory, entries, hits, cached = snapshot
    results = []
    now = instant(db.clock())
    if now < started:
        return []
    if hits:
        titles = _headlines(db, titles, now)
    ttl = (1 if domain == "tech" else 3) * _DAY
    scan = _receipt(db, directory, now, through=iso(now), ttl=ttl)
    if not scan:
        return []
    histories = dict(_histories(db, domain, entries, scan, now, ttl))
    for ident, (adapter, rows, check) in histories.items():
        if ident in blocked:
            continue
        downstream = sorted(
            name
            for name in histories
            if not cached and name not in blocked and ident in entries[name].get("requires", ())
        )
        refs = [ref for ref in hits.get(ident, ()) if ref in titles]
        dated = [ref for ref in refs if titles[ref].times["source_date"] is not None]
        metrics = _score(domain, rows, now, dated, cached, downstream)
        if not metrics:
            continue
        metrics["receipts"] = [scan, check]
        metrics["headline_ids"] = refs
        metrics["headline_keys"] = [key("headline", normal(titles[ref].title)) for ref in dated]
        metrics["headline_times"] = [titles[ref].times for ref in refs]
        event = (
            "PyPI 是否发布正式新版本" if domain == "tech" else "SEC 是否接收新的 8-K 第 2.02 项申报"
        )
        contrast = "有正反例" if metrics["both_outcomes"] else "只观察到一种结果"
        reason = (
            f"未来 {metrics['window_days']} 天内，{event}？"
            f"最近历史观测在 {metrics['last_at']}，早于目标窗口。"
            f"{metrics['at_risk']} 个可比间隔中{contrast}。"
            f"有时间收据的相关报道来源共 {len(dated)} 个。"
        )
        if downstream:
            reason += f"同轮有 {len(downstream)} 个其他项目声明依赖此包。"
        if metrics["exploratory"]:
            reason += "仅供探索，缺少外部关注线索。"
        reason += "实际影响范围未核实。"
        if cached:
            reason += "目录暂不可用，选自缓存，需重新核验。"
        results.append(
            dict(
                adapter=adapter,
                reason=reason,
                evidence_ids=[directory["id"], check["id"]],
                metrics=metrics,
            )
        )
    if not results:
        return []
    removed = _duplicates(db, domain, now, results)
    ranked = sorted(
        (r for r in results if r["adapter"].split(":")[1] not in removed),
        key=lambda r: (-r["metrics"]["score"], r["adapter"]),
    )
    # Keep an opening for discovery, without filling a slate with arbitrary
    # projects whose release times are the only evidence we have.
    supported = [r for r in ranked if not r["metrics"]["exploratory"]]
    exploration = [r for r in ranked if r["metrics"]["exploratory"]]
    return (supported + exploration[:1])[:limit]
