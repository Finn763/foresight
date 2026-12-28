"""只用合成 UTC 时钟检查登记日历、实际签发、跨队列公开和核验。"""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen import metrics as m

START = datetime(2040, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
TICK = timedelta(microseconds=1)
ISSUE = START + 3 * DAY
PUBLIC = ISSUE + 7 * DAY
TEST = START + 365 * DAY
Q = m.Question(
    "q",
    "event",
    "tech",
    "benchmark",
    START + DAY,
    START + 12 * DAY,
    1,
    START + 14 * DAY,
    True,
    START + 12 * DAY,
)
PLAN = m.EvaluationPlan(
    "annual",
    START,
    TEST,
    "benchmark",
    question_ids=("q",),
    training_event_ids=(),
    strict_blind=True,
    trial_index=1,
)


def forecast(arm="official", p=0.8, *, group="chosen", issued=ISSUE, **kwargs):
    return m.Forecast(
        "q",
        group,
        arm,
        issued,
        p,
        blind=arm not in ("market", "blend"),
        cutoff_at=issued - timedelta(minutes=1),
        method_version="v1",
        **kwargs,
    )


def evaluate(rows, public, *, plan=PLAN, questions=(Q,)):
    return m.evaluate(plan, questions, rows, as_of=TEST + DAY, prior_events={Q.event_id: public})


@pytest.mark.parametrize("offset", [-TICK, timedelta(), TICK])
def test_cross_question_lead_vetoes_the_selected_group_without_rewinding(offset):
    rows = [
        forecast(arm, p, group=group, issued=issued)
        for arm, p in (("official", 0.8), ("baseline", 0.2))
        for group, issued in (("old", ISSUE - DAY), ("chosen", ISSUE + offset))
    ]
    result = evaluate(reversed(rows), PUBLIC)
    (row,) = result["primary_rows"]
    ok = offset <= timedelta()
    assert row["group_id"] == "chosen"
    assert row["status"] == ("answered" if ok else "disqualified")
    assert row["p"] == (0.8 if ok else 0.5)
    assert result["horizons"]["first"]["answered"]["n"] == 1
    for report in (result["primary"], result["domains"]["tech"], result["rolling"][0]):
        assert report["eligible"] == report["service"]["n"] == 1
        assert report["service"]["brier"] == pytest.approx(0.04 if ok else 0.25)
        assert report["answered"]["n"] == report["oos"]["n"] == int(ok)
        assert report["paired"]["n"] == report["service_paired"]["n"] == int(ok)
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("arm", ["market", "blend"])
def test_quote_needs_its_own_full_lead_even_inside_permitted_skew(arm):
    own = forecast()
    quote = replace(forecast(arm, 0.2), issued_at=ISSUE + TICK)
    plan = replace(PLAN, reference=arm)
    exact = evaluate([own, quote], PUBLIC + TICK, plan=plan)
    assert exact["primary"]["paired"]["n"] == 1
    short = evaluate([own, quote], PUBLIC, plan=plan)
    assert short["primary"]["answered"]["n"] == short["primary"]["oos"]["n"] == 1
    assert short["primary"]["paired"]["n"] == short["primary"]["service_paired"]["n"] == 0
    assert short["primary_rows"][0]["ref"] is None
    assert short["primary_rows"][0]["selected_reference_issued_at"] == quote.issued_at.isoformat()
    assert short["primary_rows"][0]["reference_issued_at"] is None
    assert short["primary_rows"][0]["timing_vetoes"] == [arm]
    assert short["timing_sensitivity"]["public_days"] == 0


def test_early_sibling_cannot_remove_an_enrolled_question_or_supply_a_late_baseline():
    silent = replace(Q, question_id="silent")
    pending = replace(Q, question_id="pending", verified=False, outcome=None, resolved_at=None)
    plan = replace(PLAN, question_ids=("q", "silent", "pending"), fallback=0.3)
    rows = [forecast(), replace(forecast("baseline", 0.1), question_id="silent")]
    report = evaluate(
        rows, Q.registered_at + 7 * DAY - TICK, plan=plan, questions=(Q, silent, pending)
    )
    p = report["primary"]
    assert report["registered"] == p["eligible"] == 3
    assert p["pending"] == 1 and p["missing"] == p["disqualified"] == 1
    assert p["service"]["n"] == p["substituted"] == 2
    assert p["service"]["brier"] == pytest.approx(0.49)
    assert p["service_paired"]["n"] == p["answered"]["n"] == 0
    assert not report["can_claim"]


@pytest.mark.parametrize("horizon", ["first", "7d", "final"])
def test_nonterminal_attempts_do_not_change_refusal_comparator_or_hide_costs(horizon):
    refusal = forecast(p=None, refused=True, cost=0.25)
    ref = forecast("baseline", 0.95, cost=0.05)
    before = forecast(p=None, group="before", issued=ISSUE - DAY, cost=0.1)
    after = forecast(p=None, group="after", issued=ISSUE + DAY, cost=0.2)
    other = forecast("baseline", 0.1, group="after", issued=ISSUE + DAY, cost=0.01)
    report = evaluate(
        [other, after, ref, before, refusal], PUBLIC + DAY, plan=replace(PLAN, horizon=horizon)
    )
    (row,) = report["primary_rows"]
    assert row["status"] == "refused" and row["group_id"] == refusal.group_id
    assert row["cutoff_at"] == refusal.cutoff.isoformat()
    assert row["selected_issued_at"] == ISSUE.isoformat() and row["issued_at"] is None
    assert row["reference_issued_at"] == ISSUE.isoformat()
    assert row["ref"] == 0.95 and row["gain"] == pytest.approx(-0.2475)
    assert report["primary"]["paired"]["n"] == 0
    assert report["primary"]["service_paired"]["n"] == 1
    if horizon == "7d":
        assert row["cost"] == pytest.approx(0.55)
        assert row["ref_cost"] == pytest.approx(0.06)


@pytest.mark.parametrize("eligible", [True, False])
def test_an_unrelated_reference_cannot_fill_a_refusal_after_a_failed_attempt(eligible):
    refusal = forecast(p=None, refused=True)
    retry = forecast(p=None, group="retry", issued=ISSUE + DAY, eligible=eligible)
    ref = forecast("baseline", 0.2, group="retry", issued=ISSUE + DAY)
    result = evaluate([refusal, retry, ref], PUBLIC + DAY)
    assert result["primary"]["refused"] == 1
    assert result["primary"]["service_paired"]["n"] == 0


def test_a_denied_clock_is_auditable_and_still_purges_exposure_from_oos():
    sibling = replace(Q, question_id="b", domain="macro")
    later = replace(Q, closes_at=START + 20 * DAY, known_at=None, resolved_at=START + 21 * DAY)
    plan = replace(PLAN, question_ids=("q", "b"))
    early = replace(forecast(issued=ISSUE - DAY), question_id="b")
    old = forecast(group="old")
    late = forecast(issued=PUBLIC)
    control = evaluate([early, old], PUBLIC, plan=plan, questions=(later, sibling))
    assert control["primary"]["answered"]["n"] == control["primary"]["oos"]["n"] == 2
    result = evaluate([early, old, late], PUBLIC, plan=plan, questions=(later, sibling))
    assert result["primary"]["answered"]["n"] == 1
    assert result["primary"]["oos"]["n"] == result["domains"]["macro"]["oos"]["n"] == 0
    _, row = result["primary_rows"]
    assert row["group_id"] == late.group_id
    assert row["issued_at"] is None
    assert row["selected_issued_at"] == row["event_known_at"] == PUBLIC.isoformat()
    assert row["timing_vetoes"] == ["official"]


def test_only_event_clocks_verified_by_the_test_date_can_shorten_lead():
    sibling = replace(
        Q, question_id="outside", cohort="user", known_at=PUBLIC - TICK, resolved_at=TEST
    )
    rows = [forecast(), forecast("baseline", 0.3)]
    control = evaluate(rows, PUBLIC)
    for excluded in (
        replace(sibling, cohort="replay"),
        replace(sibling, resolved_at=TEST + TICK),
        replace(sibling, verified=False, outcome=None, resolved_at=None),
    ):
        assert evaluate(rows, PUBLIC, questions=(Q, excluded)) == control
    for observed in (sibling, replace(sibling, verified=False, outcome=None)):
        report = evaluate(rows, PUBLIC, questions=(Q, observed))
        assert report["primary"]["disqualified"] == 1
        assert report["primary"]["service"]["n"] == 1
        assert report["primary"]["oos"]["n"] == 0


@pytest.mark.parametrize("days", [1, 7, 30])
def test_actual_lead_is_checked_against_both_clocks_for_each_registered_horizon(days):
    release = ISSUE + days * DAY
    q = replace(Q, closes_at=release + DAY, known_at=release, resolved_at=release + 2 * DAY)
    plan = replace(PLAN, horizon=f"{days}d")
    exact = evaluate([forecast()], release, questions=(q,), plan=plan)
    assert exact["primary"]["answered"]["n"] == 1
    for own, event in ((release - TICK, release), (release, release - TICK)):
        result = evaluate([forecast()], event, questions=(replace(q, known_at=own),), plan=plan)
        assert result["primary"]["disqualified"] == 1
        assert result["primary_rows"][0]["event_known_at"] == (release - TICK).isoformat()


def test_refusal_does_not_reinstate_an_older_comparator_when_last_receipt_fails_lead():
    rows = [
        forecast(arm, p, group=group, issued=issued, refused=p is None)
        for arm, p in (("official", None), ("baseline", 0.2))
        for group, issued in (("old", ISSUE - DAY), ("last", ISSUE + TICK))
    ]
    result = evaluate(rows, PUBLIC)
    (row,) = result["primary_rows"]
    assert row["group_id"] == "last" and row["ref"] is None
    assert row["timing_vetoes"] == ["official", "baseline"]
    assert result["primary"]["service"]["brier"] == 0.25
    assert result["primary"]["service_paired"]["n"] == 0
    assert result["horizons"]["first"]["service_paired"]["n"] == 1


def test_public_day_uses_earliest_event_disclosure_even_outside_the_paired_roster():
    second = replace(
        Q, question_id="b", event_id="another", closes_at=START + 13 * DAY, known_at=PUBLIC
    )
    outside = replace(Q, question_id="outside", cohort="autonomous", known_at=PUBLIC)
    rows = [
        replace(forecast(arm, p), question_id=qid)
        for qid in ("q", "b")
        for arm, p in (("official", 0.6), ("baseline", 0.4))
    ]
    plan = replace(PLAN, question_ids=("q", "b"))
    result = m.evaluate(plan, [Q, second, outside], rows, as_of=TEST)
    timing = result["timing_sensitivity"]
    assert result["primary"]["paired"]["events"] == 2
    assert timing["scheduled_day"]["events"] == 2
    assert timing["public_days"] == timing["public_day"]["events"] == 1
    assert timing["public_day"]["gain"] == pytest.approx(0.2)
    assert timing["public_day"]["alpha"] == 0.025


def test_timing_sensitivity_merges_thresholds_before_grouping_first_public_days():
    early = replace(Q, question_id="early", known_at=PUBLIC)
    other = replace(early, question_id="other", event_id="another")
    timing = m.timing_sensitivity(
        [(Q, ISSUE, 0.8), (early, ISSUE, 0.4), (other, ISSUE, -0.2)],
        alpha=0.025,
        min_gain=0.015,
    )
    assert timing["public_days"] == timing["public_day"]["events"] == 1
    assert timing["public_day"]["gain"] == pytest.approx(0.2)


@pytest.mark.parametrize("offset, oos", [(-TICK, 0), (timedelta(), 0), (TICK, 1)])
def test_withdrawn_publication_affects_exposure_without_revoking_a_valid_answer(offset, oos):
    withdrawn = replace(
        Q,
        question_id="withdrawn",
        cohort="user",
        known_at=ISSUE + offset,
        verified=False,
        outcome=None,
    )
    rows = [forecast(), forecast("baseline", 0.2)]
    result = m.evaluate(PLAN, [Q, withdrawn], rows, as_of=TEST)
    p = result["primary"]
    assert p["service"]["n"] == p["answered"]["n"] == p["paired"]["n"] == 1
    assert p["service"]["brier"] == pytest.approx(0.04)
    assert p["oos"]["n"] == p["oos_paired"]["n"] == oos
    assert result["primary_rows"][0]["event_known_at"] == Q.known_at.isoformat()
    assert result["primary_rows"][0]["event_exposed_at"] == withdrawn.known_at.isoformat()
    ledger = m.evaluate(
        PLAN,
        [Q],
        rows,
        as_of=TEST,
        prior_events={Q.event_id: withdrawn.known_at},
        verified_events={Q.event_id: Q.known_at},
    )
    assert ledger == result


def test_withdrawn_earliest_record_cannot_hide_another_valid_short_lead():
    rows = [forecast(), forecast("baseline", 0.2)]
    historical = {Q.event_id: ISSUE - TICK}
    valid = {Q.event_id: PUBLIC - TICK}
    report = m.evaluate(
        PLAN,
        [Q],
        rows,
        as_of=TEST,
        prior_events=historical,
        verified_events=valid,
    )
    assert report["primary"]["disqualified"] == report["primary"]["service"]["n"] == 1
    assert report["primary"]["oos"]["n"] == report["primary"]["paired"]["n"] == 0
    assert report["primary_rows"][0]["event_known_at"] == (PUBLIC - TICK).isoformat()
    assert report["primary_rows"][0]["timing_vetoes"] == ["official", "baseline"]


def test_empty_verified_map_preserves_local_truth_and_purges_exposed_cluster_only():
    sibling = replace(Q, question_id="b", domain="macro")
    independent = replace(Q, question_id="c", event_id="other")
    plan = replace(PLAN, question_ids=("q", "b", "c"))
    rows = [
        replace(forecast(arm, p, issued=when), question_id=qid)
        for qid, when in (("q", ISSUE), ("b", ISSUE - DAY), ("c", ISSUE))
        for arm, p in (("official", 0.8), ("baseline", 0.2))
    ]
    report = m.evaluate(
        plan,
        [Q, sibling, independent],
        rows,
        as_of=TEST,
        prior_events={Q.event_id: ISSUE},
        verified_events={},
    )
    p = report["primary"]
    assert p["service"]["n"] == p["answered"]["n"] == p["paired"]["n"] == 3
    assert p["oos"]["n"] == p["oos_paired"]["n"] == 1
    assert report["domains"]["macro"]["oos"]["n"] == 0
    assert report["timing_sensitivity"]["public_days"] == 1
    assert {row["event_known_at"] for row in report["primary_rows"]} == {Q.known_at.isoformat()}
