"""Receipt visibility and attribution on a disposable SQLite ledger."""

from datetime import timedelta

import httpx
import pytest
import test_reported_cost_review as review
import test_science as rows
import test_science_safety as panel
import test_spending_boundary as spending

from predictor.nextgen import forecasting, models, science
from predictor.nextgen.common import dumps

db = spending.db
question = review.question


def _at(db, day):
    db.clock = lambda: rows.at(day)


def _enroll(db, *, freeze=True):
    with db.tx(write=True) as t:
        rows.enroll(t, "q", cohort="benchmark")
        if freeze:
            rows.freeze(t, "q", extra={"agent": 0.35, "zero_shot": 0.4})


def _charge(db, purpose, amount, status="metered", qid="q"):
    rid = models.reserve(db, 1000, purpose, "fixture", qid)
    if status:
        models.settle(db, rid, amount, status, {})
    return rid


def _report(db, **options):
    with db.tx(write=True) as t:
        rows.settle(t, "q")
    _at(db, 30)
    return science.report(db, "benchmark", "7d", **options)


def test_only_matching_expenses_replace_frozen_estimates_and_obey_horizon(db):
    _enroll(db)
    _at(db, 2)
    _charge(db, "plan", 120)
    _charge(db, "zero_shot", 40)
    _charge(db, "discover", 500)
    _charge(db, "discovery", 500, qid=None)
    _charge(db, "ablation", 500)
    _at(db, 14)  # Exactly seven days before the registered close.
    _charge(db, "synthesis", 70, "invalid")
    _at(db, 15)
    _charge(db, "plan", 0, "unknown")
    report = _report(db, reference="zero_shot")
    assert report["horizons"]["first"]["cost_per_question"] == pytest.approx(0.000120)
    assert report["horizons"]["final"]["cost_per_question"] is None
    assert report["primary"]["paired"]["extra_cost"] == pytest.approx(0.000150)
    agent = science.report(db, "benchmark", "7d", arm="agent")
    assert agent["primary"]["cost_per_question"] == pytest.approx(0.000190)
    assert models.budget(db)["uncertain"] == 1


def test_unanswered_expense_never_creates_a_prediction_or_a_comparator(db):
    _enroll(db, freeze=False)
    _at(db, 2)
    _charge(db, "plan", 71, "invalid")
    report = _report(db)
    primary = report["primary"]
    assert primary["missing"] == 1 and primary["refused"] == 0
    assert primary["answered"]["n"] == primary["service_paired"]["n"] == 0
    assert report["primary_rows"][0]["group_id"] is None
    assert primary["cost_per_question"] == pytest.approx(0.000071)


def test_first_service_comparison_stops_at_baseline_when_agent_never_answered(db):
    _enroll(db, freeze=False)
    with db.tx(write=True) as t:
        rows.freeze(t, "q")
    _at(db, 4)
    _charge(db, "plan", 71, "invalid")
    seven = _report(db, arm="agent")
    first = science.report(db, "benchmark", "first", arm="agent")
    assert first["primary"]["missing"] == 1
    assert first["primary"]["service_paired"]["n"] == 1
    assert seven["primary"]["cost_per_question"] == pytest.approx(0.000071)
    assert first["primary"]["service_paired"]["extra_cost"] is None


@pytest.mark.parametrize("pending", [False, True])
def test_confirmation_is_visible_only_at_its_own_clock_including_closed_annual_read(db, pending):
    _enroll(db)
    _at(db, 2)
    rid = _charge(db, "plan", 0, None if pending else "unknown")
    _at(db, 370)
    models.confirm_charge(db, rid, 37, evidence_sha256="1" * 64)
    before = _report(db)
    assert before["primary"]["cost_per_question"] is None
    _at(db, 370)
    current = science.report(db, "benchmark", "7d")
    assert current["annual"][0]["primary"]["cost_per_question"] is None
    assert current["primary"]["cost_per_question"] == pytest.approx(0.000037)
    assert current["primary"]["paired"]["gain"] == before["primary"]["paired"]["gain"]


def test_future_receipt_does_not_disclose_the_price_of_a_pending_attempt(db):
    _enroll(db)
    _at(db, 2)
    rid = _charge(db, "plan", 0, None)
    _at(db, 31)
    models.settle(db, rid, 42, "metered", {})
    assert _report(db)["primary"]["cost_per_question"] is None
    _at(db, 31)
    assert science.report(db, "benchmark")["primary"]["cost_per_question"] == 42 / models.SCALE


def test_same_tick_conflict_is_not_a_settled_amount_or_a_release_of_the_hold(db):
    _enroll(db)
    _at(db, 2)
    rid = _charge(db, "plan", 0, None)
    db.clock = lambda: rows.at(2) + timedelta(hours=1)
    models.confirm_charge(db, rid, 0, evidence_sha256="2" * 64)
    models.settle(db, rid, 0, "unknown", {})
    budget = models.budget(db)
    assert budget["blocked"] and budget["spent_micro"] == 1000
    assert _report(db)["primary"]["cost_per_question"] is None


def test_unsupported_old_usage_is_uncertain_even_if_its_status_says_metered(db):
    _enroll(db)
    _at(db, 2)
    rid = models.reserve(db, 1000, "plan", spending.FLASH, "q")
    with db.tx(write=True) as t:
        t.insert(
            "receipts",
            id="old",
            expense_id=rid,
            created_at=db.now(),
            status="metered",
            cost_micro=0,
            usage_json=dumps({"prompt_tokens": 1, "completion_tokens": 1}),
        )
    assert models.budget(db)["uncertain"] == 1
    assert _report(db)["primary"]["cost_per_question"] is None


def test_missing_blend_cannot_inherit_the_entire_research_budget(db):
    _enroll(db)
    _at(db, 2)
    _charge(db, "plan", 70)
    report = _report(db, arm="blend", reference="market")
    assert report["primary"]["missing"] == 1
    assert report["primary"]["cost_per_question"] is None


def test_delayed_blend_uses_its_own_source_freeze_and_excludes_intervening_work(db):
    qid, rule = panel._panel_question(db, "release", 1)
    _at(db, 2)
    _charge(db, "plan", 70, qid=qid)
    with db.tx(write=True) as t:
        rows.freeze(t, qid)
        panel._panel_quote(t, qid, rule, 3)
        mid = t.one("SELECT * FROM forecasts WHERE arm='market'")
        # Earlier writers left the copied cost of a blend at zero.
        t.insert("forecasts", **{**mid, "id": "pooled", "arm": "blend", "method": "blend@1"})
        panel._panel_settle(t, qid, rule)
    db.clock = lambda: rows.at(3) + timedelta(seconds=2)
    _charge(db, "synthesis", 90, "invalid", qid=qid)
    _at(db, 30)
    result = science.report(db, "benchmark", arm="blend", reference="official")
    (pair,) = result["primary_rows"]
    assert pair["ref_cost"] == 70 / models.SCALE
    assert pair["cost"] == pair["ref_cost"] and pair["extra_cost"] == 0


@pytest.mark.parametrize("unverified", [{"expense_id": "unbound"}, {"uncertain_micro": 75}])
def test_unverified_call_metadata_is_never_a_confirmed_legacy_cost(db, unverified):
    _enroll(db, freeze=False)
    _at(db, 2)
    with db.tx(write=True) as t:
        t.insert(
            "research",
            id="attempt",
            question_id="q",
            started_at=db.now(),
            cutoff=db.now(),
            finished_at=db.now(),
            reason="unavailable",
            decision="failed",
            plan="[]",
            strict_blind=1,
            record=dumps({"calls": [dict(purpose="plan", micro=100, **unverified)]}),
        )
    assert _report(db)["primary"]["cost_per_question"] is None


def test_confirmed_zero_and_unrelated_holds_do_not_suppress_a_known_price(db):
    _enroll(db)
    with db.tx(write=True) as t:
        rows.enroll(t, "other", cohort="autonomous")
    _at(db, 2)
    rid = _charge(db, "plan", 0, "unknown")
    models.confirm_charge(db, rid, 0, evidence_sha256="b" * 64)
    _charge(db, "discover", 0, "unknown")
    _charge(db, "plan", 0, "unknown", qid="other")
    _charge(db, "zero_shot", 0, "unknown")
    report = _report(db, reference="zero_shot")
    (row,) = report["primary_rows"]
    assert row["cost"] == 0 and row["ref_cost"] is None
    assert report["primary"]["paired"]["extra_cost"] is None
    assert report["primary"]["paired"]["gain"] is not None


def test_expenses_outside_the_registered_interval_do_not_enter_the_report(db):
    _enroll(db)
    _at(db, 0)
    _charge(db, "plan", 90)
    _at(db, 1)
    _charge(db, "plan", 80)
    _at(db, 21)
    _charge(db, "plan", 0, "unknown")
    result = _report(db)
    assert result["horizons"]["final"]["cost_per_question"] == 80 / models.SCALE


def test_new_freeze_only_copies_current_metered_calls_and_leaves_the_budget_hold(db, question):
    feeds, qid, _ = question
    client, _ = review.client_for(
        db,
        review.ZERO,
        review.REFUSE,
        review.ZERO,
        httpx.ConnectError("offline"),
        review.PLAN,
        review.FORECAST,
    )
    assert forecasting.issue(db, qid, feeds=feeds, client=client)["decision"] == "refuse"
    feeds.server_at += timedelta(days=1)
    issued = forecasting.issue(db, qid, feeds=feeds, client=client)
    with db.tx() as t:
        copies = {
            r["arm"]: r["cost_micro"]
            for r in t.all(
                "SELECT arm,cost_micro FROM forecasts WHERE freeze_id=?", [issued["freeze_id"]]
            )
        }
    assert copies["official"] == copies["agent"] == 240
    assert copies["zero_shot"] == 120
    budget = models.budget(db)
    assert budget["spent_micro"] == 360 + budget["uncertain_micro"] > 360
    review._finish(db, question)
    assert science.report(db, "benchmark")["primary"]["cost_per_question"] is None


@pytest.mark.parametrize(
    ("qid", "digest", "result", "pending"),
    [
        ("other", "a" * 64, "50", False),
        ("q", "bad", "50", False),
        ("q", "a" * 64, "false", False),
        ("q", "a" * 64, "50", True),
    ],
)
def test_ineligible_confirmation_cannot_price_a_charge(db, qid, digest, result, pending):
    _enroll(db)
    with db.tx(write=True) as t:
        rows.enroll(t, "other")
    _at(db, 2)
    rid = _charge(db, "plan", 0, None if pending else "unknown")
    if pending:
        # The writer rejects reconciliation while the request may still be in flight.
        db.clock = lambda: rows.at(2) + timedelta(minutes=59)
    else:
        _at(db, 4)
    with db.tx(write=True) as t:
        t.insert(
            "requests",
            id="confirm_" + rid,
            kind="charge_confirmation",
            fingerprint=digest,
            received_at=db.now(),
            question_id=qid,
            result=result,
        )
    assert _report(db)["primary"]["cost_per_question"] is None
