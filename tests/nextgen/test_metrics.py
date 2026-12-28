"""前瞻分数、分母与检验边界。"""

import json
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from predictor.nextgen import metrics as m

START = datetime(2026, 1, 1, tzinfo=UTC)


def at(day):
    return START + timedelta(days=day)


def test_binary_scores_and_reliability_are_not_confused_with_binned_brier():
    actual = m.score([(0.1, 0), (0.15, 1), (0.9, True), (1, 1)])
    assert actual["brier"] == pytest.approx(0.185625)
    assert actual["log_loss"] == pytest.approx(-math.log(0.9 * 0.15 * 0.9) / 4)
    assert actual["calibration"][0]["mean_p"] == pytest.approx(0.125)
    assert actual["calibration"][0]["observed"] == 0.5
    assert actual["calibration"][1]["n"] == 2
    assert actual["uncertainty"] == 0.1875
    assert actual["resolution"] == 0.0625
    assert actual["reliability"] == pytest.approx((0.375**2 + 0.05**2) / 2)
    assert actual["binning_residual"] == pytest.approx(-0.0109375)
    assert m.score([(0, True)])["log_loss"] == pytest.approx(-math.log(1e-9))
    assert m.score([])["brier"] is None
    json.dumps(m.score([]), allow_nan=False)


@pytest.mark.parametrize(
    "row", [(0.5, None), (0.5, 2), (True, 0), ("0.3", 1), (math.nan, 0), (1.1, 1)]
)
def test_no_silent_coercion_of_unverified_labels_or_malformed_probabilities(row):
    with pytest.raises(ValueError):
        m.score([row])


def test_cluster_test_cannot_be_gamed_by_duplicating_thresholds():
    a = m.clustered_test([("a", 0.8), ("b", -0.2)])
    b = m.clustered_test([("a", 0.8)] * 2000 + [("b", -0.2)])
    assert a["events"] == b["events"] == 2
    assert a["gain"] == b["gain"] == pytest.approx(0.3)
    assert a["ci"] == b["ci"] == [-1, 1]
    assert a["p_value"] == b["p_value"] == 1
    assert m.clustered_test([])["ci"] is None


def test_cluster_inference_accounts_for_effect_size_and_global_trial_budget():
    rows = [(str(i), 0.2) for i in range(400)]
    strong = m.clustered_test(rows, alpha=m.trial_alpha(1))
    strict = m.clustered_test(rows, alpha=m.trial_alpha(1000))
    weak = m.clustered_test(rows, min_gain=0.2)
    assert 0 < strong["p_value"] < 0.01
    assert strong["ci"][0] > strict["ci"][0] > 0
    assert strong["ci"][0] < strong["gain"] < strong["ci"][1]
    assert weak["p_value"] == 1
    assert sum(m.trial_alpha(i) for i in range(1, 10_001)) < 0.05
    for bad in (True, -1, 0, 0.01):
        with pytest.raises(ValueError):
            m.trial_alpha(bad)


def question(qid="a", event_id="a", **kwargs):
    defaults = dict(
        question_id=qid,
        event_id=event_id,
        domain="tech",
        cohort="benchmark",
        registered_at=at(1),
        closes_at=at(50),
        outcome=True,
        resolved_at=at(51),
        verified=True,
    )
    return m.Question(**(defaults | kwargs))


def row(p, day=5, *, qid="a", arm="official", group=None, **kwargs):
    defaults = dict(blind=True, method_version="v1", cost=0.5)
    return m.Forecast(qid, group or str(day), arm, at(day), p, **(defaults | kwargs))


def plan(**kwargs):
    defaults = dict(
        plan_id="eval",
        registered_at=START,
        test_at=at(100),
        cohort="benchmark",
        question_ids=("a",),
        trial_index=1,
        training_event_ids=(),
    )
    return m.EvaluationPlan(**(defaults | kwargs))


@pytest.mark.parametrize(
    "bad", [START.replace(tzinfo=None), START.astimezone(timezone(timedelta(hours=1)))]
)
def test_utc_only(bad):
    with pytest.raises(ValueError, match="UTC"):
        question(resolved_at=bad)
    with pytest.raises(ValueError, match="UTC"):
        row(0.5, cutoff_at=bad)
    with pytest.raises(ValueError, match="UTC"):
        plan(test_at=bad)
    with pytest.raises(ValueError, match="UTC"):
        m.evaluate(plan(), [], [], as_of=bad)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: question(cohort="training"),
        lambda: question(domain="all"),
        lambda: question(outcome=None),
        lambda: question(resolved_at=None),
        lambda: question(verified="false"),
        lambda: question(known_at=at(55)),
        lambda: row(0.1, cost=-1),
        lambda: row(math.nan),
        lambda: row(0.5, arm="shadow"),
        lambda: row(0.5, refused=True),
        lambda: row(0.2, cutoff_at=at(6)),
        lambda: row(0.5, blind=1),
        lambda: plan(test_at=START),
        lambda: plan(question_ids=("a", "a")),
        lambda: plan(min_gain=0),
        lambda: plan(reference="official"),
        lambda: plan(arm="market", strict_blind=True),
    ],
)
def test_bad_contract_fails_closed(factory):
    with pytest.raises(ValueError):
        factory()


def test_retries_idempotent_but_conflicting_versions_never_last_writer_wins():
    q, f = question(), row(0.7)
    report = m.evaluate(plan(), [q, q], [f, f], as_of=at(100))
    assert report["primary"]["service"]["n"] == 1
    assert report["primary"]["cost_per_question"] == 0.5
    with pytest.raises(ValueError, match="冲突"):
        m.evaluate(plan(), [q, replace(q, outcome=False)], [f], as_of=at(100))
    with pytest.raises(ValueError, match="冲突"):
        m.evaluate(plan(), [q], [f, replace(f, probability=0.4)], as_of=at(100))


def test_cutoffs_include_exact_lead_exclude_late_and_known_outcomes():
    forecasts = [
        row(p, day)
        for p, day in [(0.1, 0), (0.2, 2), (0.3, 20), (0.4, 43), (0.5, 49), (0.6, 49.5), (0.7, 50)]
    ]
    r = m.evaluate(plan(), [question()], reversed(forecasts), as_of=at(100))
    assert {h: d["answered"]["brier"] for h, d in r["horizons"].items()} == pytest.approx(
        {"first": 0.64, "30d": 0.49, "7d": 0.36, "1d": 0.25, "final": 0.16}
    )
    assert r["primary"] == r["horizons"]["7d"]
    assert r["primary"]["cost_per_question"] == 1.5
    early = m.evaluate(plan(), [question(known_at=at(43))], forecasts, as_of=at(100))
    assert early["horizons"]["final"]["answered"]["brier"] == pytest.approx(0.49)
    assert early["primary"]["answered"]["brier"] == pytest.approx(0.49)
    assert not r["can_claim"]
    json.dumps(r, allow_nan=False)


def test_service_counts_missing_and_refusals_even_without_a_forecast_row():
    qs = [question(k, k) for k in "abc"]
    qs += [
        question("d", "d", verified=False),
        question("e", "e", registered_at=at(47)),
        question("f", "f", cohort="replay"),
        question("g", "g", resolved_at=at(120)),
    ]
    fs = [row(0.9), row(None, qid="b", refused=True), row(0.99, day=47, qid="c")]
    fs.extend(row(0.5, qid=k, arm="baseline") for k in "abc")
    r = m.evaluate(plan(question_ids=tuple("abcdefg"), fallback=0.2), qs, fs, as_of=at(200))
    s = r["primary"]
    assert (s["eligible"], s["pending"], s["service"]["n"]) == (5, 2, 3)
    assert (s["missing"], s["refused"], s["substituted"]) == (1, 1, 2)
    assert s["coverage"] == s["refusal_rate"] == pytest.approx(1 / 3)
    assert s["service"]["brier"] == pytest.approx(0.43)
    assert s["answered"]["brier"] == pytest.approx(0.01)
    assert s["paired"]["n"] == 1 and s["paired"]["gain"] == pytest.approx(0.24)
    assert s["service_paired"]["n"] == 3
    assert s["service_paired"]["gain"] == pytest.approx(-0.18)
    assert s["service_paired"]["brier_skill"] == pytest.approx(-0.72)
    assert not r["can_claim"]


def test_same_question_group_and_information_cutoff_are_all_required():
    qs = [question(k, k) for k in "abcd"]
    fs = [row(0.8, qid=k) for k in "abcd"]
    fs += [
        row(0.5, arm="baseline", qid="b", group="different"),
        row(0.5, arm="baseline", qid="c", cutoff_at=at(4)),
        row(0.5, arm="baseline", qid="d", cost=0.1),
    ]
    r = m.evaluate(plan(question_ids=tuple("abcd")), qs, fs, as_of=at(101))
    sample = r["primary"]["paired"]
    assert sample["n"] == 1 and sample["events"] == 1
    assert sample["gain"] == pytest.approx(0.21)
    assert sample["brier_skill"] == pytest.approx(0.84)
    assert sample["extra_cost"] == pytest.approx(0.4)
    assert sample["gain_per_extra_cost"] == pytest.approx(0.525)
    perfect = m.evaluate(plan(), qs, [row(0.9, cost=None), row(1, arm="baseline")], as_of=at(101))
    assert perfect["primary"]["paired"]["brier_skill"] is None
    assert perfect["primary"]["paired"]["extra_cost"] is None


def test_strict_blind_and_eligibility_flags_never_silently_count_as_answers():
    r = m.evaluate(
        plan(strict_blind=True),
        [question()],
        [
            row(0.9, blind=False),
            row(0.8, day=7, eligible=False),
            row(0.7, day=9, method_version=None),
        ],
        as_of=at(101),
    )
    assert r["primary"]["coverage"] == 0
    assert r["primary"]["service"]["brier"] == 0.25
    assert not r["can_claim"]


def test_roll_forward_uses_only_resolved_prior_labels_and_purges_same_event():
    qs = [
        question("a", "overlap", closes_at=at(8), resolved_at=at(9)),
        question("b", "b", closes_at=at(8), resolved_at=at(9)),
        question("c", "c", closes_at=at(10), resolved_at=at(30)),
        question("d", "d", verified=False, closes_at=at(6), resolved_at=at(7)),
        question("e", "overlap", registered_at=at(30)),
        question("f", "new", registered_at=at(35)),
    ]
    folds = m.rolling_splits(qs, cohort="benchmark", start=START, stop=at(60), window_days=30)
    assert folds[0]["train"] == []
    assert folds[1]["train"] == ["b"]
    assert folds[1]["test"] == ["e", "f"]
    report = m.evaluate(
        plan(question_ids=tuple("abcdef"), training_event_ids=("overlap",)),
        qs,
        [row(0.7, day=36, qid="f")],
        as_of=at(100),
    )
    assert report["primary"]["oos"]["n"] == 3
    assert report["rolling"][1]["service"]["brier"] == pytest.approx(0.17)
    assert not report["can_claim"]


def test_cannot_claim_until_fixed_test_on_complete_preregistered_oos_roster():
    qs = [question(str(i), str(i)) for i in range(320)]
    fs = [
        row(p, qid=q.question_id, arm=a)
        for q in qs
        for a, p in (("official", 0.95), ("baseline", 0.15))
    ]
    protocol = plan(question_ids=tuple(q.question_id for q in qs), strict_blind=True)
    good = m.evaluate(protocol, qs, fs, as_of=at(100))
    assert good["can_claim"] and not good["reasons"]
    assert good["primary"]["service_paired"]["ci"][0] > protocol.min_gain
    assert not m.evaluate(protocol, qs, fs, as_of=at(99))["can_claim"]
    assert not m.evaluate(protocol, qs[:-1], fs, as_of=at(100))["can_claim"]
    for kwargs in (
        dict(training_event_ids=None),
        dict(training_event_ids=("1",)),
        dict(trial_index=None),
        dict(question_ids=()),
        dict(horizon="final"),
        dict(min_gain=0.8),
    ):
        assert not m.evaluate(replace(protocol, **kwargs), qs, fs, as_of=at(100))["can_claim"]
    replay = m.evaluate(
        replace(protocol, cohort="replay"),
        [replace(q, cohort="replay") for q in qs],
        fs,
        as_of=at(100),
    )
    assert replay["primary"]["answered"]["n"] == 320
    assert not replay["can_claim"]
    same_event = m.evaluate(protocol, [replace(q, event_id="one") for q in qs], fs, as_of=at(100))
    assert same_event["primary"]["service_paired"]["events"] == 1
    assert not same_event["can_claim"]


def test_plan_roundtrip_and_trial_manifest_are_immutable():
    p = plan(arm_version="locked-v1", reference_version="simple-v1")
    serialized = json.loads(json.dumps(p.to_dict()))
    assert m.EvaluationPlan.from_dict(serialized) == p
    serialized["question_ids"].append("b")
    assert p.question_ids == ("a",)
    serialized["training_event_ids"] = "ab"
    with pytest.raises(ValueError):
        m.EvaluationPlan.from_dict(serialized)


def test_primary_audit_distinguishes_disqualified_missing_and_explicit_refusal():
    qs = [question(i, i) for i in "abcd"]
    p = plan(question_ids=tuple("abcd"), strict_blind=True, arm_version="v1")
    fs = [
        row(0.8),
        row(0.9, qid="b", method_version="foreign"),
        row(None, qid="c", refused=True, cost=0.25),
    ]
    fs.extend(row(0.7, qid=i, arm="baseline", cost=0.05) for i in "abcd")
    report = m.evaluate(p, reversed(qs), reversed(fs), as_of=at(100))
    assert report["primary"]["disqualified"] == 1
    assert report["primary"]["missing"] == 1
    audit = report["primary_rows"]
    assert [r["status"] for r in audit] == ["answered", "disqualified", "refused", "missing"]
    assert audit[0]["extra_cost"] == pytest.approx(0.45)
    assert audit[0]["gain"] == pytest.approx(0.05)
    assert audit[0]["cutoff_at"] == at(5).isoformat()
    assert audit[0]["group_id"] == "5" and audit[0]["method_version"] == "v1"
    assert audit[2]["p"] == 0.5 and audit[2]["extra_cost"] == pytest.approx(0.20)
    assert audit[-1]["extra_cost"] is None
    assert report == m.evaluate(p, qs, fs, as_of=at(100))


def test_clock_cutoff_hides_future_resolution_and_cost_ratios_do_not_overflow_json():
    future = question(known_at=at(6), resolved_at=at(7))
    open_q = question(known_at=None, resolved_at=None, verified=False, outcome=None)
    assert m.evaluate(plan(), [future], [], as_of=at(4)) == m.evaluate(
        plan(), [open_q], [], as_of=at(4)
    )
    fs = [row(0.8, cost=5e-324), row(1e-160, arm="baseline", cost=0)]
    report = m.evaluate(plan(), [question(outcome=0)], fs, as_of=at(100))
    json.dumps(report, allow_nan=False)
    assert report["primary"]["paired"]["brier_skill"] is None
    assert report["primary"]["paired"]["gain_per_extra_cost"] is None


def test_market_reference_does_not_require_market_to_be_blind_but_blocks_target_leakage():
    qs = [question(str(i), str(i)) for i in range(310)]
    fs = [
        row(p, qid=q.question_id, arm=a, blind=(a == "agent"))
        for q in qs
        for a, p in (("agent", 0.95), ("market", 0.15))
    ]
    protocol = plan(
        question_ids=tuple(q.question_id for q in qs),
        arm="agent",
        reference="market",
        strict_blind=True,
    )
    assert m.evaluate(protocol, qs, fs, as_of=at(100))["can_claim"]
    fs[0] = replace(fs[0], blind=False)
    assert not m.evaluate(protocol, qs, fs, as_of=at(100))["can_claim"]
    assert not m.evaluate(replace(protocol, strict_blind=False), qs, fs, as_of=at(100))["can_claim"]


def test_many_answered_thresholds_cannot_hide_missing_independent_events():
    qs = [question(f"a{i}", "one") for i in range(600)]
    qs.extend(question(f"b{i}", f"independent{i}") for i in range(30))
    forecasts = [row(0.01, arm="baseline", qid=q.question_id) for q in qs]
    forecasts += [row(0.9, qid=q.question_id) for q in qs if q.event_id == "one"]
    protocol = plan(question_ids=tuple(q.question_id for q in qs), min_events=30)
    result = m.evaluate(protocol, qs, forecasts, as_of=at(100))
    primary = result["primary"]
    assert primary["coverage"] > 0.95
    assert primary["event_coverage"] == pytest.approx(1 / 31)
    assert not result["can_claim"]


def test_structural_horizon_exclusions_are_set_from_registration_before_results():
    qs = [question(str(i), str(i)) for i in range(310)]
    short = question("short", "s", registered_at=at(47))
    later = question("later", "l", closes_at=at(120), resolved_at=at(75))
    qs.extend([short, later])
    fs = [
        row(p, qid=q.question_id, arm=a)
        for q in qs
        for a, p in (("official", 0.95), ("baseline", 0.15))
    ]
    protocol = plan(question_ids=tuple(q.question_id for q in qs))
    result = m.evaluate(protocol, qs, fs, as_of=at(100))
    assert result["can_claim"]
    assert result["registered"] == 312
    assert result["exclusions"]["7d"] == {"too_short": 1, "due_after_test": 1, "early_outcome": 0}
    assert result["primary"]["service"]["n"] == 310
    assert result["horizons"]["1d"]["service"]["n"] == 311
    qs[0] = replace(qs[0], known_at=at(3))
    result = m.evaluate(protocol, qs, fs, as_of=at(100))
    assert result["exclusions"]["7d"]["early_outcome"] == 1
    assert not result["can_claim"]
