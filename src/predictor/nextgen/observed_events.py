"""Read-only vetoes from already checked live PyPI and EDGAR directories.

These receipts can stop a new issue. They never supply study inputs, attest
absence, or replace the independent post-window check.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import timedelta
from itertools import batched

from . import peer_release, polls
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .evidence import EvidenceStore
from .rules import Rule
from .sources import _distribution, project_name

PYPI = "pypi.org"
SEC = "data.sec.gov"
_PROJECT = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9_.-]{0,62}[a-zA-Z0-9])?")
_FILING = re.compile(r"corporate:([0-9]{10}):(1\.01|2\.01|2\.02|10-Q|10-K)")


def directory(rule: Rule, adapter: str) -> tuple[str, ...] | None:
    """Bind the registered adapter to its specific public projection."""
    if rule.measurement != "event" or rule.revision_policy != "final" or rule.unit != "次":
        return None
    if (
        rule.metric == "stable_release"
        and adapter == "tech:" + rule.subject
        and _PROJECT.fullmatch(rule.subject)
        and rule.source == f"https://pypi.org/pypi/{rule.subject}/json"
    ):
        return PYPI, project_name(rule.subject)
    if match := _FILING.fullmatch(adapter):
        cik, item = match.groups()
        name = item if item.startswith("10-") else f"8-K Item {item}"
        if (
            rule.source == f"https://data.sec.gov/submissions/CIK{cik}.json"
            and rule.metric == "SEC " + name
        ):
            return SEC, rule.source, f"SEC EDGAR · {rule.subject} · {name}"
    return None


def bound(scope, rule, adapter, domain, entity_id):
    """A matching URL alone does not identify the entity of the registered event."""
    if scope[0] == PYPI:
        return domain == "tech" and entity_id == key("ent", "pypi", rule.subject)
    return domain == "corporate" and entity_id == key("ent", "sec-cik", adapter.split(":")[1])


def _projection(doc: dict):
    if doc["source"] == SEC:
        return SEC, doc["url"], doc["title"]
    if doc["source"] == PYPI:
        url = re.fullmatch(r"https://pypi\.org/pypi/([^/]+)/json", doc["url"])
        title = re.fullmatch(r"PyPI · (\S+) (?:正式发行|同类项目正式发行核验)", doc["title"])
        if url and title and _PROJECT.fullmatch(url[1]) and _PROJECT.fullmatch(title[1]):
            if project_name(url[1]) == project_name(title[1]):
                return PYPI, project_name(url[1])
    return None


def _ordered(rows, identity):
    seen = set()
    previous = ""
    for row in rows:
        value, at = row[identity], row["at"]
        if value in seen or not previous < at == iso(at):
            return False
        seen.add(value)
        previous = at
    return True


def _release(project, doc, rows, binding):
    if binding is not None:
        files = binding["first_files"]
        if binding["project"] != project or len(files) != len(rows):
            return False
    fetched = instant(doc["fetched_at"])
    for row in rows:
        version = row["version"]
        if (
            set(row) != {"at", "version", "sha256"}
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            or not re.fullmatch("[0-9a-f]{64}", row["sha256"])
        ):
            return False
        if binding is None:
            continue  # Earlier facts-v1 snapshots kept the rows without first_files.
        file = files[version]
        item = dict(
            yanked=False,
            packagetype=file["kind"],
            filename=file["filename"],
            url=file["url"],
            size=file["size"],
            digests={"sha256": row["sha256"]},
            upload_time_iso_8601=row["at"],
        )
        if _distribution(project, version, item, fetched) != file:
            return False
    return True


def _filing(adapter, rows, binding):
    _, cik, item = adapter.split(":")
    form = item if item.startswith("10-") else "8-K"
    if binding is not None:
        start = binding["coverage_start"]
        if binding["cik"] != cik or not iso(start) == start <= rows[0]["at"]:
            return False
    for row in rows:
        number, at = row["accession"], row["at"]
        if (
            set(row) != {"accession", "at", "form", "item"}
            or (row["form"], row["item"]) != (form, item)
            or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", number)
        ):
            return False
        if binding is not None:
            category, accepted, items = binding["filings"][number]
            if (
                (category, accepted) != (form, at)
                or not isinstance(items, list)
                or (item not in items if form == "8-K" else items != [])
                or any(not re.fullmatch(r"[0-9]+\.[0-9]{2}", code) for code in items)
            ):
                return False
    return True


def authenticated(rule, adapter, doc, check, rows, stamp):
    """Recompute the parser signature and bind the retained rows to this channel."""
    scope = directory(rule, adapter)
    if not scope or _projection(doc) != scope or not isinstance(rows, list) or not rows:
        return False
    if scope[0] == PYPI and not doc["title"].endswith(" 正式发行"):
        return False
    try:
        meta = json.loads(doc["metadata"])
        attrs = {k: doc[k] for k in ("title", "summary", "url", "source", "published_at")}
        parser = {"parser": "facts-v1"}
        if "verification" in meta:
            parser["verification"] = meta["verification"]
            if not isinstance(meta["verification"], dict):
                return False
        attrs.update(metadata=parser, cites=[])
        signature = sha(dumps([attrs, doc["digest"], "official", "facts", "structured"]).encode())
        latest = doc["published_at"]
        source = check["source_date"]
        # The immutable local receipt and a dated positive row suffice for a veto.
        # HTTP Date, when present, has only whole-second precision.
        if (
            meta["parser"] != "facts-v1"
            or signature != check["snapshot"]
            or not latest == rows[-1]["at"] <= doc["available_at"] == doc["fetched_at"]
            or not doc["fetched_at"] <= check["checked_at"] <= stamp
            or not _ordered(rows, "version" if scope[0] == PYPI else "accession")
            or (
                source
                and (source > stamp or instant(latest) >= instant(source) + timedelta(seconds=1))
            )
        ):
            return False
        if scope[0] == PYPI:
            return _release(scope[1], doc, rows, meta.get("verification"))
        return _filing(adapter, rows, meta.get("verification"))
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return False


def _candidates(t, groups, since, stamp):
    # Bound the search by the earliest still-live window (ix_evidence_clock).
    # A deduplicated body may have many checks, including a later confirmation
    # after a sibling enrolled. Use the (evidence_id, checked_at) access path.
    scope = "e.source IN ('pypi.org','data.sec.gov')"
    params = [stamp, stamp, since, stamp, since]
    if len(groups) == 1:
        channel = next(iter(groups))
        if channel[0] == SEC:
            scope = "e.source='data.sec.gov' AND e.url=? AND e.title=?"
            params.extend(channel[1:])
        else:
            scope = "e.source='pypi.org' AND lower(e.url) LIKE ?"
            params.append("https://pypi.org/pypi/" + channel[1].replace("-", "%") + "/json")
    return t.all(
        f"""SELECT e.id,e.source,e.url,e.title,e.published_at,
                   (SELECT MAX(c.checked_at) FROM checks c
                    WHERE c.evidence_id=e.id AND c.checked_at BETWEEN e.fetched_at AND ?
                      AND (c.source_date IS NULL OR c.source_date BETWEEN substr(e.published_at,1,19) AND ?)
                   ) AS checked_at
            FROM evidence e WHERE e.fetched_at BETWEEN ? AND ? AND e.published_at>=?
              AND e.trust='official' AND e.isolation='structured' AND e.retention='facts'
              AND {scope} ORDER BY e.fetched_at,e.id""",
        params,
    )


def recorded(
    db: Ledger, t: Tx, windows, stamp: str, *, damaged: dict[str, str] | None = None
) -> dict[str, dict]:
    """Return one checked positive document per live question in the caller's snapshot."""
    groups = defaultdict(list)
    for q, rule in windows:
        if not q["registered_at"] <= stamp < q["deadline"]:
            continue
        start = iso(rule.window_start)
        if (
            start <= stamp
            and (scope := directory(rule, q["adapter"]))
            and bound(scope, rule, q["adapter"], q["domain"], q["entity_id"])
        ):
            groups[scope].append((q, rule, start))
    if not groups:
        return {}
    since = min(start for group in groups.values() for _, _, start in group)
    matches = {}
    for ref in _candidates(t, groups, since, stamp):
        if not ref["checked_at"]:
            continue
        # An open window ends after stamp. In a sorted directory with no future
        # entries, its last publication therefore suffices to test the left bound.
        targets = [
            (q, rule)
            for q, rule, start in groups.get(_projection(ref), ())
            if q["id"] not in matches
            and q["registered_at"] <= ref["checked_at"]
            and start <= ref["published_at"] < iso(rule.window_end)
        ]
        if not targets:
            continue
        try:
            doc, check = polls.source_receipt(t, ref["id"], ref["checked_at"])
            rows = json.loads(EvidenceStore(db).body(doc))
        except json.JSONDecodeError:
            continue  # A prose document cannot establish a directory event.
        except (InvalidLedger, OSError, UnicodeError):
            # A single missing object must not block scheduling for all domains.
            # Issuance always uses the strict path and fails closed on damage.
            if damaged is None:
                raise
            for target, _ in targets:
                damaged.setdefault(target["id"], ref["id"])
            continue
        q, rule = targets[0]
        if doc["source"] == PYPI and isinstance(rows, dict):
            # Peer validation dates the directory by coverage, not by the last
            # release. Only an actual first eligible upload can pause a window.
            if check["checked_at"] != ref["checked_at"]:
                continue
            try:
                entries = peer_release.archived_rows(doc, check, rows, stamp)
            except ValueError:
                continue
            for target, frozen in targets:
                if any(
                    frozen.window_start <= instant(item["at"]) < frozen.window_end
                    for item in entries
                ):
                    matches[target["id"]] = doc
            continue
        if check["checked_at"] == ref["checked_at"] and authenticated(
            rule, q["adapter"], doc, check, rows, stamp
        ):
            for target, _ in targets:
                matches[target["id"]] = doc
    return matches


def pending(
    db: Ledger, t: Tx, stamp: str, *, damaged: dict[str, str] | None = None
) -> dict[str, str]:
    """Find open questions with unannounced receipts in one read-only queue snapshot.

    Return question ID to evidence ID. A writer must call this under the same
    transaction lock that will be used to announce the hit.
    """
    rows = t.all(
        """SELECT q.id,q.adapter,q.deadline,q.rule_json,q.rule_hash,
                  e.domain,e.entity_id,r.registered_at FROM questions q
           JOIN registrations r ON r.question_id=q.id JOIN events e ON e.id=q.event_id
           WHERE q.deadline>? AND q.created_at<=r.registered_at AND r.registered_at<=?
             AND q.cohort<>'replay' AND e.domain IN ('tech','corporate')
             AND NOT EXISTS (SELECT 1 FROM resolutions z WHERE z.question_id=q.id)
           ORDER BY q.deadline,q.id""",
        [stamp, stamp],
    )
    candidates = {key("observed", row["id"]): row for row in rows}
    windows = []
    for ids in batched(candidates, 400):
        params = ",".join("?" for _ in ids)
        sql = f"SELECT id FROM artifacts WHERE id IN ({params}) AND kind='observed_window'"
        marked = {r["id"] for r in t.all(sql, ids)}
        for marker in ids:
            if marker in marked:
                continue
            row = candidates[marker]
            if row["rule_hash"] == sha(row["rule_json"].encode()):
                windows.append((row, Rule.model_validate_json(row["rule_json"])))
    matches = recorded(db, t, windows, stamp, damaged=damaged)
    return {qid: doc["id"] for qid, doc in matches.items()}
