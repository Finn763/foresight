"""Synthetic point-in-time authorization checks. All ledgers live only in memory."""

import json
import math
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
import test_science_final_audit as audit

from predictor.nextgen import evolution as ev
from predictor.nextgen import science
from predictor.nextgen.common import dumps, iso

DAY, START, TEST, LEAD = audit.DAY, audit.START, audit.TEST, audit.LEAD
TICK = timedelta(microseconds=1)


@pytest.fixture(scope="module")
def validation():
    ledger = audit.MemoryLedger()
    with closing(ledger.conn):
        audit.trial(ledger)
        yield ledger


def _copy(source):
    ledger = audit.MemoryLedger()
    source.conn.backup(ledger.conn)
    ledger.at = source.at
    return ledger


@pytest.fixture(scope="module")
def promotion(validation):
    ledger = _copy(validation)
    with closing(ledger.conn):
        assert science.evolve(ledger)["promoted"] == 1
        assert audit.active(ledger) == "base-v1:tech"
        ledger.window("monitor", TEST)
        ledger.window("monitor-user", TEST, "user")
        yield ledger


@pytest.fixture
def db(promotion):
    ledger = _copy(promotion)
    with closing(ledger.conn):
        yield ledger


def _decision(db, number=0):
    return science._states(db)[number]


def _actual_pair(db, q, raw, baseline, *, window="monitor", strategy="base-v1:tech"):
    db.enroll(q, window)
    issued = q.registered_at + DAY
    official = ev.predict_strategy(
        strategy, raw, domain=q.domain, baseline=baseline, specialist=raw
    )
    fid = db.study(q, issued, raw=raw, baseline=baseline, specialist=raw, official=official)
    count = science.freeze_pairs(
        db, q.question_id, fid, issued, issued - audit.SECOND, raw, baseline, raw
    )
    db.reveal(q, True)
    return count, fid


@pytest.mark.parametrize("days,public_days", [(4, 4), (10, 3), (10, 8)])
def test_short_receipt_keeps_the_actual_group_without_training_or_loss(days, public_days):
    db = audit.MemoryLedger()
    with closing(db.conn):
        q = audit.question(1, days=days)
        db.enroll(q)
        issued = q.registered_at + DAY
        fid = db.study(q, issued, official=0.2, baseline=0.8)
        public = q.registered_at + public_days * DAY - TICK
        db.reveal(q, True, known=public)
        assert science.evolve(db)["attributions"] == 1
        raw = db.scalar("SELECT detail FROM attributions")
        item = json.loads(raw)
        assert item["cause"] == "insufficient_lead" and item["freeze_id"] == fid
        assert item["eligible"] is False and item["loss"] is None
        assert science.dashboard(db, "benchmark")["attribution"]["insufficient_lead"] == 1
        assert science.evolve(db)["attributions"] == 0
        assert db.scalar("SELECT detail FROM attributions") == raw
        assert not db.scalar("SELECT COUNT(*) FROM experiments")


def test_late_verification_can_veto_but_cannot_rescore_a_delayed_validation(validation):
    db = _copy(validation)
    with closing(db.conn):
        q = audit.question(0, START + DAY)
        db.earlier_publication(q, q.registered_at + DAY + LEAD - TICK, verified=TEST + TICK)
        db.at = TEST + DAY
        counts = science.evolve(db)
        assert counts["retired"] == 1 and counts["promoted"] == 0
        state = _decision(db)
        assert state["stats"]["checked_at"] == TEST.isoformat()
        assert state["stats"]["scored"] == 300
        assert state["stats"]["invalidated_question_ids"] == [q.question_id]
        assert all(r["status"] != "promoted" for r in state["history"])
        assert state["promoted_at"] is None and audit.active(db) == "identity"


def test_withdrawal_does_not_erase_exposure_or_enable_a_promotion(validation):
    db = _copy(validation)
    with closing(db.conn):
        q = audit.question(0, START + DAY)
        exposed = q.registered_at + DAY + TICK
        db.earlier_publication(q, exposed, verified=TEST - DAY)
        db.insert("exclusions", resolution_id="user-" + q.question_id, created_at=iso(TEST))
        before = science._load(db, TEST - TICK, "benchmark")
        after = science._load(db, TEST, "benchmark")
        assert before.verified_events[q.event_id] == exposed
        assert after.verified_events[q.event_id] == q.closes_at
        assert after.prior_events[q.event_id] == before.prior_events[q.event_id] == exposed
        assert science.evolve(db)["retired"] == 1
        state = _decision(db)
        assert state["stats"]["safety_stop"] and state["stats"]["scored"] == 300
        assert state["stats"]["invalidated_question_ids"] == [q.question_id]
        assert audit.active(db) == "identity"


def test_a_new_exclusion_cannot_change_the_closed_annual_score_or_keep_a_claim():
    db = audit.MemoryLedger()
    with closing(db.conn):
        for i in range(300):
            q = audit.question(i, START + (i + 1) * DAY)
            db.enroll(q)
            fid = db.study(q, q.registered_at + DAY, official=0.8, baseline=0.2)
            db.reveal(q, True)
        old = audit.report(db)
        assert old["can_claim"] and old["annual"][0]["can_claim"]
        audit.artifact(
            db, "blind_exclusion", "blind", TEST + TICK, {"freeze_id": fid, "reason": "x"}
        )
        db.at += DAY
        current = audit.report(db)
        assert current["annual"][0]["primary"] == old["annual"][0]["primary"]
        assert current["primary"]["answered"]["n"] == 299
        assert not current["can_claim"] and not current["annual"][0]["can_claim"]
        assert current["annual"][0]["reasons"]


@pytest.mark.parametrize("offset", [-TICK, timedelta()])
def test_rechecking_support_uses_original_issue_not_registration(db, offset):
    q = audit.training_question(-1)
    stamp = TEST + TICK
    db.earlier_publication(
        q, q.registered_at + DAY + LEAD + offset, verified=stamp, window="train-user"
    )
    assert audit.active(db) == "base-v1:tech"
    db.at = stamp
    view = science._load(db, stamp, "benchmark")
    events = science._attributes(db, view, Counter(), {})
    row = next(a for a in events if a["question_id"] == q.question_id)
    assert row["eligible"] == (offset >= timedelta())
    assert audit.active(db) == ("identity" if offset < timedelta() else "base-v1:tech")
    assert science.evolve(db)["rolled_back"] == int(offset < timedelta())
    assert science.evolve(db)["decisions"] == 0


@pytest.mark.parametrize("kind", ["label", "forecast_exclusion", "blind_exclusion", "sibling"])
@pytest.mark.parametrize("elapsed", [92, 180])
def test_late_withdrawal_after_a_missed_look_matches_on_time_processing(db, kind, elapsed):
    q = audit.question(800, TEST + DAY)
    written, fid = _actual_pair(db, q, 0.2, 0.8)
    assert written == 1
    at = TEST + 90 * DAY + TICK
    if kind == "label":
        db.insert("exclusions", resolution_id=q.question_id, created_at=iso(at))
    elif kind == "sibling":
        db.earlier_publication(
            q, q.registered_at + DAY + LEAD - TICK, verified=at, window="monitor-user"
        )
    else:
        audit.artifact(db, kind, "x", at, {"freeze_id": fid, "reason": kind})

    other = _copy(db)
    with closing(other.conn):
        db.at = TEST + 90 * DAY
        assert not science.evolve(db)["rolled_back"]
        first = _decision(db)
        assert first["stats"]["scored"] == 1 and first["evidence"][q.question_id]["look"] == 1
        db.at = other.at = TEST + elapsed * DAY
        assert audit.active(db) == "identity"
        for ledger in (db, other):
            assert science.evolve(ledger)["rolled_back"] == 1
            result = _decision(ledger)
            assert result["look"] == 1 and result["stats"]["safety_stop"]
            assert result["stats"]["invalidated_question_ids"] == [q.question_id]
            assert result["monitor_gains"] == result["monitor_bounds"] == {}
            assert result["history"][-2]["stats"]["checked_at"] == (TEST + 90 * DAY).isoformat()
            assert result["history"][-1]["at"] == ledger.at.isoformat()
            assert audit.active(ledger) == "identity"
            assert not science.evolve(ledger)["decisions"]
        for k in ("evidence", "status", "reason", "stats", "look", "excluded_event_ids"):
            assert _decision(db)[k] == _decision(other)[k]


def test_validation_requires_exact_official_probability_even_one_float_apart():
    db = audit.MemoryLedger()
    with closing(db.conn):
        audit.register_candidate(db)
        q = audit.question(1)
        db.enroll(q)
        at = q.registered_at + DAY
        fid = db.study(
            q, at, raw=0.2, baseline=0.8, specialist=0.2, official=math.nextafter(0.2, 1)
        )
        assert (
            science.freeze_pairs(db, q.question_id, fid, at, at - audit.SECOND, 0.2, 0.8, 0.2) == 0
        )
        assert not db.scalar("SELECT COUNT(*) FROM experiment_pairs")


def test_official_replay_mismatch_suspends_immediately_without_rewriting_history(db, monkeypatch):
    previous = db.scalar("SELECT stats FROM decisions WHERE status='promoted'")
    original = db.all

    def damaged_read(sql, args=()):
        rows = original(sql, args)
        for r in rows:
            if r.get("arm") == "official" and r["question_id"] == "q-0":
                r["probability"] = 0.8
        return rows

    monkeypatch.setattr(db, "all", damaged_read)
    assert audit.active(db) == "identity"
    assert science.dashboard(db, "benchmark")["experiments"][0]["suspended"]
    assert science.evolve(db)["rolled_back"] == 1
    assert _decision(db)["stats"]["invalidated_question_ids"] == ["q-0"]
    assert db.scalar("SELECT stats FROM decisions WHERE status='promoted'") == previous


def test_a_missing_whole_batch_is_not_an_incremental_read_of_an_official_ledger(db, monkeypatch):
    original = db.all

    def missing_batch(sql, args=()):
        if any(
            clause in sql
            for clause in (
                "FROM attributions a",
                "FROM experiment_pairs",
                "FROM questions q JOIN events",
            )
        ):
            return []
        return original(sql, args)

    monkeypatch.setattr(db, "all", missing_batch)
    assert audit.active(db) == "identity"
    assert science.evolve(db)["rolled_back"] == 1
    assert len(_decision(db)["stats"]["invalidated_question_ids"]) == 300
    monkeypatch.setattr(db, "all", original)
    assert audit.active(db) == "identity"
    assert db.scalar("SELECT COUNT(*) FROM experiment_pairs") == 300


@pytest.mark.parametrize("elapsed", [92, 180])
def test_incremental_monitor_also_checks_the_gap_after_the_last_closed_look(promotion, elapsed):
    state = _decision(promotion)
    q = audit.question(810, TEST + DAY)
    issued = q.registered_at + DAY
    pair = ev.shadow_pair(state, q, group_id="g", issued_at=issued, probability=0.2, baseline=0.8)
    truth = replace(q, verified=True, outcome=True, resolved_at=q.closes_at)
    other = replace(
        truth,
        question_id="sibling",
        cohort="user",
        known_at=issued + LEAD - TICK,
        resolved_at=TEST + 90 * DAY + TICK,
    )
    rows = [truth, other]
    on_time = ev.advance_experiment(state, [pair], rows, as_of=TEST + 90 * DAY)
    assert on_time["stats"]["scored"] == 1 and on_time["look"] == 1
    for initial in (on_time, state):
        result = ev.advance_experiment(initial, [pair], rows, as_of=TEST + elapsed * DAY)
        assert result["status"] == "rolled_back" and result["look"] == 1
        assert result["stats"]["invalidated_question_ids"] == [q.question_id]
        assert result["history"][-2]["stats"] == on_time["stats"]
        assert result["evidence"] == on_time["evidence"]


@pytest.mark.parametrize(
    "method,value,valid",
    [
        ("identity@policy-v1", 0.2, True),
        ("identity@policy-v1", 0.8, False),
        ("base-v1:tech@policy-v1", 0.2, False),
    ],
)
def test_signed_calibration_must_match_both_strategy_and_probability(method, value, valid):
    db = audit.MemoryLedger()
    with closing(db.conn):
        state = audit.register_candidate(db)
        q = audit.question(1)
        db.enroll(q)
        at = q.registered_at + DAY
        fid = db.study(q, at, raw=0.2, baseline=0.8, specialist=0.2, official=0.2)
        db.insert(
            "forecasts",
            id="calibration",
            freeze_id=fid,
            question_id=q.question_id,
            arm="calibrated",
            probability=value,
            method=method,
            cutoff=iso(at - audit.SECOND),
            created_at=iso(at),
            cost_micro=0,
            strict_blind=1,
        )
        written = science.freeze_pairs(db, q.question_id, fid, at, at - audit.SECOND, 0.2, 0.8, 0.2)
        assert written == int(valid)
        if not valid:
            pair = ev.shadow_pair(
                state,
                q,
                group_id=fid,
                issued_at=at,
                cutoff_at=at - audit.SECOND,
                probability=0.2,
                baseline=0.8,
                specialist=0.2,
            )
            db.insert(
                "experiment_pairs",
                id=fid,
                experiment_id=state["experiment_id"],
                question_id=q.question_id,
                freeze_id=fid,
                pair_json=dumps(pair),
                created_at=iso(at),
            )
        db.at = at
        counts = science.evolve(db)
        assert counts["testing"] == int(valid) and counts["retired"] == int(not valid)


@pytest.fixture(scope="module")
def successor(promotion):
    """Deploy a second strategy with a nonidentity predecessor; keep the first under review."""
    db = _copy(promotion)
    with closing(db.conn):
        for i in range(3):
            q = audit.question(900 + i, TEST + (i + 1) * DAY)
            assert _actual_pair(db, q, 0.2, 0.21)[0] == 1
        db.at = TEST + 15 * DAY
        assert science.evolve(db)["registered"] == 1
        parent, child = science._states(db)
        assert child["incumbent"] == parent["strategy"] == "base-v1:tech"
        assert child["strategy"] == "shrink-v1:tech"
        for i in range(300):
            q = audit.question(1000 + i, db.at + (i + 1) * DAY)
            if i == 0:
                assert _actual_pair(db, q, 0.01, 0.04)[0] == 2
                continue
            # Replay independently of the writer. Both strategies consume the same raw stream.
            db.enroll(q, "monitor")
            issued = q.registered_at + DAY
            actual = ev.predict_strategy(parent["strategy"], 0.01, domain=q.domain, baseline=0.04)
            fid = db.study(q, issued, raw=0.01, baseline=0.04, specialist=0.01, official=actual)
            for state in (parent, child):
                pair = ev.shadow_pair(
                    state,
                    q,
                    group_id=fid,
                    issued_at=issued,
                    cutoff_at=issued - audit.SECOND,
                    probability=0.01,
                    baseline=0.04,
                    specialist=0.01,
                )
                assert pair
                db.insert(
                    "experiment_pairs",
                    id=fid + state["experiment_id"],
                    experiment_id=state["experiment_id"],
                    question_id=q.question_id,
                    freeze_id=fid,
                    pair_json=dumps(pair),
                    created_at=iso(issued),
                )
            db.reveal(q, True)
        db.at += 365 * DAY
        assert science.evolve(db)["promoted"] == 1
        assert audit.active(db) == child["strategy"]
        db.window("next", TEST + 365 * DAY)
        q = audit.question(2000, db.at + DAY)
        assert _actual_pair(db, q, 0.2, 0.5, window="next", strategy=child["strategy"])[0] == 2
        db.at += 90 * DAY
        assert not science.evolve(db)["rolled_back"]
        for state in science._states(db):
            assert q.question_id in state["evidence"]
        yield db


def test_a_revoked_predecessor_stops_the_entire_chain_before_the_next_evolution(successor):
    db = _copy(successor)
    with closing(db.conn):
        q = audit.training_question(-2)
        db.earlier_publication(
            q, q.registered_at + DAY + LEAD - TICK, verified=db.at, window="train-user"
        )
        assert audit.active(db) == "identity"
        dashboard = science.dashboard(db, "benchmark")
        assert sum(e["suspended"] for e in dashboard["experiments"]) == 2
        assert not dashboard["lessons"]
        assert science.evolve(db)["rolled_back"] == 2
        assert audit.active(db) == "identity" and not science.evolve(db)["decisions"]


def test_child_only_withdrawal_restores_real_parent_and_preserves_older_shadow_pairs(successor):
    db = _copy(successor)
    with closing(db.conn):
        child = _decision(db, 1)
        # The child's training events are disjoint from the first validation.
        assert child["candidate"]["support_event_ids"] == ["event-900", "event-901", "event-902"]
        assert child["strategy"] == "shrink-v1:tech"
        assert audit.active(db) == child["strategy"]
        assert science.active_strategy(db, "tech", "user", as_of=db.at) == "identity"
        with pytest.raises(ValueError, match="切换"):
            science.active_strategy(db, "tech", "benchmark", cutoff=TEST + 380 * DAY - TICK)
        # A corrupted child-only shadow record must not disqualify the parent's intact pair.
        original = db.all

        def without_child_pair(sql, args=()):
            return [
                row
                for row in original(sql, args)
                if not (
                    row.get("experiment_id") == child["experiment_id"]
                    and row.get("question_id") == "q-1000"
                    and "pair_json" in row
                )
            ]

        db.all = without_child_pair
        assert audit.active(db) == child["incumbent"]
        assert science.evolve(db)["rolled_back"] == 1
        db.all = original
        assert audit.active(db) == child["incumbent"]
        assert "q-2000" in _decision(db)["evidence"]
        assert not science.evolve(db)["decisions"]
