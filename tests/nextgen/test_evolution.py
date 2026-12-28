"""训练污染、候选白名单、前瞻配对和上线回退。"""

import json
import math
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen import evolution as ev
from predictor.nextgen.metrics import Question


def at(day):
    return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day)


def question(i, *, day=0, domain="tech", cohort="benchmark", event=None):
    return Question(f"q{i}", event or f"e{i}", domain, cohort, at(day), at(day + 10))


def resolve(q, outcome=1):
    return replace(q, outcome=outcome, verified=True, resolved_at=q.closes_at + timedelta(days=1))


@pytest.mark.parametrize(
    ("p", "inputs", "cause"),
    [
        (None, {}, "data_missing"),
        (0.05, {"evidence_count": 0}, "data_missing"),
        (0.05, {"source_error": True}, "source_error"),
        (0.05, {"latest_evidence_at": at(2), "cutoff_at": at(1)}, "time_leakage"),
        (0.05, {"definition_error": True}, "definition_error"),
        (0.05, {"specialist": 0.9}, "reasoning_error"),
        (0.05, {"baseline": 0.8}, "base_rate_error"),
        (0.05, {}, "model_bias"),
        (0.05, {"raw": 0.75}, "calibration_error"),
        (0.05, {"resolution_error": True}, "resolution_error"),
        (0.5, {}, "randomness"),
        (0.9, {}, "ok"),
    ],
)
def test_attribution_prioritizes_integrity_failures_over_model_changes(p, inputs, cause):
    result = ev.attribute_error(resolve(question(1)), p, **inputs)
    assert result["cause"] == cause
    assert result["detail"]
    assert len(ev.propose_candidates([result] * 10)) == 0
    json.dumps(result, allow_nan=False)


def test_no_training_from_unresolved_contaminated_or_replay_labels():
    examples = []
    for i in range(6):
        examples.append(ev.attribute_error(question(i), 0.1))
        examples.append(ev.attribute_error(resolve(question(i + 10)), 0.1, source_error=True))
        examples.append(ev.attribute_error(resolve(question(i + 20, cohort="replay")), 0.1))
        examples.append(ev.attribute_error(resolve(question(i + 30, event="one")), 0.1))
    assert not ev.propose_candidates(examples)
    with pytest.raises(ValueError):
        ev.attribute_error(resolve(question(1)), 0.5, latest_evidence_at=at(1))
    with pytest.raises(ValueError):
        ev.attribute_error(resolve(question(1)), math.nan)


def candidate():
    rows = [ev.attribute_error(resolve(question(i)), 0.1, baseline=0.9) for i in range(4)]
    return ev.propose_candidates(rows)[0]


def test_candidates_are_falsifiable_scoped_and_reproducible():
    rows = [ev.attribute_error(resolve(question(i)), 0.1, baseline=0.9) for i in range(4)]
    rows += [ev.attribute_error(resolve(question("other")), 0.8)]
    assert ev.propose_candidates(rows) == ev.propose_candidates(reversed(rows))
    c = ev.propose_candidates(rows)[0]
    assert c["hypothesis"] and c["status"] == "candidate"
    assert len(c["support_event_ids"]) == 4
    assert "eother" in c["training_event_ids"]
    assert ev.predict_strategy(c["strategy"], 0.1, domain="tech", baseline=0.9) == pytest.approx(
        0.42
    )
    assert ev.predict_strategy(c["strategy"], 0.1, domain="price", baseline=0.9) == 0.1
    assert ev.predict_strategy(c["strategy"], 0.1, domain="tech") == 0.1
    assert ev.predict_strategy("identity", 0.1, domain="tech") == 0.1
    for invalid in ("exec:tool", "shrink-v9:tech", "base-v1:all", "base-v1:tech:1", None):
        with pytest.raises(ValueError):
            ev.predict_strategy(invalid, 0.4, domain="tech")
    with pytest.raises(ValueError):
        ev.predict_strategy("identity", 0.1, domain="tech", specialist=math.inf)


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        ({}, 0.2),
        ({"specialist": 0.9}, 0.34),
        ({"raw": 0.9}, 0.25),
    ],
)
def test_other_supported_hypotheses_change_predictions_without_external_code(inputs, expected):
    examples = [ev.attribute_error(resolve(question(i)), 0.1, **inputs) for i in range(4)]
    c = ev.propose_candidates(examples)[0]
    assert ev.predict_strategy(c["strategy"], 0.1, domain="tech", specialist=0.9) == pytest.approx(
        expected
    )


def register(**kwargs):
    params = dict(
        experiment_id="t1",
        registered_at=at(20),
        test_at=at(60),
        trial_index=1,
        cohort="benchmark",
        incumbent="identity",
    )
    return ev.register_experiment(candidate(), **(params | kwargs))


def pair(state, q, **kwargs):
    params = dict(
        group_id="f1", issued_at=q.registered_at + timedelta(days=1), probability=0.1, baseline=0.9
    )
    return ev.shadow_pair(state, q, **(params | kwargs))


def batch(state, *, day=21, n=310, outcome=1, event=None):
    qs = [question(f"at{day}-{i}", day=day, event=event) for i in range(n)]
    return [pair(state, q) for q in qs], [resolve(q, outcome) for q in qs]


@pytest.mark.parametrize(
    "bad",
    [
        dict(trial_index=0),
        dict(test_at=at(20)),
        dict(registered_at=at(10)),
        dict(cohort="replay"),
        dict(min_events=1),
        dict(min_gain=0),
        dict(incumbent="untrusted"),
        dict(incumbent="base-v1:tech"),
        dict(incumbent="base-v1:price"),
        dict(horizon="final"),
        dict(monitor_days=0),
        dict(min_monitor_events=1),
        dict(rollback_margin=0),
    ],
)
def test_registration_freezes_authority_and_effect_size_boundaries(bad):
    with pytest.raises(ValueError):
        register(**bad)


def test_hypothesis_and_thresholds_cannot_be_rewritten():
    c = candidate()
    c["strategy"] = "untrusted"
    with pytest.raises(ValueError):
        ev.register_experiment(
            c, experiment_id="e", registered_at=at(20), test_at=at(60), trial_index=1
        )
    state = register()
    assert state["status"] == "registered" and state["active_strategy"] == "identity"
    assert state["strategy"] == "base-v1:tech"
    assert state["alpha"] > register(trial_index=200)["alpha"]
    state["min_gain"] = 0
    with pytest.raises(ValueError):
        ev.advance_experiment(state, [], [], as_of=at(60))


def test_shadow_freeze_refuses_resolved_and_skips_out_of_scope():
    state = register()
    q = question(100, day=21)
    for other in [
        question(1, day=21),
        question(100, day=19),
        question(100, day=21, cohort="user"),
        question(100, day=21, domain="supply"),
        question(100, day=55),
    ]:
        assert pair(state, other) is None
    assert pair(state, q, issued_at=at(30.001)) is None
    assert pair(state, q, issued_at=at(30)) is not None
    with pytest.raises(ValueError):
        pair(state, resolve(q))
    with pytest.raises(ValueError):
        pair(state, q, cutoff_at=at(23))
    with pytest.raises(ValueError):
        pair(state, q, issued_at=at(22).replace(tzinfo=None))
    frozen = pair(state, q)
    assert frozen["incumbent_p"] == 0.1 and frozen["candidate_p"] == pytest.approx(0.42)
    assert frozen["question_id"] == q.question_id and frozen["group_id"] == "f1"
    assert "outcome" not in frozen
    json.dumps(frozen, allow_nan=False)


def test_tampered_cross_experiment_and_conflicting_shadow_rows_fail_closed():
    state = register()
    q = question(100, day=21)
    good = pair(state, q)
    for invalid in (
        good | {"candidate_p": 1},
        good | {"baseline": 0.5},
        pair(register(experiment_id="other"), q),
        pair(state, q, probability=0.5),
    ):
        with pytest.raises(ValueError):
            ev.advance_experiment(state, [good, invalid], [resolve(q)], as_of=at(60))
    with pytest.raises(ValueError):
        ev.advance_experiment(state, [good], [resolve(replace(q, event_id="else"))], as_of=at(60))


def test_retries_and_updates_never_pad_experiment_or_allow_early_stopping():
    state = register()
    pairs, qs = batch(state)
    testing = ev.advance_experiment(state, pairs, qs, as_of=at(59))
    assert testing["status"] == "testing" and testing["active_strategy"] == "identity"
    assert testing["stats"]["pairs"] == 310 and "gain" not in testing["stats"]
    assert state == register()
    assert testing == ev.advance_experiment(testing, pairs, qs, as_of=at(59))
    assert ev.advance_experiment(testing, pairs, qs, as_of=at(60))["status"] == "promoted"
    q = question(99, day=21)
    old = pair(state, q)
    update = pair(state, q, group_id="f2", issued_at=at(25), probability=0.9, baseline=0.1)
    retired = ev.advance_experiment(state, [update, old, old] * 100, [resolve(q)], as_of=at(60))
    assert retired["status"] == "retired"
    assert retired["stats"]["pairs"] == retired["stats"]["events"] == 1
    assert retired["stats"]["gain"] == pytest.approx(-0.1664)


@pytest.mark.parametrize("failure", ["one_event", "late", "unverified", "missing", "loss", "weak"])
def test_incomplete_or_unconvincing_oos_never_promotes(failure):
    state = register()
    pairs, qs = batch(
        state,
        outcome=0 if failure == "loss" else 1,
        event="single" if failure == "one_event" else None,
    )
    if failure == "late":
        qs[-1] = replace(qs[-1], resolved_at=at(61))
    elif failure == "unverified":
        qs[-1] = replace(qs[-1], verified=False)
    elif failure == "missing":
        pairs.pop()
    elif failure == "weak":
        pairs = [pair(state, question(f"at21-{i}", day=21), baseline=0.11) for i in range(310)]
    retired = ev.advance_experiment(state, pairs, qs, as_of=at(100))
    assert retired["status"] == "retired" and retired["reason"]
    assert retired["active_strategy"] == "identity"
    assert retired == ev.advance_experiment(retired, [], [], as_of=at(120))


def test_promotion_uses_fresh_monitor_events_and_rolls_back_to_actual_predecessor():
    state = register(incumbent="shrink-v1:tech")
    pairs, qs = batch(state)
    promoted = ev.advance_experiment(state, pairs, qs, as_of=at(60))
    assert promoted["status"] == "promoted"
    assert promoted["active_strategy"] == "base-v1:tech"
    assert promoted["stats"]["ci"][0] > state["min_gain"]
    assert json.loads(json.dumps(promoted, allow_nan=False)) == promoted
    assert pair(promoted, question(501, day=62, event=qs[0].event_id)) is None
    next_pairs, next_qs = batch(promoted, day=61, n=510, outcome=0)
    assert (
        ev.advance_experiment(promoted, pairs + next_pairs, qs + next_qs, as_of=at(149))["status"]
        == "promoted"
    )
    rolled = ev.advance_experiment(promoted, pairs + next_pairs, qs + next_qs, as_of=at(150))
    assert rolled["status"] == "rolled_back"
    assert rolled["active_strategy"] == "shrink-v1:tech"
    assert rolled["stats"]["events"] == 510
    assert rolled["stats"]["ci"][1] < -state["rollback_margin"]
    assert rolled == ev.advance_experiment(rolled, [], [], as_of=at(151))
    assert [d["status"] for d in rolled["history"]][-2:] == ["promoted", "rolled_back"]


def test_monitors_advance_only_at_registered_times_and_charge_each_look():
    state = register()
    pairs, qs = batch(state)
    promoted = ev.advance_experiment(state, pairs, qs, as_of=at(60))
    first_pairs, first_qs = batch(promoted, day=61, n=6, outcome=0)
    first = ev.advance_experiment(promoted, first_pairs, first_qs, as_of=at(150))
    assert first["status"] == "promoted" and first["stats"]["events"] == 6
    assert first == ev.advance_experiment(first, first_pairs, first_qs, as_of=at(150))
    second_pairs, second_qs = batch(first, day=151, n=510, outcome=0)
    second = ev.advance_experiment(
        first, first_pairs + second_pairs, first_qs + second_qs, as_of=at(240)
    )
    assert second["status"] == "rolled_back" and second["stats"]["events"] == 510
    assert second["stats"]["alpha"] < first["stats"]["alpha"] < promoted["stats"]["alpha"]
    catch_up = ev.advance_experiment(
        promoted, first_pairs + second_pairs, first_qs + second_qs, as_of=at(247)
    )
    assert catch_up["status"] == "rolled_back"
    assert catch_up["stats"] == second["stats"]
    assert catch_up["history"][-1]["at"] == at(247).isoformat()


def test_demo_cli_is_deterministic_isolated_and_writes_no_database(tmp_path):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "predictor.nextgen.evolution", "demo"],
        capture_output=True,
        encoding="utf8",
        cwd=tmp_path,
        check=True,
    )
    actual = json.loads(result.stdout)
    assert actual == ev.run_demo()
    assert actual["isolated"] and not actual["official"]
    assert actual["transitions"] == [
        "candidate",
        "registered",
        "testing",
        "promoted",
        "rolled_back",
    ]
    assert actual["rejected"]["status"] == "retired"
    assert actual["rollback"]["status"] == "rolled_back"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mutation", ["omit", "swap_truth", "swap_pair"])
def test_observed_validation_ledger_cannot_shrink_or_change_before_promotion(mutation):
    state = register()
    pairs, qs = batch(state, n=301)
    qs[0] = replace(qs[0], outcome=0)
    testing = ev.advance_experiment(state, pairs, qs, as_of=at(50))
    if mutation == "omit":
        pairs.pop(0)
        qs.pop(0)
    elif mutation == "swap_truth":
        qs[0] = replace(qs[0], outcome=1)
    else:
        pairs[0] = pair(state, question("at21-0", day=21), probability=0.95)
    with pytest.raises(ValueError, match="快照"):
        ev.advance_experiment(testing, pairs, qs, as_of=at(60))


def test_sparse_monitor_windows_accumulate_fresh_events_without_resetting_error_budget():
    state = register()
    state = ev.advance_experiment(state, *batch(state), as_of=at(60))
    amounts = []
    for i in range(12):
        pairs, qs = batch(state, day=61 + i * 90, n=35, outcome=0)
        state = ev.advance_experiment(state, pairs, qs, as_of=at(150 + i * 90))
        assert state["stats"]["events"] == 35
        cumulative = state["stats"]["cumulative"]
        assert cumulative["events"] == 35 * (i + 1)
        amounts.append(state["stats"]["alpha"] + cumulative["alpha"])
        if state["status"] == "rolled_back":
            break
    assert state["status"] == "rolled_back"
    assert sum(amounts) < state["alpha"]
    assert cumulative["ci"][1] < -state["rollback_margin"]


def test_revocation_of_a_promotion_label_recovers_incumbent_before_next_statistical_look():
    state = register(incumbent="shrink-v1:tech")
    pairs, qs = batch(state)
    promoted = ev.advance_experiment(state, pairs, qs, as_of=at(60))
    qs[1] = replace(qs[1], verified=False)
    result = ev.advance_experiment(promoted, pairs, qs, as_of=at(61))
    assert result["status"] == "rolled_back"
    assert result["active_strategy"] == "shrink-v1:tech"
    assert result["stats"]["invalidated_question_ids"] == [qs[1].question_id]
    assert result["history"][-2] == promoted["history"][-1]


def test_rollback_checks_upper_bound_for_missing_pairs_without_imputing_real_scores():
    state = register()
    promoted = ev.advance_experiment(state, *batch(state), as_of=at(60))
    pairs, qs = batch(promoted, day=61, n=500, outcome=0)
    few_missing = ev.advance_experiment(promoted, pairs[:-1], qs, as_of=at(150))
    assert few_missing["status"] == "rolled_back"
    stats = few_missing["stats"]
    assert stats["gain"] == pytest.approx(-0.1664)
    assert stats["events"] == stats["scored"] == 499
    assert stats["ci"][1] < stats["best_case_upper"] < -0.015
    many_missing = ev.advance_experiment(promoted, pairs[:300], qs, as_of=at(150))
    assert many_missing["status"] == "promoted"
    assert many_missing["stats"]["best_case_upper"] > 0


def test_polling_an_unchanged_ledger_before_checkpoints_does_not_emit_another_state():
    state = register()
    pairs, qs = batch(state)
    testing = ev.advance_experiment(state, pairs, qs, as_of=at(52))
    assert ev.advance_experiment(testing, pairs, qs, as_of=at(53)) == testing
    promoted = ev.advance_experiment(testing, pairs, qs, as_of=at(60))
    assert ev.advance_experiment(promoted, pairs, qs, as_of=at(140)) == promoted
