"""Offline checks for export receipts and durable job health."""

import socket
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import jobs
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger

START = datetime(2025, 12, 31, 23, 56, tzinfo=UTC)
FINISH = START + timedelta(minutes=8)


@pytest.fixture
def db(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected settings, network or process access")

    for cls in (Config, Settings):
        monkeypatch.setattr(cls, "__init__", forbidden)
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    config = Config.model_construct(
        home=tmp_path,
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: START)
    assert not ledger.pg and ledger.init()
    return ledger


def _export(db, kind, **receipt):
    path = db.home / (
        "backups/foresight-test.zip" if kind == "backup" else "analytics/foresight-test.duckdb"
    )
    path.parent.mkdir()
    with path.open("xb") as file:
        file.write(b"local export")
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind=kind, payload={}, token=db.now()[:10], now=db.now())
    task = jobs.claim(db, jid=jid)
    db.clock = lambda: FINISH
    result = {"verified": True, "path": str(path), **receipt}
    assert jobs.finish(db, task, result=result) == "done"


def _slot(db, kind):
    with db.tx() as t:
        return jobs.export_slot(t, db, kind, db.now()[:10])


@pytest.mark.parametrize("kind", ["backup", "analytics"])
def test_snapshot_day_is_utc_and_leaves_the_new_daily_slot_available(db, kind):
    _export(db, kind, created_at="2026-01-01T07:57:00+08:00", rotation_skipped=2)
    snapshot = START + timedelta(minutes=1)
    assert _slot(db, kind) == "2026-01-01"
    details = jobs.progress(db)["details"]
    assert details["export_times"][kind] == iso(snapshot)
    assert details["rotation_skipped"] == 2 and details["missing_exports"] == 0
    db.clock = lambda: snapshot + timedelta(hours=26)
    assert jobs.progress(db)["details"]["stale_exports"] == 0
    db.clock = lambda: snapshot + timedelta(hours=26, microseconds=1)
    assert jobs.progress(db)["details"]["stale_exports"] == 1


def test_snapshot_taken_after_midnight_covers_today_even_if_queued_yesterday(db):
    _export(db, "analytics", created_at="2025-12-31T19:00:00-05:00")
    assert _slot(db, "analytics") is None
    assert jobs.progress(db)["details"]["export_times"]["analytics"] == iso(
        START + timedelta(minutes=4)
    )


def test_legacy_receipt_without_snapshot_time_uses_completion(db):
    _export(db, "backup")
    assert _slot(db, "backup") is None
    assert jobs.progress(db)["details"]["export_times"]["backup"] == iso(FINISH)
    db.clock = lambda: FINISH + timedelta(hours=26, seconds=1)
    assert jobs.progress(db)["details"]["stale_exports"] == 1


def test_today_still_gets_one_repair_after_a_cross_day_export(db):
    _export(db, "backup", created_at=iso(START))
    day = db.now()[:10]
    assert _slot(db, "backup") == day
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="backup", token=day, payload={}, now=db.now())
    assert _slot(db, "backup") is None
    task = jobs.claim(db, jid=jid)
    # Both exports finish at the same clock tick. Their random-looking job IDs
    # cannot be used to infer which snapshot is newer.
    missing = db.home / "backups" / "foresight-missing.zip"
    result = {"verified": True, "path": str(missing), "created_at": iso(FINISH)}
    assert jobs.finish(db, task, result=result) == "done"
    repair = _slot(db, "backup")
    assert repair and repair != day and _slot(db, "backup") == repair
    details = jobs.progress(db)["details"]
    assert details["missing_exports"] == 1 and details["export_times"]["backup"] == iso(FINISH)


@pytest.mark.parametrize(
    "created_at",
    [None, 123, "invalid", "2026-01-01T00:02:00", iso(FINISH + timedelta(seconds=1))],
)
def test_invalid_or_future_snapshot_never_falls_back_to_completion(db, created_at):
    _export(db, "backup", created_at=created_at)
    assert _slot(db, "backup")
    assert jobs.progress(db)["details"]["stale_exports"] == 1


def test_clock_rollback_does_not_certify_a_future_completion(db):
    _export(db, "analytics", created_at=iso(FINISH - timedelta(minutes=2)))
    db.clock = lambda: FINISH - timedelta(minutes=1)
    assert _slot(db, "analytics")
    assert jobs.progress(db)["details"]["stale_exports"] == 1


def test_each_failure_requires_a_strictly_later_success_for_the_same_input(db):
    def record(token, minute, status, *, kind="evolve", payload=1):
        db.clock = lambda: START + timedelta(minutes=minute)
        with db.tx(write=True) as t:
            jid = jobs.enqueue(
                t, kind=kind, payload={"id": payload}, token=token, now=db.now(), max_attempts=1
            )
        task = jobs.claim(db, jid=jid)
        if status == "failed":
            assert jobs.finish(db, task, error="timeout") == status
        else:
            assert jobs.finish(db, task, result={"skipped": status == "skipped"}) == status
        return jid

    record("old", 0, "failed")
    record("recovered", 1, "done")
    record("tie", 1, "failed")
    failed = record("again", 2, "failed")
    record("ignored", 3, "skipped")
    record("other-kind", 4, "done", kind="digest")
    record("other-input", 5, "done", payload="1")
    assert jobs.progress(db)["failed_jobs"] == 2
    record("fixed", 6, "done")
    health = jobs.progress(db)
    assert health["failed_jobs"] == 0 and health["details"]["recovered_24h"] == 0
    assert jobs.compensate(db, failed) == failed
    assert jobs.finish(db, jobs.claim(db, jid=failed), result={"ok": True}) == "done"
    details = jobs.progress(db)["details"]
    assert details["terminations_24h"] == 3 and details["recovered_24h"] == 1


def test_many_distinct_inputs_do_not_rescan_successes_per_failure(db, monkeypatch):
    original = db.tx
    steps = 0

    def count():
        nonlocal steps
        steps += 100
        return 0

    @contextmanager
    def measured(**kwargs):
        with original(**kwargs) as t:
            t.connection.set_progress_handler(count, 100)
            yield t

    # Only half the failed inputs recover. The other successes share the kind
    # and completion time, so an index on kind/status/time alone cannot match them.
    db.clock = lambda: FINISH
    costs = []
    previous = 0
    for size in (128, 512):
        with original(write=True) as t:
            for n in range(previous, size):
                for status, stamp, qid in (
                    ("failed", iso(START), n),
                    ("done", iso(FINISH), n if n % 2 else -n - 1),
                ):
                    t.insert(
                        "jobs",
                        id=f"{status}-{n}",
                        kind="watch",
                        payload=dumps({"qid": qid}),
                        status=status,
                        priority=4,
                        attempts=1,
                        max_attempts=1,
                        due_at=stamp,
                        created_at=stamp,
                        updated_at=stamp,
                    )
        steps = 0
        with monkeypatch.context() as patch:
            patch.setattr(db, "tx", measured)
            assert jobs.progress(db)["failed_jobs"] == size // 2
        costs.append(steps)
        previous = size
    assert costs[1] <= costs[0] * 4 * 2, costs
