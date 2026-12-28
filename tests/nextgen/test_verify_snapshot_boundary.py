"""Offline boundary checks for scheduled copies and snapshot-time recovery."""

from datetime import timedelta
from pathlib import Path

import pytest
import test_rollover_recovery_review as review

from predictor.nextgen import backup, jobs, models
from predictor.nextgen.common import dumps, iso, sha
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import replay
from scripts import verify_recovery

db = review.db
replacement = review.replacement


@pytest.mark.parametrize("which", ["earlier", "later"])
@pytest.mark.parametrize("bad_clock", [None, "invalid", iso(review.AFTER + timedelta(seconds=1))])
def test_invalid_clock_on_either_tied_receipt_stops_the_copy(db, tmp_path, which, bad_clock):
    earlier = review._daily(db, finish_at=review.AFTER)
    later = review._daily(db)
    receipt = earlier if which == "earlier" else later
    with db.tx(write=True) as t:
        t.execute(
            "UPDATE jobs SET result=? WHERE kind='backup' AND created_at=?",
            [dumps(dict(receipt, created_at=bad_clock)), receipt["created_at"]],
        )
    dest = tmp_path / "drill.zip"
    with pytest.raises((ValueError, InvalidLedger)):
        verify_recovery._copy_daily(db, dest)
    assert not dest.exists()


@pytest.mark.parametrize(
    "problem", ["bytes", "pin", "counts", "objects", "engine", "path", "proof", "late_proof"]
)
def test_rejected_latest_archive_never_opens_the_destination(db, tmp_path, problem):
    earlier = review._daily(db, finish_at=review.AFTER)
    task = review._start(db)
    receipt = backup.backup(db)
    path = Path(receipt["path"])
    if problem == "bytes":
        with path.open("ab") as out:
            out.write(b"damaged")
    elif problem == "pin":
        receipt["sha256"] = earlier["sha256"]
    elif problem == "counts":
        receipt["counts"]["jobs"] += 1
    elif problem == "objects":
        receipt["objects"] += 1
    elif problem == "engine":
        receipt["engine"] = "postgresql"
    elif problem == "path":
        other = path.with_name(f"{path.stem.rsplit('-', 1)[0]}-{'0' * 32}.zip")
        other.write_bytes(path.read_bytes())
        receipt["archive"] = receipt["path"] = str(other)
    checked_at = review.AFTER + timedelta(seconds=1) if problem == "late_proof" else review.AFTER
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id=backup._validation_id(Path(receipt["path"]), receipt["sha256"]),
            kind="backup_validation",
            created_at=iso(checked_at),
            detail=dumps(
                dict(
                    sha256=receipt["sha256"],
                    snapshot=earlier["created_at"] if problem == "proof" else receipt["created_at"],
                )
            ),
        )
    assert jobs.finish(db, task, result=receipt) == "done"
    dest = tmp_path / "drill.zip"
    with pytest.raises((ValueError, InvalidLedger)):
        verify_recovery._copy_daily(db, dest)
    assert not dest.exists()
    assert Path(earlier["path"]).is_file()


def test_source_change_during_preflight_stops_before_copy(db, tmp_path, monkeypatch):
    receipt = review._daily(db)
    manifest = backup._manifest

    def changed(bundle, fp):
        result = manifest(bundle, fp)
        with Path(receipt["path"]).open("ab") as out:
            out.write(b"changed")
        return result

    monkeypatch.setattr(backup, "_manifest", changed)
    dest = tmp_path / "drill.zip"
    with pytest.raises((ValueError, InvalidLedger)):
        verify_recovery._copy_daily(db, dest)
    assert not dest.exists()


def test_copy_is_hashed_again_even_after_a_valid_preflight(db, tmp_path, monkeypatch):
    review._daily(db)
    copy = verify_recovery.shutil.copyfileobj

    def damaged(src, dst, length):
        copy(src, dst, length)
        dst.write(b"damaged")

    monkeypatch.setattr(verify_recovery.shutil, "copyfileobj", damaged)
    with pytest.raises(ValueError, match="checksum"):
        verify_recovery._copy_daily(db, tmp_path / "drill.zip")


@pytest.mark.parametrize("field", ["home", "source"])
def test_job_identity_cannot_disagree_with_the_sealed_archive(db, tmp_path, field):
    receipt = review._daily(db)
    with db.tx(write=True) as t:
        receipt.update(source=backup._source_id(t, db.home), home=backup._path_id(db.home))
        receipt[field] = "0" * 64
        t.execute("UPDATE jobs SET result=? WHERE kind='backup'", [dumps(receipt)])
    dest = tmp_path / "drill.zip"
    with pytest.raises((ValueError, InvalidLedger)):
        verify_recovery._copy_daily(db, dest)
    assert not dest.exists()


def test_legacy_job_still_requires_the_sealed_source_in_a_shared_vault(replacement, tmp_path):
    target, receipt = replacement
    legacy = {k: v for k, v in receipt.items() if k not in ("source", "home")}
    with target.tx(write=True) as t:
        t.execute("UPDATE jobs SET result=? WHERE kind='backup'", [dumps(legacy)])
    dest = tmp_path / "drill.zip"
    with pytest.raises((ValueError, InvalidLedger)):
        verify_recovery._copy_daily(target, dest)
    assert not dest.exists()


def test_legacy_job_without_identity_fields_is_bound_to_its_own_archive(db, tmp_path):
    receipt = review._daily(db)
    legacy = {k: v for k, v in receipt.items() if k not in ("source", "home")}
    with db.tx(write=True) as t:
        t.execute("UPDATE jobs SET result=? WHERE kind='backup'", [dumps(legacy)])
        job = t.scalar("SELECT id FROM jobs WHERE kind='backup'")
    dest = tmp_path / "drill.zip"
    copied = verify_recovery._copy_daily(db, dest)
    assert copied["job_id"] == job
    assert backup._digest(dest) == receipt["sha256"]


def test_same_paths_and_valid_receipt_cannot_substitute_another_installation(
    db, tmp_path, monkeypatch
):
    # Simulate the archive from an earlier installation at the same source paths.
    rows = backup._rows

    def previous_installation(t, table):
        for row in rows(t, table):
            if table == "meta":
                row = dict(row, installed_at=iso(review.BEFORE - timedelta(days=1)))
            yield row

    with monkeypatch.context() as m:
        m.setattr(backup, "_rows", previous_installation)
        review._daily(db)
    dest = tmp_path / "drill.zip"
    with pytest.raises((ValueError, InvalidLedger)):
        verify_recovery._copy_daily(db, dest)
    assert not dest.exists()


def test_slow_restore_clock_does_not_hide_a_group_at_the_snapshot_boundary(db, tmp_path):
    fid = review._freeze_sample(db)["freeze_id"]
    expected = replay(db, fid)
    receipt = review._daily(db)
    slow = review.BEFORE - timedelta(seconds=1)
    target = Ledger(db.config.model_copy(update={"home": tmp_path / "slow"}), clock=lambda: slow)
    report = verify_recovery._drill(target, receipt)
    assert report["frozen_groups"] == 1
    assert report["replay_digest"] == sha(dumps([sha(dumps(expected).encode())]).encode())
    assert target.now() == iso(slow)
    with target.tx() as t:
        assert t.scalar("SELECT updated_at FROM jobs WHERE status='retry'") == iso(slow)
    assert target.integrity() == receipt["counts"]
    assert models.budget(target)["recovery_blocked"]


def test_clock_correction_keeps_later_freeze_in_storage_only(db, tmp_path):
    review._freeze_sample(db)
    db.clock = lambda: review.BEFORE - timedelta(microseconds=1)
    receipt = backup.backup(db, tmp_path / "manual.zip")
    target = Ledger(
        db.config.model_copy(update={"home": tmp_path / "later"}), clock=lambda: review.AFTER
    )
    report = verify_recovery._drill(target, receipt)
    assert target.integrity() == receipt["counts"]
    assert receipt["counts"]["freezes"] == 1
    assert report["frozen_groups"] == 0
    assert report["replay_digest"] == sha(dumps([]).encode())


@pytest.mark.parametrize("scheduled", [True, False])
def test_independent_verification_and_analysis_use_the_same_snapshot(db, monkeypatch, scheduled):
    captured = db.now()
    if scheduled:
        review._daily(db)
        db.clock = lambda: review.AFTER
    source_time = db.now()
    verified = []
    verify = backup.verify

    def independent(path, *, expected_sha256):
        result = verify(path, expected_sha256=expected_sha256)
        verified.append((path, expected_sha256))
        return result

    def analysis(restored, dest):
        assert not restored.pg and restored.now() == captured
        assert models.budget(restored)["recovery_blocked"]
        return {"views": {}}

    monkeypatch.setattr(backup, "verify", independent)
    monkeypatch.setattr(backup, "analytics", analysis)
    report = verify_recovery.run(db, scheduled=scheduled)
    archive = db.home / "verify" / report["folder"] / "snapshot.zip"
    assert verified == [(archive, report["sha256"])]
    assert report["created_at"] == captured
    assert report["restores"][0]["billing_locked"]
    assert db.now() == source_time
