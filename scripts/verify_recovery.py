"""Owner-initiated recovery drill. Never start a worker or forward a provider credential."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import SecretStr

from predictor.nextgen import backup, jobs, models
from predictor.nextgen.common import Config, dumps, instant, iso, sha, write_json
from predictor.nextgen.db import Ledger, Tx
from predictor.nextgen.evidence import replay
from predictor.nextgen.windows_pg import is_cluster


def fresh_database(db: Ledger, name: str) -> SecretStr:
    """A local PG drill is only valid on the dedicated private cluster from private_postgres.py."""
    from psycopg import connect, sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    private = db.home / "private"
    dsn = db.config.dsn()
    if not db.pg or not dsn or db.config.database_url is not None:
        raise ValueError("private Windows cluster required")
    cfg = conninfo_to_dict(dsn)
    port = int((private / "cluster.port").read_text(encoding="ascii"))
    if (cfg.get("host"), cfg.get("port"), cfg.get("user"), cfg.get("dbname")) != (
        "127.0.0.1",
        str(port),
        "foresight_app",
        "foresight",
    ):
        raise ValueError("unexpected source database")
    with connect(
        host="127.0.0.1",
        port=port,
        user="foresight_owner",
        dbname="postgres",
        password=(private / "admin.secret").read_text(encoding="ascii").strip(),
        autocommit=True,
        connect_timeout=5,
    ) as c:
        if not is_cluster(c, private / "cluster"):
            raise ValueError("unexpected cluster directory")
        if (
            not name.startswith("foresight_drill_")
            or not name.removeprefix("foresight_drill_").isalnum()
        ):
            raise ValueError("invalid drill identifier")
        c.execute(sql.SQL("CREATE DATABASE {} OWNER foresight_app").format(sql.Identifier(name)))
        c.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(name)))
    url = dsn.rsplit("/", 1)[0] + "/" + name
    if conninfo_to_dict(url) != conninfo_to_dict(make_conninfo(dsn, dbname=name)):
        raise ValueError("unexpected target")
    return SecretStr(url)


def _snapshot_ledger(db: Ledger, stamp: str) -> Ledger:
    # Restore, lease recovery and billing use the target clock. Only readers see this clock.
    captured = instant(stamp)
    return Ledger(db.config, clock=lambda: captured)


def _delivery_at(db: Ledger, stamp: str) -> dict | None:
    """Reconstruct from retained receipts only. Do not advance the study during restoration."""
    from predictor.nextgen import delivery_weeks

    frozen = _snapshot_ledger(db, stamp)
    result = delivery_weeks.report(frozen)
    if not result["registered"]:
        with frozen.tx() as t:
            if t.scalar("SELECT 1 FROM artifacts WHERE kind LIKE ? LIMIT 1", ["delivery_%"]):
                raise ValueError("delivery records without a registered calendar")
        return None
    with frozen.tx() as t:
        assessed = delivery_weeks.overview(t, result["as_of"])
    counts = result["report"]["counts"]
    if (
        not assessed
        or assessed["issued"] != counts["issued"]
        or assessed["targets"] != counts["total"]
        or assessed["verified"] > counts["verified"]
        or result["official"]
        or result["can_claim"]
        or result["report"]["can_promote"]
    ):
        raise ValueError("delivery replay differs from the independently assessed records")
    return {
        "as_of": result["as_of"],
        "calendar_sha256": result["plan"]["calendar_sha256"],
        "model_sha256": result["plan"]["model_sha256"],
        "counts": counts,
        "verified": assessed["verified"],
        "awaiting_assessment": assessed["awaiting_assessment"],
        "digest": sha(dumps(result).encode()),
    }


def _drill(db: Ledger, receipt: dict) -> dict:
    file = Path(receipt["archive"])
    result = backup.restore(file, db, expected_sha256=receipt["sha256"])
    stamp = result["created_at"]
    if stamp != receipt["created_at"]:
        raise ValueError("restored snapshot time differs from receipt")
    if db.integrity() != receipt["counts"] or not models.budget(db)["recovery_blocked"]:
        raise ValueError("recovery mismatch or payment lock missing")
    try:
        models.reserve(db, 1, "plan", "drill", None)
    except models.BudgetExceeded:
        pass
    else:
        raise AssertionError("paid attempt was not denied")
    frozen = _snapshot_ledger(db, stamp)
    with frozen.tx() as t:
        if t.scalar("SELECT COUNT(*) FROM jobs WHERE status='running' OR lease IS NOT NULL"):
            raise ValueError("orphaned task ownership")
        groups = t.all("SELECT id FROM freezes WHERE frozen_at<=? ORDER BY id", [stamp])
    seals = [sha(dumps(replay(frozen, row["id"], as_of=stamp)).encode()) for row in groups]
    return dict(
        engine=result["target_engine"],
        requeued=result["requeued"],
        frozen_groups=len(seals),
        replay_digest=sha(dumps(seals).encode()),
        delivery=_delivery_at(db, stamp),
        billing_locked=True,
    )


def _latest_daily(t: Tx, now: str) -> tuple[dict, dict]:
    """Match jobs._latest_export while retaining the exact job for the proof window."""
    latest = None
    for job in t.execute(
        """SELECT id,created_at,updated_at,result FROM jobs WHERE kind='backup'
           AND status='done' AND updated_at=(SELECT MAX(updated_at) FROM jobs
               WHERE kind='backup' AND status='done') ORDER BY id DESC"""
    ):
        receipt, stamp = jobs._export_receipt(job, now)
        if (
            not receipt
            or receipt.get("verified") is not True
            or stamp is None
            or receipt.get("created_at") != stamp
            or iso(job["created_at"]) > stamp
        ):
            raise ValueError("missing verified scheduled backup")
        if latest is None or stamp > latest[1]["created_at"]:
            latest = dict(job), receipt
    if latest is None:
        raise ValueError("no completed scheduled backup")
    return latest


def _copy_daily(source: Ledger, dest: Path) -> dict:
    """Use the newest successful job and its independent, immutable validation receipt."""
    root = jobs._export_root(source, "backup").resolve()
    with source.tx() as t:
        latest, receipt = _latest_daily(t, source.now())
        origin = backup._source_id(t, source.home)
        home = backup._path_id(source.home)
        # Older jobs kept these identities only in the sealed manifest.
        if ("source" in receipt or "home" in receipt) and (
            receipt.get("source") != origin or receipt.get("home") != home
        ):
            raise ValueError("scheduled backup receipt belongs to another installation")
        pin = receipt.get("sha256")
        if not isinstance(pin, str) or not backup._HEX.fullmatch(pin):
            raise ValueError("invalid scheduled backup checksum")
        if not isinstance(receipt.get("path"), str):
            raise ValueError("missing scheduled backup path")
        location = Path(receipt["path"])
        if (
            location.parent != root
            or receipt.get("archive") != str(location)
            or not backup._NAME.fullmatch(location.name)
        ):
            raise ValueError("scheduled backup is outside this installation")
        before = backup._file_stamp(location)
        proof = t.one(
            "SELECT detail,created_at FROM artifacts WHERE kind='backup_validation' AND id=?",
            [backup._validation_id(location, pin)],
        )
        if (
            not proof
            or proof["detail"] != dumps(dict(sha256=pin, snapshot=receipt["created_at"]))
            or not receipt["created_at"] <= iso(proof["created_at"]) <= iso(latest["updated_at"])
        ):
            raise ValueError("scheduled backup validation receipt does not match")
        installation = backup._summary(backup._rows(t, "meta"))
    # Authenticate and copy the same open archive. A shared vault may hold another
    # installation's valid ZIP, even when its validation was restored with the jobs.
    with location.open("rb") as src:
        if backup._seal(src) != pin:
            raise ValueError("scheduled backup failed its checksum")
        with zipfile.ZipFile(src) as bundle:
            manifest = backup._manifest(bundle, src)
        if (
            manifest["source"] != origin
            or manifest["home"] != home
            or manifest["managed"] != backup._path_id(location)
            or manifest["tables"]["meta"] != installation
            or manifest["engine"] != ("postgresql" if source.pg else "sqlite")
        ):
            raise ValueError("scheduled backup does not belong to this source")
        expected = {k: manifest[k] for k in ("created_at", "protocol", "objects", "engine")}
        expected["counts"] = backup._counts(manifest)
        if dumps(expected) != dumps({k: receipt.get(k) for k in expected}):
            raise ValueError("scheduled backup manifest differs from receipt")
        if backup._file_stamp(location) != before:
            raise ValueError("scheduled backup changed during validation")
        src.seek(0)
        with dest.open("xb") as dst:
            dest.chmod(0o600)
            shutil.copyfileobj(src, dst, 1 << 20)
    if backup._file_stamp(location) != before or backup._digest(dest) != pin:
        raise ValueError("scheduled backup changed or failed its checksum")
    return dict(receipt, path=str(dest), archive=str(dest), job_id=latest["id"])


def run(source: Ledger, *, postgres: bool = False, scheduled: bool = False):
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + uuid4().hex[:5]
    folder = source.home / "verify" / ("recovery-" + name)
    folder.mkdir(mode=0o700, parents=True)
    archive = folder / "snapshot.zip"
    receipt = _copy_daily(source, archive) if scheduled else backup.backup(source, archive)
    checked = backup.verify(Path(receipt["archive"]), expected_sha256=receipt["sha256"])
    if checked["counts"] != receipt["counts"]:
        raise ValueError("verified backup counts differ")
    if checked["created_at"] != receipt["created_at"]:
        raise ValueError("verified snapshot time differs from receipt")
    options = dict(database_url=None, provider="none", model_enabled=False, offline=True)
    sqlite = Ledger(Config.model_construct(home=folder / "sqlite", **options))
    restored = [_drill(sqlite, receipt)]
    if postgres:
        options["database_url"] = fresh_database(source, "foresight_drill_" + name.lower())
        target = Ledger(Config.model_construct(home=folder / "postgres", **options))
        restored.append(_drill(target, receipt))
        if restored[0]["replay_digest"] != restored[1]["replay_digest"]:
            raise ValueError("replay differs between storage engines")
        if restored[0]["delivery"] != restored[1]["delivery"]:
            raise ValueError("delivery calendar or results differ between storage engines")
    snapshot = backup.analytics(
        _snapshot_ledger(sqlite, checked["created_at"]), folder / "analysis.duckdb"
    )
    report = dict(
        ok=True,
        scheduled=scheduled,
        job_id=receipt.get("job_id"),
        folder=folder.name,
        created_at=receipt["created_at"],
        sha256=receipt["sha256"],
        objects=receipt["objects"],
        counts=receipt["counts"],
        restores=restored,
        views=snapshot["views"],
    )
    write_json(folder / "report.json", report)
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--latest-scheduled",
        action="store_true",
        help="仅用最近成功的自动备份和独立校验回执恢复，不临时生成新备份",
    )
    p.add_argument(
        "--private-postgres",
        action="store_true",
        help="另在本机 Foresight 专库新建独立恢复库，不删除演练结果",
    )
    a = p.parse_args()
    try:
        source = Ledger(Config())
        scratch = source.home / "verify"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            tempfile.tempdir = tmp
            report = run(source, postgres=a.private_postgres, scheduled=a.latest_scheduled)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except Exception as e:
        print(json.dumps(dict(ok=False, error=type(e).__name__)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
