"""Isolated, signed studies only. The diagnostic worker has no source or model handle."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_science_review import DAY, START, Index

from predictor.nextgen import contracts, forecasting, jobs, operations, settlement, shadow
from predictor.nextgen.common import Config, dumps, key
from predictor.nextgen.db import InvalidLedger, Ledger


@pytest.fixture
def lab(tmp_path):
    db = Ledger(
        Config.model_construct(home=tmp_path, provider="none", model_enabled=False, offline=True),
        clock=lambda: START,
    )
    assert db.init() and not db.pg
    with db.tx(write=True) as t:
        shadow.register(t, db.now())
    return db


def prepare(lab, *, cohort="benchmark", manual=False, days=14, short=False):
    feeds = Index(lab)
    proposal = contracts.propose(feeds.fetch("tech:transformers"), now=lab.clock(), days=days)
    qid = proposal.enroll(lab, cohort)
    if short:
        feeds.times = feeds.times[:3]
    signed = forecasting.issue(lab, qid, feeds=feeds, manual=manual, token="one")
    with lab.tx() as t:
        task = t.one("SELECT * FROM jobs WHERE kind='method_check'")
    return feeds, qid, signed, task


def complete(lab, task):
    assert task
    current = jobs.claim(lab, jid=task["id"])
    result = operations.dispatch(lab, current)
    jobs.finish(lab, current, result=result)
    return result


def test_first_seal_reproduces_without_isolating_official_labels(lab):
    feeds, qid, signed, task = prepare(lab)
    count = lab.integrity()
    assert signed["decision"] == "forecast"
    lab.clock = lambda: START + timedelta(minutes=1)
    result = complete(lab, task)
    assert result == dict(recorded=True, arm="event", decision="forecast", official=False)
    assert shadow.execute(lab, json.loads(task["payload"])["entry"])["reused"]
    assert shadow.report(lab)["methods"][0]["pending"] == 1
    assert lab.integrity()["forecasts"] == count["forecasts"]
    assert lab.integrity()["scores"] == lab.integrity()["experiment_pairs"] == 0
    with lab.tx() as t:
        saved = json.loads(t.scalar("SELECT detail FROM artifacts WHERE kind='method_readout'"))
        assert saved["freeze_id"] == signed["freeze_id"]
        assert saved["estimate"]["parameters"]["shadow_only"] is True
    lab.clock = lambda: START + 17 * DAY
    feeds.server_at = lab.clock()
    assert settlement.settle(lab, qid, feeds=feeds)["outcome"] == 0
    report = shadow.report(lab)
    assert not report["can_promote"] and not report["official"]
    item = report["methods"][0]
    assert item["paired"] == item["events"] == item["completed"] == 1
    assert item["delta"] == pytest.approx(
        signed["arms"]["specialist"] ** 2 - saved["probability"] ** 2
    )
    assert lab.integrity()["scores"] == count["forecasts"]
    assert item["timing"]["sequential"]["events"] == 1
    lab.clock = lambda: START + 500 * DAY
    assert shadow.report(lab)["as_of"] == report["test_at"]


@pytest.mark.parametrize("mode", ["expired", "excluded", "withdrawn", "other_event_observed"])
def test_shadow_never_reissues_after_an_exclusion_or_window_close(lab, mode):
    _, qid, signed, task = prepare(lab)
    if mode == "expired":
        lab.clock = lambda: START + timedelta(minutes=20, microseconds=1)
    else:
        with lab.tx(write=True) as t:
            t.insert(
                "artifacts",
                id=key("observed", qid) if mode == "other_event_observed" else "ex",
                kind={
                    "other_event_observed": "observed_window",
                    "excluded": "blind_exclusion",
                    "withdrawn": "forecast_exclusion",
                }[mode],
                created_at=lab.now(),
                detail=dumps(dict(freeze_id=signed["freeze_id"], reason="for test")),
            )
    assert complete(lab, task)["skipped"]
    item = shadow.report(lab)["methods"][0]
    assert not item["completed"] and not item["events"]
    if mode in ("excluded", "withdrawn"):
        assert item["excluded"] == 1


@pytest.mark.parametrize("mode", ["no_model_output", "no_worker", "manual"])
def test_service_denominator_includes_a_missing_diagnostic_forecast(lab, mode):
    feeds, qid, signed, task = prepare(
        lab, manual=mode == "manual", short=mode == "no_model_output"
    )
    if mode == "no_model_output":
        assert signed["decision"] == "refuse"
        assert complete(lab, task)["decision"] == "refuse"
    if mode == "manual":
        assert task is None
    lab.clock = lambda: START + 17 * DAY
    feeds.server_at = lab.clock()
    settlement.settle(lab, qid, feeds=feeds)
    item = shadow.report(lab)["methods"][0]
    assert item["assigned"] == 1 and item["paired"] == 0
    if mode == "manual":
        assert item["excluded"] == 1 and item["events"] == 0
    else:
        assert item["service_brier"] == 0.25 and item["events"] == 1
        assert item["refused"] == int(mode == "no_model_output")


@pytest.mark.parametrize("days,cohort", [(7, "benchmark"), (14, "autonomous"), (14, "user")])
def test_unassigned_or_too_late_questions_never_enter_comparison(lab, days, cohort):
    assert prepare(lab, cohort=cohort, days=days)[-1] is None
    assert shadow.report(lab)["methods"][0]["assigned"] == 0


def test_other_horizons_and_later_studies_do_not_add_events(lab):
    feeds, qid, signed, task = prepare(lab)
    first = complete(lab, task)
    assert first["recorded"]
    second = contracts.propose(feeds.fetch("tech:transformers"), now=lab.clock(), days=22).enroll(
        lab, "benchmark"
    )
    lab.clock = lambda: START + DAY
    feeds.server_at = lab.clock()
    for q in (qid, second):
        forecasting.issue(lab, q, token=q, feeds=feeds)
    item = shadow.report(lab)["methods"][0]
    assert item["assigned"] == item["completed"] == 1
    with lab.tx() as t:
        assert t.scalar("SELECT count(*) FROM jobs WHERE kind='method_check'") == 1


def test_changed_plan_cannot_publish_or_block_issuer(lab, monkeypatch):
    monkeypatch.setattr(shadow, "_design", lambda: "{}")
    _, _, signed, task = prepare(lab)
    assert signed["decision"] == "forecast" and task is None
    with pytest.raises(InvalidLedger):
        shadow.report(lab)


def test_estimator_cannot_write_to_official_arms_or_consume_a_lost_lease(lab, monkeypatch):
    _, _, _, task = prepare(lab)
    aid = json.loads(task["payload"])["entry"]

    def lost(t):
        raise jobs.LostLease("expired")

    with pytest.raises(jobs.LostLease):
        shadow.execute(lab, aid, lease=lost)
    assert not shadow.report(lab)["methods"][0]["completed"]
    monkeypatch.setitem(
        shadow.MODELS,
        "event",
        SimpleNamespace(
            VERSION="test",
            predict=lambda **kw: dict(probability=True, method="invalid", version="test"),
        ),
    )
    with pytest.raises(Exception, match="概率|版本"):
        shadow.execute(lab, aid)
    assert lab.integrity()["scores"] == 0


@pytest.mark.parametrize("change", ["paired_values", "availability", "materials", "parameters"])
def test_snapshot_replays_the_estimate_not_just_its_two_saved_copies(lab, monkeypatch, change):
    _, _, _, task = prepare(lab)
    complete(lab, task)
    records = shadow._records

    def damaged(t, now):
        entries, inputs, outputs = records(t, now)
        item, _ = next(iter(outputs.values()))
        if change == "paired_values":
            item["probability"] = item["estimate"]["probability"] = 0.999
        elif change == "materials":
            item["evidence"] = ["unrelated"]
        elif change == "parameters":
            item["estimate"]["parameters"]["shadow_only"] = False
        else:
            item["available_at"] = "2026-12-01T00:00:00.000000Z"
        return entries, inputs, outputs

    monkeypatch.setattr(shadow, "_records", damaged)
    with pytest.raises(InvalidLedger):
        shadow.report(lab)


@pytest.mark.parametrize(
    "first_public,expected,paired",
    [
        (timedelta(), 0, 0),
        (timedelta(days=6), 1, 0),
        (timedelta(days=7), 1, 0),
        (timedelta(days=7, minutes=1), 1, 1),
    ],
)
def test_earliest_knowledge_across_event_controls_both_leads(lab, first_public, expected, paired):
    from predictor.nextgen.science import _load

    feeds, qid, signed, task = prepare(lab)
    lab.clock = lambda: START + timedelta(minutes=1)
    complete(lab, task)
    lab.clock = lambda: START + 17 * DAY
    feeds.server_at = lab.clock()
    settlement.settle(lab, qid, feeds=feeds)
    with lab.tx() as t:
        view = _load(t, lab.clock(), "benchmark")
        view.prior_events[view.questions[qid].event_id] = START + first_public
        result = shadow.snapshot(t, lab.clock(), view)["methods"][0]
    assert (result["events"], result["paired"]) == (expected, paired)
    if expected and first_public < shadow.LEAD:
        assert result["short_lead"] == 1 and result["excluded"] == 0
        assert result["service_brier"] == result["reference_brier"] == 0.25
        assert result["coverage"] == result["reference_coverage"] == 0
    elif expected and not paired:
        assert result["service_brier"] == 0.25
        assert result["reference_brier"] == pytest.approx(signed["arms"]["specialist"] ** 2)
        assert result["coverage"] == 0 and result["reference_coverage"] == 1
    if not expected:
        assert result["excluded"] == 1


def test_timing_uses_joint_issuance_and_reports_no_attempts_separately(lab, monkeypatch):
    feeds, qid, _, task = prepare(lab)
    effective = START + timedelta(minutes=2)
    lab.clock = lambda: effective
    complete(lab, task)
    lab.clock = lambda: START + 17 * DAY
    feeds.server_at = lab.clock()
    settlement.settle(lab, qid, feeds=feeds)
    observed = []
    sensitivity = shadow.timing_sensitivity

    def capture(rows, **kwargs):
        observed.extend(rows)
        return sensitivity(rows, **kwargs)

    monkeypatch.setattr(shadow, "timing_sensitivity", capture)
    item = shadow.report(lab)["methods"][0]
    assert [signed for _, signed, _ in observed] == [effective]
    assert item["coverage"] == item["reference_coverage"] == 1
    assert item["missing"] == 0 and item["paired"] == 1
    assert item["paired_delta"] == item["delta"]
