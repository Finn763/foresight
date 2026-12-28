"""Purely isolated, with the real HTTP client and record format, synthetic service and clock."""

import json
from copy import deepcopy
from datetime import timedelta

import httpx
import pytest
from test_science_review import DAY, START, Index, ScriptedStudy

from predictor.nextgen import ablations, contracts, forecasting, local, models, science, settlement
from predictor.nextgen.common import Config, dumps, iso, key
from predictor.nextgen.db import InvalidLedger, Ledger


@pytest.fixture
def db(tmp_path, monkeypatch):
    cfg = Config.model_construct(home=tmp_path, offline=True, provider="local")
    db = Ledger(cfg, clock=lambda: START)
    assert db.init() and not db.pg
    monkeypatch.setattr(local, "headers", lambda _: {})
    monkeypatch.setattr(local, "ensure", lambda _: pytest.fail("must never launch a real model"))
    with db.tx(write=True) as t:
        ablations.register(t, db.now())
    return db


def enroll(db, arm="prior", days=14, cohort="benchmark"):
    for i in range(80):
        feeds = Index(db, f"package-{i}")
        proposal = contracts.propose(feeds.fetch(f"tech:package-{i}"), now=db.clock(), days=days)
        identity = proposal.feed.entity
        event = key("ev", key("ent", identity.namespace, identity.external_id), proposal.cluster)
        aid = key("assign", ablations.ID, event)
        if ablations.assigned_method(aid) == arm:
            return feeds, proposal.enroll(db, cohort), aid
    raise AssertionError("fixture did not span four deterministic assignments")


def client(db, *, shadow=False, change=None):
    script = ScriptedStudy()

    def handle(request):
        payload = json.loads(request.content)
        context = json.loads(payload["messages"][1]["content"])
        purpose = (
            "zero_shot"
            if "contract" in context
            else "plan"
            if "options" in context
            else "synthesis"
        )
        answer = script.ask(purpose, None, context)
        if shadow:
            assert purpose == "synthesis"
            answer["h"] = 0.8
            if change:
                change(context, answer)
        return httpx.Response(
            200,
            json={
                "model": local.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": dumps(answer)}}],
                "usage": {"total_tokens": 25, "prompt_tokens": 14, "completion_tokens": 11},
            },
        )

    return models.ResearchClient(db, transport=httpx.MockTransport(handle))


def issue(db, *, manual=False):
    feeds, qid, aid = enroll(db)
    frozen = forecasting.issue(
        db, qid, feeds=feeds, token="first", client=client(db), manual=manual
    )
    assert frozen["arms"]["agent"] == pytest.approx(0.36)
    assert frozen["strict_blind"] is not manual
    return feeds, qid, aid, frozen["freeze_id"]


def row(db, arm="prior"):
    view = ablations.report(db)
    assert view["registered"] and not view["official"] and not view["can_promote"]
    return next(r for r in view["methods"] if r["arm"] == arm)


@pytest.mark.parametrize("mode", ["ok", "refuse", "missing"])
def test_full_pair_reuses_only_frozen_evidence_and_verifies_real_receipts(db, monkeypatch, mode):
    feeds, qid, aid, _ = issue(db)
    assert row(db)["exposed"] == 1
    before = db.integrity()

    def check(context, answer):
        assert (
            context["prior"]
            == context["evidence"]["A"]["reference_class"]
            == {"status": "withheld"}
        )
        assert context["as_of"] == iso(START)
        if mode == "refuse":
            answer.update(data_quality="incompatible")

    monkeypatch.setattr(ablations, "ResearchClient", lambda d: client(d, shadow=True, change=check))
    db.clock = lambda: START + timedelta(minutes=10)
    if mode != "missing":
        assert ablations.execute(db, aid) == dict(
            recorded=True, decision="refuse" if mode == "refuse" else "forecast", official=False
        )
        assert ablations.execute(db, aid) == dict(reused=True)
    assert row(db)["pending"] == 1
    after = db.integrity()
    for table in (
        "forecasts",
        "research",
        "freezes",
        "scores",
        "decisions",
        "lessons",
        "experiments",
    ):
        assert before[table] == after[table]
    db.clock = lambda: START + 18 * DAY
    feeds.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    result = row(db)
    assert result["completed"] == int(mode != "missing")
    assert result["refused"] == int(mode == "refuse")
    assert result["paired"] == int(mode == "ok") and result["scored"] == 1
    assert result["service_full_brier"] == pytest.approx(0.36**2)
    assert result["service_ablation_brier"] == pytest.approx((0.52 if mode == "ok" else 0.5) ** 2)
    if mode == "ok":
        assert result["delta"] == pytest.approx(0.52**2 - 0.36**2)
    else:
        assert result["delta"] is None and result["interval"] is None
    assert science.report(db, "benchmark", "7d")["primary"]["answered"]["n"] == 1
    assert db.integrity()["scores"] == before["forecasts"]
    db.clock = lambda: START + 500 * DAY
    assert ablations.report(db)["as_of"] == iso(START + 365 * DAY)


@pytest.mark.parametrize("kind", ["blind_exclusion", "forecast_exclusion"])
def test_exclusion_prevents_later_synthesis_and_removes_its_denominator(db, kind):
    _, _, aid, fid = issue(db)
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            kind=kind,
            id=key("exclude", fid),
            created_at=db.now(),
            detail=dumps(dict(reason="fixture", freeze_id=fid)),
        )
    assert ablations.execute(db, aid)["skipped"]
    assert row(db)["excluded"] == 1 and not row(db)["pending"]


def test_manual_forecast_not_offered_and_second_threshold_not_reassigned(db):
    feeds, qid, aid, _ = issue(db, manual=True)
    assert row(db)["assigned"] == 1 and not row(db)["exposed"]
    _, other, second = enroll(db, days=21)
    assert other != qid and second == aid and row(db)["assigned"] == 1
    db.clock = lambda: START + DAY
    feeds.server_at = db.clock()
    forecasting.issue(db, other, feeds=feeds, token="other", client=client(db))
    assert not row(db)["exposed"]


@pytest.mark.parametrize("days,cohort", [(7, "benchmark"), (14, "user"), (14, "autonomous")])
def test_eligibility_at_registration(db, days, cohort):
    enroll(db, days=days, cohort=cohort)
    assert not row(db)["assigned"]


def test_both_window_checks_and_disabled_provider_prevent_backfilling(db, monkeypatch):
    _, _, aid, _ = issue(db)
    db.config.provider = "deepseek"
    assert ablations.execute(db, aid)["skipped"]
    db.config.provider = "local"

    def late(*args):
        db.clock = lambda: START + timedelta(minutes=20, microseconds=1)

    monkeypatch.setattr(ablations, "ResearchClient", lambda d: client(d, shadow=True, change=late))
    assert ablations.execute(db, aid)["skipped"]
    assert ablations.execute(db, aid)["skipped"]
    assert not row(db)["completed"]
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM local_calls WHERE purpose='ablation'") == 1


def test_lease_failure_cannot_store_result_and_stale_lease_does_not_hide_a_retry(db, monkeypatch):
    *_, aid, _ = issue(db)
    monkeypatch.setattr(ablations, "ResearchClient", lambda d: client(d, shadow=True))

    def lose(_):
        raise TimeoutError("lost lease")

    with pytest.raises(TimeoutError):
        ablations.execute(db, aid, lease=lose)
    assert not row(db)["completed"]
    assert ablations.execute(db, aid)["recorded"]
    assert row(db)["completed"] == 1
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM local_calls WHERE purpose='ablation'") == 1


def test_duplicate_evidence_is_invalid_without_resampling_or_a_score(db, monkeypatch):
    feeds, qid, aid, _ = issue(db)

    def duplicate(_, out):
        out["against"] = out["support"]

    monkeypatch.setattr(
        ablations, "ResearchClient", lambda d: client(d, shadow=True, change=duplicate)
    )
    result = ablations.execute(db, aid)
    assert result["decision"] == "invalid" and result["skipped"] and not result["official"]
    assert ablations.execute(db, aid)["reused"]
    assert row(db)["invalid"] == 1 and row(db)["refused"] == row(db)["completed"] == 0
    db.clock = lambda: START + 18 * DAY
    feeds.server_at = db.clock()
    settlement.settle(db, qid, feeds=feeds)
    item = row(db)
    assert not item["paired"] and item["scored"] == 1
    assert item["service_ablation_brier"] == 0.25 and item["ablation_brier"] is None
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM local_calls WHERE purpose='ablation'") == 1


@pytest.mark.parametrize("stage", ["nominate", "offer"])
def test_savepoint_preserves_official_forecast_on_failed_auxiliary_registration(
    db, monkeypatch, stage
):
    def broken(t, *args, **kwargs):
        t.insert("artifacts", id="partial", kind="bad", detail="{}", created_at=db.now())
        t.execute("SELECT * FROM missing_table")

    monkeypatch.setattr(ablations, stage, broken)
    *_, fid = issue(db)
    with db.tx() as t:
        assert (
            t.scalar(
                "SELECT probability FROM forecasts WHERE freeze_id=? AND arm='official'", [fid]
            )
            is not None
        )
        assert not t.scalar("SELECT 1 FROM artifacts WHERE id='partial'")
        error = json.loads(t.scalar("SELECT detail FROM artifacts WHERE kind='research_error'"))
        assert error["stage"] == stage and "missing_table" not in dumps(error)
    assert not row(db)["exposed"]


def test_all_reductions_are_local_and_do_not_mutate_originals():
    context = {
        "prior": 1,
        "previous_hypotheses": ["h"],
        "evidence": {
            "A": {
                "reference_class": 1,
                "contrasts": {"hit_examples": [1], "miss_examples": [0], "hit_count": 2},
                "historical_cases": ["a"],
            },
            "B": {"id": "source"},
        },
        "candidate_drivers": {"peer": "peer", "x": "x"},
    }
    original = deepcopy(context)
    for arm in ablations.METHODS:
        reduced = ablations._reduce(context, arm)
        assert reduced != context and context == original
        if arm == "sources":
            assert list(reduced["evidence"]) == ["A"] and "peer" not in reduced["candidate_drivers"]
        elif arm == "examples":
            assert reduced["evidence"]["A"]["contrasts"] == dict(
                hit_examples=[], miss_examples=[], hit_count=2
            )
        elif arm == "memory":
            assert (
                not reduced["previous_hypotheses"]
                and "historical_cases" not in reduced["evidence"]["A"]
            )
    with pytest.raises(InvalidLedger):
        ablations._reduce(context, "unknown")


def test_readers_verify_both_receipts_and_degrade_without_disabling_official_report(
    db, monkeypatch
):
    from predictor.nextgen.interaction import Request, ask
    from predictor.nextgen.presentation import grounded_answer

    _, _, aid, _ = issue(db)
    monkeypatch.setattr(ablations, "ResearchClient", lambda d: client(d, shadow=True))
    ablations.execute(db, aid)
    evidence = ask(db, Request(action="experiments", days=30))
    assert evidence["days"] == 30 and evidence["ablations"] == ablations.report(db)
    assert "累计完成 1 次" in grounded_answer(["experiments"], [dict(result=evidence)], "")
    assert science.dashboard(db, "user", "first")["ablations"] is None
    monkeypatch.setattr(ablations, "_identity", lambda _: False)
    with pytest.raises(InvalidLedger):
        ablations.report(db)
    snapshot = science.dashboard(db, "benchmark", "first")
    assert snapshot["ablations"]["error"] == "InvalidLedger" and snapshot["metrics"]["n"] == 0


def test_contract_cannot_be_changed_after_registration(db, monkeypatch):
    monkeypatch.setitem(ablations.PLAN, "min_lead_days", 5)
    with pytest.raises(InvalidLedger):
        ablations.report(db)
    *_, fid = issue(db)
    with db.tx() as t:
        assert t.scalar("SELECT 1 FROM freezes WHERE id=?", [fid])
        assert not t.scalar("SELECT 1 FROM artifacts WHERE kind='research_assignment'")
