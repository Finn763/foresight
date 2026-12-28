"""Reopen official event directories in the transaction that can publish a label.

Only the independent fetch can supply the observation. Other consumers' authenticated
receipts can veto it, including receipts committed while that fetch was in flight.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from . import expansion, observed_events, peer_release, polls
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .evidence import EvidenceStore
from .rules import Rule
from .sources import Feed, project_name

MALFORMED = (
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    RecursionError,
)


@dataclass
class Dispute:
    reason: str = ""
    ids: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    # A different SEC horizon is affected only if its own proof used that acceptance.
    acceptances: set[tuple[str, str]] = field(default_factory=set)

    def add(self, reason, eid):
        self.reason = self.reason or reason
        if eid not in self.ids:
            self.ids.append(eid)


def applies(rule: Rule, adapter: str) -> bool:
    return bool(observed_events.directory(rule, adapter)) or (
        adapter == expansion.GITHUB + rule.subject
        and expansion.supports(adapter)
        and rule.measurement == "event"
        and rule.metric == "github_stable_release"
        and rule.revision_policy == "final"
        and rule.unit == "次"
    )


def _signature(doc, check, cites=()):
    meta = json.loads(doc["metadata"])
    attrs = {k: doc[k] for k in ("title", "summary", "url", "source", "published_at")}
    parser = {"parser": "facts-v1"}
    if "verification" in meta:
        parser["verification"] = meta["verification"]
    attrs.update(metadata=parser, cites=list(cites))
    sig = sha(dumps([attrs, doc["digest"], "official", "facts", "structured"]).encode())
    return meta["parser"] == "facts-v1" and check["snapshot"] == sig


def _github(t, rule, doc, check, rows):
    """The parser combines tags at the same instant and cites every additional page."""
    if not isinstance(rows, list) or not rows or doc["published_at"] != rows[-1]["at"]:
        return False
    cites = [
        r["target_url"]
        for r in t.all(
            """SELECT target_url FROM citations WHERE evidence_id=? AND relation='cites'
               ORDER BY target_url""",
            [doc["id"]],
        )
    ]
    prefix = rule.source.removesuffix("page=1")
    pages = [prefix + f"page={n}" for n in range(2, len(cites) + 2)]
    if len(cites) > 3 or cites != pages or not _signature(doc, check, cites):
        return False
    tags, ids, last = set(), set(), ""
    for row in rows:
        at, numbers = row["at"], row["ids"]
        versions = row["version"].split(",")
        if (
            set(row) != {"at", "version", "ids"}
            or not last < at == iso(at) <= doc["fetched_at"]
            or versions != sorted(set(versions))
            or any(not expansion._TAG.fullmatch(v) or v in tags for v in versions)
            or not isinstance(numbers, list)
            or len(numbers) < len(versions)
            or any(type(i) is not int or i <= 0 or i in ids for i in numbers)
            or numbers != sorted(set(numbers))
        ):
            return False
        tags.update(versions)
        ids.update(numbers)
        last = at
    # A full last page would have required a further fetch, even if all
    # retained tags were stable and no drafts had been filtered out.
    return len(ids) < (1 + len(cites)) * 100 and doc["summary"] == (
        f"共 {len(tags)} 个正式标签，最近为 {rows[-1]['version']}，公开于 {last}。"
    )


def _sec_channel(rule, adapter, doc):
    prefix = f"SEC EDGAR · {rule.subject} · "
    name = doc["title"].removeprefix(prefix)
    channel = adapter.rsplit(":", 1)[0] + ":" + name.removeprefix("8-K Item ")
    target = rule.model_copy(update={"metric": "SEC " + name})
    scope = observed_events.directory(target, channel)
    if scope == (doc["source"], doc["url"], doc["title"]):
        return target, channel
    return None


def _sec(target, channel, doc, check, rows, stamp):
    # Different projections of this CIK can corroborate accession identity only.
    binding = json.loads(doc["metadata"]).get("verification")
    if rows:
        if not observed_events.authenticated(target, channel, doc, check, rows, stamp):
            return False
        if binding is None:
            return True  # Older facts-v1 positive receipts lack the full form projection.
    elif rows != [] or doc["published_at"] is not None or not _signature(doc, check):
        return False
    _, cik, item = channel.split(":")
    form = item if item.startswith("10-") else "8-K"
    start = binding["coverage_start"]
    if binding["cik"] != cik or not iso(start) == start <= doc["fetched_at"]:
        return False
    matches = {}
    for number, (kind, at, items) in binding["filings"].items():
        if (
            kind != form
            or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", number)
            or not start <= at == iso(at) <= doc["fetched_at"]
            or not isinstance(items, list)
            or any(not re.fullmatch(r"[0-9]+\.[0-9]{2}", x) for x in items)
            or bool(items) != (form == "8-K")
        ):
            return False
        if form == item or item in items:
            matches[number] = at
    return matches == {r["accession"]: r["at"] for r in rows}


def _channel(rule, adapter, ref):
    if adapter.startswith(expansion.GITHUB):
        return (
            ref["source"] == "api.github.com"
            and ref["url"] == rule.source
            and ref["title"] == f"{rule.subject} · GitHub 正式发行"
        )
    if adapter.startswith("corporate:"):
        return _sec_channel(rule, adapter, ref) is not None
    if observed_events._projection(ref) != observed_events.directory(rule, adapter):
        return False
    pkg = ref["url"].split("/")[-2]
    return ref["title"] == peer_release._archive_title(pkg) or ref["title"].endswith(" 正式发行")


def _read(store, t, rule, adapter, eid, checked, stamp, *, current=None):
    doc, check = polls.source_receipt(t, eid, checked)
    through = check["source_date"]
    if (
        not doc["available_at"] == doc["fetched_at"] == iso(doc["fetched_at"])
        or not check["checked_at"] == checked == iso(checked) <= stamp
        or not _channel(rule, adapter, doc)
        or (current is not None and current != doc)
    ):
        return None
    if through:
        lag = instant(checked) - instant(through)
        if (
            not iso(through) == through <= stamp
            or not -timedelta(minutes=3) <= lag <= timedelta(minutes=15)
            or (
                doc["published_at"]
                and instant(doc["published_at"]) >= instant(through) + timedelta(seconds=1)
            )
        ):
            return None
    elif current is not None or doc["source"] == "api.github.com":
        return None
    body = store.body(doc)
    rows = json.loads(body)
    if dumps(rows) != body:
        return None
    if doc["source"] == "pypi.org":
        pkg = doc["url"].split("/")[-2]
        if doc["title"] == peer_release._archive_title(pkg):
            if not isinstance(rows, dict) or current is not None:
                return None
            rows = peer_release.archived_rows(doc, check, rows, stamp)
        elif not observed_events.authenticated(rule, adapter, doc, check, rows, stamp):
            return None
    elif doc["source"] == "data.sec.gov":
        target, channel = _sec_channel(rule, adapter, doc)
        if current is not None and adapter != channel:
            return None
        if not _sec(target, channel, doc, check, rows, stamp):
            return None
    elif not _github(t, rule, doc, check, rows):
        return None
    if doc["source"] == "data.sec.gov":
        binding = json.loads(doc["metadata"]).get("verification")
        coverage = binding["coverage_start"] if binding else rows[0]["at"]
    else:
        coverage = rows[0]["at"] if rows else None
    return rows, coverage


def _history(t, rule, current, stamp, since):
    if rule.metric == "stable_release":
        channel = "e.source='pypi.org' AND lower(e.url) LIKE ?"
        target = "https://pypi.org/pypi/" + project_name(rule.subject).replace("-", "%") + "/json"
    else:
        channel, target = "e.url=?", rule.source
    return t.all(
        f"""SELECT e.id,e.url,e.source,e.title,c.checked_at,c.source_date FROM evidence e
            JOIN checks c ON c.evidence_id=e.id
            WHERE {channel} AND e.id<>? AND e.trust='official' AND e.isolation='structured'
              AND e.retention='facts' AND c.checked_at BETWEEN ? AND ?
              AND e.fetched_at<=c.checked_at AND (c.source_date IS NULL OR c.source_date<=?)
            ORDER BY CASE WHEN c.checked_at>=? AND c.source_date>=? THEN 0 ELSE 1 END,
                     c.checked_at DESC,e.id""",
        [target, current, since, stamp, stamp, iso(rule.window_end), iso(rule.window_end)],
    )


def _versions(rows):
    return {v: row["at"] for row in rows for v in row["version"].split(",")}


def inspect(db: Ledger, t: Tx, q: dict, rule: Rule, feed: Feed, stamp: str) -> Dispute:
    """Compare only complete, visible receipts. Do not reuse the other consumer's verdict."""
    store = EvidenceStore(db)
    dispute = Dispute()
    adapter = q["adapter"]
    eid = feed.ids[0]
    start, end = iso(rule.window_start), iso(rule.window_end)
    sec = adapter.startswith("corporate:")
    namespace = "sec-cik" if sec else "github" if adapter.startswith(expansion.GITHUB) else "pypi"
    entity = adapter.split(":")[1] if sec else rule.subject
    owner = t.scalar("SELECT entity_id FROM events WHERE id=?", [q["event_id"]])
    if (
        owner != key("ent", namespace, entity)
        or (feed.entity.namespace, feed.entity.external_id) != (namespace, entity)
        or feed.domain != q["domain"]
        or feed.source != rule.source
        or feed.evidence[0]["url"] != rule.source
        or iso(feed.fetched_at) > stamp
    ):
        raise InvalidLedger("独立目录的主体、来源或获取时间与登记不符")
    original = _read(
        store, t, rule, adapter, eid, iso(feed.fetched_at), stamp, current=feed.evidence[0]
    )
    if not original or original[0] != feed.rows or original[1] != iso(feed.coverage_start):
        raise InvalidLedger("独立核验未能重现官方目录原件")
    rows, _ = original
    hits = [r for r in rows if start <= r["at"] < end]
    first = hits[0]["at"] if hits else None
    versions = {} if sec else _versions(hits)
    current = {r["accession"]: (r["form"], r["at"]) for r in rows} if sec else {}
    seen = current.copy()
    affected, proofs = set(), defaultdict(set)
    if sec:
        for row in hits:
            proofs[row["accession"]].add((eid, row["at"]))
    checked = set()
    since = "" if sec or versions else end
    for ref in _history(t, rule, eid, stamp, since):
        did, at, source = ref["id"], ref["checked_at"], ref["source_date"]
        final = bool(source and end <= at and end <= source)
        if did in checked or not (final or sec or versions) or not _channel(rule, adapter, ref):
            continue
        try:
            snapshot = _read(store, t, rule, adapter, did, at, stamp)
        except (OSError, InvalidLedger, UnicodeError):
            # Missing bytes can block this decision but cannot discredit another issuer.
            if not sec or ref["title"] == feed.evidence[0]["title"]:
                dispute.unreadable.append(did)
            checked.add(did)
            continue
        except MALFORMED:
            continue  # A title, URL or summary alone cannot identify a parser projection.
        if snapshot is None:
            continue
        prior, coverage = snapshot
        checked.add(did)
        matching = ref["title"] == feed.evidence[0]["title"] if sec else True
        if sec:
            # The resolver's response need not be the last complete directory
            # in the writer's snapshot. A later removal can also affect peers.
            if final and matching and coverage <= start and at >= iso(feed.fetched_at):
                removed = {r["accession"] for r in hits} - {r["accession"] for r in prior}
                if removed:
                    dispute.add("窗口内已见申报从官方索引消失", did)
                    affected.update(removed)
            for row in prior:
                number, accepted = row["accession"], row["at"]
                identity = row["form"], accepted
                if seen.setdefault(number, identity) != identity:
                    dispute.add("同一申报编号的表单或接收时间发生变化", did)
                    affected.add(number)
                if matching and start <= accepted < end:
                    proofs[number].add((did, accepted))
                    if number not in current:
                        dispute.add("窗口内已见申报从官方索引消失", did)
                        affected.add(number)
        elif versions:
            if any(v in versions and versions[v] != when for v, when in _versions(prior).items()):
                dispute.add("同版本首次上传时间变化，须核查撤回或重传", did)
        if not final or not matching:
            continue
        earlier = next((r["at"] for r in prior if start <= r["at"] < end), None)
        if earlier is None and (not coverage or coverage > start):
            continue  # A partial history cannot establish a negative.
        if earlier != first:
            dispute.add("截止后收录快照的结果或最早可知时刻不一致", did)
    for number in affected:
        dispute.acceptances.update(proofs[number])
    return dispute
