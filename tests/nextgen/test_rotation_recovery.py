"""SQLite WAL, synthetic scheduled receipts and vetoed ZIP removals."""

import json
import socket
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from predictor.nextgen import backup, jobs
from predictor.nextgen.common import Config, instant, iso
from predictor.nextgen.db import Ledger

START = datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)


@pytest.fixture
def db(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected settings, network or subprocess access")

    def sqlite_only(config):
        assert config.database_url is None and config.home.resolve().is_relative_to(tmp_path)

    monkeypatch.setattr(Config, "__init__", forbidden)
    monkeypatch.setattr(Config, "dsn", sqlite_only)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    config = Config.model_construct(
        home=tmp_path / "ledger",
        backup_dir=tmp_path / "vault",
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
        retain_backups=2,
    )
    ledger = Ledger(config, clock=lambda: START)
    assert not ledger.pg and ledger.init()
    return ledger


@pytest.fixture
def attempts(db, monkeypatch):
    paths = []
    unlink = Path.unlink

    def veto(path, *args, **kwargs):
        if path.suffix == ".zip":
            assert path.parent == db.config.backup_dir
            paths.append(path)
            raise PermissionError("Keep the synthetic ZIP")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", veto)
    return paths


def _at(db, second):
    db.clock = lambda: START + timedelta(seconds=second)


def _scheduled(db, second):
    _at(db, second)
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="backup", payload={}, token=db.now(), now=db.now())
    task = jobs.claim(db, jid=jid)
    assert task
    return task, backup.scheduled_backup(db, lease=jobs.guard(db, task))


def test_snapshot_clock_precedes_version_read_and_concurrent_wal_commit(db, monkeypatch):
    check = db.check_version

    def midnight(t):
        check(t)
        assert t.scalar("PRAGMA query_only") == 1
        monkeypatch.setattr(db, "check_version", check)
        _at(db, 2)
        with db.tx(write=True) as writer:
            writer.insert("artifacts", id="late", kind="fixture", created_at=db.now(), detail="{}")

    monkeypatch.setattr(db, "check_version", midnight)
    result = backup.backup(db)
    assert result["created_at"] == iso(START)
    assert result["counts"]["artifacts"] == 0 and db.integrity()["artifacts"] == 1


def test_only_scheduled_result_adds_the_archived_origin(db, monkeypatch):
    origin = iter(["a" * 64])
    with monkeypatch.context() as patch:
        patch.setattr(backup, "_source_id", lambda t, home: next(origin))
        task, result = _scheduled(db, 0)
    with zipfile.ZipFile(result["path"]) as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
    assert result["source"] == manifest["source"] == "a" * 64
    assert result["home"] == manifest["home"] == backup._path_id(db.home)
    assert jobs.finish(db, task, result=result) == "done"
    manual = backup.backup(db, db.home / "manual.zip")
    assert {"home", "source"}.isdisjoint(manual)


def test_unacknowledged_validation_cannot_displace_legacy_success(db, attempts, monkeypatch):
    task, completed = _scheduled(db, 0)
    legacy = {k: v for k, v in completed.items() if k not in ("source", "home")}
    assert jobs.finish(db, task, result=legacy) == "done"
    lost, interrupted = _scheduled(db, 1)
    reconstructed = []
    materialize = backup._materialize

    def record(z, scratch, manifest, **opts):
        reconstructed.append(manifest["created_at"])
        return materialize(z, scratch, manifest, **opts)

    monkeypatch.setattr(backup, "_materialize", record)
    db.clock = lambda: instant(lost["lease_until"]) + timedelta(seconds=1)
    latest = backup.backup(db)
    assert attempts == [Path(interrupted["path"])]
    assert interrupted["created_at"] in reconstructed
    assert latest["rotation_errors"] == {"permission": 1}


def test_same_completion_prefers_latest_valid_snapshot_then_falls_back(db, attempts):
    db.config.retain_backups = 4
    first, older = _scheduled(db, 0)
    second, newer = _scheduled(db, 1)
    assert jobs.finish(db, second, result=newer) == "done"
    assert jobs.finish(db, first, result=older) == "done"
    _at(db, 2)
    manual = backup.backup(db)
    db.config.retain_backups = 2
    _at(db, 3)
    another = backup.backup(db)
    assert set(attempts) == {Path(older["path"]), Path(manual["path"])}

    attempts.clear()
    Path(newer["path"]).write_bytes(b"synthetic damage")
    _at(db, 4)
    result = backup.backup(db)
    assert set(attempts) == {Path(manual["path"]), Path(another["path"])}
    assert result["rotation_errors"] == {"invalid": 1, "permission": 2}


def test_finish_during_publication_protects_the_newly_confirmed_file(db, attempts, monkeypatch):
    task, pending = _scheduled(db, 0)
    _at(db, 1)
    manual = backup.backup(db)
    publish = backup._publish

    def finish(staged, path):
        publish(staged, path)
        assert jobs.finish(db, task, result=pending) == "done"

    monkeypatch.setattr(backup, "_publish", finish)
    _at(db, 2)
    backup.backup(db)
    assert attempts == [Path(manual["path"])]


@pytest.mark.parametrize("problem", ["partial_origin", "protocol", "objects", "no_proof"])
def test_invalid_done_receipt_cannot_displace_the_last_recoverable_job(db, attempts, problem):
    task, good = _scheduled(db, 0)
    assert jobs.finish(db, task, result=good) == "done"
    if problem == "no_proof":
        _at(db, 1)
        with db.tx(write=True) as t:
            jid = jobs.enqueue(t, kind="backup", payload={}, token="manual", now=db.now())
        task = jobs.claim(db, jid=jid)
        bad = backup.backup(db)
    else:
        task, bad = _scheduled(db, 1)
        if problem == "partial_origin":
            bad.pop("home")
        elif problem == "protocol":
            bad["protocol"] = "unrelated"
        else:
            bad["objects"] = False  # False == 0 in Python but not in the manifest.
    assert jobs.finish(db, task, result=bad) == "done"
    _at(db, 2)
    backup.backup(db)
    assert attempts == [Path(bad["path"])]


def test_completion_after_selection_cancels_stale_prune(db, attempts, monkeypatch):
    task, pending = _scheduled(db, 0)
    _at(db, 1)
    backup.backup(db)
    select = backup._last_completed

    def finish_after_read(t, copies, now):
        selected = select(t, copies, now)
        assert selected is None and t.scalar("PRAGMA query_only") == 1
        monkeypatch.setattr(backup, "_last_completed", select)
        assert jobs.finish(db, task, result=pending) == "done"
        return selected

    monkeypatch.setattr(backup, "_last_completed", finish_after_read)
    _at(db, 2)
    result = backup.backup(db)
    assert not attempts and Path(pending["path"]).is_file()
    assert result["rotation_errors"] == {"invalid": 1}


def test_manifest_order_fills_the_slot_after_protecting_a_completed_daily(
    db, attempts, monkeypatch
):
    db.config.retain_backups = 3
    task, completed = _scheduled(db, 0)
    assert jobs.finish(db, task, result=completed) == "done"
    _at(db, 1)
    capture = backup._capture
    earlier = {}

    def overlap(ledger, path, managed):
        monkeypatch.setattr(backup, "_capture", capture)
        _at(db, 2)
        earlier.update(backup.backup(db))
        _at(db, 3)
        return capture(ledger, path, managed)

    monkeypatch.setattr(backup, "_capture", overlap)
    later = backup.backup(db)
    assert earlier["path"] > later["path"] and earlier["created_at"] < later["created_at"]
    _at(db, 4)
    result = backup.backup(db)
    assert attempts == [Path(earlier["path"])]
    assert result["rotation_errors"] == {"permission": 1}
