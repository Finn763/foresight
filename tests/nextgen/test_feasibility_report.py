"""Prospective diagnostics can explain blockers, never conduct an extra test."""

from datetime import timedelta

import pytest
import test_science as samples
from test_science import at, enroll, freeze, settle

from predictor.nextgen import cli, feasibility, interaction, presentation, science
from predictor.nextgen.common import dumps, iso, key

db = samples.db


def _observe(t, qid, day):
    t.insert(
        "artifacts",
        id=key("observed", qid),
        kind="observed_window",
        created_at=iso(at(day)),
        detail=dumps(dict(question_id=qid, rule_hash="rule-" + qid, evidence_id="src")),
    )


def test_no_enrollment_is_distinct_from_a_failed_window(db):
    before = db.integrity()
    report = cli.execute(cli.parser().parse_args(["feasibility"]), db)
    assert report["diagnostic"] and not report["can_claim"]
    assert not report["can_promote"] and not report["windows"]
    assert report["calendar_example"]["conditional"]
    assert report["strategy_example"]["incumbent"] == "identity"
    assert db.integrity() == before


def test_counts_single_events_once_and_distinguishes_fit_from_verified(db):
    with db.tx(write=True) as t:
        for qid in ("one", "another"):
            enroll(t, qid, event="shared", cohort="benchmark", close=20)
            freeze(t, qid, day=3)
        enroll(t, "short", day=2, close=8, cohort="benchmark")
        enroll(t, "late", day=2, close=388, cohort="benchmark")
        enroll(t, "open", day=1, close=19, cohort="benchmark")
        enroll(t, "user", day=1, close=19, cohort="user")
    db.clock = lambda: at(14)
    before = db.integrity()
    report = feasibility.report(db)
    assert len(report["windows"]) == 1
    w = report["windows"][0]
    assert w["eligible"] == 3 and w["pending"] == 3 and w["registered_events"] == 2
    assert w["paired_events"] == w["verified"] == 0 and w["paired_gap"] == 300
    assert w["not_yet_registered_gap"] == 298 and not w["enrollment_closed"]
    assert w["locked_without_pair"] == 1
    assert w["excluded"]["too_short"] == 1 and w["excluded"]["due_after_test"] == 1
    assert w["conditions"]["events_at_gain_03"] == 1000
    assert w["conditions"]["gain_at_event_floor"] > 0.03
    assert w["conditions"]["calendar_days"] == 359
    assert w["conditions"]["days_at_gain_03"] == 1000
    assert w["trial_index"] == 1 and w["alpha"] == 0.025
    assert w["nominated_source"] == "baseline" and not w["official_can_claim"]
    assert db.integrity() == before


def test_first_seen_is_conditional_and_cannot_receive_a_label_in_advance(db):
    with db.tx(write=True) as t:
        enroll(t, "item", cohort="benchmark", close=20)
        freeze(t, "item", day=2)
        _observe(t, "item", 6)
        settle(t, "item", day=21, known=5)
    before = db.integrity()
    db.clock = lambda: at(6) - timedelta(microseconds=1)
    one = feasibility.report(db)
    assert one["windows"][0]["observed_before_cutoff"] == 0
    db.clock = lambda: at(6)
    report = feasibility.report(db)
    w = report["windows"][0]
    assert w["observed_before_cutoff"] == 1 and w["verified"] == 0
    assert w["excluded"]["early_outcome"] == 0
    row = report["pending"][0]
    assert row["issued_at"] == iso(at(2)) and row["minimum_public_at"] == iso(at(9))
    assert row["cutoff"] == iso(at(13)) and row["observed_at"] == iso(at(6))
    assert row["slack_seconds"] == 11 * 86400 and row["early_risk"]
    assert {"outcome", "loss", "brier", "score"}.isdisjoint(row)
    assert not report["can_claim"] and report["as_of"] == iso(at(6))
    db.clock = lambda: at(21)
    final = feasibility.report(db)
    w = final["windows"][0]
    assert not final["pending"] and w["verified"] == 1 and w["observed_before_cutoff"] == 0
    assert w["excluded"]["early_outcome"] == 1 and not w["official_can_claim"]
    assert db.integrity() == before


def test_same_clock_selected_and_no_retrospective_switch_to_more_favorable_issuance(db):
    with db.tx(write=True) as t:
        enroll(t, "item", cohort="benchmark", close=20)
        for day in (1, 13, 14):
            freeze(t, "item", day=day)
        _observe(t, "item", 14)
    db.clock = lambda: at(14)
    report = feasibility.report(db)
    row = report["pending"][0]
    assert row["frozen"] and row["issued_at"] == iso(at(13)) and row["slack_seconds"] == 0
    assert row["minimum_public_at"] == iso(at(20))
    assert row["early_risk"] and not report["windows"][0]["observed_before_cutoff"]
    assert report["windows"][0]["observed_within_lead"] == 1
    assert row["freeze_id"] == "f-item-13"


def test_closed_assessment_is_owned_by_its_original_clock(db):
    with db.tx(write=True) as t:
        enroll(t, "late", cohort="benchmark", close=360)
        freeze(t, "late", day=3)
        settle(t, "late", day=366, known=360)
    db.clock = lambda: at(365) - timedelta(days=6)
    assert feasibility.report(db)["windows"][0]["enrollment_closed"]
    db.clock = lambda: at(370)
    before = science.report(db, "benchmark", "7d")["annual"][0]
    w = feasibility.report(db)["windows"][0]
    assert w["test_closed"] and w["as_of"] == before["as_of"]
    assert w["verified"] == 0 and w["pending"] == 1 and not w["official_can_claim"]
    assert w["official_reasons"] == before["reasons"]
    assert w["closed_count_shortfall"]
    assert science.report(db, "benchmark", "7d")["annual"][0] == before


@pytest.mark.parametrize("horizon", ["first", "1d", "7d", "30d", "final"])
def test_only_registered_seven_day_diagnostics_surface_in_the_score_summary(db, horizon):
    with db.tx(write=True) as t:
        enroll(t, "item", cohort="benchmark", close=20)
        freeze(t, "item", day=2)
        _observe(t, "item", 6)
    db.clock = lambda: at(7)
    request = interaction.Request(action="performance", horizon=horizon)
    data = interaction.ask(db, request)
    if horizon != "7d":
        assert not data.get("readiness")
        return
    page = science.dashboard(db, "benchmark", "7d")["metrics"]
    assert data["readiness"] == page["checkpoints"]["readiness"]
    risk = data["readiness"][0]
    assert risk["observed_before_cutoff"] == 1 and risk["events_at_gain_03"] == 1000
    answer = presentation.grounded_answer(["performance"], [{"result": data}], "")
    assert "提前" in answer and "1000" in answer and "条件" in answer
    assert not interaction.ask(db, request.model_copy(update={"cohort": "autonomous"})).get(
        "readiness"
    )
