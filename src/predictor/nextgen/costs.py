"""Question expenses visible to a report, independent of forecast eligibility."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING

from . import models
from .common import instant, iso
from .db import Tx
from .metrics import Arm, CostLookup

if TYPE_CHECKING:
    from .science import _Snapshot

# Only research work belongs to the service. Selection and auxiliary
# experiments still consume the global budget.
RESEARCH = frozenset(
    {
        "plan",
        "synthesis",
        "counterexample",
        "independent_review",
        "search",
        "fetch",
        "research",
        "refresh",
    }
)
SOURCE = {
    "official": "research",
    "agent": "research",
    "blend": "research",
    "zero_shot": "zero_shot",
}

_EXPENSES = """
    SELECT e.id,e.question_id,e.purpose,e.model,e.created_at AS started,
           r.id AS receipt_id,r.created_at AS finished,r.status,r.cost_micro,r.usage_json,
           m.created_at AS call_at,m.model AS actual,m.question_id AS call_qid,
           m.purpose AS call_purpose,a.result AS confirmed,a.received_at AS reconciled,
           a.question_id AS confirmed_qid,a.fingerprint AS proof
    FROM expenses e JOIN questions q ON q.id=e.question_id
    LEFT JOIN receipts r ON r.expense_id=e.id AND r.created_at<=?
    LEFT JOIN model_calls m ON m.expense_id=e.id AND m.created_at<=?
    LEFT JOIN requests a ON a.id='confirm_' || e.id AND a.kind='charge_confirmation'
                        AND a.received_at<=?
    WHERE e.created_at<=? AND q.cohort=?
"""


def recorded(calls: list[dict]) -> float | None:
    """Only self-contained older records can stand in for a missing ledger."""
    total = 0
    for call in calls:
        micro = call.get("micro")
        if (
            type(micro) is not int
            or micro < 0
            or call.get("expense_id")
            or call.get("expense_ids")
            or call.get("uncertain_micro")
        ):
            return None
        total += micro
    return total / models.SCALE


def read(t: Tx, snapshot: _Snapshot, cohort: str) -> CostLookup | None:
    """Read both clocks in one snapshot. Incur at reservation, resolve as of the report."""
    if not snapshot.questions:
        return None
    # A standalone SQLite evaluation snapshot may contain only the scoring tables.
    if not getattr(t, "pg", False) and not t.scalar(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='expenses'"
    ):
        return None
    stamp = iso(snapshot.now)
    conflicts = {
        r["id"]
        for r in t.all(
            "SELECT id FROM alerts WHERE title=? AND created_at<=?", [models._CONFLICT, stamp]
        )
    }
    history = defaultdict(list)
    for row in t.stream(_EXPENSES, [stamp, stamp, stamp, stamp, cohort]):
        q = snapshot.questions.get(row["question_id"])
        purpose = row["purpose"]
        if q is None or (purpose != "zero_shot" and purpose not in RESEARCH):
            continue
        started = instant(row["started"])
        if q.registered_at <= started < q.deadline:
            source = "zero_shot" if purpose == "zero_shot" else "research"
            history[q.question_id, source].append((started, models.reported_micro(row, conflicts)))
    if not history:
        return None

    # A blend uses the independent study sealed before the quote. Research
    # started while waiting for the quote belongs to a different publication.
    blends = defaultdict(list)
    for f in snapshot.forecasts:
        if f.arm == "blend":
            study = snapshot.studies[f.group_id]
            frozen = instant(study["frozen_at"])
            if (
                study["independent_qid"] == f.question_id
                and study["independent_at"] == study["frozen_at"]
                and frozen < f.issued_at
            ):
                blends[f.question_id].append((f.issued_at, frozen))

    def lookup(qid: str, arm: Arm, until: datetime, fallback: float | None) -> float | None:
        if arm not in SOURCE:
            return fallback
        if arm == "blend":
            frozen = max(
                (at for issued, at in blends.get(qid, ()) if issued <= until), default=None
            )
            if frozen is None:
                return fallback
            until = frozen
        # Frozen costs are copies of these charges. Older snapshots without
        # expenses still carry per-attempt amounts, including explicit zeroes.
        amounts = [micro for at, micro in history.get((qid, SOURCE[arm]), ()) if at <= until]
        if not amounts:
            return fallback
        return None if None in amounts else sum(amounts) / models.SCALE

    return lookup
