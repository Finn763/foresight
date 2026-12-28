"""前瞻日历、可撤销证据和漏答的独立反例。仅使用内存与每例独立的 SQLite。"""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
import test_science as ledger_rows

from predictor.nextgen import discovery, events, market, science
from predictor.nextgen import evolution as ev
from predictor.nextgen import metrics as m
from predictor.nextgen.common import Config, dumps, iso, key
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.rules import Rule

at = ledger_rows.at
DAY = timedelta(days=1)
TICK = timedelta(microseconds=1)


@pytest.fixture
def db(tmp_path):
    ledger = Ledger(
        Config.model_construct(home=tmp_path, database_url=None, provider="none"),
        clock=lambda: at(90),
    )
    assert not ledger.pg and ledger.init()
    return ledger


def _exclude(t, fid, when, kind="forecast_exclusion"):
    t.insert(
        "artifacts",
        id="exclude-" + fid,
        kind=kind,
        detail=dumps({"freeze_id": fid, "reason": "月度特征缺月"}),
        created_at=iso(when),
    )


def _question(i, day=1, *, event=None, cohort="benchmark"):
    return m.Question(str(i), event or f"e{i}", "price", cohort, at(day), at(day + 20))


def _truth(q, known=None, y=1):
    return replace(
        q, verified=True, outcome=y, known_at=known or q.closes_at, resolved_at=q.closes_at + DAY
    )


def _evaluate(questions, forecasts, **kwargs):
    plan = m.EvaluationPlan(
        "fixed",
        at(0),
        at(60),
        "benchmark",
        strict_blind=True,
        question_ids=tuple(q.question_id for q in questions if q.cohort == "benchmark"),
        trial_index=1,
        training_event_ids=(),
        **kwargs,
    )
    return m.evaluate(plan, questions, forecasts, as_of=at(60))


def _row(q, issued, p, arm="official", group="g", **kwargs):
    return m.Forecast(
        q.question_id,
        group,
        arm,
        issued,
        p,
        blind=arm != "market",
        method_version="m1",
        cutoff_at=at(2),
        **kwargs,
    )


def _trial():
    training = [ev.attribute_error(_truth(_question(i, -30)), 0.1, baseline=0.9) for i in range(3)]
    return ev.register_experiment(
        ev.propose_candidates(training)[0],
        experiment_id="safety",
        registered_at=at(0),
        test_at=at(60),
        trial_index=2,
        horizon="7d",
    )


def _pair(state, q, issued=None, group="g", p=0.1):
    return ev.shadow_pair(
        state,
        q,
        group_id=group,
        issued_at=issued or q.registered_at + DAY,
        probability=p,
        baseline=1 - p,
        specialist=p,
    )


@pytest.mark.parametrize("delay", [-TICK, timedelta(), TICK])
def test_exact_actual_lead_is_a_veto_never_an_instruction_to_rewind(delay):
    q = _question("touch")
    earlier = _row(q, at(3), 0.97, group="old")
    chosen = _row(q, at(10) + delay, 0.1)
    truth = _truth(q, known=at(17))
    result = _evaluate([truth], [earlier, chosen])
    audit = result["primary_rows"][0]
    assert audit["group_id"] == "g"
    assert audit["p"] == (0.1 if delay <= timedelta() else 0.5)
    assert result["primary"]["disqualified"] == int(delay > timedelta())

    trial = _trial()
    pairs = [_pair(trial, q, at(3), "old", 0.97), _pair(trial, q, chosen.issued_at)]
    stats = ev.advance_experiment(trial, pairs, [truth], as_of=at(60))["stats"]
    assert stats["scored"] == int(delay <= timedelta())
    if stats["scored"]:
        assert stats["gain"] == pytest.approx(0.4736)


def test_early_reveal_cannot_remove_loss_or_create_a_promotion():
    trial = _trial()
    qs = [_question(i + 10) for i in range(300)]
    fs = [_row(q, at(3), 0.9) for q in qs]
    pairs = [_pair(trial, q) for q in qs]
    truth = [_truth(q) for q in qs]
    truth[0] = _truth(qs[0], known=at(14) - TICK)
    result = _evaluate(truth, fs)
    assert result["exclusions"]["7d"]["early_outcome"] == 1
    assert result["primary"]["service"]["n"] == 300
    assert result["primary"]["answered"]["n"] == 299
    assert result["primary"]["service"]["brier"] == pytest.approx((299 * 0.01 + 0.25) / 300)
    decision = ev.advance_experiment(trial, pairs, truth, as_of=at(60))
    assert decision["status"] == "retired" and decision["stats"]["scored"] == 299


@pytest.mark.parametrize(
    "arm,offset,ok",
    [
        ("market", -TICK, False),
        ("market", timedelta(), False),
        ("market", TICK, True),
        ("market", timedelta(seconds=300), True),
        ("market", timedelta(seconds=300) + TICK, False),
        ("baseline", -TICK, False),
        ("baseline", timedelta(), True),
        ("baseline", TICK, False),
    ],
)
def test_same_group_does_not_authorize_a_different_comparison_clock(arm, offset, ok):
    q = _truth(_question("a"))
    own = _row(q, at(3), 0.8)
    ref = _row(q, at(3) + offset, 0.5, arm)
    result = _evaluate([q], [own, ref], reference=arm)
    assert result["primary"]["paired"]["n"] == int(ok)
    assert result["primary"]["answered"]["n"] == 1
    if arm == "market":
        assert _evaluate([q], [ref], reference=arm)["primary"]["service_paired"]["n"] == 0


def test_service_fallback_is_never_a_market_price_or_an_answer():
    qs = [_truth(_question(i)) for i in range(5)]
    fs = [
        _row(qs[0], at(3), 0.8),
        _row(qs[1], at(3), None, refused=True),
        _row(qs[2], at(3), 0.9, eligible=False),
        _row(qs[3], at(3), None),
    ]
    fs.extend(_row(q, at(3), 0.4, "baseline") for q in qs)
    report = _evaluate(qs, fs, fallback=0.2)
    p = report["primary"]
    assert (p["refused"], p["disqualified"], p["missing"], p["substituted"]) == (1, 1, 2, 4)
    assert p["service"]["brier"] == pytest.approx((0.04 + 4 * 0.64) / 5)
    assert p["answered"]["brier"] == pytest.approx(0.04)
    assert p["paired"]["n"] == 1 and p["service_paired"]["n"] == 5
    assert not report["can_claim"]


@pytest.mark.parametrize(
    "cohort,delay,expected",
    [
        ("user", -TICK, 0),
        ("autonomous", timedelta(), 0),
        ("user", TICK, 1),
        ("replay", -TICK, 1),
    ],
)
def test_public_sibling_during_research_purges_even_a_later_withdrawn_truth(
    cohort, delay, expected
):
    q = _question("live")
    sibling = _question("old", 0, event=q.event_id, cohort=cohort)
    old = replace(_truth(sibling, at(3) + delay), verified=False)
    questions = [_truth(q), old]
    primary = _evaluate(questions, [_row(q, at(3), 0.8)])["primary"]
    assert primary["oos"]["n"] == expected
    assert primary["service"]["n"] == 1
    state = _trial()
    pair = _pair(state, q, at(3))
    result = ev.advance_experiment(state, [pair], questions, as_of=at(60))
    assert result["stats"]["scored"] == expected
    assert bool(result["stats"]["known_events"]) is (not expected)


def test_incomplete_monitor_window_includes_pending_and_never_retests_late_labels():
    state = _trial()
    qs = [_question(i + 10) for i in range(300)]
    active = ev.advance_experiment(
        state, [_pair(state, q) for q in qs], list(map(_truth, qs)), as_of=at(60)
    )
    q, pending = _question("m", 70), _question("later", 70)
    pairs = [_pair(active, q), _pair(active, pending)]
    first = ev.advance_experiment(active, pairs, [_truth(q), pending], as_of=at(150))
    assert first["stats"]["eligible"] == 2 and first["stats"]["scored"] == 1
    assert first["stats"]["best_case_upper"] == 1
    assert first["stats"]["cumulative"]["events"] == 1
    assert first["monitor_bounds"][pending.event_id] == 1
    assert pending.event_id not in first["monitor_gains"]
    later = replace(_truth(pending), resolved_at=at(170))
    second = ev.advance_experiment(first, pairs, [_truth(q), later], as_of=at(240))
    assert second["stats"]["eligible"] == 0 and second["stats"]["cumulative"]["events"] == 1
    assert second["look"] == 2
    assert second["stats"]["alpha"] < first["stats"]["alpha"]
    altered = [_pair(active, q, p=0.3), pairs[1]]
    stopped = ev.advance_experiment(second, altered, [_truth(q), later], as_of=at(241))
    assert stopped["status"] == "rolled_back"
    assert stopped["stats"]["invalidated_question_ids"] == ["m"]
    assert not stopped["monitor_gains"] and stopped["look"] == 2


def test_freeze_exclusion_is_effective_at_its_real_time_and_preserves_service(db):
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "q")
        ledger_rows.freeze(t, "q", p=0.99)
        ledger_rows.settle(t, "q")
        _exclude(t, "f-q-3", at(30))
    db.clock = lambda: at(30) - TICK
    assert science.report(db)["primary"]["answered"]["n"] == 1
    db.clock = lambda: at(30)
    for arm in ("official", "raw", "specialist", "baseline"):
        ref = "official" if arm == "baseline" else "baseline"
        r = science.report(db, "autonomous", "7d", ref, strict=False, arm=arm)
        assert r["excluded_freezes"] == 1 and r["disputed"] == 0
        assert r["primary"]["service"]["n"] == r["primary"]["disqualified"] == 1
        assert r["primary"]["service"]["brier"] == 0.25
        assert r["primary"]["answered"]["n"] == r["primary"]["oos"]["n"] == 0
        assert r["primary"]["service_paired"]["n"] == 0
        assert r["domains"]["tech"]["disqualified"] == r["rolling"][0]["disqualified"] == 1
        assert r["annual"][0]["primary"]["disqualified"] == 1
    assert science.report(db)["primary"]["cost_per_question"] == 0.2
    assert science.evolve(db)["registered"] == 0
    dashboard = science.dashboard(db)
    assert dashboard["errors"] == []
    assert dashboard["metrics"]["n"] == dashboard["metrics"]["disqualified"] == 1
    assert all(r["n"] == 0 for r in dashboard["metrics"]["comparisons"])
    with db.tx() as t:
        attr = json.loads(t.scalar("SELECT detail FROM attributions"))
        assert not attr["eligible"] and attr["loss"] is None
        assert t.scalar("SELECT COUNT(*) FROM forecasts") == 4


def test_pending_freeze_exclusion_never_creates_training_support_or_shadow_rows(db):
    ledger_rows.seed(db)
    db.clock = lambda: at(110)
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "excluded", day=95)
        ledger_rows.freeze(t, "excluded", day=96)
        _exclude(t, "f-excluded-96", at(103))
        assert (
            science.freeze_pairs(
                t, "excluded", "f-excluded-96", at(96), at(96) - timedelta(minutes=1), 0.1, 0.9, 0.3
            )
            == 0
        )
    report = science.report(db, horizon="7d")
    assert report["primary"]["pending"] == 1 and report["excluded_freezes"] == 1
    with db.tx(write=True) as t:
        ledger_rows.settle(t, "excluded", day=116)
    db.clock = lambda: at(120)
    assert science.evolve(db)["testing"] == 0
    with db.tx() as t:
        assert not t.scalar("SELECT COUNT(*) FROM experiment_pairs")
        row = t.scalar("SELECT detail FROM attributions WHERE question_id='excluded'")
        assert not json.loads(row)["eligible"]


def test_excluding_an_already_observed_pair_stops_trial_without_rewriting_its_snapshot(db):
    ledger_rows.seed(db)
    db.clock = lambda: at(110)
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "exclude", day=95)
        assert ledger_rows.freeze(t, "exclude", day=96, pair=True) == 1
    assert science.evolve(db)["testing"] == 1
    db.clock = lambda: at(111)
    with db.tx(write=True) as t:
        _exclude(t, "f-exclude-96", db.clock())
    assert science.evolve(db)["retired"] == 1
    assert science.evolve(db)["decisions"] == 0
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM experiment_pairs") == 1
        assert t.scalar("SELECT COUNT(*) FROM decisions WHERE status='testing'") == 1


@pytest.mark.parametrize("cause", ["training", "promotion", "monitor_label", "monitor_group"])
def test_revocation_disables_live_strategy_before_evolve_and_is_terminal(db, cause):
    ledger_rows.promote(db)
    db.clock = lambda: at(545)
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "monitor", day=460, start=366)
        assert ledger_rows.freeze(t, "monitor", day=462, pair=True, extra={"official": 0.42}) == 1
        ledger_rows.settle(t, "monitor", day=481)
    assert science.evolve(db)["rolled_back"] == 0
    db.clock = lambda: at(546)
    with db.tx(write=True) as t:
        first = science._states(t)[0]
        assert first["evidence"]["monitor"]["look"] == 1
        assert first["monitor_gains"] and first["look"] == 1
        assert science.active_strategy(t, "tech", "autonomous") == "base-v1:tech"
        if cause == "training":
            _exclude(t, "f-tech-autonomous-seed0-3", db.clock())
        elif cause == "promotion":
            _exclude(t, "f-valid0-102", db.clock())
        elif cause == "monitor_label":
            ledger_rows.revoke(t, "monitor", 546)
        else:
            _exclude(t, "f-monitor-462", db.clock())
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
    inactive = science.dashboard(db)
    assert inactive["experiments"][0]["suspended"]
    assert inactive["experiments"][0]["delta"] is None
    assert not inactive["lessons"]
    assert science.evolve(db)["rolled_back"] == 1
    assert science.evolve(db)["decisions"] == 0
    with db.tx() as t:
        state = science._states(t)[0]
        assert state["status"] == "rolled_back" and state["stats"]["safety_stop"]
        assert not state["monitor_gains"] and not state["monitor_bounds"]
        assert state["look"] == 1
        assert science.active_strategy(t, "tech", "autonomous") == "identity"


def test_sibling_known_at_issue_stays_out_of_experiments_after_being_disputed(db):
    ledger_rows.seed(db)
    db.clock = lambda: at(130)
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "other", event="match", day=91, close=97, cohort="user")
        ledger_rows.settle(t, "other", day=98, exclude=True)
        ledger_rows.enroll(t, "sample", event="match", day=95)
        assert ledger_rows.freeze(t, "sample", day=100, pair=True) == 0
        ledger_rows.settle(t, "sample", day=116)
    assert science.evolve(db)["testing"] == 0
    r = science.report(db, "autonomous", "7d")
    assert r["primary"]["answered"]["n"] == 4 and r["primary"]["oos"]["n"] == 3
    with db.tx() as t:
        attr = t.scalar("SELECT detail FROM attributions WHERE question_id='sample'")
        assert not json.loads(attr)["eligible"]


def test_old_plan_reads_after_new_plan_and_rejects_in_place_rewriting(db, monkeypatch):
    monkeypatch.setattr(ledger_rows, "PLAN", science._PLAN_V1)
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "old", cohort="benchmark")
        ledger_rows.freeze(t, "old", method="policy-v1")
        ledger_rows.settle(t, "old")
    newer = dict(science._PLAN_V1, policy="policy-v2", selection="new panel")
    monkeypatch.setattr(science, "PLAN", newer)
    monkeypatch.setattr(ledger_rows, "PLAN", newer)
    db.clock = lambda: at(401)
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "next", day=370, start=366, cohort="benchmark")
        ledger_rows.freeze(t, "next", day=372, method="policy-v2")
        ledger_rows.settle(t, "next", day=391)
    r = science.report(db, "benchmark", "7d")
    assert r["primary"]["answered"]["n"] == 2
    assert [a["plan"]["arm_version"] for a in r["annual"]] == ["policy-v1", "policy-v2"]
    assert [a["plan"]["trial_index"] for a in r["annual"]] == [1, 3]
    assert science.evolve(db)["attributions"] == 2
    monkeypatch.setattr(ledger_rows, "PLAN", dict(newer, min_gain=0.001))
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "rewritten", cohort="user")
    with pytest.raises(InvalidLedger):
        science.report(db, "user")


def test_excluding_the_last_update_never_reinstates_a_winning_old_value(db):
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "q")
        ledger_rows.freeze(t, "q", day=3, p=0.99)
        ledger_rows.freeze(t, "q", day=9, p=0.01)
        ledger_rows.settle(t, "q")
        _exclude(t, "f-q-9", at(23))
    result = science.report(db, horizon="7d")
    assert result["horizons"]["first"]["answered"]["n"] == 1
    assert result["primary"]["disqualified"] == 1
    assert result["primary"]["service"]["brier"] == 0.25
    assert result["primary"]["service_paired"]["n"] == 0
    science.evolve(db)
    with db.tx() as t:
        attr = json.loads(t.scalar("SELECT detail FROM attributions"))
        assert not attr["eligible"] and attr["loss"] is None


def test_later_update_after_sibling_reveal_does_not_taint_earlier_horizon(db):
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "prior", event="shared", cohort="user", close=16)
        ledger_rows.enroll(t, "later", event="shared")
        ledger_rows.freeze(t, "later", day=3)
        ledger_rows.settle(t, "prior", day=17)
        ledger_rows.freeze(t, "later", day=18)
        ledger_rows.settle(t, "later")
    report = science.report(db, horizon="7d")
    assert report["primary"]["oos"]["n"] == 1
    assert report["horizons"]["final"]["oos"]["n"] == 0
    science.evolve(db)
    with db.tx() as t:
        attr = json.loads(t.scalar("SELECT detail FROM attributions WHERE question_id='later'"))
        assert attr["eligible"] and attr["freeze_id"] == "f-later-3"


@pytest.mark.parametrize(
    "price,receipt,paired,audited",
    [
        (0.5, "fresh", 1, 1),
        (0.5, "absent", 1, 0),
        (0.5, "mismatch", 0, 0),
        (0.5000000000001, "fresh", 0, 0),
    ],
)
def test_market_midpoint_and_read_receipt_must_match_the_actual_freeze(
    db, price, receipt, paired, audited
):
    read = at(3) + timedelta(seconds=30)
    observed = read - timedelta(seconds=2)
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "q")
        ledger_rows.freeze(t, "q")
        ledger_rows.settle(t, "q")
        t.insert(
            "evidence",
            id="price",
            url="https://example.org/offline",
            source="quote",
            title="报价",
            summary="双边价",
            available_at=iso(read),
            fetched_at=iso(read),
            version=1,
            digest="test",
            fingerprint="test",
            retention="facts",
            trust="market",
            isolation="quote",
            metadata="{}",
        )
        if receipt != "absent":
            t.insert(
                "checks",
                id="receipt",
                evidence_id="price",
                snapshot="test",
                checked_at=iso(read),
                source_date=iso(observed if receipt == "fresh" else observed - TICK),
            )
        t.insert(
            "quotes",
            id="quote",
            freeze_id="f-q-3",
            provider="fixture",
            contract="q",
            bid=0.44,
            ask=0.56,
            observed_at=iso(observed),
            fetched_at=iso(read),
            evidence_id="price",
        )
        t.insert(
            "forecasts",
            id="mid",
            freeze_id="f-q-3",
            question_id="q",
            arm="market",
            probability=price,
            method="kalshi-mid@1",
            parameters="{}",
            created_at=iso(read + TICK),
            cutoff=iso(at(3) - timedelta(minutes=1)),
            rationale="中点",
            strict_blind=0,
            cost_micro=0,
        )
    result = science.report(db, reference="market")
    assert result["primary"]["answered"]["n"] == 1
    assert result["primary"]["paired"]["n"] == paired
    assert result["quote_audit"]["receipts"] == audited
    assert not result["can_claim_market"]
    if paired:
        row = result["primary_rows"][0]
        assert row["market_clock"] == ("receipt" if audited else "issued_at")
        assert row["quote"]["age_seconds"] == 2
        assert row["quote"]["read_delay_seconds"] == 30


@pytest.mark.parametrize("decision", ["refuse", "failed", "defer"])
def test_attempt_costs_are_arm_specific_and_engine_only_refusal_is_not_an_agent_call(db, decision):
    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "attempt")
        t.insert(
            "research",
            id="r",
            question_id="attempt",
            started_at=iso(at(1)),
            cutoff=iso(at(2)),
            finished_at=iso(at(3)),
            decision=decision,
            reason="调用结束",
            plan="[]",
            strict_blind=1,
            record=dumps(
                {
                    "calls": [
                        {"purpose": "plan", "micro": 50000},
                        {"purpose": "zero_shot", "micro": 20000},
                    ]
                }
            ),
        )
        ledger_rows.settle(t, "attempt")
        ledger_rows.enroll(t, "engine", cohort="user")
        ledger_rows.freeze(t, "engine", decision="refuse")
        ledger_rows.settle(t, "engine")
    for arm, cost in (("agent", 0.05), ("official", 0.05), ("zero_shot", 0.02)):
        primary = science.report(db, arm=arm)["primary"]
        assert primary["cost_per_question"] == cost
        assert primary["refused"] == int(decision == "refuse" and arm != "zero_shot")
        assert primary["missing"] == 1 - primary["refused"]
    assert science.report(db, "user", arm="agent")["primary"]["missing"] == 1


def test_offline_market_arrays_cannot_certify_a_receipt_or_lower_statistical_floors():
    qs = [_truth(_question(i)) for i in range(300)]
    fs = [
        replace(_row(q, at(3), p, arm), cutoff_at=None)
        for q in qs
        for arm, p in (("official", 0.99), ("market", 0.01))
    ]
    result = _evaluate(qs, fs, reference="market")
    assert result["primary"]["paired"]["n"] == 300
    assert {r["market_clock"] for r in result["primary_rows"]} == {"aligned_only"}
    assert not result["can_claim_market"]
    smaller = _evaluate(qs[:299], fs, reference="market", min_events=30)
    assert not smaller["can_claim"] and "独立事件数不足" in smaller["reasons"]


def test_claim_uses_complete_service_test_even_at_exact_coverage_threshold():
    qs = [_truth(_question(i)) for i in range(1000)]
    fs = [_row(q, at(3), 1.0) for q in qs[:950]]
    fs += [_row(q, at(3), 0.8 if i < 950 else 1.0, "baseline") for i, q in enumerate(qs)]
    report = _evaluate(qs, fs)
    primary = report["primary"]
    assert primary["coverage"] == primary["event_coverage"] == 0.95
    assert primary["paired"]["ci"][0] > 0.015
    assert primary["service_paired"]["n"] == 1000
    assert primary["service_paired"]["gain"] == pytest.approx(0.0255)
    assert primary["service_paired"]["ci"][0] < 0.015 and not report["can_claim"]


def test_partial_cluster_sensitivity_bounds_both_mean_and_variance():
    full = {str(i): -0.03 for i in range(600)}
    alpha = 0.001
    robust = m.sensitivity_upper(full, {"partial": -0.6}, alpha=alpha)
    # 只用均值上界重算平方和会产生更窄的区间，甚至小于另一种补全的真实上界。
    uppers = [
        m.clustered_test([*full.items(), ("partial", gain)], alpha=alpha)["ci"][1]
        for gain in (-0.85, -0.8, -0.7, -0.6)
    ]
    assert uppers[-1] < uppers[0] <= robust
    assert max(uppers) <= robust
    with pytest.raises(ValueError):
        m.sensitivity_upper(full, {"1": 0}, alpha=alpha)


def test_missing_strategy_input_cannot_pad_a_successful_trial():
    trial = _trial()
    qs = [_question(i + 10) for i in range(301)]
    pairs = [_pair(trial, q) for q in qs[:-1]]
    pairs.append(
        ev.shadow_pair(trial, qs[-1], group_id="missing", issued_at=at(2), probability=0.1)
    )
    result = ev.advance_experiment(trial, pairs, list(map(_truth, qs)), as_of=at(60))
    assert result["status"] == "retired"
    assert result["stats"]["scored"] == 300 and result["stats"]["eligible"] == 301
    assert result["stats"]["p_value"] is None


def test_removing_previous_user_sibling_cannot_rescue_a_later_test():
    trial = _trial()
    q = _question("live", day=25)
    pair = _pair(trial, q)
    old = _truth(_question("old", day=1, cohort="user", event=q.event_id))
    testing = ev.advance_experiment(trial, [pair], [q, old], as_of=at(27))
    result = ev.advance_experiment(testing, [pair], [_truth(q)], as_of=at(60))
    assert result["stats"]["scored"] == 0
    assert result["stats"]["known_events"] == {q.event_id: at(21).isoformat()}


def test_threshold_change_cannot_be_hidden_by_reserializing_the_decision():
    state = _trial()
    state["min_gain"] = 0.001
    with pytest.raises(ValueError, match="冻结"):
        ev.advance_experiment(ev._seal(state), [], [], as_of=at(60))


def test_monitor_cannot_fall_back_to_older_group_when_latest_is_missing_or_withdrawn(db):
    ledger_rows.promote(db)
    db.clock = lambda: at(545)
    with db.tx(write=True) as t:
        for name in ("withdrawn", "missing"):
            ledger_rows.enroll(t, name, day=460, start=366)
            assert ledger_rows.freeze(t, name, day=462, pair=True, extra={"official": 0.42}) == 1
            ledger_rows.freeze(t, name, day=465, pair=name == "withdrawn", extra={"official": 0.42})
            ledger_rows.settle(t, name, day=481)
        _exclude(t, "f-withdrawn-465", at(470))
    assert not science.evolve(db)["rolled_back"]
    with db.tx() as t:
        state = science._states(t)[0]
        assert state["stats"]["eligible"] == 2 and state["stats"]["scored"] == 0
        assert state["stats"]["best_case_upper"] == 1 and not state["monitor_gains"]


def test_blind_only_exclusion_preserves_service_without_authorizing_trials(db):
    with db.tx(write=True) as t:
        for i in range(3):
            qid = f"manual{i}"
            ledger_rows.enroll(t, qid, domain="macro")
            ledger_rows.freeze(t, qid)
            ledger_rows.settle(t, qid)
            _exclude(t, f"f-{qid}-3", at(24), "blind_exclusion")
    db.clock = lambda: at(24) - TICK
    assert science.report(db)["primary"]["answered"]["n"] == 3
    db.clock = lambda: at(24)
    strict = science.report(db, horizon="7d")
    assert strict["blind_exclusions"] == 3 and strict["excluded_freezes"] == 0
    assert strict["primary"]["disqualified"] == strict["primary"]["service"]["n"] == 3
    assert strict["primary"]["service_paired"]["n"] == 0
    raw = science.report(db, horizon="7d", strict=False)
    assert raw["primary"]["answered"]["n"] == raw["primary"]["paired"]["n"] == 3
    assert raw["primary"]["answered"]["brier"] == pytest.approx(0.81)
    assert raw["primary"]["cost_per_question"] == pytest.approx(0.2)
    assert science.evolve(db)["registered"] == 0
    with db.tx() as t:
        assert all(
            not json.loads(a["detail"])["eligible"]
            for a in t.all("SELECT detail FROM attributions")
        )


def test_blind_only_exclusion_of_an_existing_promotion_takes_effect_immediately(db):
    ledger_rows.promote(db)
    with db.tx(write=True) as t:
        _exclude(t, "f-valid0-102", db.clock(), "blind_exclusion")
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
    assert science.evolve(db)["rolled_back"] == 1
    assert science.report(db, strict=False)["primary"]["answered"]["n"] == 303
    assert science.report(db)["primary"]["answered"]["n"] == 302


def _panel_question(
    db, name, day, *, extended=False, operator="gt", metric="UNRATE", cohort="benchmark", length=20
):
    db.clock = lambda: at(day)
    domain = "tech" if extended else "macro"
    adapter = "tech:langchain" if extended else "macro:" + metric
    rule = Rule(
        subject=name,
        metric="releases" if extended else metric,
        measurement="first_release",
        unit="%",
        region="US",
        precision=1,
        threshold="4.2",
        operator=operator,
        period="2024-01-01",
        window_start=at(day),
        window_end=at(day + length),
        source=f"https://api.stlouisfed.org/fred/series/observations?series_id={metric}&output_type=4",
        claim="离线合约 " + name,
        exceptions=("撤销",),
    )
    with db.tx(write=True) as t:
        eid = events.event(
            t,
            db.now(),
            entity=events.Identity("test", name, name),
            subject_key=name,
            title=name,
            summary=name,
            domain=domain,
            topics=[],
        )
    qid = events.register(
        db,
        eid,
        rule,
        deadline=rule.window_end,
        adapter=adapter,
        cohort=cohort,
        params={"panel": events.PANEL_PLAN["selection"]} if extended else {},
    )
    return qid, rule


def _panel_settle(t, qid, rule):
    known = rule.window_end
    checked = iso(known + DAY)
    t.insert(
        "adjudications",
        id="judge-" + qid,
        question_id=qid,
        rule_hash=t.scalar("SELECT rule_hash FROM questions WHERE id=?", [qid]),
        status="verified",
        reason="离线确定性输入",
        evidence_ids="[]",
        observations="[]",
        created_at=checked,
    )
    t.insert(
        "resolutions",
        id="truth-" + qid,
        question_id=qid,
        adjudication_id="judge-" + qid,
        outcome=1,
        status="verified",
        observed_at=iso(known),
        verified_at=checked,
    )


def _panel_quote(t, qid, rule, day, *, wrong_ticker=False):
    ticker = market.contract(rule)
    assert ticker
    if wrong_ticker:
        ticker += "-WRONG"
    read = at(day) + timedelta(seconds=10)
    observed = read - timedelta(seconds=2)
    fid = f"f-{qid}-{day}"
    eid = "doc-" + qid
    t.insert(
        "evidence",
        id=eid,
        url=market.KALSHI + ticker,
        source="Kalshi",
        title="测试报价",
        summary="测试双边价",
        available_at=iso(read),
        fetched_at=iso(read),
        version=day,
        digest="fixture",
        fingerprint="fixture",
        retention="facts",
        trust="market",
        isolation="quote",
        metadata=dumps({"signature": "fixture"}),
    )
    t.insert(
        "checks",
        id="receipt-" + qid,
        evidence_id=eid,
        snapshot="fixture",
        checked_at=iso(read),
        source_date=iso(observed),
    )
    t.insert(
        "quotes",
        id="quote-" + qid,
        freeze_id=fid,
        provider="Kalshi",
        contract=ticker,
        bid=0.45,
        ask=0.55,
        observed_at=iso(observed),
        fetched_at=iso(read),
        evidence_id=eid,
    )
    t.insert(
        "forecasts",
        id="mid-" + qid,
        freeze_id=fid,
        question_id=qid,
        arm="market",
        probability=0.5,
        method="kalshi-mid@1",
        parameters="{}",
        created_at=iso(read + TICK),
        cutoff=iso(at(day) - timedelta(minutes=1)),
        rationale="中点",
        strict_blind=0,
        cost_micro=0,
    )


def test_extension_market_uses_only_new_original_plan_unrate_and_preserves_both_primary_clocks(db):
    old, rule = _panel_question(db, "old", 1)
    with db.tx(write=True) as t:
        ledger_rows.freeze(t, old, day=3)
        _panel_quote(t, old, rule, 3)
        _panel_settle(t, old, rule)
        registration = discovery.register_extension(t, iso(at(30)))
    panel, _ = _panel_question(db, "new-project", 30, extended=True)
    matches = set()
    for name, day, operator, metric in [
        ("same-instant", 30, "gt", "UNRATE"),
        ("match", 31, "gt", "UNRATE"),
        ("wrong", 32, "gt", "UNRATE"),
        ("unlisted", 33, "gt", "PAYEMS"),
        ("direction", 34, "ge", "UNRATE"),
        ("next-year", 370, "gt", "UNRATE"),
        ("past-end", 395, "gt", "UNRATE"),
    ]:
        qid, rule = _panel_question(db, name, day, operator=operator, metric=metric)
        with db.tx(write=True) as t:
            ledger_rows.freeze(t, qid, day=day + 1)
            if name in ("same-instant", "match", "wrong", "past-end"):
                _panel_quote(t, qid, rule, day + 1, wrong_ticker=name == "wrong")
            if name in ("match", "wrong", "next-year"):
                matches.add(qid)
            _panel_settle(t, qid, rule)
    db.clock = lambda: at(421)
    result = science.report(db, "benchmark", "7d")
    initial, extension, following = result["annual"]
    assert [a["plan"]["trial_index"] for a in result["annual"]] == [1, 4, 3]
    assert old in initial["plan"]["question_ids"] and old not in following["plan"]["question_ids"]
    assert panel not in result["plan"]["question_ids"]
    assert extension["plan"]["question_ids"] == [panel]
    assert extension["protocol_id"] == registration["id"]
    assert "independent_tests" not in initial and "independent_tests" not in following
    aux = extension["independent_tests"]
    assert aux["zero_shot"]["plan"]["question_ids"] == [panel]
    assert aux["zero_shot"]["plan"]["trial_index"] == 6
    control = aux["market"]
    assert control["plan"]["trial_index"] == 8
    assert set(control["plan"]["question_ids"]) == matches
    assert control["plan"]["test_at"] == extension["plan"]["test_at"]
    assert control["plan"]["registered_at"] == extension["plan"]["registered_at"]
    assert control["reference_audit"]["source_selection"] == events.PLAN["selection"]
    assert len(control["reference_audit"]["source_cohort_ids"]) == 2
    assert control["primary"]["service"]["n"] == 3
    assert control["primary"]["paired"]["n"] == control["quote_audit"]["receipts"] == 1
    assert control["reference_audit"]["unmatched"] == 2
    assert not control["can_claim"] and not control["can_claim_market"]
    standalone = science.report(db, "benchmark", "7d", "market")
    assert standalone["primary"] == control["primary"]
    assert standalone["alpha"] == m.trial_alpha(8)
    assert not standalone["exploratory"]
    board = science.dashboard(db, "benchmark", "7d")["metrics"]
    comparisons = {row["arm"]: row for row in board["comparisons"]}
    observed = comparisons["market"]
    assert observed["selection"] == events.PANEL_PLAN["selection"]
    assert observed["source_selection"] == events.PLAN["selection"]
    assert observed["n"] == len(observed["question_ids"]) == 1
    assert set(observed["question_ids"]) < matches
    assert observed["denominator"] == 3 and observed["coverage"] == pytest.approx(1 / 3)
    assert observed["service_brier"] == pytest.approx(0.81)
    assert observed["brier"] == 0.25
    assert observed["delta"] == pytest.approx(0.25 - 0.81)
    assert comparisons["zero_shot"]["denominator"] == 0


def _freeze_with_local_receipt(
    t, qid, rule, *, kind="valid", version="research-1.1", arm_version=None
):
    # All call and forecast rows below are synthetic. No client or model is created.
    stamp = iso(rule.window_start + DAY)
    cutoff = iso(rule.window_start + DAY - timedelta(seconds=1))
    call_id, study, fid, eid = ("call-" + qid, "study-" + qid, "group-" + qid, "doc-" + qid)
    model = "offline-fixture"
    record = {
        "calls": [{"id": call_id, "purpose": "zero_shot", "model": model, "micro": 0}],
        "version": "other" if kind == "version" else version,
    }
    context = {"as_of": cutoff, "contract": rule.model_dump(mode="json")}
    if kind == "extra":
        context["history"] = [0.3]
    if kind != "missing":
        t.insert(
            "local_calls",
            id=call_id,
            question_id=qid,
            purpose="zero_shot",
            model=model,
            request_json=dumps(
                {
                    "model": model,
                    **({"tools": [{"type": "web_search"}]} if kind == "tools" else {}),
                    "messages": [
                        {"role": "system", "content": science._ZERO_SYSTEM},
                        {"role": "user", "content": dumps(context)},
                    ],
                }
            ),
            response_json=dumps({"probability": 0.1 if kind != "mismatch" else 0.9}),
            usage_json="{}",
            created_at=stamp if kind == "late" else cutoff,
        )
    t.insert(
        "research",
        id=study,
        question_id=qid,
        started_at=cutoff,
        cutoff=cutoff,
        finished_at=stamp,
        decision="forecast",
        reason="离线签发",
        plan="[]",
        record=dumps(record),
        strict_blind=1,
    )
    t.insert(
        "evidence",
        id=eid,
        url="https://example.org/" + qid,
        source="fixture",
        title="测试事实",
        summary="测试事实",
        available_at=cutoff,
        fetched_at=cutoff,
        version=1,
        digest="fixture",
        fingerprint="fixture",
        retention="facts",
        trust="official",
        isolation="structured",
        metadata="{}",
    )
    t.insert(
        "readings",
        id="read-" + qid,
        research_id=study,
        evidence_id=eid,
        consumer="engine",
        payload="{}",
    )
    t.insert(
        "freezes",
        id=fid,
        question_id=qid,
        research_id=study,
        frozen_at=stamp,
        manifest="{}",
        digest="fixture",
        idempotency=fid,
    )
    for arm, p, method in (
        ("official", 0.95, "policy-v1"),
        ("baseline", 0.95, "fixture@1"),
        ("zero_shot", 0.1, "zero-shot/offline-fixture@" + (arm_version or record["version"])),
    ):
        t.insert(
            "forecasts",
            id=fid + arm,
            freeze_id=fid,
            question_id=qid,
            arm=arm,
            probability=p,
            method=method,
            cutoff=cutoff,
            created_at=stamp,
            parameters="{}",
            rationale="离线",
            strict_blind=1,
            cost_micro=0,
        )
    _panel_settle(t, qid, rule)


def test_only_actual_matching_zero_shot_receipts_can_enter_the_predeclared_test(db):
    with db.tx(write=True) as t:
        discovery.register_extension(t, iso(at(30)))
    for day, kind in enumerate(
        ("valid", "extra", "missing", "mismatch", "late", "blind", "tools", "version"), start=31
    ):
        qid, rule = _panel_question(db, kind, day, extended=True)
        with db.tx(write=True) as t:
            _freeze_with_local_receipt(t, qid, rule, kind=kind)
            if kind == "blind":
                _exclude(t, "group-" + qid, at(40), "blind_exclusion")
    db.clock = lambda: at(395)
    result = science.report(db, "benchmark", "7d", "zero_shot")
    assert result["test_kind"] == "independent" and result["registered"] == 8
    assert result["primary"]["disqualified"] == 1
    assert result["reference_audit"]["matched"] == 1 and result["reference_audit"]["unmatched"] == 7
    (row,) = [r for r in result["primary_rows"] if r["ref"] is not None]
    assert row["model_call_id"] == "call-" + row["question_id"]
    assert len(row["request_digest"]) == 64
    assert not result["can_claim"]
    assert science.report(db, "benchmark", "7d")["primary"]["paired"]["n"] == 7


def test_zero_shot_can_pass_only_its_own_fixed_test_when_primary_does_not(db):
    db.clock = lambda: at(31)
    with db.tx(write=True) as t:
        discovery.register_extension(t, iso(at(30)))
        for i in range(300):
            name = f"offline-{i}"
            rule = Rule(
                subject=name,
                metric="count",
                measurement="value",
                threshold="2",
                operator="gt",
                unit="items",
                source="https://example.org/study",
                window_start=at(31),
                window_end=at(51),
                claim=name,
                exceptions=("撤销",),
            )
            eid = events.event(
                t,
                db.now(),
                entity=events.Identity("fixture", name, name),
                subject_key=name,
                title=name,
                summary=name,
                domain="tech",
                topics=[],
            )
            qid = events.register(
                db,
                eid,
                rule,
                deadline=rule.window_end,
                adapter="tech:langchain",
                params={"panel": events.PANEL_PLAN["selection"]},
                cohort="benchmark",
                tx=t,
            )
            _freeze_with_local_receipt(t, qid, rule)
    db.clock = lambda: at(395) - TICK
    assert not science.report(db, "benchmark", "7d", "zero_shot")["can_claim"]
    db.clock = lambda: at(395)
    result = science.report(db, "benchmark", "7d")
    assert result["alpha"] == m.trial_alpha(4) and not result["can_claim"]
    (window,) = result["annual"]
    controls = window["independent_tests"]
    assert controls["zero_shot"]["alpha"] == m.trial_alpha(6)
    assert controls["zero_shot"]["primary"]["paired"]["events"] == 300
    assert controls["zero_shot"]["can_claim"]
    assert not controls["market"]["registered"] and not controls["market"]["can_claim"]
    assert not science.report(db, "benchmark", "1d", "zero_shot")["can_claim"]
    assert not science.report(db, "benchmark", "7d", "zero_shot", strict=False)["can_claim"]


def test_common_shock_diagnostic_aggregates_dates_after_event_clustering():
    qs = [
        replace(_truth(_question(i)), source_id="major" if i < 280 else "small") for i in range(300)
    ]
    fs = [_row(q, at(3), p, arm) for q in qs for arm, p in (("official", 0.9), ("baseline", 0.1))]
    result = _evaluate(qs, fs)
    assert result["primary"]["service_paired"]["events"] == 300
    audit = result["timing_sensitivity"]
    assert audit["exploratory"] and audit["issued_days"] == audit["public_days"] == 1
    assert audit["scheduled_day"]["events"] == 1 and audit["scheduled_day"]["ci"] == [-1, 1]
    assert audit["max_overlapping_events"] == 300
    assert audit["months"]["2024-01"]["events"] == audit["quarters"]["2024-Q1"]["events"] == 300
    assert audit["without_largest_source"]["removed"] == "major"
    assert audit["without_largest_source"]["events"] == 20


def test_adding_an_empty_extension_preserves_legacy_annual_results_and_skips_spent_even_numbers(db):
    from collections import Counter

    with db.tx(write=True) as t:
        ledger_rows.enroll(t, "original", cohort="benchmark")
        ledger_rows.freeze(t, "original")
        ledger_rows.settle(t, "original")
    db.clock = lambda: at(365)
    old = science.report(db, "benchmark", "7d")["annual"][0]
    with db.tx(write=True) as t:
        legacy = ev.register_experiment(
            _trial()["candidate"],
            experiment_id="legacy",
            registered_at=at(0),
            test_at=at(60),
            trial_index=4,
            horizon="7d",
        )
        science._save(t, legacy, Counter())
        discovery.register_extension(t, db.now())
    current = science.report(db, "benchmark", "7d")
    prior, panel = current["annual"]
    assert prior == old
    assert panel["registered"] == 0 and not panel["can_claim"]
    tests = panel["independent_tests"]
    assert [r["plan"]["trial_index"] for r in (panel, tests["zero_shot"], tests["market"])] == [
        12,
        14,
        16,
    ]
    assert current["plan"] == old["plan"]
    assert current["primary"] == old["primary"]


def test_historical_calendar_conflict_can_only_remove_a_previously_accepted_score(db):
    qid, rule = _panel_question(db, "calendar", 1)
    prefix = key("calq", qid) + "."
    with db.tx(write=True) as t:
        ledger_rows.freeze(t, qid, day=3)
        _panel_settle(t, qid, rule)
        for n, value in enumerate((rule.window_end - DAY, rule.window_end), start=1):
            t.insert(
                "artifacts",
                kind="calendar_review",
                id=prefix + f"{n:012d}",
                created_at=iso(at(23 + n)),
                detail=dumps({"question_id": qid, "value": iso(value), "evidence_id": "calendar"}),
            )
    db.clock = lambda: at(23)
    assert science.report(db, "benchmark", "7d")["primary"]["answered"]["n"] == 1
    db.clock = lambda: at(26)
    report = science.report(db, "benchmark", "7d", strict=False)
    assert report["primary"]["pending"] == report["disputed"] == 1
    assert report["primary"]["service"]["n"] == 0
    assert science.evolve(db)["attributions"] == 0


@pytest.mark.parametrize("release", [at(1) - TICK, at(20), None])
def test_user_service_rejects_old_mislabeled_truth_against_pre_enrollment_calendar(db, release):
    from predictor.nextgen import calendars
    from predictor.nextgen.evidence import EvidenceStore, Source

    # Simulate reading an old ledger whose issuer had ignored a pre-existing schedule.
    qid, rule = _panel_question(db, "old-client", 1, cohort="user")
    entries = {rule.period: iso(release) if release else None}
    doc = EvidenceStore(db).collect(
        Source(
            url=calendars.EMPLOYMENT,
            title="日历",
            source="BLS",
            summary="合成日程",
            fetched_at=at(0),
            trust="official",
            retention="facts",
            content=dumps(entries),
            metadata={"parser": "calendar-v2"},
        ),
        structured=True,
    )
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            kind="calendar_v2",
            id=key("cal", calendars.EMPLOYMENT) + ".000000000001",
            created_at=iso(at(0)),
            detail=dumps(
                {"evidence_id": doc["id"], "url": calendars.EMPLOYMENT, "entries": entries}
            ),
        )
        ledger_rows.freeze(t, qid, day=3, blind=False)
        _panel_settle(t, qid, rule)
    db.clock = lambda: at(25)
    report = science.report(db, "user", "final", strict=False)
    assert report["disputed"] == report["primary"]["pending"] == 1
    assert report["primary"]["service"]["n"] == 0
    assert science.evolve(db)["attributions"] == 0
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM resolutions") == 1


def test_market_rollover_assigns_short_and_long_contracts_once_using_only_enrollment_clocks(db):
    with db.tx(write=True) as t:
        discovery.register_extension(t, iso(at(1)))
    _panel_question(db, "rolling-project", 350, extended=True)
    short, _ = _panel_question(db, "fits-both", 351, length=15)
    long, _ = _panel_question(db, "fits-later", 352, length=20)
    db.clock = lambda: at(353)

    def windows():
        report = science.report(db, "benchmark", "7d", "market")
        return report, [w for w in report["annual"] if w["test_kind"] == "independent"]

    result, two = windows()
    assert [w["plan"]["question_ids"] for w in two] == [[short], [long]]
    assert [w["primary"]["pending"] for w in two] == [1, 1]
    assert result["plan"]["question_ids"] == [short]
    db.clock = lambda: at(366)
    next_result, same = windows()
    assert [w["plan"]["question_ids"] for w in same] == [[short], [long]]
    assert next_result["plan"]["question_ids"] == [long]


@pytest.mark.parametrize("version", ["research-1.1", "research-1.2"])
@pytest.mark.parametrize("arm_version", ["research-1.1", "research-1.2"])
def test_shared_zero_shot_template_does_not_allow_cross_version_receipts(db, version, arm_version):
    with db.tx(write=True) as t:
        discovery.register_extension(t, iso(at(30)))
    qid, rule = _panel_question(db, "trace", 31, extended=True)
    with db.tx(write=True) as t:
        _freeze_with_local_receipt(t, qid, rule, version=version, arm_version=arm_version)
    db.clock = lambda: at(395)
    result = science.report(db, "benchmark", "7d", "zero_shot")
    assert result["primary"]["answered"]["n"] == 1
    assert result["primary"]["paired"]["n"] == int(version == arm_version)
    (row,) = result["primary_rows"]
    if version == arm_version:
        assert row["reference_version"].endswith("@" + version)
        assert row["model_call_id"] == "call-" + qid
    else:
        assert row["ref"] is None and "model_call_id" not in row
