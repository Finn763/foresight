"""Read-only equivalence for PyPI registrations. Physical IDs still authenticate receipts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import batched
from types import MappingProxyType

from .common import key, sha
from .db import InvalidLedger, Tx
from .rules import Rule


def target(rule: Rule, body: dict) -> dict:
    """Original question key fields. Never substitute a canonical spelling when saving."""
    fields = {
        k: body[k]
        for k in (
            "subject",
            "metric",
            "measurement",
            "period",
            "region",
            "window_start",
            "window_end",
            "unit",
            "operator",
            "source",
            "revision_policy",
        )
    }
    fields["threshold"] = str(rule.threshold.normalize()) if rule.threshold is not None else None
    return fields


_OWNER = """
    SELECT e.id AS event_id,e.entity_id,e.domain,e.subject_key,x.namespace,x.external_id,
           e.created_at AS discovered,x.created_at AS identified
    FROM events e JOIN entities x ON x.id=e.entity_id
"""


def _project(row, rule: Rule, adapter: str, stamp: str) -> str:
    # Imported here because sources constructs events.Identity.
    from .observed_events import PYPI, bound, directory

    scope = directory(rule, adapter)
    if not (
        row
        and scope
        and scope[0] == PYPI
        and bound(scope, rule, adapter, row["domain"], row["entity_id"])
        and row["namespace"] == "pypi"
        and row["external_id"] == rule.subject
        and row["identified"] <= row["discovered"] <= stamp
        and rule.event_id
        and rule.event_id == row["subject_key"]
        and row["event_id"] == key("ev", row["entity_id"], row["subject_key"])
    ):
        raise InvalidLedger("PyPI 发行判据与原登记主体或事件周期不符")
    return scope[1]


def _releases(t: Tx, stamp: str, *, project=None, cycle=None, verification=False):
    """The spelling filter only narrows the scan. Authenticate both ends before grouping."""
    where = "q.cohort<>'replay' AND g.registered_at<=? AND lower(q.adapter) LIKE ?"
    args = [stamp, "tech:" + (project.replace("-", "%") if project is not None else "%")]
    if cycle is not None:
        where += " AND o.subject_key=?"
        args.append(cycle)
    # No projection is needed when all registered adapters already use canonical names.
    # Avoid reading and parsing the entire release history on every ordinary freeze.
    if project is None and not t.scalar(
        f"""SELECT 1 FROM questions q JOIN registrations g ON g.question_id=q.id
            WHERE {where} AND (q.adapter<>lower(q.adapter) OR q.adapter LIKE ?
                   OR q.adapter LIKE ? ESCAPE '!' OR q.adapter LIKE ?)
              AND q.rule_json LIKE ? LIMIT 1""",
        [*args, "%.%", "%!_%", "%--%", '%"stable_release"%'],
    ):
        return
    # Only registration needs the prior verification time. No verdict participates
    # in reconstruction of the equivalence classes or the ordering of assignments.
    prior = "NULL"
    if verification:
        prior = """(SELECT r.verified_at FROM resolutions r
                    WHERE r.question_id=q.id AND r.status='verified' AND r.verified_at<=?)"""
        args.insert(0, stamp)
    for row in t.all(
        f"""SELECT o.*,q.id AS qid,q.cohort,q.adapter,q.rule_hash,q.rule_json,q.created_at,
                   g.registered_at,{prior} AS verified_at
            FROM questions q JOIN registrations g ON g.question_id=q.id
            JOIN ({_OWNER}) o ON o.event_id=q.event_id
            WHERE {where} AND q.rule_json LIKE ?""",
        [*args, '%"stable_release"%'],
    ):
        if sha(row["rule_json"].encode()) != row["rule_hash"]:
            raise InvalidLedger("PyPI 判据摘要不符")
        try:
            rule = Rule.model_validate_json(row["rule_json"])
        except ValueError as exc:
            raise InvalidLedger("PyPI 发行判据无法验证") from exc
        if rule.metric != "stable_release":
            continue
        name = _project(row, rule, row["adapter"], row["created_at"])
        if row["created_at"] > row["registered_at"] or row["qid"] != key(
            "q", target(rule, rule.model_dump(mode="json"))
        ):
            raise InvalidLedger("PyPI 题号或登记时间与冻结判据不符")
        if project is None or project == name:
            yield row, rule, name


def revealed(t: Tx, event_id: str, rule: Rule, adapter: str, cohort: str, stamp: str) -> bool:
    """Keep qids separate. Guard equivalent contracts across cohorts and prior labels across windows."""
    owner = t.one(_OWNER + " WHERE e.id=?", [event_id])
    project = _project(owner, rule, adapter, stamp)
    contract = target(rule, rule.model_dump(mode="json"))
    for row, other, _ in _releases(t, stamp, project=project, verification=cohort == "benchmark"):
        if (
            cohort == "benchmark"
            and row["subject_key"] == rule.event_id
            and row["verified_at"]
            and row["verified_at"] <= stamp
        ):
            return True
        if row["cohort"] != cohort:
            previous = target(other, other.model_dump(mode="json"))
            previous.update(subject=rule.subject, source=rule.source)
            if previous == contract:
                raise ValueError("frozen question conflict")
    return False


@dataclass(frozen=True, slots=True)
class EventIndex:
    """Only changed IDs need entries. Use a stable key even before its spelling is enrolled."""

    aliases: Mapping[str, str]
    originals: Mapping[str, tuple[str, str]]
    sources: Mapping[str, str]

    def event(self, physical: str) -> str:
        return self.aliases.get(physical, physical)

    def original(self, question):
        return self.originals.get(question.question_id, (question.event_id, question.source_id))


EMPTY = EventIndex(MappingProxyType({}), MappingProxyType({}), MappingProxyType({}))


def read(t: Tx, stamp: str) -> EventIndex:
    aliases, originals, sources = {}, {}, {}
    for row, _, project in _releases(t, stamp):
        if project == row["external_id"]:
            continue
        physical = row["event_id"]
        canonical = key("ev", key("ent", "pypi", project), row["subject_key"])
        aliases[physical] = canonical
        originals[row["qid"]] = (physical, row["adapter"])
        sources[row["adapter"]] = "tech:" + project
    if not aliases:
        return EMPTY
    return EventIndex(
        MappingProxyType(aliases), MappingProxyType(originals), MappingProxyType(sources)
    )


def related(t: Tx, event_id: str, stamp: str) -> set[str]:
    """Physical IDs for live checks. Do not infer identity from a title or adapter alone."""
    from .sources import project_name

    row = t.one(_OWNER + " WHERE e.id=?", [event_id])
    if not row or row["namespace"] != "pypi":
        return {event_id}
    project = project_name(row["external_id"])
    ids = {
        r["event_id"] for r, _, _ in _releases(t, stamp, project=project, cycle=row["subject_key"])
    }
    return ids if event_id in ids else {event_id}


def first_assignment(t: Tx, ids: set[str], stamp: str, kind: str, protocol: str) -> str | None:
    """The first registration wins even when a later alias has a completed result."""
    earliest = None
    for group in batched(ids, 400):
        marks = ",".join("?" for _ in group)
        first = t.one(
            f"""SELECT id,created_at FROM artifacts WHERE id IN ({marks}) AND created_at<=?
                ORDER BY created_at,id LIMIT 1""",
            [*(key(kind, protocol, eid) for eid in group), stamp],
        )
        if first:
            candidate = first["created_at"], first["id"]
            if earliest is None or candidate < earliest:
                earliest = candidate
    return earliest[1] if earliest else None


def blocked(t: Tx, event_id: str, stamp: str, kind: str, protocol: str) -> bool:
    """An alias cannot hide a prior quote, verification (even withdrawn), or observation."""
    ids = related(t, event_id, stamp)
    if len(ids) > 1 and first_assignment(t, ids, stamp, kind, protocol) != key(
        kind, protocol, event_id
    ):
        return True
    for group in batched(ids, 400):
        marks = ",".join("?" for _ in group)
        rows = t.all(
            f"""SELECT q.id, r.id AS truth, m.freeze_id AS quote_id FROM questions q
                LEFT JOIN resolutions r ON r.question_id=q.id AND r.status='verified'
                LEFT JOIN freezes z ON z.question_id=q.id
                LEFT JOIN quotes m ON m.freeze_id=z.id
                WHERE q.event_id IN ({marks}) AND q.cohort<>'replay'""",
            group,
        )
        if any(r["truth"] or r["quote_id"] for r in rows):
            return True
        if kind != "method":
            continue
        for batch in batched({key("observed", r["id"]) for r in rows}, 400):
            params = ",".join("?" for _ in batch)
            if t.scalar(f"SELECT 1 FROM artifacts WHERE id IN ({params})", batch):
                return True
    return False


def first_entries(index: EventIndex, records: dict) -> set[str]:
    """Records are ordered by registration time then immutable ID, never by result."""
    selected = {}
    for aid, entry in records.items():
        selected.setdefault(index.event(entry["event_id"]), aid)
    return set(selected.values())
