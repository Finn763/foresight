"""Exercise the daily ZIP path on isolated SQLite. No production settings or files."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from predictor.nextgen import backup, jobs, operations
from predictor.nextgen.common import Config, iso
from predictor.nextgen.db import Ledger

START = datetime(2027, 1, 1, tzinfo=UTC)


def _ledger(home):
    db = Ledger(
        Config.model_construct(
            home=home,
            database_url=None,
            offline=True,
            provider="none",
            model_enabled=False,
            daily_cny=0,
            monthly_cny=0,
            retain_backups=3,
        ),
        clock=lambda: START,
    )
    assert not db.pg
    return db


@pytest.fixture
def db(tmp_path, monkeypatch):
    def block(*args, **kwargs):
        pytest.fail("unexpected settings read")

    monkeypatch.setattr(Config, "__init__", block)
    db = _ledger(tmp_path / "live")
    assert db.init()
    return db


def _daily(db, day):
    db.clock = lambda: START + timedelta(days=day)
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="backup", payload={}, token=db.now(), now=db.now())
    task = jobs.claim(db, jid=jid)
    result = operations.dispatch(db, task)
    assert jobs.finish(db, task, result=result) == "done"
    return result


def _installs(monkeypatch):
    calls = []
    original = backup._materialize

    def replay(z, scratch, manifest, **opts):
        calls.append(manifest["created_at"])
        return original(z, scratch, manifest, **opts)

    monkeypatch.setattr(backup, "_materialize", replay)
    return calls


def test_scheduler_rechecks_bytes_and_only_reuses_matching_retained_reconstructions(
    db, monkeypatch
):
    prior = [_daily(db, day) for day in range(3)]
    calls = _installs(monkeypatch)
    digest = backup._seal
    checked = set()

    def read(fp, **kwargs):
        checked.add(Path(fp.name))
        return digest(fp, **kwargs)

    monkeypatch.setattr(backup, "_seal", read)
    result = _daily(db, 3)
    assert {Path(a["path"]) for a in prior} <= checked
    assert calls == [db.now(), iso(START)]
    assert result["pruned"] == [Path(prior[0]["path"]).name]
    assert not result["rotation_skipped"]
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM artifacts WHERE kind='backup_validation'") == 4
    assert backup.verify(result["path"], expected_sha256=result["sha256"])["objects"] == 0


def test_unpinned_retained_archive_is_reconstructed_before_pruning(db, monkeypatch):
    first = _daily(db, 0)
    db.clock = lambda: START + timedelta(days=1)
    manual = backup.backup(db)
    _daily(db, 2)
    calls = _installs(monkeypatch)
    result = _daily(db, 3)
    assert calls == [db.now(), manual["created_at"], first["created_at"]]
    assert result["pruned"] == [Path(first["path"]).name]
    assert Path(manual["path"]).is_file()


def test_original_receipt_does_not_qualify_a_changed_retained_file(db):
    paths = [Path(_daily(db, day)["path"]) for day in range(3)]
    data = paths[-1].read_bytes()
    paths[-1].write_bytes(bytes([data[0] ^ 1]) + data[1:])
    result = _daily(db, 3)
    assert result["rotation_skipped"] == 1 and not result["pruned"]
    assert all(p.is_file() for p in paths)


@pytest.mark.parametrize("install", ["init", "restore"])
def test_secondary_indexes_do_not_rewrite_an_existing_migration(db, tmp_path, monkeypatch, install):
    other = _ledger(tmp_path / "blank")
    with monkeypatch.context() as m:
        m.setattr(Ledger, "_indexes", staticmethod(lambda t: None))
        assert other.init()
    with other.tx() as t:
        before = t.all("SELECT * FROM meta ORDER BY id")
        assert not t.scalar("SELECT 1 FROM sqlite_master WHERE name='ix_evidence_digest'")
    if install == "init":
        assert not other.init()
    else:
        report = backup.backup(db)
        backup.restore(report["path"], other, expected_sha256=report["sha256"])
    with other.tx() as t:
        assert before == t.all("SELECT * FROM meta ORDER BY id")
        assert [r["name"] for r in t.all("PRAGMA index_info(ix_evidence_digest)")] == [
            "digest",
            "fetched_at",
            "id",
        ]
