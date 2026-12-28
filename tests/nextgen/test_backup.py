"""独立 SQLite / DuckDB，合成样本绝不连接环境中的 PG、模型或网络。"""

import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from predictor.nextgen import backup as b
from predictor.nextgen.common import Config, dumps, iso, sha
from predictor.nextgen.db import TABLES, InvalidLedger, Ledger
from predictor.nextgen.events import Identity, event, question, register
from predictor.nextgen.evidence import EvidenceStore, Source, object_path, replay
from predictor.nextgen.forecasting import freeze
from predictor.nextgen.jobs import LostLease, claim, enqueue, finish, guard
from predictor.nextgen.operations import dispatch
from predictor.nextgen.research import Study
from predictor.nextgen.rules import Rule

T = datetime(2026, 1, 8, 9, 10, 11, 123456, tzinfo=UTC)
DAY = timedelta(days=1)
P = 0.6789012345678901
BIG = 2**63 - 1


def ledger(path, now=T):
    db = Ledger(
        Config.model_construct(
            home=path, database_url=None, retain_backups=2, offline=True, provider="none"
        ),
        clock=lambda: now,
    )
    assert not db.pg
    return db


@pytest.fixture
def db(tmp_path):
    result = ledger(tmp_path / "live")
    assert result.init()
    return result


def collect(db, text="初版", url="https://source.example/release"):
    source = Source(
        url + "?api_key=ignored&utm_campaign=test",
        "发布信息",
        text,
        "测试机构",
        db.clock(),
        published_at=db.clock() - DAY,
        retention="facts",
        trust="official",
        content=dumps({"record": text, "value": P}),
        cites=("https://example.org/",),
    )
    return EvidenceStore(db).collect(source, structured=True)


def seed(db):
    first = collect(db)
    second = collect(db, "修订\n二版✓")
    twin = collect(db, "修订\n二版✓", "https://copy.example/release")
    assert first["id"] == second["prior_id"] and second["digest"] == twin["digest"]
    with db.tx(write=True) as t:
        eid = event(
            t,
            db.now(),
            entity=Identity("lab", "pkg", "测试包"),
            subject_key="one",
            title="发布",
            domain="tech",
            summary="测试",
            topics=["测试"],
        )
    rule = Rule(
        subject="pkg",
        metric="release",
        measurement="event",
        window_start=T,
        window_end=T + DAY,
        source=second["url"],
        claim="是否将发布新版？",
        operator="occurs",
        exceptions=("取消",),
        unit="项",
    )
    qid = register(
        db, eid, rule, deadline=T + DAY, adapter="synthetic", params={}, cohort="benchmark"
    )
    q, contract, _ = question(db, qid)
    study = Study(q, contract, T, "仅用于隔离验收", decision="forecast", cutoff=T)
    study.readings[second["id"], "specialist"] = {"p": P, "input": "读到第二版"}
    for arm, p in (("specialist", P), ("baseline", 0.5)):
        study.arms[arm] = dict(
            method=arm, version="1", probability=p, parameters={"exact": P}, rationale="合成验证"
        )
    fid = freeze(db, study, "static-fixture")["freeze_id"]
    with db.tx(write=True) as t:
        for state in ("running", "done", "failed", "skipped", "queued", "retry"):
            t.insert(
                "jobs",
                id=state,
                kind="issue",
                payload=dumps({"question": qid}),
                status=state,
                priority=1,
                attempts=2,
                max_attempts=2,
                due_at=iso(T - DAY),
                lease="old" if state == "running" else None,
                lease_until=iso(T + 10 * DAY) if state == "running" else None,
                error=None,
                result='{"ok":true}' if state == "done" else None,
                created_at=iso(T - DAY),
                updated_at=iso(T),
            )
            t.insert(
                "job_log", id="log-" + state, job_id=state, status=state, detail="记录", at=iso(T)
            )
        t.insert(
            "expenses",
            id="expense",
            created_at=iso(T),
            purpose="边界",
            model="测试",
            question_id=qid,
            reserved_micro=BIG,
        )
    return fid


def dump(db):
    with db.tx() as t:
        return {name: t.all(f'SELECT * FROM "{name}" ORDER BY id') for name in TABLES}


@pytest.mark.parametrize("initialized", [False, True])
def test_roundtrip_all_tables_seals_and_recovery(db, tmp_path, initialized):
    fid = seed(db)
    before = dump(db)
    expected_replay = replay(db, fid)
    for name in ("private", "runtime", "tmp"):
        folder = db.home / name
        folder.mkdir()
        (folder / "unrelated").write_bytes(b"must-not-export")
    # 无人引用的 CAS、临时文件以及旧协议数据均不进入包。
    extra = object_path(db.home, "1" * 64)
    extra.parent.mkdir(exist_ok=True)
    extra.write_bytes(b"must-not-export")
    out = b.backup(db, tmp_path / "独立.zip")
    archive = Path(out["archive"])
    assert archive == tmp_path / "独立.zip" and archive.is_file()
    assert out["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert out["counts"] == db.integrity() and out["objects"] == 2
    with zipfile.ZipFile(archive) as z:
        members = {"manifest.json", *("tables/" + name + ".jsonl" for name in TABLES)}
        members.update(
            object_path(db.home, x["digest"]).relative_to(db.home).as_posix()
            for x in before["evidence"]
        )
        assert set(z.namelist()) == members
        assert all(
            b"must-not-export" not in z.read(n) and b"api_key=" not in z.read(n) for n in members
        )
        assert sum(1 for _ in z.open("tables/forecasts.jsonl")) == 5
    check = b.verify(archive, expected_sha256=out["sha256"])
    assert check["verified"] and check["counts"] == out["counts"]
    # 验证、恢复只依赖归档，离线移开源库。
    db.home.rename(tmp_path / "offline")
    dst = ledger(tmp_path / "new", T + DAY)
    if initialized:
        dst.init()
    restored = b.restore(archive, dst, expected_sha256=out["sha256"])
    assert restored["requeued"] == 1 and restored["counts"] == dst.integrity() == out["counts"]
    for result in (restored, check, out):
        json.dumps(result, allow_nan=False)
    assert replay(dst, fid) == expected_replay
    after = dump(dst)
    interrupted = next(x for x in before["jobs"] if x["id"] == "running")
    interrupted.update(
        status="retry",
        attempts=1,
        lease=None,
        lease_until=None,
        due_at=dst.now(),
        updated_at=dst.now(),
    )
    assert after == before
    assert not (dst.home / "objects" / b._MARKER).exists()
    for table in ("meta", "forecasts", "job_log"):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"), dst.tx(write=True) as t:
            t.execute(f"DELETE FROM {table}")
    with pytest.raises(InvalidLedger):
        b.restore(archive, dst)
    assert dump(dst) == after


def test_wal_snapshot_while_writer_commits(db, tmp_path, monkeypatch):
    collect(db)
    previous = dump(db)
    rows = b._rows
    invoked = []

    def concurrent(t, name):
        yield from rows(t, name)
        if name == "entities" and not invoked:
            invoked.append(True)
            collect(db, "并发版")
            with db.tx(write=True) as writer:
                Identity("sample", "x", "另一个写者").save(writer, db.now())

    monkeypatch.setattr(b, "_rows", concurrent)
    archive = Path(b.backup(db)["path"])
    assert db.integrity()["evidence"] == 2 and invoked
    target = ledger(tmp_path / "restored")
    b.restore(archive, target)
    assert dump(target) == previous


@pytest.mark.parametrize("interruption", ["transient", "persistent", "competing"])
def test_windows_object_publication_does_not_lose_or_overwrite_data(
    db, tmp_path, monkeypatch, interruption
):
    collect(db)
    before = dump(db)
    archive = Path(b.backup(db)["path"])
    target = ledger(tmp_path / "restore-target")
    real = Path.rename
    attempts = []

    def held(path, dest):
        if dest == target.home / "objects":
            attempts.append(path)
            if interruption == "competing":
                dest.mkdir()
                (dest / "other-owner").write_bytes(b"keep")
            if len(attempts) <= 2 or interruption == "persistent":
                err = PermissionError("simulated Windows busy folder")
                err.winerror = 5
                raise err
        return real(path, dest)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", held)
        if interruption == "transient":
            b.restore(archive, target)
            assert len(attempts) == 3 and dump(target) == before
        elif interruption == "persistent":
            with pytest.raises(PermissionError):
                b.restore(archive, target)
            assert len(attempts) == 6 and not (target.home / "objects").exists()
        else:
            with pytest.raises(FileExistsError):
                b.restore(archive, target)
            assert (
                len(attempts) == 1 and (target.home / "objects/other-owner").read_bytes() == b"keep"
            )
    if interruption == "persistent":
        b.restore(archive, target)
        assert dump(target) == before
    assert dump(db) == before


def test_refuse_nonempty_same_or_unrelated_target(db, tmp_path):
    archive = Path(b.backup(db, tmp_path / "empty.zip")["path"])
    with pytest.raises(InvalidLedger, match="独立"):
        b.restore(archive, db)
    other = ledger(tmp_path / "other")
    other.init()
    with other.tx(write=True) as t:
        Identity("fixture", "test", "有数据").save(t, other.now())
    before = dump(other)
    with pytest.raises(InvalidLedger, match="已有业务"):
        b.restore(archive, other)
    assert dump(other) == before
    own = ledger(tmp_path / "unrelated")
    own.home.mkdir()
    with sqlite3.connect(own.path) as con:
        con.execute("CREATE TABLE customers(id int)")
    con.close()
    raw = own.path.read_bytes()
    with pytest.raises(InvalidLedger, match="非协议"):
        b.restore(archive, own)
    assert own.path.read_bytes() == raw
    unrelated = ledger(tmp_path / "nonempty")
    unrelated.home.mkdir()
    (unrelated.home / "keep.txt").write_text("hello")
    with pytest.raises(InvalidLedger, match="非空"):
        b.restore(archive, unrelated)
    assert not unrelated.path.exists()


@pytest.mark.parametrize("initialized", [False, True])
def test_rollback_after_publishing_objects_and_retry(db, tmp_path, initialized, monkeypatch):
    seed(db)
    out = b.backup(db)
    dest = ledger(tmp_path / "dst", T + DAY)
    if initialized:
        dest.init()
    publish = b._publish_objects

    def crash(*args):
        publish(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(b, "_publish_objects", crash)
        with pytest.raises(KeyboardInterrupt):
            b.restore(Path(out["path"]), dest)
    assert (dest.home / "objects" / b._MARKER).is_file()
    if initialized:
        assert dest.integrity()["forecasts"] == 0
    else:
        with sqlite3.connect(dest.path) as conn:
            assert not conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        conn.close()
    other = b.backup(db, tmp_path / "different.zip")
    with pytest.raises(InvalidLedger, match="不属于本次"):
        b.restore(Path(other["path"]), dest)
    assert b.restore(Path(out["path"]), dest)["requeued"] == 1
    assert dest.integrity() == db.integrity()


def _repack(src, out, mutate):
    """主动重新生成 CRC 和内封印，检查归档边界之外的真实约束，不只依靠损坏字节。"""
    with zipfile.ZipFile(src) as z:
        entries = {name: z.read(name) for name in z.namelist()}
    m = json.loads(entries["manifest.json"])
    mutate(entries, m)
    entries["manifest.json"] = dumps(m).encode()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
        z.comment = b"foresight-sha256=" + b"0" * 64
    body = out.read_bytes()[:-64]
    out.write_bytes(body + hashlib.sha256(body).hexdigest().encode())


@pytest.mark.parametrize(
    "attack",
    [
        "extra",
        "missing",
        "edited",
        "count",
        "reorder",
        "version",
        "column",
        "ref",
        "clock",
        "future",
        "seal",
        "blob",
        "migration",
        "read",
        "probability",
    ],
)
def test_self_resealed_damage_is_rejected(db, tmp_path, attack):
    seed(db)
    archive = Path(b.backup(db)["archive"])
    evil = tmp_path / "evil.zip"

    def change(entries, m):
        obj = next(n for n in entries if n.startswith("objects/"))
        if attack == "extra":
            entries["../outside"] = b"must not be extracted"
        elif attack == "missing":
            del entries[obj]
        elif attack == "edited":
            entries[obj] = b"changed"
        elif attack == "count":
            m["tables"]["forecasts"]["rows"] += 1
        elif attack == "reorder":
            file = "tables/forecasts.jsonl"
            entries[file] = b"".join(reversed(entries[file].splitlines(keepends=True)))
        elif attack == "version":
            m["protocol"] = "old"
        else:
            table = {
                "column": "jobs",
                "ref": "readings",
                "clock": "events",
                "future": "evidence",
                "seal": "freezes",
                "blob": "updates",
                "migration": "meta",
                "read": "readings",
                "probability": "forecasts",
            }[attack]
            file = f"tables/{table}.jsonl"
            rows = list(map(json.loads, entries[file].splitlines()))
            if attack == "column":
                rows[0]["arbitrary) VALUES (1)"] = 2
            elif attack == "ref":
                rows[0]["evidence_id"] = "orphan"
            elif attack == "clock":
                rows[0]["created_at"] = "2026-01-08"
            elif attack == "future":
                for x in rows:
                    x["fetched_at"] = iso(T + DAY)
            elif attack == "seal":
                rows[0]["manifest"] = "{}"
            elif attack == "blob":
                rows[0]["evidence_ids"] = '["missing"]'
            elif attack == "migration":
                rows[0]["checksum"] = "invalid"
            elif attack == "read":
                rows[0]["payload"] = "{}"
            elif attack == "probability":
                next(row for row in rows if row["arm"] == "official")["probability"] = 0.11
            entries[file] = b"".join((dumps(r) + "\n").encode() for r in rows)
            m["tables"][table]["sha256"] = sha(entries[file])

    _repack(archive, evil, change)
    dst = ledger(tmp_path / "new")
    with pytest.raises(InvalidLedger):
        b.verify(evil)
    with pytest.raises(InvalidLedger):
        b.restore(evil, dst)
    assert not dst.home.exists()
    assert not (tmp_path / "outside").exists()


def test_corrupt_bytes_and_external_pin_before_target_creation(db, tmp_path):
    out = b.backup(db)
    path = Path(out["path"])
    with pytest.raises(InvalidLedger, match="可信"):
        b.verify(path, expected_sha256="0" * 64)
    dst = ledger(tmp_path / "new")
    with pytest.raises(InvalidLedger, match="可信"):
        b.restore(path, dst, expected_sha256="1" * 64)
    assert not dst.home.exists()
    raw = bytearray(path.read_bytes())
    raw[0] ^= 1  # 包括 ZIP 元信息
    path.write_bytes(raw)
    with pytest.raises(InvalidLedger, match="整体摘要"):
        b.verify(path)


def test_no_publication_or_rotation_when_cas_missing_or_invalid(db, tmp_path):
    doc = collect(db)
    previous = [Path(b.backup(db)["path"]) for _ in range(2)]
    path = object_path(db.home, doc["digest"])
    path.write_bytes(b"bad content")
    with pytest.raises(InvalidLedger, match="摘要"):
        b.backup(db)
    path.unlink()
    with pytest.raises(InvalidLedger, match="缺少"):
        b.backup(db)
    with pytest.raises(InvalidLedger, match="缺少"):
        b.analytics(db, tmp_path / "bad.duckdb")
    assert not (tmp_path / "bad.duckdb").exists()
    assert set(previous[0].parent.iterdir()) == set(previous)
    assert all(b.verify(p)["objects"] == 1 for p in previous)


def test_refuse_links_even_when_hash_matches(db, tmp_path):
    doc = collect(db)
    path = object_path(db.home, doc["digest"])
    os.link(path, tmp_path / "outside")
    with pytest.raises(InvalidLedger, match="链接"):
        b.backup(db)


@pytest.mark.parametrize("artifact", [True, False])
def test_secrets_never_exported(db, tmp_path, artifact):
    value = "synthetic-private-placeholder"
    if artifact:
        with db.tx(write=True) as t:
            t.insert(
                "artifacts",
                id="secret",
                kind="test",
                detail=dumps({"api_key": value}),
                created_at=db.now(),
            )
    else:
        EvidenceStore(db).collect(
            Source(
                "https://source.example/",
                "标题",
                "无敏感字段",
                "样本",
                T,
                retention="full",
                content="Authorization: Bearer " + value,
            )
        )
    for cmd, target in ((b.backup, tmp_path / "bad.zip"), (b.analytics, tmp_path / "bad.duckdb")):
        with pytest.raises(InvalidLedger, match="凭证") as exc:
            cmd(db, target)
        assert value not in str(exc.value) and not target.exists()


def test_rotate_only_verified_managed_archives_after_success(db, tmp_path, monkeypatch):
    directory = tmp_path / "vault"
    db.config.backup_dir = directory
    first = Path(b.backup(db)["path"])
    unrelated = directory / "foresight-20000101T000000000000Z-00000000000000000000000000000000.zip"
    unrelated.write_bytes(first.read_bytes())
    manual = Path(b.backup(db, directory / "first.zip")["path"])
    db.clock = lambda: T + DAY
    broken = Path(b.backup(db)["path"])
    broken.write_bytes(b"corrupt")
    db.clock = lambda: T + 2 * DAY
    second = Path(b.backup(db)["path"])
    assert first.is_file() and broken.is_file() and manual.is_file()
    db.clock = lambda: T + 3 * DAY
    with monkeypatch.context() as m:

        def fail(*args):
            raise OSError("磁盘写失败")

        m.setattr(b, "_publish", fail)
        with pytest.raises(OSError, match="磁盘"):
            b.backup(db)
    assert first.exists() and second.exists()
    before = set(directory.iterdir())
    with pytest.raises(FileExistsError):
        b.backup(db, manual)
    assert set(directory.iterdir()) == before
    out = b.backup(db)
    assert out["pruned"] == [first.name] and out["rotation_skipped"] == 1
    assert set(directory.iterdir()) == {unrelated, manual, broken, second, Path(out["path"])}
    assert broken.read_bytes() == b"corrupt" and b.verify(second)["ok"]


def test_analytics_is_standalone_auditable_and_separates_experiments(db, tmp_path):
    fid = seed(db)
    db.clock = lambda: T + 2 * DAY
    with db.tx(write=True) as t:
        rec = t.one("SELECT * FROM forecasts WHERE arm='official'")
        qid = rec["question_id"]
        t.insert(
            "forecasts", **(rec | {"id": "additional", "arm": "candidate", "probability": 0.9})
        )
        t.insert(
            "experiments",
            id="test",
            hypothesis="待证",
            strategy="test",
            plan="{}",
            registered_at=iso(T),
        )
        t.insert(
            "experiment_pairs",
            id="shadow",
            experiment_id="test",
            question_id=qid,
            freeze_id=fid,
            pair_json='{"p":0.9}',
            created_at=iso(T),
        )
        evidence = t.scalar("SELECT evidence_id FROM readings")
        t.insert(
            "adjudications",
            id="judge",
            question_id=qid,
            rule_hash=t.scalar("SELECT rule_hash FROM questions"),
            status="verified",
            reason="合成隔离样本",
            evidence_ids=dumps([evidence]),
            observations="[]",
            created_at=db.now(),
        )
        t.insert(
            "resolutions",
            id="truth",
            question_id=qid,
            adjudication_id="judge",
            outcome=1,
            status="verified",
            observed_at=iso(T + DAY),
            verified_at=db.now(),
        )
        t.insert(
            "scores",
            id="grade",
            forecast_id=rec["id"],
            resolution_id="truth",
            brier=(P - 1) ** 2,
            log_loss=-math.log(P),
            created_at=db.now(),
        )
        # 跨列式批次边界，保留 Unicode、空值和 64 位整数。
        for n in range(257):
            t.insert(
                "artifacts",
                id=f"检验-{n}",
                kind="only-test",
                detail="跨行\n字段",
                created_at=db.now(),
            )
    before = dump(db)
    out = b.analytics(db, tmp_path / "analysis.duckdb")
    assert out["diagnostic_only"] and "archive" not in out
    json.dumps(out, allow_nan=False)
    assert out["counts"] == db.integrity() and out["objects"] == 2
    assert out["views"] == {
        "official.questions": 1,
        "official.forecasts": 1,
        "official.inputs": 1,
        "official.scores": 1,
        "comparison.forecasts": 4,
        "experiment.forecasts": 1,
        "experiment.pairs": 1,
    }
    path = Path(out["path"])
    assert not Path(str(path) + ".wal").exists()
    assert out["sha256"] == sha(path.read_bytes()) and before == dump(db)
    with pytest.raises(FileExistsError):
        b.analytics(db, path)
    with db.tx(write=True) as t:
        t.insert(
            "exclusions",
            id="exclude",
            resolution_id="truth",
            reason="交叉冲突",
            created_at=db.now(),
        )
    second = b.analytics(db)
    assert second["views"]["official.scores"] == 0 and second["counts"]["scores"] == 1
    db.home.rename(tmp_path / "offline")
    with duckdb.connect(str(path), read_only=True) as con:
        assert con.execute("SELECT probability FROM official.forecasts").fetchall() == [(P,)]
        assert con.execute("SELECT brier FROM official.scores").fetchall() == [((1 - P) ** 2,)]
        assert con.execute("SELECT arm FROM experiment.forecasts").fetchall() == [("candidate",)]
        assert con.execute("SELECT reserved_micro FROM audit.expenses").fetchone()[0] == BIG
        assert con.execute("SELECT diagnostic_only FROM audit.snapshot").fetchone()[0]
        assert (
            dict(con.execute("SELECT table_name,row_count FROM audit.table_counts").fetchall())
            == out["counts"]
        )
        for name in TABLES:
            data = con.execute(f'SELECT * FROM audit."{name}" ORDER BY id')
            fields = [col[0] for col in data.description]
            assert [dict(zip(fields, row, strict=True)) for row in data.fetchall()] == before[name]


def test_analytics_empty_ledger_and_atomic_failure(db, tmp_path, monkeypatch):
    out = b.analytics(db)
    assert not any(out["views"].values())
    assert out["objects"] == 0 and out["counts"] == db.integrity()
    path = tmp_path / "failure.duckdb"

    def fail(*args):
        raise OSError("模拟发布失败")

    monkeypatch.setattr(b, "_publish", fail)
    with pytest.raises(OSError):
        b.analytics(db, path)
    assert not path.exists() and not list(tmp_path.glob(".analytics-*"))


def test_real_queue_can_reclaim_only_inflight_task_once(db, tmp_path):
    with db.tx(write=True) as t:
        running = enqueue(
            t, kind="backup", payload={}, token="active", now=db.now(), max_attempts=1
        )
        done = enqueue(t, kind="digest", payload={}, token="finished", now=db.now())
        later = enqueue(
            t, kind="resolve", payload={}, token="later", now=db.now(), due_at=iso(T + DAY)
        )
    previous = claim(db, jid=running)
    assert finish(db, claim(db, jid=done), result={"ok": True}) == "done"
    package = dispatch(db, previous)
    target = ledger(tmp_path / "recovery", T + timedelta(seconds=10))
    assert b.restore(Path(package["path"]), target)["requeued"] == 1
    with target.tx() as t, pytest.raises(LostLease):
        guard(target, previous)(t)
    assert claim(target, jid=done) is None and claim(target, jid=later) is None
    current = claim(target)
    assert current["id"] == running and current["lease"] != previous["lease"]
    assert current["attempts"] == current["max_attempts"] == 1
    with pytest.raises(LostLease):
        finish(target, previous, result={"ok": True})
    assert finish(target, current, result={"ok": True}) == "done"
    assert claim(target) is None
    # 原库完全不变，原工作者并未被测试操作接管。
    with db.tx() as t:
        guard(db, previous)(t)


def test_reject_initialized_target_with_damaged_immutability_guard(db, tmp_path):
    package = b.backup(db)
    target = ledger(tmp_path / "unprotected")
    target.init()
    with target.tx(write=True) as t:
        t.execute("DROP TRIGGER protect_forecasts_UPDATE")
    before = dump(target)
    with pytest.raises(InvalidLedger, match="不可变保护"):
        b.restore(Path(package["path"]), target)
    assert dump(target) == before
    assert not (target.home / "objects").exists()


def test_abrupt_process_exit_after_cas_publish_preserves_recoverable_snapshot(db, tmp_path):
    fid = seed(db)
    package = b.backup(db)
    target = ledger(tmp_path / "abrupt", T + DAY)
    # 子进程只在本测试的全新目标触发强退，不执行 finally、回滚或临时目录清理。
    code = """
import os, sys
from pathlib import Path
from predictor.nextgen import backup as b
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger

archive, home, pin = sys.argv[1:]
db = Ledger(Config.model_construct(home=Path(home),database_url=None,provider="none",offline=True))
assert not db.pg
publish = b._publish_objects
def stop_after_publish(*args):
    publish(*args)
    os._exit(73)
b._publish_objects = stop_after_publish
b.restore(Path(archive),db,expected_sha256=pin)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            "-c",
            code,
            package["archive"],
            str(target.home),
            package["sha256"],
        ],
        cwd=tmp_path,
        capture_output=True,
        timeout=45,
    )
    assert result.returncode == 73, result.stderr.decode("utf8", errors="replace")
    assert (target.home / "objects" / b._MARKER).is_file()
    restored = b.restore(Path(package["archive"]), target, expected_sha256=package["sha256"])
    assert restored["counts"] == db.integrity() == target.integrity()
    assert restored["requeued"] == 1 and replay(db, fid) == replay(target, fid)
