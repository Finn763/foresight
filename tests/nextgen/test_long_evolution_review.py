"""Multi-year, offline authorization review. Only the science API writes experiment records."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta

import pytest
import test_science as cases

from predictor.nextgen import evolution, governance, science
from predictor.nextgen.common import iso
from predictor.nextgen.db import MIGRATIONS, Tx
from predictor.nextgen.forecasting import record_forecast

REGISTER = 25
FIRST = REGISTER + 365
SECOND = FIRST + 15 + 365
BASE = "base-v1:tech"
SHRINK = "shrink-v1:tech"


class _Season(Tx):
    """Use the real SQLite constraints and transactions without opening a configured ledger."""

    day = 0

    def now(self):
        return iso(cases.at(self.day))

    @contextmanager
    def tx(self, *, write=False):
        with self.connection:
            self.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield self

    def run(self, day):
        assert day >= self.day
        self.day = day
        return science.evolve(self)

    def active(self):
        return science.active_strategy(self, "tech", "benchmark")

    def states(self):
        return [
            json.loads(row["stats"])["state"]
            for row in self.all(
                """SELECT d.stats FROM experiments e JOIN decisions d ON d.id=(
                       SELECT id FROM decisions WHERE experiment_id=e.id
                       ORDER BY created_at DESC,id DESC LIMIT 1)
                   ORDER BY e.registered_at"""
            )
        ]


@contextmanager
def _season(source=None):
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA foreign_keys=ON")
        db = _Season(conn, pg=False)
        if source is None:
            for sql in MIGRATIONS.values():
                conn.executescript(sql)
            governance.register(db, db.now())
        else:
            source.connection.backup(conn)
            db.day = source.day
        yield db


def _issue(db, qid, day, strategy, *, raw=0.2, baseline=0.8, event=None):
    # As in the issuer, raw is the specialist, and the calibrated arm names the actual policy.
    start = max(s for s in (0, FIRST, FIRST + 360) if s <= day)
    cases.enroll(
        db,
        qid,
        day=day,
        close=day + 10,
        cohort="benchmark",
        start=start,
        event=event,
        adapter=f"tech:source-{day % 4}",
    )
    official = evolution.predict_strategy(
        strategy, raw, domain="tech", baseline=baseline, specialist=raw
    )
    issued = cases.at(day + 1)
    cutoff = issued - timedelta(minutes=1)
    cases.freeze(
        db, qid, day=day + 1, p=raw, baseline=baseline, specialist=raw, extra={"official": official}
    )
    fid = db.scalar("SELECT id FROM freezes WHERE question_id=?", [qid])
    record_forecast(
        db,
        freeze_id=fid,
        qid=qid,
        arm="calibrated",
        stamp=iso(issued),
        cutoff=iso(cutoff),
        blind=True,
        data=dict(
            method=strategy,
            version=science.PLAN["policy"],
            probability=official,
            parameters={"strategy": strategy, "input": raw},
            rationale="offline calibration",
        ),
    )
    return science.freeze_pairs(db, qid, fid, issued, cutoff, raw, baseline, raw)


def _batch(db, prefix, days, pairs, *, raw=0.2, baseline=0.8):
    """No policy changes within a batch. Every pair precedes its label."""
    strategy = db.active()
    for i, day in enumerate(days):
        qid = f"{prefix}-{i}"
        assert _issue(db, qid, day, strategy, raw=raw, baseline=baseline) == pairs
        cases.settle(db, qid, day=day + 11)


@pytest.fixture(scope="module")
def promoted():
    with _season() as db:
        _batch(db, "seed", range(1, 4), 0)
        assert db.run(REGISTER)["registered"] == 1
        _batch(db, "first", range(REGISTER + 1, REGISTER + 301), 1)
        assert db.run(FIRST - 1)["testing"] == 1
        assert db.run(FIRST)["promoted"] == 1
        assert db.active() == BASE
        yield db


def test_old_calibration_failures_are_not_failures_of_the_restored_identity(promoted):
    with _season(promoted) as db:
        # All three raw predictions were right. Only the now-withdrawn adjustment hurt.
        for i in range(3):
            assert _issue(db, f"late-{i}", FIRST + 1, BASE, raw=0.8, baseline=0.01) == 1
        cases.revoke(db, "first-0", FIRST + 3)
        assert db.run(FIRST + 3)["rolled_back"] == 1
        assert db.active() == "identity"
        for i in range(3):
            cases.settle(db, f"late-{i}", day=FIRST + 12)
        result = db.run(FIRST + 13)
        assert db.scalar("SELECT COUNT(*) FROM attributions WHERE cause='calibration_error'") == 3
        assert result["registered"] == 0, [s["strategy"] for s in db.states()]
        assert db.run(FIRST + 14)["decisions"] == 0


def test_retrial_after_rollback_remembers_previously_observed_then_revoked_events(promoted):
    with _season(promoted) as db:
        cases.revoke(db, "first-0", FIRST + 1)
        assert db.run(FIRST + 1)["rolled_back"] == 1
        _batch(db, "new", range(FIRST + 2, FIRST + 5), 0)
        assert db.run(FIRST + 16)["registered"] == 1
        old, retry = db.states()
        assert old["status"] == "rolled_back"
        assert retry["incumbent"] == "identity" and retry["strategy"] == old["strategy"]
        assert retry["trial_index"] > old["trial_index"] and retry["alpha"] < old["alpha"]
        assert retry["candidate"]["support_event_ids"] == [f"event-new-{i}" for i in range(3)]
        # A withdrawal cancels support, but cannot turn an observed event into a fresh holdout.
        seen = {row["event_id"] for row in old["evidence"].values()}
        assert seen <= set(retry["excluded_event_ids"])
        assert seen <= set(retry["candidate"]["training_event_ids"])
        assert "event-first-0" not in retry["candidate"]["support_event_ids"]


@pytest.mark.parametrize("signed", [True, False])
def test_a_pre_rollback_failure_is_not_fresh_even_when_probabilities_agree(promoted, signed):
    with _season(promoted) as db:
        # Same probability under both strategies. The issue still belongs to the old term.
        if signed:
            assert _issue(db, "old-bias", FIRST + 1, BASE, baseline=0.2) == 1
        else:
            cases.enroll(
                db, "old-bias", day=FIRST + 1, close=FIRST + 11, cohort="benchmark", start=FIRST
            )
            assert (
                cases.freeze(
                    db, "old-bias", day=FIRST + 2, p=0.2, baseline=0.2, specialist=0.2, pair=True
                )
                == 1
            )
        cases.revoke(db, "first-0", FIRST + 3)
        assert db.run(FIRST + 3)["rolled_back"] == 1
        cases.settle(db, "old-bias", day=FIRST + 12)
        _batch(db, "fresh", range(FIRST + 4, FIRST + 6), 0, baseline=0.2)
        assert db.run(FIRST + 17)["registered"] == 0
        _batch(db, "third", [FIRST + 18], 0, baseline=0.2)
        assert db.run(FIRST + 30)["registered"] == 1
        _, trial = db.states()
        assert trial["candidate"]["support_event_ids"] == [
            "event-fresh-0",
            "event-fresh-1",
            "event-third-0",
        ]
        assert "event-old-bias" in trial["excluded_event_ids"]


def test_stale_signed_policy_cannot_support_an_experiment_even_at_the_same_probability():
    with _season() as db:
        _batch(db, "seed", [1, 2], 0, baseline=0.2)
        assert db.active() == "identity"
        assert _issue(db, "stale", 3, BASE, baseline=0.2) == 0
        cases.settle(db, "stale", day=14)
        assert db.run(REGISTER)["registered"] == 0
        assert db.scalar("SELECT COUNT(*) FROM attributions WHERE cause='model_bias'") == 3


def test_a_withdrawn_event_cannot_supply_support_through_another_question():
    with _season() as db:
        _batch(db, "seed", range(1, 4), 0)
        assert _issue(db, "sibling", 1, "identity", event="event-seed-0") == 0
        cases.settle(db, "sibling", day=12)
        cases.revoke(db, "sibling", 13)
        assert _issue(db, "withdrawn", 4, "identity") == 0
        cases.settle(db, "withdrawn", day=15, exclude=True)
        assert db.run(REGISTER)["registered"] == 0
        _batch(db, "fresh", [REGISTER + 1], 0)
        assert db.run(REGISTER + 13)["registered"] == 1
        (trial,) = db.states()
        assert trial["candidate"]["support_event_ids"] == [
            "event-fresh-0",
            "event-seed-1",
            "event-seed-2",
        ]
        assert {"event-withdrawn", "event-seed-0"} <= set(trial["excluded_event_ids"])
        assert not db.scalar("SELECT COUNT(*) FROM attributions WHERE question_id='withdrawn'")


@pytest.mark.parametrize("disputed", ["seed-0", "support-sibling", "validation-0"])
def test_disputes_of_support_or_in_scope_validation_still_stop_the_trial(disputed):
    with _season() as db:
        _batch(db, "seed", range(1, 4), 0)
        assert db.run(REGISTER)["registered"] == 1
        _batch(db, "validation", [REGISTER + 1], 1)
        assert _issue(db, "support-sibling", REGISTER + 2, "identity", event="event-seed-0") == 0
        cases.settle(db, "support-sibling", day=REGISTER + 13)
        assert db.run(REGISTER + 14)["testing"] == 1
        cases.revoke(db, disputed, REGISTER + 15)
        result = db.run(REGISTER + 15)
        assert result["retired"] == 1 and result["promoted"] == 0
        assert db.active() == "identity"
        assert db.states()[0]["stats"]["safety_stop"]


def test_an_excluded_training_event_cannot_veto_an_unrelated_year_of_validation():
    with _season() as db:
        _batch(db, "seed", range(1, 4), 0)
        assert _issue(db, "old", 4, "identity", raw=0.9) == 0
        cases.settle(db, "old", day=15)
        assert db.run(REGISTER)["registered"] == 1
        (trial,) = db.states()
        assert "event-old" in trial["excluded_event_ids"]
        assert "event-old" not in trial["candidate"]["support_event_ids"]
        _batch(db, "clean", range(REGISTER + 1, REGISTER + 301), 1)
        assert db.run(REGISTER + 315)["testing"] == 1
        with _season(db) as control:
            assert control.run(FIRST)["promoted"] == 1
            (reference,) = control.states()
        # A second horizon on a previously seen cycle is outside the trial from inception.
        assert _issue(db, "later", FIRST + 1 - 30, "identity", event="event-old") == 0
        cases.settle(db, "later", day=FIRST - 18)
        cases.revoke(db, "later", FIRST - 17)
        counts = db.run(FIRST)
        (final,) = db.states()
        assert counts["promoted"] == 1, final["reason"]
        assert final["stats"]["events"] == final["stats"]["eligible"] == 300
        assert "later" not in final["evidence"]
        assert final["plan_hash"] == reference["plan_hash"] == trial["plan_hash"]
        assert final["stats"] == reference["stats"] and final["evidence"] == reference["evidence"]
        assert final["stats"]["scored"] == final["min_events"] == 300
        assert final["stats"]["ci"][0] > final["min_gain"] == 0.015
        assert not governance.veto(final["stats"]["timing_sensitivity"], final["min_gain"])


@pytest.fixture(scope="module")
def successor(promoted):
    with _season(promoted) as db:
        _batch(db, "bias", range(FIRST + 1, FIRST + 4), 1, baseline=0.2)
        assert db.run(FIRST + 15)["registered"] == 1
        # The last label is in the child's validation but the parent's fifth look is still open.
        days = [*range(FIRST + 16, FIRST + 315), FIRST + 361]
        _batch(db, "second", days, 2, raw=0.01, baseline=0.04)
        assert db.run(SECOND)["promoted"] == 1
        parent, child = db.states()
        assert child["strategy"] == db.active() == SHRINK
        assert child["incumbent"] == parent["strategy"] == BASE
        assert "second-299" in child["evidence"] and "second-299" not in parent["evidence"]
        yield db


def test_replaying_a_real_parent_pair_during_child_suspension_is_schedule_invariant(successor):
    def monitor(db, delay):
        cases.revoke(db, "second-299", SECOND + 1)
        assert db.active() == BASE
        if not delay:
            assert db.run(SECOND + 1)["rolled_back"] == 1
        assert _issue(db, "restored", SECOND + 2, db.active()) == 1
        if delay:
            assert db.run(SECOND + 4)["rolled_back"] == 1
        cases.settle(db, "restored", day=SECOND + 13)
        db.run(FIRST + 450)
        parent, child = db.states()
        assert parent["look"] == 5 and child["status"] == "rolled_back"
        assert db.active() == BASE
        return parent

    with _season(successor) as prompt, _season(successor) as delayed:
        control = monitor(prompt, False)
        replay = monitor(delayed, True)
        assert control["evidence"]["restored"]["look"] == 5
        assert control["stats"]["scored"] == 1
        assert control["monitor_gains"]["event-restored"] == pytest.approx(0.3264)
        assert control["monitor_bounds"]["event-second-299"] == 1.0
        assert replay["stats"]["scored"] == control["stats"]["scored"]
        assert replay["stats"] == control["stats"]
        assert replay["evidence"]["restored"] == control["evidence"]["restored"]
        assert replay["monitor_gains"] == control["monitor_gains"]
        assert replay["monitor_bounds"] == control["monitor_bounds"]


@pytest.mark.parametrize("withdrawal", ["label", "blind_exclusion", "earlier_publication"])
def test_delayed_rollback_keeps_both_sides_of_the_actual_suspension(successor, withdrawal):
    with _season(successor) as db:
        assert _issue(db, "before", SECOND + 1, SHRINK) == 2
        if withdrawal == "label":
            cases.revoke(db, "second-299", SECOND + 3)
        elif withdrawal == "blind_exclusion":
            fid = db.scalar("SELECT id FROM freezes WHERE question_id='second-299'")
            db.insert(
                "artifacts",
                id="withdrawn-blindness",
                kind=withdrawal,
                detail=json.dumps({"freeze_id": fid, "reason": "review"}),
                created_at=iso(cases.at(SECOND + 3)),
            )
        else:
            # The earlier public time was verified only after the first signed pair.
            cases.enroll(
                db,
                "sibling",
                day=FIRST + 361,
                close=FIRST + 364,
                cohort="user",
                start=FIRST,
                event="event-second-299",
            )
            cases.settle(db, "sibling", day=SECOND + 3, known=FIRST + 364)
        assert db.active() == BASE
        assert _issue(db, "after", SECOND + 4, BASE) == 1
        # Both policies give 0.5 here. A stale signed method is still invalid.
        assert _issue(db, "stale", SECOND + 5, SHRINK, raw=0.5, baseline=0.5) == 0
        for i, qid in enumerate(("before", "after", "stale")):
            cases.settle(db, qid, day=SECOND + 16 + i)
        assert db.run(FIRST + 450)["rolled_back"] == 1
        parent, child = db.states()
        assert child["status"] == "rolled_back" and db.active() == BASE
        assert parent["stats"]["scored"] == 2
        assert parent["evidence"]["before"]["look"] == parent["evidence"]["after"]["look"] == 5
        assert "stale" not in parent["evidence"]
        assert "event-stale" in parent["monitor_bounds"]
        assert db.run(FIRST + 451)["decisions"] == 0


def test_suspension_between_cutoff_and_issue_is_not_a_valid_parent_pair(successor):
    with _season(successor) as db:
        # The child was still authorized at the study cutoff, one minute before the withdrawal.
        cases.revoke(db, "second-299", SECOND + 3)
        assert db.active() == BASE
        assert _issue(db, "crossing", SECOND + 2, BASE) == 0
        assert not db.scalar("SELECT COUNT(*) FROM experiment_pairs WHERE question_id='crossing'")


def test_a_missed_child_look_cannot_backdate_its_new_evidence_over_a_real_issue(successor):
    with _season(successor) as db:
        # The child's first look is due before the parent's sixth. It has not yet run.
        assert _issue(db, "pending-look", SECOND + 74, SHRINK) == 2
        cases.settle(db, "pending-look", day=SECOND + 85)
        cases.revoke(db, "pending-look", SECOND + 91)
        assert db.active() == SHRINK
        assert _issue(db, "before-catchup", SECOND + 92, SHRINK) == 2
        assert db.run(SECOND + 94)["rolled_back"] == 1
        assert db.active() == BASE
        cases.settle(db, "before-catchup", day=SECOND + 103)
        db.run(FIRST + 540)
        parent, child = db.states()
        assert child["status"] == "rolled_back" and child["evidence"]["pending-look"]["look"] == 1
        assert "pending-look" not in parent["evidence"]
        assert "event-pending-look" in parent["monitor_bounds"]
        assert parent["stats"]["scored"] == 1
        assert parent["evidence"]["before-catchup"]["look"] == 6
        assert db.active() == BASE
