"""Identity, topic and impact graph. Text similarity suggests a match, never a fact."""

from __future__ import annotations

import json
import re
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import PROTOCOL, event_identity
from .common import COHORTS, DOMAINS, dumps, instant, iso, key, sha
from .db import Ledger, Tx
from .evidence import normal, readable
from .rules import Rule

PLAN = {
    "primary_metric": "brier",
    "horizon": "7d",
    "arm": "official",
    "reference": "baseline",
    "other_references": ["specialist", "zero_shot", "market"],
    "horizons": ["first", "30d", "7d", "1d", "final"],
    "min_gain": 0.015,
    "min_events": 300,
    "min_coverage": 0.95,
    "fallback": 0.5,
    "strict_blind": True,
    "test_days": 365,
    "cluster": "event_id",
    "alpha_family": 0.05,
    "protocol": PROTOCOL,
    "policy": "policy-v1",
    "initial": "specialist",
    "initial_calibration": "identity",
    "log_epsilon": 1e-9,
    "pairing": "same_question_and_freeze",
    "selection": "independent rotating panel v1",
    "price_horizon_days": 8,
    "quote_max_skew_seconds": 300,
    "quote_max_age_seconds": 90,
    "quote_max_spread": 0.12,
    "learning": "prospective paired trials only",
}


PANEL_PLAN = {**PLAN, "selection": "independent extension 2026-12-27"}


@dataclass(frozen=True)
class Identity:
    namespace: str
    external_id: str
    name: str
    aliases: tuple[str, ...] = ()

    def save(self, t: Tx, now: str) -> str:
        if not all(normal(x) for x in (self.namespace, self.external_id, self.name)):
            raise ValueError("missing entity identifiers")
        eid = key("ent", self.namespace, self.external_id)
        t.insert(
            "entities",
            id=eid,
            ignore=True,
            namespace=self.namespace,
            external_id=self.external_id,
            name=self.name,
            created_at=now,
        )
        for value in (self.name, self.external_id, *self.aliases):
            token = normal(value)
            if token:
                t.insert(
                    "aliases",
                    id=key("alias", eid, token),
                    ignore=True,
                    entity_id=eid,
                    alias=value,
                    normalized=token,
                )
        return eid


def identify(t: Tx, name: str, *, namespace: str | None = None) -> dict | None:
    query = "SELECT e.* FROM entities e JOIN aliases a ON e.id=a.entity_id WHERE a.normalized=?"
    rows = t.all(
        query + (" AND e.namespace=?" if namespace else ""),
        [normal(name)] + ([namespace] if namespace else []),
    )
    if any(row["namespace"] == "pypi" for row in rows):
        from .sources import DataError, project_name

        # The legacy index erases punctuation. Only verified external names establish identity.
        candidates = [row for row in rows if row["namespace"] == "pypi"]
        rows = [row for row in rows if row["namespace"] != "pypi"]
        try:
            wanted = project_name(name)
        except DataError:
            wanted = None
        matches = []
        for row in candidates:
            external = row["external_id"]
            try:
                if project_name(external) == wanted and row["id"] == key("ent", "pypi", external):
                    matches.append(row)
            except DataError:
                continue
        if matches:
            # Prefer the canonical row, otherwise return the earliest real registration.
            rows.append(
                min(matches, key=lambda r: (r["external_id"] != wanted, r["created_at"], r["id"]))
            )
    if len(rows) > 1:
        raise ValueError("ambiguous entity; use a verified registry identifier")
    return rows[0] if rows else None


def event(
    t: Tx,
    now: str,
    *,
    entity: Identity,
    subject_key: str,
    title: str,
    domain: str,
    summary: str,
    topics: list[str],
) -> str:
    if domain not in DOMAINS or not all(x.strip() for x in (title, subject_key, summary)):
        raise ValueError("incomplete event")
    eid = entity.save(t, now)
    event_id = key("ev", eid, subject_key)
    is_new = t.insert(
        "events",
        id=event_id,
        ignore=True,
        entity_id=eid,
        subject_key=subject_key,
        domain=domain,
        title=title,
        summary=summary,
        topics=dumps(sorted(set(topics))),
        created_at=now,
    )
    if is_new:
        timeline(t, event_id, now, "discovered", summary)
    elif t.scalar("SELECT domain FROM events WHERE id=?", [event_id]) != domain:
        raise ValueError("conflicting domain for registered event")
    return event_id


def timeline(
    t: Tx,
    event_id: str,
    now: str,
    kind: str,
    detail: str,
    evidence_id: str | None = None,
    *,
    unique: str | None = None,
) -> bool:
    return t.insert(
        "timeline",
        id=key("tl", event_id, kind, unique or detail, evidence_id),
        ignore=True,
        event_id=event_id,
        at=now,
        kind=kind,
        detail=detail,
        evidence_id=evidence_id,
    )


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-zA-Z0-9]{2,}|[\u3400-\u9fff]+", text.casefold())
    return {
        item
        for w in words
        for item in (
            list(w[i : i + 2] for i in range(len(w) - 1))
            if w[0] >= "\u3400" and len(w) > 1
            else [w]
        )
    }


def similar(
    t: Tx,
    text: str,
    *,
    as_of: datetime,
    domain: str | None = None,
    limit: int = 5,
    exclude: str | None = None,
    verified_only: bool = False,
) -> list[dict]:
    """Use only events and resolutions which had already become visible at the cutoff."""
    cutoff = iso(as_of)
    rows = t.all(
        """SELECT e.*, x.name FROM events e JOIN entities x ON x.id=e.entity_id
           WHERE e.created_at<=? AND (?=0 OR EXISTS (
              SELECT 1 FROM questions q JOIN resolutions r ON r.question_id=q.id
              WHERE q.event_id=e.id AND q.created_at<=? AND r.status='verified'
              AND r.verified_at<=? AND NOT EXISTS (
                SELECT 1 FROM exclusions z WHERE z.resolution_id=r.id AND z.created_at<=?
              ))) ORDER BY e.created_at DESC,e.id""",
        [cutoff, int(verified_only), cutoff, cutoff, cutoff],
    )
    terms = _tokens(text)
    identities = event_identity.read(t, cutoff)
    excluded = identities.event(exclude) if exclude else None
    ranked = []
    for row in rows:
        if identities.event(row["id"]) == excluded:
            continue
        bag = _tokens(" ".join((row["name"], row["title"], row["summary"], row["topics"])))
        score = len(bag & terms) / max(len(bag | terms), 1)
        if score > 0:
            ranked.append((score + (0.10 if row["domain"] == domain else 0), row))
    result = []
    seen = set()
    for score, row in sorted(ranked, key=lambda x: x[0], reverse=True):
        if len(result) >= limit:
            break
        cluster = identities.event(row["id"])
        if cluster in seen:
            continue
        seen.add(cluster)
        outcomes = t.all(
            """SELECT q.title,r.outcome,r.verified_at FROM questions q
                          JOIN resolutions r ON q.id=r.question_id
                          WHERE q.event_id=? AND q.created_at<=? AND r.status='verified' AND r.verified_at<=?
                          AND NOT EXISTS (SELECT 1 FROM exclusions x WHERE x.resolution_id=r.id AND x.created_at<=?)
                          ORDER BY r.verified_at,q.id LIMIT 5""",
            [row["id"], cutoff, cutoff, cutoff],
        )
        result.append(
            dict(
                id=row["id"],
                title=row["title"],
                domain=row["domain"],
                similarity=round(score, 4),
                results=outcomes,
            )
        )
    return result


def relate(
    t: Tx,
    now: str,
    upstream: str,
    downstream: str,
    kind: str,
    basis: str,
    invalidation: str,
    evidence_id: str,
    *,
    scope_id: str | None = None,
) -> str:
    proof = readable(t, evidence_id, instant(now), strict=False)
    if kind == "fact" and proof["trust"] not in ("official", "primary"):
        raise ValueError("unverified statements cannot establish factual relationships")
    if not basis.strip() or not invalidation.strip():
        raise ValueError("relationship requires evidence and an invalidation condition")
    rel = key("rel", upstream, downstream, kind, basis, invalidation, evidence_id)
    if scope_id:
        rel = key("bound_rel", rel, scope_id)
    if t.insert(
        "relationships",
        id=rel,
        ignore=True,
        upstream=upstream,
        downstream=downstream,
        kind=kind,
        basis=basis,
        invalidation=invalidation,
        evidence_id=evidence_id,
        created_at=now,
    ):
        timeline(t, downstream, now, "relationship", basis, evidence_id, unique=rel)
    return rel


def signal(
    t: Tx,
    now: str,
    event_id: str,
    reason: str,
    evidence_id: str | None,
    *,
    unique: str,
    include_source=True,
    exclude_question: str | None = None,
) -> list[str]:
    """A change enqueues research, never a numeric correction. Traversal terminates on cycles."""
    if evidence_id is not None and not t.scalar(
        """SELECT 1 FROM evidence WHERE id=? AND fetched_at<=? AND available_at<=?
           AND (published_at IS NULL OR published_at<=?)""",
        [evidence_id, now, now, now],
    ):
        raise ValueError("该触发证据在信号产生时尚不可得")
    from .connections import links

    queue = deque([(event_id, None)])
    seen = set()
    triggered = []
    while queue:
        current, target = queue.popleft()
        if (current, None) in seen or (current, target) in seen:
            continue
        seen.add((current, target))
        if include_source or current != event_id:
            for row in t.all(
                """SELECT q.id FROM questions q WHERE q.event_id=? AND q.deadline>? AND q.created_at<=?
                    AND NOT EXISTS (SELECT 1 FROM resolutions r WHERE r.question_id=q.id AND r.verified_at<=?)""",
                [current, now, now, now],
            ):
                if row["id"] == exclude_question or (target and row["id"] != target):
                    continue
                message = reason if current == event_id else f"关联事件 {event_id} 更新，需独立复核"
                if t.insert(
                    "signals",
                    id=key("sig", unique, row["id"]),
                    ignore=True,
                    question_id=row["id"],
                    reason=message,
                    evidence_id=evidence_id,
                    created_at=now,
                ):
                    triggered.append(row["id"])
        for rel in links(t, now, event_id=current, outbound=True):
            bound = rel.get("scope", {}).get("question_ids")
            if bound and target and target != bound[0]:
                continue
            queue.append((rel["downstream"], bound[1] if bound else None))
    return triggered


def invalidate(t: Tx, now: str, rel_id: str, reason: str, evidence_id: str) -> None:
    readable(t, evidence_id, instant(now), strict=False)
    if not reason.strip():
        raise ValueError("invalidation needs a reason")
    dest = t.scalar("SELECT downstream FROM relationships WHERE id=?", [rel_id])
    if not dest:
        raise KeyError(rel_id)
    if t.insert(
        "invalidations",
        id=key("invalid", rel_id),
        ignore=True,
        relationship_id=rel_id,
        reason=reason,
        evidence_id=evidence_id,
        created_at=now,
    ):
        timeline(t, dest, now, "invalidated", reason, evidence_id)
        signal(t, now, dest, "上游关系失效", evidence_id, unique=rel_id)


class AlreadyRevealed(ValueError):
    """A previous online verification rules out a new blind enrollment."""


def register(
    db: Ledger,
    event_id: str,
    rule: Rule,
    *,
    deadline: datetime,
    adapter: str,
    params: dict,
    cohort: str,
    tx: Tx | None = None,
) -> str:
    """Enroll before reasoning. The same objective contract cannot silently switch cohort or adapter."""
    if cohort not in COHORTS or cohort == "replay":
        raise ValueError("replays must use the isolated historical runner")
    if not adapter or not rule.exceptions:
        raise ValueError("missing official adapter or exception policy")
    end = iso(deadline)
    if instant(deadline) > rule.window_end:
        raise ValueError("forecast deadline after observation window")
    body = rule.model_dump(mode="json")
    full = dumps(body)
    digest = sha(full.encode())
    qid = key("q", event_identity.target(rule, body))
    with nullcontext(tx) if tx is not None else db.tx(write=True) as t:
        found = t.one("SELECT * FROM questions WHERE id=?", [qid])
        if found:
            if (
                found["rule_hash"],
                found["adapter"],
                found["params"],
                found["cohort"],
                found["event_id"],
                found["deadline"],
            ) != (digest, adapter, dumps(params), cohort, event_id, end):
                raise ValueError("frozen question conflict")
            return qid
        now = db.now()
        if now >= end:
            raise ValueError("cannot enroll a past question")
        # Keep retries idempotent. A withdrawal cannot undo exposure to a verified answer.
        if rule.metric == "stable_release" and event_identity.revealed(
            t, event_id, rule, adapter, cohort, now
        ):
            raise AlreadyRevealed("同一事件已揭晓，不能再次登记独立盲测")
        if cohort == "benchmark" and t.scalar(
            """SELECT 1 FROM questions q JOIN resolutions r ON r.question_id=q.id
               WHERE q.event_id=? AND q.cohort<>'replay' AND r.status='verified'
                 AND r.verified_at<=? LIMIT 1""",
            [event_id, now],
        ):
            raise AlreadyRevealed("同一事件已揭晓，不能再次登记独立盲测")
        chosen = (
            PANEL_PLAN
            if cohort == "benchmark" and params.get("panel") == PANEL_PLAN["selection"]
            else PLAN
        )
        plan = t.one(
            "SELECT * FROM cohorts WHERE cohort=? AND test_at>=? AND plan=? ORDER BY registered_at DESC LIMIT 1",
            [cohort, end, dumps(chosen)],
        )
        cid = plan["id"] if plan else key("cohort", cohort, now, chosen["selection"])
        if not plan:
            test_at = iso(instant(now) + timedelta(days=PLAN["test_days"]))
            t.insert(
                "cohorts",
                id=cid,
                cohort=cohort,
                registered_at=now,
                test_at=test_at,
                plan=dumps(chosen),
            )
        t.insert(
            "questions",
            id=qid,
            event_id=event_id,
            cohort=cohort,
            title=rule.claim,
            deadline=end,
            rule_json=full,
            rule_hash=digest,
            adapter=adapter,
            params=dumps(params),
            created_at=now,
        )
        t.insert(
            "registrations",
            id=key("reg", qid),
            question_id=qid,
            registered_at=now,
            protocol=PROTOCOL,
            plan=dumps({"cohort_id": cid, **chosen}),
            fallback=chosen["fallback"],
        )
        timeline(t, event_id, now, "registered", rule.claim, unique=qid)
        if cohort == "benchmark":
            from .ablations import isolated, nominate

            with isolated(t, "nominate", qid, now):
                nominate(t, now, qid=qid, event_id=event_id, deadline=end, rule=rule, params=params)
            from . import shadow

            with isolated(t, "nominate", qid, now, protocol=shadow.ID):
                shadow.enroll(t, qid, now, rule, params)
    return qid


def calendar_change(t: Tx, q: dict, now: str, *, historical=False) -> dict | None:
    """Do not infer an intraday publication clock from a vintage date."""
    if not q["adapter"].startswith("macro:"):
        return None
    warning = t.scalar(
        "SELECT detail FROM artifacts WHERE id=? AND kind='calendar_hold' AND created_at<=?",
        [key("hold", q["id"]), now],
    )
    if warning:
        hold = json.loads(warning)
        if hold["question_id"] != q["id"] or hold["rule_hash"] != sha(q["rule_json"].encode()):
            raise ValueError("独立日历核对与冻结判据不一致")
        return hold
    prefix = key("calq", q["id"]) + "."
    checks = t.all(
        """SELECT detail,created_at FROM artifacts WHERE kind='calendar_review'
                    AND id BETWEEN ? AND ? AND created_at<=? ORDER BY id DESC""",
        [prefix + "0" * 12, prefix + "9" * 12, now],
    )
    rule = json.loads(q["rule_json"])
    original = iso(rule["window_start" if rule["metric"] == "DFEDTARU" else "window_end"])
    for item in checks:
        data = json.loads(item["detail"])
        if data["question_id"] != q["id"]:
            raise ValueError("日历更新不属于当前题目")
        if data["value"] != original:
            return data
        if not historical:
            break
    return None


def question(db: Ledger, qid: str) -> tuple[dict, Rule, dict]:
    with db.tx() as t:
        row = t.one(
            """SELECT q.*,e.domain,e.title AS event_title FROM questions q
                       JOIN events e ON e.id=q.event_id WHERE q.id=?""",
            [qid],
        )
    if not row:
        raise KeyError("unknown question")
    if sha(row["rule_json"].encode()) != row["rule_hash"]:
        raise ValueError("altered resolution rules")
    return row, Rule.model_validate_json(row["rule_json"]), json.loads(row["params"])
