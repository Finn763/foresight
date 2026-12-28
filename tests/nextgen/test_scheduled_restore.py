"""The scheduled-copy drill cannot silently replace a bad daily ZIP with a new one."""

import json
from pathlib import Path

import pytest
import test_backup_validation_receipts as results

from predictor.nextgen import backup
from predictor.nextgen.common import dumps
from predictor.nextgen.db import InvalidLedger
from scripts import verify_recovery

db = results.db


def test_latest_scheduled_drill_replays_the_file_and_its_inflight_lease(db, monkeypatch):
    earlier = results._daily(db, 0)
    last = results._daily(db, 1)
    before = db.integrity()

    def no_new_export(*args, **kwargs):
        pytest.fail("the drill must not make a replacement source backup")

    monkeypatch.setattr(backup, "backup", no_new_export)
    report = verify_recovery.run(db, scheduled=True)
    assert report["scheduled"] and report["sha256"] == last["sha256"] != earlier["sha256"]
    assert report["created_at"] == last["created_at"]
    assert report["counts"] == last["counts"]
    assert report["restores"][0]["requeued"] == 1
    assert report["restores"][0]["billing_locked"]
    assert (db.home / "verify" / report["folder"] / "snapshot.zip").read_bytes() == Path(
        last["path"]
    ).read_bytes()
    assert db.integrity() == before


def test_no_completed_backup_is_not_a_successful_recovery(db):
    with pytest.raises(ValueError, match="scheduled"):
        verify_recovery.run(db, scheduled=True)
    assert not (db.home / "backups").exists()


@pytest.mark.parametrize(
    "problem", ["checksum", "outside", "renamed", "missing", "changed_date", "copied"]
)
def test_verify_never_falls_back_to_an_earlier_or_unpinned_copy(db, tmp_path, problem):
    previous = results._daily(db, 0)
    last = results._daily(db, 1)
    path = Path(last["path"])
    if problem == "checksum":
        raw = path.read_bytes()
        path.write_bytes(raw[:8] + b"broken" + raw[14:])
    elif problem == "missing":
        path.rename(path.with_suffix(".missing"))
    else:
        if problem in ("outside", "renamed"):
            new = tmp_path / path.name if problem == "outside" else path.with_name("other.zip")
            path.rename(new)
            last["archive"] = last["path"] = str(new)
        if problem == "changed_date":
            last["created_at"] = previous["created_at"]
        if problem == "copied":
            last = {**previous, "path": str(path), "archive": str(path)}
        with db.tx(write=True) as t:
            t.execute(
                "UPDATE jobs SET result=? WHERE kind='backup' AND updated_at=?",
                [dumps(last), db.now()],
            )
    with pytest.raises((OSError, InvalidLedger, ValueError)):
        verify_recovery.run(db, scheduled=True)
    assert Path(previous["path"]).is_file()
    assert not list((db.home / "verify").glob("*/report.json"))


def test_only_a_validated_automatic_job_can_supply_the_external_pin(db):
    result = results._daily(db, 0)
    directory = Path(result["archive"]).parent
    manual = backup.backup(db, directory)
    with db.tx(write=True) as t:
        t.execute("UPDATE jobs SET result=? WHERE kind='backup'", [json.dumps(manual)])
    with pytest.raises(ValueError, match="receipt"):
        verify_recovery.run(db, scheduled=True)
