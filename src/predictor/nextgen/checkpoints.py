"""A read-only view of unanswered evaluation questions before adjudication.

No probability is substituted here. Only the scoring module can apply the
registered fallback, after the independent verifier supplies a usable label.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import timedelta

from . import science
from .common import instant, iso
from .db import InvalidLedger, Ledger, Tx
from .events import calendar_change
from .metrics import EvaluationPlan, select_versions

LEADS = {"30d": 30, "7d": 7, "1d": 1}


def _holds(t: Tx, view) -> dict[str, list[str]]:
    stamp = iso(view.now)
    blocks = defaultdict(list)
    for qid in view.disputed:
        blocks[qid].append("disputed")
    for item in t.all(
        """SELECT DISTINCT question_id FROM adjudications
           WHERE status='review' AND created_at<=?""",
        [stamp],
    ):
        if item["question_id"] not in blocks:
            blocks[item["question_id"]].append("review")
    for item in t.all(
        "SELECT detail FROM artifacts WHERE kind='observed_window' AND created_at<=?", [stamp]
    ):
        info = json.loads(item["detail"])
        qid = info["question_id"]
        if qid in view.rule_hashes:
            if info["rule_hash"] != view.rule_hashes[qid]:
                raise InvalidLedger("提前观测记录与问题判据不符")
            blocks[qid].append("observed")
    for qid in science._calendar_reviews(t, view.now):
        if qid in view.questions:
            question = t.one("SELECT id,adapter,rule_json FROM questions WHERE id=?", [qid])
            if calendar_change(t, question, stamp, historical=True):
                blocks[qid].append("calendar")
    return blocks


def snapshot(t: Tx, view, horizon: str) -> dict:
    if horizon not in LEADS:
        raise ValueError("仅核对 30d、7d、1d 固定提前量")
    lead = timedelta(days=LEADS[horizon])
    now = view.now
    holds = _holds(t, view)
    # The market trial owns its clock, even when its question belongs to an earlier
    # original panel. Never transfer the question to a newer overlapping trial.
    open_markets = {
        w["id"]
        for w in view.windows.values()
        if "market" in w.get("secondary", {})
        and horizon == w["plan"]["horizon"]
        and now < instant(w["test_at"])
    }
    market_windows = {
        qid: owner
        for qid, owner in view.market_windows.items()
        if owner in open_markets and qid not in view.exposed_at_registration
    }
    pending = defaultdict(list)
    groups = defaultdict(list)
    for qid, q in view.questions.items():
        if q.cohort == "benchmark" and q.registered_at < now:
            source = view.memberships[qid]
            if view.windows[source].get("secondary") and qid in view.exposed_at_registration:
                continue
            pending[source].append(q)
    for f in view.forecasts:
        if f.issued_at <= now and f.arm in ("official", "baseline", "zero_shot", "market"):
            if f.group_id in view.blind_exclusions:
                f = replace(f, eligible=False, blind=False)
            groups[f.question_id].append(f)
    windows, rows = [], []
    closed = 0
    for w in view.windows.values():
        if w["cohort"] != "benchmark":
            continue
        stop = instant(w["test_at"])
        members = pending[w["id"]]
        primary_closed = stop <= now
        if primary_closed:
            closed += 1
            members = [q for q in members if q.question_id in market_windows]
            if not members:
                continue
        spec = w["plan"]
        plan = EvaluationPlan(
            w["id"],
            instant(w["registered_at"]),
            stop,
            "benchmark",
            arm=spec["arm"],
            reference=spec["reference"],
            horizon=horizon,
            strict_blind=spec["strict_blind"],
            arm_version=spec["policy"],
        )
        batch = []
        counts = Counter()
        for q in members:
            qid = q.question_id
            market_window = market_windows.get(qid)
            cutoff = q.closes_at - lead
            if q.closes_at > stop:
                counts["due_after_test"] += 1
                continue
            if cutoff < q.registered_at:
                counts["too_short"] += 1
                continue
            if qid in view.voided:
                counts["void"] += 1
                continue
            if q.scorable(now):
                counts["verified"] += 1
                continue

            visible = sorted(groups[qid], key=lambda f: (f.issued_at, f.group_id))
            known = view.verified_events.get(q.event_id)
            choice = select_versions(plan, q, visible, horizon, lead, known)
            vetoes = list(holds[qid])
            if choice.timing_vetoes or (known is not None and known <= cutoff):
                vetoes.append("event_clock")
            exposure = view.prior_events.get(q.event_id)
            if exposure is not None and exposure <= max(
                q.registered_at,
                choice.terminal.issued_at if choice.terminal else q.registered_at,
                choice.reference_issued or q.registered_at,
            ):
                vetoes.append("prior_exposure")
            gid = choice.source.group_id if choice.source else None

            def paired(arm):
                # Only auxiliary tests that really registered this question.
                # A visible later market quote cannot change the independent pick.
                if horizon != spec["horizon"]:
                    return None
                if arm == "zero_shot" and arm not in w.get("secondary", {}):
                    return None
                if arm == "market" and not market_window:
                    return None
                other = select_versions(
                    replace(plan, reference=arm), q, visible, horizon, lead, known
                )
                return bool(
                    not vetoes
                    and other.answer
                    and other.reference
                    and other.answer.group_id == gid == other.reference.group_id
                    and science._reference_eligible(view, other.reference)
                )

            physical, adapter = view.identities.original(q)
            batch.append(
                dict(
                    question_id=qid,
                    event_id=physical,
                    domain=q.domain,
                    adapter=adapter,
                    window_id=market_window if primary_closed else w["id"],
                    source_window_id=w["id"],
                    market_window_id=market_window,
                    deadline=iso(q.closes_at),
                    cutoff=iso(cutoff),
                    locked=now >= cutoff,
                    status=choice.status,
                    group_id=gid,
                    freeze_id=gid if gid in view.studies else None,
                    issued_at=iso(choice.answer.issued_at) if choice.answer else None,
                    baseline_pair=None
                    if primary_closed
                    else bool(not vetoes and choice.answer and choice.reference),
                    zero_shot_pair=paired("zero_shot"),
                    market_pair=paired("market"),
                    holds=vetoes,
                )
            )
        rows.extend(batch)
        if primary_closed:
            continue
        next_at = min(
            (r["cutoff"] for r in batch if not r["locked"] and not r["holds"]), default=None
        )
        windows.append(
            dict(
                id=w["id"],
                selection=spec["selection"],
                test_at=w["test_at"],
                registered=len(members),
                too_short=counts["too_short"],
                due_after_test=counts["due_after_test"],
                void=counts["void"],
                verified=counts["verified"],
                pending=len(batch),
                pending_events=len({view.questions[r["question_id"]].event_id for r in batch}),
                held=sum(bool(r["holds"]) for r in batch),
                locked=sum(r["locked"] for r in batch),
                locked_pairs=sum(r["locked"] and r["baseline_pair"] for r in batch),
                provisional_pairs=sum(not r["locked"] and r["baseline_pair"] for r in batch),
                next_at=next_at,
            )
        )
    # Auxiliary-only rows must not increase the extension's primary or zero-shot denominator.
    market_pending = Counter(r["market_window_id"] for r in rows if r["market_window_id"])
    market_pairs = Counter(r["market_window_id"] for r in rows if r["locked"] and r["market_pair"])
    for window in windows:
        if window["id"] in open_markets:
            window["market_pending"] = market_pending[window["id"]]
            window["market_locked_pairs"] = market_pairs[window["id"]]
    return dict(
        horizon=horizon,
        as_of=iso(now),
        can_claim=False,
        closed_windows=closed,
        windows=windows,
        rows=sorted(rows, key=lambda r: (r["cutoff"], r["question_id"])),
        note="仅列在途独立评测题。截面已过只表示不能再补发。提前公开、冲突或撤销仍可能影响资格。未决题不填结果、不计分。辅助配对为空表示不在预登记范围。",
    )


def overview(t: Tx, view, horizon: str) -> dict | None:
    """Keep the dashboard small even when several annual windows overlap."""
    if horizon not in LEADS:
        return None
    result = snapshot(t, view, horizon)
    if horizon == "7d":
        from .feasibility import open_summary

        result["readiness"] = open_summary(t, view, result)
    rows = result.pop("rows")
    recent = [r for r in rows if r["locked"]]
    upcoming = [r for r in rows if not r["locked"] and not r["holds"]]
    return {**result, "recent": recent[-5:][::-1], "upcoming": upcoming[:5]}


def report(db: Ledger, horizon: str = "7d") -> dict:
    with db.tx() as t:
        return snapshot(t, science._load(t, instant(db.now()), "benchmark"), horizon)
