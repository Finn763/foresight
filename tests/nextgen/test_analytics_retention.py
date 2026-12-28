"""仅用 tmp_path 下的离线账本和真实 DuckDB 文件验证保留边界。"""

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from predictor.nextgen import backup as b
from predictor.nextgen.common import Config, dumps, sha
from predictor.nextgen.db import InvalidLedger, Ledger

START = datetime(2026, 1, 1, tzinfo=UTC)


def _ledger(home, installed=START):
    config = Config.model_construct(
        home=home, database_url=None, retain_backups=2, offline=True, provider="none"
    )
    db = Ledger(config, clock=lambda: installed)
    assert not db.pg and db.init()
    return db


@pytest.fixture
def db(tmp_path):
    return _ledger(tmp_path / "live")


def _at(db, day, dest=None, *, export=b.analytics):
    db.clock = lambda: START + timedelta(days=day)
    return export(db, dest)


def _snapshot(db, day, dest=None):
    return Path(_at(db, day, dest)["path"])


def _receipt(path):
    return path.with_suffix(".duckdb.json")


def test_only_default_analytics_rotates_and_manual_files_never_count(db, tmp_path):
    db.config.retain_backups = 3
    first = _snapshot(db, 1)
    second = _snapshot(db, 2)
    third = _snapshot(db, 3)
    assert first.parent == db.home / "analytics" and first.is_file()
    db.config.retain_backups = 2
    manual = [
        _snapshot(db, 4, first.parent),
        _snapshot(db, 5, first.parent / "choice.duckdb"),
        _snapshot(db, 6, tmp_path / "exports"),
    ]
    assert first.is_file() and second.is_file()
    assert all(not _receipt(p).exists() for p in manual)
    legacy = first.with_name("foresight-20010101T000000000000Z-" + "a" * 32 + ".duckdb")
    shutil.copyfile(first, legacy)
    out = _at(db, 7)
    assert set(out["pruned"]) == {first.name, second.name}
    assert out["rotation_skipped"] == 0 and out["rotation_errors"] == {}
    assert all(not p.exists() and not _receipt(p).exists() for p in (first, second))
    assert all(p.is_file() for p in [*manual, legacy, third])
    latest = Path(out["path"])
    assert json.loads(_receipt(latest).read_bytes())["sha256"] == sha(latest.read_bytes())
    assert _receipt(third).is_file()
    json.dumps(out, allow_nan=False)


def test_rotation_uses_verified_time_and_ignores_future_or_missing_receipt(db):
    db.config.retain_backups = 5
    second = _snapshot(db, 2)
    future = _snapshot(db, 20)
    first = _snapshot(db, 1)
    unsigned = _snapshot(db, 3)
    _receipt(unsigned).unlink()
    db.config.retain_backups = 2
    out = _at(db, 4)
    assert out["pruned"] == [first.name] and out["rotation_skipped"] == 1
    assert all(p.is_file() for p in (second, future, unsigned))
    assert not _receipt(unsigned).exists()


def test_changed_bytes_bad_receipts_links_and_wal_do_not_displace_a_valid_copy(db, tmp_path):
    db.config.retain_backups = 20
    old = _snapshot(db, 1)
    intact = _snapshot(db, 2)
    damaged, truncated, bad, linked, shared, wal, altered = [_snapshot(db, i) for i in range(3, 10)]
    data = bytearray(damaged.read_bytes())
    data[-1] ^= 1
    mtime = damaged.stat().st_mtime_ns
    damaged.write_bytes(data)
    os.utime(damaged, ns=(mtime, mtime))
    truncated.write_bytes(b"bad")
    _receipt(bad).write_bytes(b"{")
    os.link(linked, tmp_path / "other.duckdb")
    os.link(_receipt(shared), tmp_path / "other.json")
    wal.with_suffix(".duckdb.wal").write_bytes(b"pending")
    outside = tmp_path / "outside.duckdb"
    shutil.copyfile(altered, outside)
    metadata = json.loads(_receipt(altered).read_bytes())
    metadata["name"] = "../../outside.duckdb"
    _receipt(altered).write_text(dumps(metadata), encoding="utf8")
    protected = [damaged, truncated, bad, linked, shared, wal, altered]
    before = {p: (sha(p.read_bytes()), _receipt(p).read_bytes()) for p in protected}
    db.config.retain_backups = 2
    out = _at(db, 10)
    assert out["pruned"] == [old.name] and out["rotation_skipped"] == len(protected)
    assert intact.is_file() and outside.read_bytes() == altered.read_bytes()
    assert {p: (sha(p.read_bytes()), _receipt(p).read_bytes()) for p in protected} == before


def test_moved_pair_foreign_ledger_and_new_install_at_same_path_are_protected(db, tmp_path):
    original = _snapshot(db, 1)
    moved = _snapshot(db, 2)
    renamed = moved.with_name("foresight-20260103T000000000000Z-" + "b" * 32 + ".duckdb")
    moved.rename(renamed)
    _receipt(moved).rename(_receipt(renamed))
    foreign = _snapshot(_ledger(tmp_path / "other"), 3)
    for p in (foreign, _receipt(foreign)):
        p.rename(original.parent / p.name)
    previous = _snapshot(db, 4)
    out = _at(db, 5)
    assert out["pruned"] == [original.name] and out["rotation_skipped"] == 2
    assert previous.exists() and renamed.exists() and (original.parent / foreign.name).exists()
    db.path.rename(tmp_path / "retired.sqlite3")
    replacement = _ledger(db.home, START + timedelta(days=6))
    _snapshot(replacement, 7)
    out = _at(replacement, 8)
    assert out["pruned"] == [] and previous.exists()
    assert out["rotation_skipped"] == 4


def test_replacing_directory_at_the_same_path_does_not_adopt_old_files(db, tmp_path):
    first = _snapshot(db, 1)
    original = first.parent.rename(tmp_path / "retired")
    first.parent.mkdir()
    for item in original.iterdir():
        item.rename(first.parent / item.name)
    _snapshot(db, 2)
    out = _at(db, 3)
    assert out["pruned"] == [] and out["rotation_errors"] == {"invalid": 1}
    assert first.exists() and _receipt(first).exists()


def test_invalid_field_types_do_not_abort_rotation_of_other_pairs(db):
    db.config.retain_backups = 4
    first = _snapshot(db, 1)
    damaged = _snapshot(db, 2)
    _receipt(damaged).write_bytes(b'{"created_at":null,"sha256":false}')
    keep = _snapshot(db, 3)
    db.config.retain_backups = 2
    out = _at(db, 4)
    assert out["pruned"] == [first.name] and out["rotation_errors"] == {"invalid": 1}
    assert damaged.exists() and keep.exists()


def test_resealing_a_modified_database_cannot_reuse_the_original_filename(db):
    old = _snapshot(db, 1)
    _snapshot(db, 2)
    record = json.loads(_receipt(old).read_bytes())
    before = old.stat().st_mtime_ns
    data = bytearray(old.read_bytes())
    data[0] ^= 1
    old.write_bytes(data)
    os.utime(old, ns=(before, before))
    record["sha256"] = sha(data)
    record.pop("seal")
    record["seal"] = sha(dumps(record).encode())
    _receipt(old).write_bytes(dumps(record).encode())
    out = _at(db, 3)
    assert out["pruned"] == [] and out["rotation_errors"] == {"invalid": 1}
    assert old.read_bytes() == data and _receipt(old).is_file()


def test_failed_default_publication_preserves_both_existing_pairs(db, monkeypatch):
    first = _snapshot(db, 1)
    second = _snapshot(db, 2)
    prior = {first, _receipt(first), second, _receipt(second)}

    def fail_publish(*args):
        raise PermissionError("unwritable")

    monkeypatch.setattr(b, "_publish", fail_publish)
    with pytest.raises(PermissionError):
        _at(db, 3)
    assert set(first.parent.iterdir()) == prior


@pytest.mark.parametrize("change", ["replace_file", "change_receipt", "link_receipt"])
def test_recheck_the_pair_after_hashing_before_each_unlink(db, tmp_path, monkeypatch, change):
    old = _snapshot(db, 1)
    receipt = _receipt(old)
    _snapshot(db, 2)
    digest = b._digest
    unlink = Path.unlink

    def changed_after_digest(path):
        value = digest(path)
        if path == old:
            if change == "replace_file":
                replacement = tmp_path / "replacement"
                shutil.copy2(old, replacement)
                replacement.replace(old)
            elif change == "change_receipt":
                stamp = receipt.stat().st_mtime_ns
                receipt.write_bytes(b"!" + receipt.read_bytes()[1:])
                os.utime(receipt, ns=(stamp, stamp))
        return value

    def linked_after_unlink(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == old and change == "link_receipt":
            os.link(receipt, tmp_path / "other.json")

    monkeypatch.setattr(b, "_digest", changed_after_digest)
    monkeypatch.setattr(Path, "unlink", linked_after_unlink)
    out = _at(db, 3)
    if change == "link_receipt":
        assert not old.exists() and out["pruned"] == [old.name]
        assert receipt.samefile(tmp_path / "other.json")
    else:
        assert old.exists() and out["pruned"] == []
    assert receipt.is_file() and out["rotation_errors"] == {"invalid": 1}


@pytest.mark.parametrize("export", [b.analytics, b.backup])
def test_both_jobs_report_permission_failures_and_retry_without_losing_receipts(
    db, monkeypatch, export
):
    path = Path(_at(db, 1, export=export)["path"])
    _at(db, 2, export=export)
    unlink = Path.unlink

    def deny(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("private detail")
        return unlink(candidate, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny)
        out = _at(db, 3, export=export)
    assert out["verified"] and out["pruned"] == [] and out["rotation_skipped"] == 1
    assert out["rotation_errors"] == {"permission": 1} and "private detail" not in dumps(out)
    assert path.is_file() and (export is b.backup or _receipt(path).is_file())
    retry = _at(db, 4, export=export)
    assert path.name in retry["pruned"] and not path.exists()
    assert retry["rotation_errors"] == {} and retry["rotation_skipped"] == 0


def test_receipt_publish_failure_leaves_unmanaged_snapshot_and_no_pruning(db, monkeypatch):
    first = _snapshot(db, 1)
    second = _snapshot(db, 2)
    publish = b._publish

    def fail_receipt(staged, dest):
        if dest.suffix == ".json":
            raise OSError("disk full")
        publish(staged, dest)

    with monkeypatch.context() as patch:
        patch.setattr(b, "_publish", fail_receipt)
        out = _at(db, 3)
    detached = Path(out["path"])
    assert out["verified"] and out["pruned"] == [] and out["rotation_skipped"] == 1
    assert out["rotation_errors"] == {"io": 1} and not _receipt(detached).exists()
    assert first.exists() and second.exists()
    assert _at(db, 4)["pruned"] == [first.name]
    assert sha(detached.read_bytes()) == out["sha256"]


def test_default_directory_cannot_redirect_publication(db, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    directory = db.home / "analytics"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(directory))
        assert directory.is_junction()
    else:
        directory.symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidLedger):
        b.analytics(db)
    assert not list(outside.iterdir())


def test_preexisting_wal_is_never_paired_with_a_new_database(db, tmp_path):
    target = tmp_path / "manual.duckdb"
    wal = target.with_suffix(".duckdb.wal")
    wal.write_bytes(b"another database")
    with pytest.raises(InvalidLedger, match="WAL"):
        b.analytics(db, target)
    assert not target.exists() and wal.read_bytes() == b"another database"


@pytest.mark.parametrize("export", [b.analytics, b.backup])
def test_scan_denied_is_reported_even_when_no_retention_has_run(db, monkeypatch, export):
    iterdir = Path.iterdir

    def denied(path):
        if path in (db.home / "analytics", db.home / "backups"):
            raise PermissionError("private directory")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    out = export(db)
    assert out["pruned"] == [] and out["rotation_skipped"] == 1
    assert out["rotation_errors"] == {"permission": 1} and Path(out["path"]).is_file()


def test_standalone_copy_and_existing_duckdb_reader_survive_new_export(db, tmp_path, monkeypatch):
    before = db.integrity()
    first = _snapshot(db, 1)
    rows = b._rows

    def concurrent_writer(transaction, name):
        yield from rows(transaction, name)
        if name == "entities" and Path(transaction.one("PRAGMA database_list")["file"]) == db.path:
            assert transaction.scalar("PRAGMA query_only") == 1
            with db.tx(write=True) as writer:
                writer.insert(
                    "artifacts", id="later", kind="test", detail="{}", created_at=db.now()
                )

    monkeypatch.setattr(b, "_rows", concurrent_writer)
    with duckdb.connect(str(first), read_only=True) as reader:
        out = _at(db, 2)
        assert out["rotation_skipped"] == 0
        second = Path(out["path"])
        assert reader.execute("SELECT count(*) FROM audit.meta").fetchone() == (before["meta"],)
    assert not first.with_suffix(".duckdb.wal").exists()
    alone = tmp_path / "independent.duckdb"
    shutil.copyfile(second, alone)
    assert db.integrity() == before | {"artifacts": 1}
    db.home.rename(tmp_path / "offline")
    with duckdb.connect(
        str(alone), read_only=True, config={"enable_external_access": "false"}
    ) as con:
        assert (
            dict(con.execute("SELECT table_name,row_count FROM audit.table_counts").fetchall())
            == before
        )
        assert con.execute("SELECT * FROM official.scores").fetchall() == []
        assert con.execute("SELECT * FROM audit.artifacts").fetchall() == []
        assert con.execute("SELECT diagnostic_only FROM audit.snapshot").fetchone() == (True,)
