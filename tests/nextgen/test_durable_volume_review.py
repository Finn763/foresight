"""Offline volume review. Measure work on synthetic ledgers, never wall time."""

import json
import socket
import subprocess
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import mkdtemp

import duckdb
import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import audit, backup, jobs
from predictor.nextgen.common import Config, dumps, iso, key
from predictor.nextgen.db import Ledger, Tx
from predictor.nextgen.evidence import EvidenceStore, Source

START = datetime(2025, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
BULLETIN = "https://volume.example/bulletin"


class _Clock:
    at = START

    def __call__(self):
        return self.at


@pytest.fixture
def db(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected settings, network or process access")

    for cls in (Config, Settings):
        monkeypatch.setattr(cls, "__init__", forbidden)
    monkeypatch.setattr(Config, "dsn", lambda self: None)  # Includes validation ledgers.
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)

    # Keep scratch databases inside this test's unique base, including on failure.
    def scratch(*, dir=tmp_path, prefix="check-"):
        assert Path(dir).resolve().is_relative_to(tmp_path.resolve())
        return nullcontext(mkdtemp(dir=dir, prefix=prefix))

    monkeypatch.setattr(backup, "TemporaryDirectory", scratch)
    config = Config.model_construct(
        home=tmp_path / "source",
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=_Clock())
    assert not ledger.pg and ledger.init()
    return ledger


def _measure(db, monkeypatch, operation, interval=100):
    """Count SQLite VM instructions in real transactions, excluding fixture setup."""
    original = db.tx
    steps = 0

    def count():
        nonlocal steps
        steps += interval
        return 0

    @contextmanager
    def measured(**kwargs):
        with original(**kwargs) as t:
            t.connection.set_progress_handler(count, interval)
            yield t

    with monkeypatch.context() as patch:
        patch.setattr(db, "tx", measured)
        result = operation()
    return result, steps


def _bulletin(db, content="unchanged", url=BULLETIN, *, published=None):
    doc = Source(
        url,
        "Bulletin",
        "Daily reading",
        "Synthetic series",
        db.clock(),
        published_at=published or db.clock(),
        trust="official",
        retention="facts",
        content=content,
    )
    return EvidenceStore(db).collect(doc, structured=True)


def _claim(db, kind):
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind=kind, payload={}, token=db.now()[:10], now=db.now())
    task = jobs.claim(db, jid=jid)
    assert task and task["kind"] == kind
    return task


@pytest.mark.parametrize("kind", ["backup", "analytics"])
def test_midnight_export_covers_only_its_snapshot_day_and_age(db, kind):
    # A slow but in-budget export can finish on the other side of midnight.
    start = START + 365 * DAY - timedelta(minutes=4)
    db.clock.at = start
    _bulletin(db)
    task = _claim(db, kind)
    report = getattr(backup, kind)(db, lease=jobs.guard(db, task))
    assert report["verified"] and report["created_at"] == iso(start)
    assert report["counts"]["checks"] == 1 and Path(report["path"]).is_file()
    db.clock.at += timedelta(minutes=8)
    assert jobs.finish(db, task, result=report) == "done"
    day = db.now()[:10]
    with db.tx() as t:
        slot = jobs.export_slot(t, db, kind, day)
    # Isolate export freshness from the independent business and source clocks.
    db.clock.at = start + timedelta(hours=26)
    _bulletin(db, "new edition")
    assert jobs.finish(db, _claim(db, "evolve"), result={"ok": True}) == "done"
    assert jobs.progress(db)["status"] == "ok"
    db.clock.at += timedelta(seconds=1)
    health = jobs.progress(db)
    observed = bool(slot), health["details"]["stale_exports"], health["status"]
    assert observed == (True, 1, "degraded")


def _hourly_history(db, first_day, end_day):
    """Hourly evolution. One exhausted job per week, followed by normal success."""

    def rows():
        for hour in range(24 * first_day, 24 * end_day):
            stamp = iso(START + timedelta(hours=hour))
            failed = hour % (7 * 24) == 0
            yield (
                key("job", "evolve", str(hour)),
                "failed" if failed else "done",
                3 if failed else 1,
                stamp,
                stamp,
                stamp,
                None if failed else '{"ok":true}',
                "timeout" if failed else None,
            )

    with db.tx(write=True) as t:
        t.connection.executemany(
            """INSERT INTO jobs(id,kind,payload,status,priority,attempts,max_attempts,
                   due_at,created_at,updated_at,result,error)
               VALUES (?,'evolve','{}',?,2,?,3,?,?,?,?,?)""",
            rows(),
        )
    db.clock.at = START + end_day * DAY


def test_health_does_not_rescan_all_successes_for_each_old_failure(db, monkeypatch):
    costs = []
    previous = 0
    for days in (91, 365):
        _hourly_history(db, previous, days)
        health, steps = _measure(db, monkeypatch, lambda: jobs.progress(db))
        assert health["failed_jobs"] == 0
        assert sum(health["details"]["counts_24h"].values()) == 24
        assert len(health["jobs"]) == 40
        costs.append(steps)
        previous = days
    # Four times as many jobs. Allow even twice the linear cost per job.
    assert costs[1] * 91 <= costs[0] * 365 * 2, costs


def test_health_still_finds_a_year_old_failure_until_the_same_input_succeeds(db):
    def watch(qid):
        with db.tx(write=True) as t:
            jid = jobs.enqueue(
                t,
                kind="watch",
                payload={"qid": qid},
                token=qid + db.now(),
                now=db.now(),
                max_attempts=1,
            )
        return jobs.claim(db, jid=jid)

    failed = watch("first")
    assert jobs.finish(db, failed, error="source unavailable") == "failed"
    _hourly_history(db, 0, 365)
    assert jobs.finish(db, watch("second"), result={"ok": True}) == "done"
    health = jobs.progress(db)
    assert failed["id"] not in {job["id"] for job in health["jobs"]}
    assert health["failed_jobs"] == 1
    assert jobs.finish(db, watch("first"), result={"ok": True}) == "done"
    assert jobs.progress(db)["failed_jobs"] == 0


def test_one_due_claim_is_independent_of_completed_history(db, monkeypatch):
    costs = []
    previous = 0
    for days in (30, 365):
        _hourly_history(db, previous, days)
        with db.tx(write=True) as t:
            jid = jobs.enqueue(t, kind="evolve", payload={}, token=db.now()[:10], now=db.now())
        task, steps = _measure(db, monkeypatch, lambda: jobs.claim(db), interval=1)
        assert task["id"] == jid and task["attempts"] == 1
        assert jobs.finish(db, task, result={"ok": True}) == "done"
        costs.append(steps)
        previous = days
    assert costs[1] <= costs[0] * 2, costs


def test_full_retention_does_not_gate_new_backup_on_rebuilding_old_ledgers(db, monkeypatch):
    """Require full validation of the new copy. Verify old copies separately before pruning."""
    old = set()
    for day in range(365 - db.config.retain_backups, 365):
        db.clock.at = START + day * DAY
        _bulletin(db, f"reading {day}")
        path, managed = backup._destination(db, None, ".zip")
        assert managed
        backup._capture(db, path, backup._path_id(path))
        old.add(path)
    db.clock.at = START + 365 * DAY
    _bulletin(db, "year end")
    materialize = backup._materialize
    publish = backup._publish
    unlink = Path.unlink
    rebuilt = []
    before_publication = []

    def observe(z, scratch, manifest, **kwargs):
        materialize(z, scratch, manifest, **kwargs)
        rebuilt.append(manifest["created_at"])

    def publish_new(staged, dest):
        before_publication.extend(rebuilt)
        publish(staged, dest)

    def preserve(path, *args, **kwargs):
        if path in old:
            raise PermissionError("Preserve synthetic archives")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(backup, "_materialize", observe)
    monkeypatch.setattr(backup, "_publish", publish_new)
    monkeypatch.setattr(Path, "unlink", preserve)
    task = _claim(db, "backup")
    result = backup.backup(db, lease=jobs.guard(db, task))
    assert result["verified"] and result["objects"] == len(old) + 1
    assert all(path.is_file() for path in old)
    assert before_publication == [db.now()], {
        "rebuilds_before_publication": len(before_publication),
        "retention": len(old),
    }


def _editions(db, first_day, end_day):
    # Bulk seed revisions with an explicit new availability time. As in collect(),
    # the publisher, publication date, body and signature all stay the same.
    if not first_day:
        _bulletin(db)
    with db.tx(write=True) as t:
        row = t.one("SELECT * FROM evidence WHERE url=? ORDER BY version DESC LIMIT 1", [BULLETIN])
        assert row["version"] == max(1, first_day * 4)
        meta = json.loads(row["metadata"])
        for slot in range(row["version"], end_day * 4):
            at = iso(START + timedelta(hours=6 * slot))
            meta["previous_projection"] = row["id"]
            row.update(
                prior_id=row["id"],
                id=key("src", row["url"], slot + 1, meta["signature"]),
                fetched_at=at,
                available_at=at,
                version=slot + 1,
                metadata=dumps(meta),
            )
            t.insert("evidence", **row)
            t.insert(
                "checks",
                id=key("check", row["id"], at),
                evidence_id=row["id"],
                checked_at=at,
                snapshot=meta["signature"],
            )
    db.clock.at = START + end_day * DAY


def test_new_digest_lookup_does_not_scan_unrelated_editions(db, monkeypatch):
    costs = []
    previous = 0
    for days in (30, 365):
        _editions(db, previous, days)
        url = f"https://volume.example/new/{days}"
        row, steps = _measure(db, monkeypatch, lambda: _bulletin(db, str(days), url), interval=1)
        assert row["version"] == 1
        with db.tx() as t:
            assert not t.scalar("SELECT 1 FROM citations WHERE evidence_id=?", [row["id"]])
        costs.append(steps)
        previous = days
    # A new URL and digest have zero matches at both sizes. Allow index depth growth.
    assert costs[1] <= costs[0] * 3, costs


def test_unchanged_check_uses_the_latest_edition_without_replaying_history(db, monkeypatch):
    costs = []
    previous = 0
    for days in (30, 365):
        _editions(db, previous, days)
        row, steps = _measure(db, monkeypatch, lambda: _bulletin(db, published=START), interval=1)
        assert row["version"] == days * 4
        with db.tx() as t:
            assert t.scalar("SELECT COUNT(*) FROM evidence") == days * 4
            assert t.scalar("SELECT COUNT(*) FROM checks WHERE evidence_id=?", [row["id"]]) == 2
        costs.append(steps)
        previous = days
    assert costs[1] <= costs[0] * 3, costs


def test_full_audit_and_verified_snapshot_read_one_body_for_a_year_of_editions(
    db, monkeypatch, tmp_path
):
    _editions(db, 0, 365)
    body = EvidenceStore.body
    all_rows = Tx.all
    reads = []
    batches = []

    def read(store, record):
        reads.append(record["digest"])
        return body(store, record)

    def observe(t, sql, params=()):
        rows = all_rows(t, sql, params)
        batches.append(len(rows))
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(EvidenceStore, "body", read)
        patch.setattr(Tx, "all", observe)
        review = audit.audit(db)
    # Run restore's actual pinned reconstruction, including the object tree, in isolation.
    archive = tmp_path / "year.zip"
    pin = backup._capture(db, archive, None)
    restored, _, report = backup._load(archive, tmp_path, pin, objects=True)
    assert review["verified"] and report["verified"]
    assert review["counts"] == report["counts"]
    assert report["counts"]["checks"] == report["counts"]["evidence"] == 4 * 365
    assert len(reads) == review["objects"] == report["objects"] == 1
    with restored.tx() as t:
        latest = t.scalar("SELECT id FROM evidence WHERE version=?", [4 * 365])
    record = EvidenceStore(restored).read(latest, as_of=db.clock(), strict=True)
    assert record["digest"] == reads[0] and record["content"] == "unchanged"
    print("Largest list materialized during audit (rows)", max(batches))


def test_duckdb_verification_also_bounds_wide_batches_by_bytes(db):
    """Count text bytes delivered to Python before a single row can be checked."""
    request = dumps({"messages": [{"role": "user", "content": "observation " * 3000}]})
    with db.tx(write=True) as t:
        for n in range(128):
            t.insert(
                "local_calls",
                id=key("call", n),
                purpose="synthesis",
                model="synthetic",
                request_json=request,
                response_json="{}",
                usage_json="{}",
                created_at=iso(START + n * DAY),
            )
    db.clock.at = START + 365 * DAY
    written, fetched = [], []

    class MeasuredConnection:
        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO") and args:
                written.append(len(args[0][0].encode()))
            self.cursor = con.execute(sql, *args)
            return self

        def __getattr__(self, name):
            return getattr(self.cursor, name)

        def fetchmany(self, *args, **kwargs):
            rows = self.cursor.fetchmany(*args, **kwargs)
            fetched.append(sum(len(s.encode()) for row in rows for s in row if isinstance(s, str)))
            return rows

    config = {"enable_external_access": "false", "threads": "2"}
    with db.tx() as t, duckdb.connect(":memory:", config=config) as con:
        con.execute("CREATE SCHEMA audit")
        measured = MeasuredConnection()
        backup._duck_copy(measured, t, "local_calls")
        original = backup._summary(backup._rows(t, "local_calls"))
        checked = backup._summary(backup._duck_rows(measured, "local_calls"))
    assert checked == original and checked["rows"] == 128
    # All rows fit individually. Apply the writer's serialized input budget on readback too.
    assert len(written) > 1 and max(written) <= 2 << 20
    assert max(fetched) <= 2 << 20, {"written": written, "fetched": fetched}
