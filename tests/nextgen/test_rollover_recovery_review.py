"""Offline recovery checks with real SQLite snapshots, job leases and validation receipts."""

import socket
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from predictor.config import Settings
from predictor.nextgen import backup, events, forecasting, jobs, operations
from predictor.nextgen.common import Config, dumps, instant, sha
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import EvidenceStore, Source, replay
from predictor.nextgen.research import Study
from predictor.nextgen.rules import Rule
from scripts import verify_recovery

BEFORE = datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)
AFTER = BEFORE + timedelta(seconds=2)


@pytest.fixture
def db(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected settings, network, subprocess or PostgreSQL access")

    monkeypatch.setattr(Config, "__init__", forbidden)
    monkeypatch.setattr(Settings, "__init__", forbidden)
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(verify_recovery, "fresh_database", forbidden)
    config = Config.model_construct(
        home=tmp_path / "source",
        backup_dir=tmp_path / "vault",
        retain_backups=2,
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    source = Ledger(config, clock=lambda: BEFORE)
    assert not source.pg and source.init()
    return source


def _slot(db):
    with db.tx() as t:
        return jobs.export_slot(t, db, "backup", db.now()[:10])


def _start(db):
    with db.tx(write=True) as t:
        slot = jobs.export_slot(t, db, "backup", db.now()[:10])
        assert slot
        jid = jobs.enqueue(t, kind="backup", payload={}, token=slot, now=db.now())
    task = jobs.claim(db, jid=jid)
    assert task
    return task


def _daily(db, *, finish_at=None):
    task = _start(db)
    result = operations.dispatch(db, task)
    if finish_at is not None:
        db.clock = lambda: finish_at
    assert jobs.finish(db, task, result=result) == "done"
    return result


def test_same_completion_tick_drills_the_newer_snapshot(db, tmp_path):
    # Yesterday's daily export finishes just as today's slot opens.
    yesterday = _daily(db, finish_at=AFTER)
    today = _daily(db)
    with db.tx() as t:
        _, expected = jobs._latest_export(t, "backup", db.now())
    assert yesterday["created_at"] < expected == today["created_at"]
    copied = verify_recovery._copy_daily(db, tmp_path / "drill.zip")
    assert copied["created_at"] == expected
    assert copied["sha256"] == today["sha256"]


def _pending(db):
    with db.tx(write=True) as writer:
        writer.insert(
            "expenses",
            id="pending",
            created_at=db.now(),
            reserved_micro=1,
            purpose="fixture",
            model="fixture",
        )


def test_midnight_during_preflight_does_not_postdate_the_read_snapshot(db, monkeypatch):
    # tx() has read meta, so a concurrent WAL commit is outside its snapshot.
    tables = backup._tables

    def cross_midnight(t, **kwargs):
        names = tables(t, **kwargs)
        m.setattr(backup, "_tables", tables)
        db.clock = lambda: AFTER
        _pending(db)
        db.clock = lambda: AFTER + timedelta(seconds=1)
        return names

    with monkeypatch.context() as m:
        m.setattr(backup, "_tables", cross_midnight)
        result = _daily(db)
    assert result["counts"]["expenses"] == 0 and db.integrity()["expenses"] == 1
    assert (result["created_at"][:10], _slot(db)) == ("2025-12-31", "2026-01-01")


@pytest.fixture
def replacement(db, tmp_path):
    db.clock = lambda: AFTER
    original = _daily(db)
    db.clock = lambda: AFTER + timedelta(minutes=1)
    transfer = backup.backup(db, tmp_path / "transfer.zip")
    target = Ledger(
        db.config.model_copy(update={"home": tmp_path / "replacement"}),
        clock=lambda: AFTER + timedelta(minutes=2),
    )
    backup.restore(transfer["archive"], target, expected_sha256=transfer["sha256"])
    return target, original


def test_shared_vault_does_not_suppress_the_replacement_instances_first_backup(replacement):
    target, _ = replacement
    assert _slot(target), "The only completed archive in the shared vault belongs to the source"


def test_rejected_foreign_archive_is_not_copied_into_the_replacement_home(replacement):
    target, original = replacement
    with pytest.raises((ValueError, InvalidLedger)):
        verify_recovery.run(target, scheduled=True)
    assert not any(
        backup._digest(path) == original["sha256"]
        for path in (target.home / "verify").glob("*/snapshot.zip")
    ), "The failed drill left a complete copy of another installation's ZIP"


@pytest.fixture
def prune_attempts(monkeypatch):
    # Stop at the actual prune decision. Never remove a ZIP in this test.
    attempted = []
    original = Path.unlink

    def protect_archive(path, *args, **kwargs):
        if path.suffix == ".zip":
            attempted.append(path)
            raise PermissionError("archive retained by test")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", protect_archive)
    return attempted


def test_interrupted_retry_cannot_rotate_away_only_completed_scheduled_backup(db, prune_attempts):
    completed = _daily(db)
    db.clock = lambda: AFTER
    task = _start(db)
    operations.dispatch(db, task)  # Process stops after validation, before jobs.finish.
    db.clock = lambda: instant(task["lease_until"]) + timedelta(seconds=1)
    retry = jobs.claim(db, jid=task["id"])
    assert retry and retry["attempts"] == 2
    operations.dispatch(db, retry)  # Another interruption before acknowledgement.
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM jobs WHERE kind='backup' AND status='done'") == 1
    assert Path(completed["path"]) not in prune_attempts


def test_rotation_keeps_newer_snapshot_when_another_export_wins_the_race(
    db, monkeypatch, prune_attempts
):
    # Two directory exports overlap before the next automatic rotation. There is
    # no preceding 'done' job that could accidentally protect the newer one.
    capture = backup._capture
    earlier = {}

    def interleave(ledger, path, managed):
        m.setattr(backup, "_capture", capture)
        db.clock = lambda: BEFORE + timedelta(milliseconds=200)
        earlier.update(backup.backup(db))
        db.clock = lambda: BEFORE + timedelta(milliseconds=400)
        _pending(db)
        return capture(ledger, path, managed)

    with monkeypatch.context() as m:
        m.setattr(backup, "_capture", interleave)
        later = backup.backup(db)

    db.clock = lambda: AFTER
    newest = _daily(db)
    assert earlier["created_at"] < later["created_at"] < newest["created_at"]
    assert earlier["counts"]["expenses"] == 0 and later["counts"]["expenses"] == 1
    assert Path(later["path"]) not in prune_attempts, "The older ZIP won on filename"


def _freeze_sample(db):
    with db.tx(write=True) as t:
        eid = events.event(
            t,
            db.now(),
            entity=events.Identity("fixture", "pkg", "Package"),
            subject_key="release",
            title="Release",
            domain="tech",
            summary="Test",
            topics=["pkg"],
        )
    rule = Rule(
        subject="pkg",
        metric="release",
        measurement="event",
        operator="occurs",
        window_start=BEFORE,
        window_end=BEFORE + timedelta(days=1),
        unit="release",
        source="https://example.org/release",
        claim="New release?",
        exceptions=("cancelled",),
    )
    qid = events.register(
        db, eid, rule, deadline=rule.window_end, adapter="fixture", params={}, cohort="user"
    )
    question, rule, _ = events.question(db, qid)
    doc = EvidenceStore(db).collect(
        Source(
            rule.source,
            "Release",
            "Version one",
            "Fixture",
            BEFORE,
            trust="primary",
            retention="facts",
            content='{"version":1}',
        ),
        structured=True,
    )
    study = Study(question, rule, BEFORE, "fixture", decision="forecast", cutoff=BEFORE)
    study.readings[doc["id"], "specialist"] = {"version": 1}
    for arm in ("baseline", "specialist"):
        study.arms[arm] = dict(method=arm, version=1, probability=0.5, parameters={}, rationale=arm)
    return forecasting.freeze(db, study, "fixture")


def test_drill_digest_excludes_post_snapshot_comparisons_after_clock_correction(db, tmp_path):
    signed = _freeze_sample(db)
    fid = signed["freeze_id"]
    db.clock = lambda: AFTER
    doc = EvidenceStore(db).collect(
        Source("https://example.org/book", "Book", "Test book", "Fixture", AFTER, trust="market"),
        quote=True,
    )
    with db.tx(write=True) as t:
        t.insert(
            "quotes",
            id="quote",
            freeze_id=fid,
            provider="fixture",
            contract="release",
            observed_at=db.now(),
            fetched_at=db.now(),
            bid=0.3,
            ask=0.4,
            evidence_id=doc["id"],
        )
        for arm, probability in (("market", 0.35), ("blend", 0.45)):
            forecasting.record_forecast(
                t,
                qid=signed["question_id"],
                freeze_id=fid,
                arm=arm,
                stamp=db.now(),
                cutoff=signed["cutoff"],
                blind=False,
                data=dict(
                    method=arm, version=1, probability=probability, parameters={}, rationale=arm
                ),
            )

    # The time service corrects the clock by one second before capture.
    db.clock = lambda: AFTER - timedelta(seconds=1)
    _daily(db)
    db.clock = lambda: AFTER + timedelta(minutes=1)
    pinned = verify_recovery._copy_daily(db, tmp_path / "drill.zip")
    target = Ledger(db.config.model_copy(update={"home": tmp_path / "drill"}), clock=db.clock)
    report = verify_recovery._drill(target, pinned)
    at_snapshot = replay(target, fid, as_of=pinned["created_at"])
    at_drill = replay(target, fid)
    assert {f["arm"] for f in at_drill["forecasts"]} - {
        f["arm"] for f in at_snapshot["forecasts"]
    } == {"market", "blend"}

    def digest(group):
        return sha(dumps([sha(dumps(group).encode())]).encode())

    assert report["replay_digest"] == digest(at_snapshot), {
        "matches_drill_clock": report["replay_digest"] == digest(at_drill)
    }
