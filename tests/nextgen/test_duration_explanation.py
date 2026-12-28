"""Numerical attributions require two comparable, unretracted event studies."""

import json
from datetime import timedelta

import pytest
import test_reliability_review as sample

from predictor.nextgen import forecasting, grounding, interaction, operations, presentation, views
from predictor.nextgen.common import dumps

db, qid, index = sample.db, sample.qid, sample.index


def _group(n, hits, age, *, policy="identity", method="kaplan_meier@2.4.0", **changes):
    prob = (hits + 0.5) / (n + 1)
    params = dict(
        history_sha256="a" * 64,
        events=375,
        n_obs=375,
        age_steps=age,
        horizon_steps=15 - age,
        time_unit="days",
        at_risk=n,
        incidence=hits / n,
        competing=0,
        censored=0,
        boundary_mass_each=0.5,
    )
    params.update(changes)
    return dict(
        official=dict(probability=prob, parameters=dumps(dict(strategy=policy))),
        specialist=dict(probability=prob, method=method, parameters=dumps(params)),
    )


def test_exact_counts_explain_waiting_instead_of_implying_new_evidence():
    text = grounding.duration_change(_group(327, 261, 0.125), _group(294, 228, 0.25))
    assert "等待" in text and "261/327" in text and "228/294" in text
    assert "33" in text and "平滑" in text


@pytest.mark.parametrize(
    "change",
    [
        {"censored": 1},
        {"competing": 1},
        {"history_sha256": "b" * 64},
        {"history_sha256": None},
        {"method": "kaplan_meier@new"},
        {"method": "aalen_johansen@2.4.0"},
        {"policy": "expert-v1:tech"},
        {"horizon_steps": 13},
        {"age_steps": 0},
        {"incidence": 0.775},
        {"incidence": 0.5},
        {"boundary_mass_each": 0},
        {"time_unit": "weeks"},
        {"events": 330},
        {"at_risk": 0},
    ],
)
def test_do_not_infer_an_explanation_from_noncomparable_parameters(change):
    current = _group(294, 228, 0.25, **change)
    assert not grounding.duration_change(_group(327, 261, 0.125), current)


def test_unavailable_or_different_history_must_not_acquire_a_waiting_explanation():
    a, b = _group(327, 261, 0.125), _group(294, 227, 0.25)
    assert not grounding.duration_change(a, b)
    assert not grounding.duration_change({}, b)
    assert not grounding.duration_change(a, {})
    b = _group(294, 228, 0.25)
    b["official"]["probability"] = 0.77
    assert not grounding.duration_change(a, b)
    b["official"]["parameters"] = json.dumps({})
    assert not grounding.duration_change(a, b)


def test_real_issuer_exposes_only_a_valid_pair_and_hides_it_after_withdrawal(db, index):
    from predictor.nextgen import contracts, sources

    # At issue, intervals shorter than one day are already excluded. Waiting
    # another day removes the two-day intervals, keeping a fixed end time.
    intervals = [2, 3, 5, 9] * 4
    dates = [sample.START - timedelta(days=1)]
    for days in intervals:
        dates.append(dates[-1] - timedelta(days=days))
    index.releases = list(reversed(dates))
    feed = sources.Feeds(db).fetch("tech:reviewlib")
    qid = contracts.propose(feed, now=db.clock(), days=6).enroll(db, "benchmark")
    before = forecasting.issue(db, qid, feed=feed)
    db.clock = lambda: sample.START + timedelta(hours=27)
    after = forecasting.issue(db, qid)
    assert before["probability"] != after["probability"]
    item = interaction.ask(db, interaction.Request(action="question", question_id=qid))
    explanation = item["latest"]["duration_change"]
    assert "12/16" in explanation and "8/12" in explanation
    assert explanation in presentation.grounded_answer(["question"], [{"result": item}], "")
    assert not views.detail(db, qid)["forecasts"][1].get("duration_change")
    operations.quarantine(db, before["freeze_id"], "核查第一轮")
    assert all(not f.get("duration_change") for f in views.detail(db, qid)["forecasts"])
