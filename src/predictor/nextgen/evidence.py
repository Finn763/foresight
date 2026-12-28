"""Versioned evidence with a strict as-observed cutoff and explicit retention policy."""

from __future__ import annotations

import html
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from .common import atomic, dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx

# Do not rely on a deny list for strict blindness. Only data parsed through a structured
# adapter can qualify. Textual retrieval is always marked as screened at best.
_MARKET = re.compile(
    r"poly[\s._-]*market|kalshi|metaculus|manifold[\s.]*markets?|predictit|predict[.]fun|"
    r"betfair|sportsbook|bookmaker|odds\b|implied\s+(?:odds|chance|probabilit)|"
    r"prediction.market|betting[ -](?:line|market|price)|traders?\s+(?:bet|assign)|"
    r"(?P<pricing>traders?\s+price[ds]?)|"
    r"(?:priced? (?:in|at)|(?<!historical )(?:chances?|probabilit(?:y|ies)) (?:of|at))"
    r"[^.\n]{0,70}\d{1,3}\s*%|"
    r"(?<![a-z])(?:yes|no)\s*+(?:(?:at|[:@])\s*+)?"
    r"(?:\d+(?:\.\d+)?\s*(?:¢|cents?|%|美分|c\b)|\$0?\.\d)|"
    r"(?:预测|竞猜|博彩|押注)市场|赔率|賠率|盘口|隐含概率|市場(?:預測|機率)|"
    r"(?:市场|押注|交易员).{0,25}?(?:概率|机率|押注|定价(?!为?每(?:磅|桶|吨|千克|加仑|蒲式耳)))|"
    r"(?P<expectation>市场预期[为是]?\s*\d+(?:\.\d+)?\s*%)|"
    r"(?:市场(?!份额|占有率)|押注|交易员).{0,25}?[0-9]\s*%|"
    r"(?P<rate>\d{1,3}\s*%\s*的?(?:概率|几率|机率|可能性))|"
    r"[0-9]\s*%.{0,12}?(?:概率|胜算|几率|机率|可能性)",
    re.I,
)
_UNIT = re.compile(
    r"(?:\s*/\s*|\s+(?:per|an?)\s+)"
    r"(?:pound|bushel|barrel|gallon|ounce|ton|tonne|kg|lb|kwh|mmbtu|mile)\b",
    re.I,
)
_UNIT_PRICE = re.compile(
    r"\s+[a-z]{2,20}(?:\s+[a-z]{2,20}){0,2}\s+at\s+\$?\d+(?:\.\d+)?(?:\s*(?:¢|cents?))?"
    + _UNIT.pattern,
    re.I,
)
_HISTORICAL_RATE = re.compile(
    r"(?:(?:历史|过往|以往)(?:样本|记录|统计|案例)|过去\s*\d+\s*次)(?:中有?|[有为])?\s*$"
)
_MACRO_RELEASE = re.compile(
    r"(?:CPI|PPI|GDP|通胀率|失业率)(?:同比|环比)?[^\n。；%]{0,12}%[，, ]*$", re.I
)
_INLINE_TAG = re.compile(r"</?(?:a|b|i|u|em|strong|span|mark|small|font|wbr)\b[^<>]{0,256}>", re.I)

# Sub-dollar prices alone are common in commodity, equity and technology feeds.
# Require a binary side, an event contract, or an explicit dollar payoff nearby.
_DOLLAR = r"(?:\$1(?:\.00?)?(?!\d|\.\d)|(?:1|one|a) dollar\b)"
_OUTCOME = re.compile(
    r"(?<![a-z])(?:yes|no|affirmative|negative)(?![a-z])[\s+'\"’”_-]{0,8}"
    r"(?:(?:is|now)\s+)?(?:contracts?|shares?|tokens?|positions?|sides?|bets?|"
    r"trad(?:es?|ed|ing)|chang(?:e|ed|ing) hands|quoted|priced|costs?|at|@)\b|"
    r"\b(?:event|binary)[\s_-]contracts?\b|\bfor (?:yes|no)(?=\s*+[,.;!?]|$)|"
    r"(?:肯定|否定|事件|二元|[“「『‘\"'][是否会會][”」』’\"']|(?:\b|买|押)[是否]|yes|no)\s*"
    r"(?:合[约約]|份[额額]|选项|選項|方|股|报[价價]?|報價?|[价價]格)|"
    rf"(?P<payout>\b(?:pay(?:s|ing)?(?: out)?|settles? at|redeemable for|face value of)\s+{_DOLLAR}|"
    rf"{_DOLLAR}[- ](?:payout|payoff|face value)\b|"
    r"(?:面值|兑[现付]|兌[現付]|赔付|(?:到期|命中|事件发生|兑现)[后将可]?获得?|(?:到期|每份)支付)"
    r"\s*[1一壹]\s*美元)",
    re.I,
)
_CONTRACT = re.compile(r"\b(?:contracts?|shares?|bets?)\b|合[约約]|份[额額]|押注", re.I)
_ONES = r"(?:one|two|three|four|five|six|seven|eight|nine)"
_CN_DIGIT = r"[零〇一二两三四五六七八九十壹贰貳叁參肆伍陆陸柒捌玖拾]"
_PRICE = re.compile(
    rf"(?<![\d.])(?:\d{{1,2}}(?:\.\d{{1,4}})?|(?:{_CN_DIGIT} ?){{1,4}}|"
    rf"\b(?:{_ONES}|ten|eleven|twelve|(?:thir|four|fif|six|seven|eigh|nine)teen|"
    rf"(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[- ]{_ONES})?))"
    r"[\s+_-]{0,4}(?:¢|美 ?分|(?:u\.?s\.? )?c(?:ents?)?(?![a-z]))|"
    r"(?:\$|usd)\s*0?\.\d{1,4}|(?<![\d.])0?\.\d{1,4}\s*(?:美元|usd\b|dollars?\b)|"
    rf"零[点點]{_CN_DIGIT}{{1,4}}美元|(?:\bat|报|成交价为)\s*(?:0\.\d{{1,4}}|\d{{1,2}}%)",
    re.I,
)
_SENTENCE = re.compile(r"[。；;!?！？]|(?<![uU]\.[sS])\.(?=\s)")
_SECRET = re.compile(
    r"(?i)^(?:api[_-]?key|[a-z_]*token|signature|sig|key|auth|password|secret|credential|x-amz-.+)$"
)
_TRACKING = re.compile(r"(?i)^(?:utm_.+|gclid|fbclid|ref_src|mc_[ce]id)$")


def _market_clue(value: str) -> bool:
    for match in _MARKET.finditer(value):
        if match.lastgroup == "pricing" and _UNIT_PRICE.match(value, match.end()):
            continue
        before = value[max(0, match.start() - 32) : match.start()]
        if match.lastgroup == "rate" and _HISTORICAL_RATE.search(before):
            continue
        if match.lastgroup == "expectation" and _MACRO_RELEASE.search(before):
            continue
        return True
    # Scan prices once, bounding context on both sides even on long untrusted feeds.
    for price in _PRICE.finditer(value):
        if _UNIT.match(value, price.end()):
            continue
        start, stop = max(0, price.start() - 80), price.end() + 64
        for marker in _OUTCOME.finditer(value, start, stop):
            if marker.lastgroup == "payout":
                if not _UNIT.match(value, marker.end()) and _CONTRACT.search(value, start, stop):
                    return True
            else:
                left, right = sorted((marker.start(), price.start()))
                if not _SENTENCE.search(value, left, right):
                    return True
    return False


def market_text(value: str) -> bool:
    value = unquote(value)
    # Reject malformed numeric entities before the HTML decoder converts them to integers.
    if "&#" in value and re.search(r"&#(?:\d{32}|[xX][0-9a-fA-F]{32})", value):
        return True
    value = unicodedata.normalize("NFKC", html.unescape(value))
    if not value.isascii():
        value = "".join(c for c in value if unicodedata.category(c) != "Cf")
    value = re.sub(r"\s{2,}", " ", value)
    if _market_clue(value):
        return True
    # Check attributes as supplied first, then the words visible across inline markup.
    if "<" in value:
        plain = _INLINE_TAG.sub("", value)
        return plain != value and _market_clue(plain)
    return False


def same_observation(previous: Iterable[dict], new: dict) -> bool:
    """A repeat check or first file attestation does not by itself change a fact."""
    identity = (
        "source",
        "url",
        "title",
        "digest",
        "published_at",
        "trust",
        "isolation",
        "retention",
    )
    seen = attested = False
    after = None
    for old in previous:
        if any(old[k] != new[k] for k in identity):
            continue
        if new["source"] != "pypi.org":
            return True
        if not seen:
            after = json.loads(new["metadata"]).get("verification")
        seen = True
        # A legacy receipt with no file metadata is weak evidence. Once an
        # identity exists, it cannot hide a later replacement of the same bytes.
        if before := json.loads(old["metadata"]).get("verification"):
            attested = True
            if before == after:
                return True
            # A project's serial also advances on documentation edits and
            # later wheels. Keep the receipt, but only new release facts or
            # changed first-file identities justify another model request.
            if isinstance(before, dict) and isinstance(after, dict) and after.get("catalog"):
                if {k: v for k, v in before.items() if k != "catalog"} == {
                    k: v for k, v in after.items() if k != "catalog"
                }:
                    return True
    return seen and not attested


def clean_url(url: str) -> str:
    """Strip tracking and auth query parameters; never accept credentials or non-web URLs."""
    if not isinstance(url, str) or not url.isprintable() or "\\" in url:
        raise ValueError("invalid public URL")
    u = urlsplit(url.strip())
    if (
        not u.hostname
        or "." not in u.hostname
        or u.scheme not in ("http", "https")
        or u.username is not None
        or u.password is not None
        or u.port not in (None, 80, 443)
        or any(c.isspace() for c in u.netloc)
    ):
        raise ValueError("invalid public URL")
    pairs = [
        (k, v)
        for k, v in parse_qsl(u.query, keep_blank_values=True)
        if not _SECRET.fullmatch(k) and not _TRACKING.fullmatch(k)
    ]
    return urlunsplit((u.scheme, u.hostname.lower(), u.path or "/", urlencode(pairs), ""))


def normal(value: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


def object_path(home: Path, digest: str) -> Path:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise InvalidLedger("malformed evidence digest")
    return home / "objects" / digest[:2] / digest[2:]


def read_body(home: Path, record: dict) -> str:
    data = object_path(home, record["digest"]).read_bytes()
    if sha(data) != record["digest"]:
        raise InvalidLedger("evidence object checksum mismatch")
    return data.decode("utf-8")


@dataclass(frozen=True)
class Source:
    url: str
    title: str
    summary: str
    source: str
    fetched_at: datetime
    published_at: datetime | None = None
    available_at: datetime | None = None
    trust: str = "secondary"
    retention: str = "summary"
    content: str = ""
    metadata: dict = field(default_factory=dict)
    cites: tuple[str, ...] = ()
    source_date: datetime | None = None


class EvidenceStore:
    def __init__(self, db: Ledger):
        self.db = db

    def collect(self, doc: Source, *, structured=False, quote=False, lease=None) -> dict:
        """Only application-owned parsers may mark a record as structured or a verified source."""
        if doc.retention not in ("metadata", "summary", "facts", "full"):
            raise ValueError("unknown retention policy")
        if doc.trust not in ("official", "primary", "secondary", "unverified", "market"):
            raise ValueError("unknown source class")
        url = clean_url(doc.url)
        fetched = iso(doc.fetched_at)
        available = iso(doc.available_at or doc.fetched_at)
        published = iso(doc.published_at) if doc.published_at else None
        if available > fetched or (published and published > available) or fetched > self.db.now():
            raise ValueError("invalid publication, availability or observation clock")
        if not doc.summary.strip() or not doc.title.strip() or not doc.source.strip():
            raise ValueError("URL alone is not evidence")
        summary = doc.summary
        if doc.retention == "metadata":
            # A citation grants no right to retain an additional abstract.
            summary = doc.title
            body = dumps({"title": doc.title, "url": url})
        elif doc.retention == "summary":
            body = doc.summary.strip()
        else:
            if not doc.content.strip():
                raise ValueError("missing retained facts")
            body = doc.content
        if len(body.encode()) > 8 * 1024 * 1024:
            raise ValueError("snapshot too large")
        if quote != (doc.trust == "market"):
            raise ValueError("market sources require the post-freeze channel")
        if structured and (doc.trust not in {"official", "primary"} or doc.retention != "facts"):
            raise ValueError("only structured first-party facts can be marked as blind")
        refs = sorted(set(clean_url(u) for u in doc.cites))
        attributes = dict(
            title=doc.title,
            summary=summary,
            url=url,
            source=doc.source,
            metadata=doc.metadata,
            cites=refs,
            published_at=published,
        )
        if quote:
            isolation = "quote"
        elif market_text(dumps(attributes) + " " + body):
            isolation = "blocked"
        elif structured:
            isolation = "structured"
        else:
            isolation = "screened"
        data = body.encode()
        digest = sha(data)
        # Lexical search normalization removes minus signs, decimal points and
        # delimiters. Only identical retained material can prove a reprint.
        fp = digest
        signature = sha(dumps([attributes, digest, doc.trust, doc.retention, isolation]).encode())
        dest = object_path(self.db.home, digest)
        if dest.exists():
            if sha(dest.read_bytes()) != digest:
                raise InvalidLedger("evidence object checksum mismatch")
        with self.db.tx(write=True) as t:
            if lease:
                lease(t)
            head = t.one("SELECT * FROM evidence WHERE url=? ORDER BY version DESC LIMIT 1", [url])
            # SEC publishes all forms in one directory. A different view of unchanged
            # submissions is not a revision. Keep the URL-wide serial for archived readers.
            prior = head
            if structured and urlsplit(url).hostname in ("data.sec.gov", "pypi.org"):
                prior = t.one(
                    "SELECT * FROM evidence WHERE url=? AND title=? AND isolation='structured' "
                    "ORDER BY version DESC LIMIT 1",
                    [url, doc.title],
                )
            prev = json.loads(prior["metadata"]) if prior else {}
            checked = (
                t.scalar("SELECT MAX(checked_at) FROM checks WHERE evidence_id=?", [prior["id"]])
                if prior
                else None
            )
            if (head and fetched < head["fetched_at"]) or (checked and fetched < checked):
                raise ValueError("out-of-order snapshot")
            if not dest.exists():
                atomic(dest, data)
            if (
                not prior
                or prev.get("signature") != signature
                or (doc.available_at is not None and prior["available_at"] != available)
            ):
                version = 1 + (head["version"] if head else 0)
                record = dict(
                    id=key("src", url, version, signature),
                    url=url,
                    source=doc.source,
                    title=doc.title,
                    summary=summary,
                    published_at=published,
                    available_at=available,
                    fetched_at=fetched,
                    version=version,
                    prior_id=head["id"] if head else None,
                    digest=digest,
                    fingerprint=fp,
                    retention=doc.retention,
                    trust=doc.trust,
                    isolation=isolation,
                    metadata=dumps(
                        {
                            **doc.metadata,
                            "signature": signature,
                            "previous_projection": prior["id"] if prior else None,
                        }
                    ),
                )
                t.insert("evidence", **record)
                for target in refs:
                    t.insert(
                        "citations",
                        id=key("ref", record["id"], target),
                        evidence_id=record["id"],
                        target_url=target,
                        relation="cites",
                    )
                twin = t.one(
                    "SELECT * FROM evidence WHERE digest=? AND url<>? ORDER BY fetched_at,id LIMIT 1",
                    [fp, url],
                )
                if twin:
                    t.insert(
                        "citations",
                        id=key("copy", record["id"], twin["id"]),
                        evidence_id=record["id"],
                        target_url=twin["url"],
                        relation="same_content",
                    )
            else:
                record = prior
            t.insert(
                "checks",
                id=key("check", record["id"], fetched),
                ignore=True,
                evidence_id=record["id"],
                checked_at=fetched,
                snapshot=signature,
                source_date=iso(doc.source_date) if doc.source_date else None,
            )
        return record

    def read(self, doc_id: str, *, as_of: datetime, strict: bool = False) -> dict:
        with self.db.tx() as t:
            row = readable(t, doc_id, as_of, strict=strict)
        return {**row, "content": self.body(row)}

    def body(self, record: dict) -> str:
        return read_body(self.db.home, record)

    def as_of(self, urls: Iterable[str], cutoff: datetime, *, strict=False) -> list[dict]:
        """Latest eligible check per URL, with identical retained bodies counted only once."""
        result = []
        seen = set()
        at = iso(cutoff)
        with self.db.tx() as t:
            for url in dict.fromkeys(clean_url(u) for u in urls):
                row = t.one(
                    """SELECT e.* FROM evidence e WHERE e.url=? AND e.fetched_at<=?
                       AND e.available_at<=? AND e.retention<>'metadata'
                       AND (e.isolation='structured' OR (e.isolation='screened' AND ?=0))
                       ORDER BY COALESCE((SELECT MAX(c.checked_at) FROM checks c
                           WHERE c.evidence_id=e.id AND c.checked_at<=?), e.fetched_at) DESC,
                           e.version DESC LIMIT 1""",
                    [url, at, at, int(strict), at],
                )
                if not row or row["digest"] in seen:
                    continue
                seen.add(row["digest"])
                result.append({**row, "content": self.body(row)})
        return result


def readable(t: Tx, doc_id: str, as_of: datetime, *, strict: bool) -> dict:
    row = t.one("SELECT * FROM evidence WHERE id=?", [doc_id])
    if not row or max(row["fetched_at"], row["available_at"]) > iso(as_of):
        raise ValueError("evidence was unavailable at cutoff")
    if row["isolation"] not in (("structured",) if strict else ("structured", "screened")):
        raise ValueError("market isolation failed")
    if row["retention"] == "metadata":
        raise ValueError("citation-only record cannot support a prediction")
    return row


def replay(db: Ledger, freeze_id: str, *, as_of: str | None = None) -> dict:
    """Recover exact retained model inputs. Never fetch live content or generate a past forecast."""
    from .backup import _commitments

    store = EvidenceStore(db)
    with db.tx() as t:
        stamp = min(iso(as_of), db.now()) if as_of is not None else db.now()
        freeze = t.one("SELECT * FROM freezes WHERE id=? AND frozen_at<=?", [freeze_id, stamp])
        if not freeze:
            raise KeyError(freeze_id)
        _commitments(t, freeze_id=freeze_id)
        study = t.one("SELECT * FROM research WHERE id=?", [freeze["research_id"]])
        readings = t.all("SELECT * FROM readings WHERE research_id=? ORDER BY id", [study["id"]])
        for r in readings:
            doc = readable(
                t, r["evidence_id"], instant(study["cutoff"]), strict=bool(study["strict_blind"])
            )
            r["document"] = {**doc, "content": store.body(doc)}
            r["payload"] = json.loads(r["payload"])
        permitted = set(json.loads(freeze["manifest"])["arms"]) | {"market", "blend"}
        forecasts = [
            row
            for row in t.all(
                "SELECT * FROM forecasts WHERE freeze_id=? AND created_at<=? ORDER BY arm",
                [freeze_id, stamp],
            )
            if row["arm"] in permitted
        ]
        return dict(freeze=freeze, study=study, inputs=readings, forecasts=forecasts)
