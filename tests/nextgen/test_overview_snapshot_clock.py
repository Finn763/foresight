"""Clock and commit boundaries on disposable, offline SQLite ledgers."""

from datetime import timedelta

import pytest
import test_export_snapshot_dates as exports
import test_reporting_continuity_review as filings
import test_science as rows
from test_reporting_continuity_review import DAY, HOUR, MINUTE, START

from predictor.nextgen import forecasting, jobs, models, operations, science, settlement, views
from predictor.nextgen.common import iso, write_json
from predictor.nextgen.db import Ledger

db = filings.db
billing = exports.db
TICK = timedelta(microseconds=1)


@pytest.fixture(autouse=True)
def no_archives(monkeypatch):
    monkeypatch.setattr(views, "archives", lambda db: {})


def test_no_visible_check_is_distinct_from_a_live_clock_fault(db):
    filings._enroll(db)
    reader = Ledger(db.config, clock=lambda: START - TICK)
    past = views.overview(reader)
    assert not past["events"]
    assert past["health"]["freshness_hours"] is None
    assert past["health"]["details"]["no_source_checks"] == 1
    assert past["health"]["details"]["source_clock_error"] == 0
    assert past["health"]["coverage"] is None
    assert past["triage"]["counts"]["formal_questions"] == 0
    assert views.overview(db)["health"]["freshness_hours"] == 0

    # A watchdog inspecting the very same ledger must still report clock rollback.
    for live in (jobs.progress(reader), jobs.heartbeat(reader), views.status(reader)):
        assert live["status"] == "degraded"
        assert live["details"]["source_clock_error"] == 1


def test_wall_clock_overview_does_not_hide_a_future_source_receipt(db):
    filings._enroll(db)
    live = Ledger(db.config)
    with db.tx(write=True) as t:
        t.execute(
            """INSERT INTO checks(id,evidence_id,checked_at,snapshot)
               SELECT 'bad-clock',evidence_id,?,snapshot FROM checks LIMIT 1""",
            [iso(live.clock() + HOUR)],
        )
    health = views.overview(live)["health"]
    assert health["details"]["source_clock_error"] == 1
    assert health["status"] == "degraded"


def test_progress_checks_its_snapshot_for_skew_not_a_later_commit(db):
    feeds, _, _ = filings._enroll(db)
    db.clock = lambda: START + 2 * MINUTE

    def tick():
        feeds.fetch(f"corporate:{filings.CIK}:2.02")
        return START + MINUTE

    current = jobs.progress(Ledger(db.config, clock=tick))
    assert current["details"]["source_clock_error"] == 0
    assert current["freshness_hours"] == pytest.approx(1 / 60)
    rolled_back = jobs.progress(Ledger(db.config, clock=lambda: START + MINUTE))
    assert rolled_back["details"]["source_clock_error"] == 1


def test_overview_samples_the_clock_once_including_budget_and_host_ages(db):
    now = START + 12 * HOUR - TICK
    write_json(db.home / "heartbeat.json", dict(updated_at=iso(now), status="ok"))
    write_json(db.home / "supervisor.json", dict(at=iso(now), running=True))
    ticks = iter([now])
    page = views.overview(Ledger(db.config, clock=lambda: next(ticks)))
    health = page["health"]
    assert page["as_of"] == page["triage"]["as_of"] == iso(now)
    assert health["age_seconds"] == 0
    assert health["host_receipts"][0]["state"] == "running"
    assert health["spent_micro"] == 0


def test_future_host_files_are_unknown_to_replay_but_invalid_to_live_checks(db):
    db.clock = lambda: START
    before = views.overview(db)["health"]
    later = iso(START + HOUR)
    write_json(db.home / "heartbeat.json", dict(updated_at=later, status="ok"))
    write_json(db.home / "supervisor.json", dict(at=later, running=True))
    assert views.overview(db)["health"] == before
    live = views.status(db)
    assert live["age_seconds"] < 0 and live["host_receipts"][0]["state"] == "invalid"


def test_same_tick_commit_cannot_split_events_coverage_and_metrics(db, monkeypatch):
    feeds, qid, _ = filings._enroll(db)
    db.clock = lambda: START + MINUTE
    signed = forecasting.issue(db, qid, feeds=feeds)
    before = views.overview(db, horizon="7d")
    assert before["health"]["coverage"] == 1
    world = views.world

    def read_then_commit(t, stamp):
        events = world(t, stamp)
        operations.quarantine(db, signed["freeze_id"], "同一时刻追加的复核")
        return events

    with monkeypatch.context() as patch:
        patch.setattr(views, "world", read_then_commit)
        during = views.overview(db, horizon="7d")
    assert during == before
    assert views.overview(db)["health"]["coverage"] == 0


def test_later_exclusion_job_and_check_do_not_rewrite_earlier_health(db):
    feeds, qid, _ = filings._enroll(db)
    db.clock = lambda: START + MINUTE
    signed = forecasting.issue(db, qid, feeds=feeds)
    reader = Ledger(db.config, clock=lambda: START + HOUR)
    before = views.overview(reader)["health"]
    db.clock = lambda: START + 2 * HOUR
    operations.quarantine(db, signed["freeze_id"], "稍后追加的复核")
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="evolve", payload={}, token="later", now=db.now())
    assert jobs.finish(db, jobs.claim(db, jid=jid), result={"ok": True}) == "done"
    feeds.fetch(f"corporate:{filings.CIK}:2.02")
    assert views.overview(reader)["health"] == before
    assert views.overview(db)["health"]["last_success_at"] == db.now()


def test_compensation_cannot_erase_a_failure_from_a_previous_page(db):
    db.clock = lambda: START
    with db.tx(write=True) as t:
        jid = jobs.enqueue(
            t, kind="evolve", payload={}, token="retry", now=db.now(), max_attempts=1
        )
    task = jobs.claim(db, jid=jid)
    db.clock = lambda: START + MINUTE
    assert jobs.finish(db, task, error="超时") == "failed"
    reader = Ledger(db.config, clock=db.clock)
    db.clock = lambda: START + HOUR
    jobs.compensate(db, jid)
    assert jobs.finish(db, jobs.claim(db, jid=jid), result={"ok": True}) == "done"
    assert views.overview(db)["health"]["details"]["recovered_24h"] == 1
    old = views.overview(reader)["health"]
    assert old["failed_jobs"] == old["details"]["terminations_24h"] == 1
    assert old["details"]["recovered_24h"] == 0 and old["last_success_at"] is None
    (record,) = old["jobs"]
    assert (record["status"], record["attempts"], record["error"]) == ("failed", 1, "超时")


def test_experiments_lessons_and_errors_follow_the_dashboard_clock(db):
    db.clock = lambda: rows.at(90)
    assert rows.seed(db)["registered"] == 1
    earlier = science.dashboard(Ledger(db.config, clock=lambda: rows.at(90) - TICK))
    assert earlier["experiments"] == earlier["lessons"] == earlier["errors"] == []
    reader = Ledger(db.config, clock=db.clock)
    original = science.dashboard(reader)
    assert original["experiments"][0]["status"] == "registered"
    assert original["lessons"][0]["status"] == "candidate" and original["errors"]
    db.clock = lambda: rows.at(455)
    assert science.evolve(db)["retired"] == 1
    assert science.dashboard(reader) == original


def test_later_verification_and_review_do_not_change_triage_or_prior_totals(db):
    feeds, qid, end = filings._enroll(db)
    db.clock = lambda: end + 2 * DAY
    reader = Ledger(db.config, clock=db.clock)
    pending = views.overview(reader)
    db.clock = lambda: end + 3 * DAY
    assert settlement.settle(db, qid, feeds=feeds)["status"] == "verified"
    certified = Ledger(db.config, clock=db.clock)
    verified = views.overview(certified)
    db.clock = lambda: end + 3 * DAY + TICK
    with db.tx(write=True) as t:
        rid = t.scalar("SELECT id FROM resolutions WHERE question_id=?", [qid])
        t.insert("exclusions", id="hold", resolution_id=rid, reason="待核对", created_at=db.now())
    assert views.overview(db)["reviews"][0]["question_id"] == qid
    assert views.overview(reader) == pending
    assert views.overview(certified) == verified


def test_late_receipt_preserves_replayed_reservation_and_live_accounting(billing):
    # Only synthetic rows, with no provider, paid call, request or model input.
    with billing.tx(write=True) as t:
        t.insert(
            "expenses",
            id="reserved",
            purpose="test",
            model="none",
            created_at=billing.now(),
            reserved_micro=500,
        )
    before = views.overview(billing)["health"]
    assert before["pending"] == 1 and before["spent_micro"] == 500
    with billing.tx(write=True) as t:
        t.insert(
            "receipts",
            id="receipt_v2_test",
            expense_id="reserved",
            status="invalid",
            usage_json='{"error":"timeout"}',
            cost_micro=20,
            created_at=iso(billing.clock() + HOUR),
        )
    assert views.overview(billing)["health"] == before
    live = models.budget(billing)
    assert live["pending"] == 0 and live["spent_micro"] == 20 and live["last_error"] == "timeout"
