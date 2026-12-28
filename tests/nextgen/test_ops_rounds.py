"""旧命令的双入口必须共用预测、快照、互斥和故障语义。"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from predictor.config import Settings
from predictor.data.storage import Storage
from predictor.ops.lock import LockWaitTimeout, acquire_lock, lock_state, wait_acquire
from predictor.pipeline import Prediction
from predictor.timeutil import CN_TZ
from scripts import daily, evolve

ROOT = Path(__file__).resolve().parents[2]


def test_kernel_lock_excludes_contender_even_with_stale_metadata(tmp_path):
    path = tmp_path / "evolve.lock"
    with acquire_lock(path):
        path.write_text(f"{os.getpid()}|{time.time() - 86400}", encoding="utf-8")
        assert lock_state(path) == "active"  # backup_db 只探查锁标记时也要识别真实持有者
        source = (
            "from predictor.ops.lock import acquire_lock\n"
            "from pathlib import Path\n"
            "import sys\n"
            "with acquire_lock(Path(sys.argv[1])):\n"
            "    print('unexpected entry')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-c", source, str(path)],
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        )
        assert proc.returncode != 0 and "已在运行" in proc.stderr, proc
        with pytest.raises(LockWaitTimeout):
            with wait_acquire(path, timeout_seconds=0):
                pytest.fail("仍活跃的锁被误接管")


def test_release_never_unlinks_someone_elses_marker(tmp_path):
    path = tmp_path / "evolve.lock"
    with acquire_lock(path):
        path.write_text("1234|2345", encoding="utf-8")
    assert path.read_text(encoding="utf-8") == "1234|2345"


def test_wait_does_not_retry_or_swallow_exit_from_protected_work(tmp_path):
    lock = tmp_path / "evolve.lock"
    with pytest.raises(SystemExit) as exc:
        with wait_acquire(lock, timeout_seconds=0):
            raise SystemExit(77)
    assert exc.value.code == 77 and not lock.exists()


def test_authentication_failure_stays_actionable_without_logging_secret(
    tmp_path, monkeypatch, capsys
):
    from scripts.health_check import _event_alerts

    def auth_failure(*args):
        raise RuntimeError("HTTP 401 Unauthorized private-marker")

    st = Storage(str(tmp_path / "test.db"))
    st.create_schema()
    monkeypatch.setattr(daily, "predict_with_websearch", auth_failure)
    assert daily._predict_safely(1, st, None, datetime.now(UTC)) is None
    assert any("认证失败" in item for item in _event_alerts(st, datetime.now(UTC)))
    assert "private-marker" not in str(st.list_events()) + capsys.readouterr().out
    st.close()


def test_added_question_event_uses_utc_time_and_legacy_store_keeps_beijing_clock(tmp_path):
    st = Storage(str(tmp_path / "test.db"))
    st.create_schema()
    daily._ensure_question_families(st, datetime(2026, 12, 7, 1, 0, tzinfo=UTC))
    records = st.list_events(types=["question_added"])
    assert records
    for record in records:
        event = json.loads(record["detail"])
        stamp = datetime.fromisoformat(event["closes"])
        assert stamp.utcoffset() == timedelta(0)
        assert (
            stamp.astimezone(CN_TZ).replace(tzinfo=None) == st.get_question(event["qid"]).closes_at
        )
    st.close()


def test_dead_worker_releases_os_lock_and_can_resume(tmp_path):
    path = tmp_path / "evolve.lock"
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            "-c",
            "from pathlib import Path\nfrom predictor.ops.lock import acquire_lock\n"
            "import sys,os\nwith acquire_lock(Path(sys.argv[1])):\n    os._exit(19)\n",
            str(path),
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 19 and path.exists()
    with wait_acquire(path, timeout_seconds=0):
        assert path.read_text(encoding="utf-8").startswith(f"{os.getpid()}|")
    assert not path.exists()


def _predict(qid, st, client, now):
    pid = st.add_prediction(qid, 0.6, evidence_ids=[1], model_runs={})
    return Prediction(
        id=pid,
        question_id=qid,
        probability=0.6,
        rationale="test",
        evidence_ids=[1],
        model_runs={},
        report_md="",
    )


def test_both_entry_points_share_db_relative_outputs_and_replay_is_idempotent(
    tmp_path,
    monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "isolated" / "legacy.db"
    st = Storage(str(db))
    st.create_schema()
    st.add_question(
        "新题", (datetime.now(UTC) + timedelta(days=7)).astimezone(CN_TZ).replace(tzinfo=None)
    )
    monkeypatch.setattr(daily, "predict_with_websearch", _predict)
    daily._run(argparse.Namespace(db=str(db)), Settings(_env_file=None))
    assert (db.parent / "latest_scoreboard.json").is_file()
    assert (db.parent / "resolutions.template.csv").is_file()
    assert not (tmp_path / "data").exists()
    before = st._conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
    assert before >= 1
    stats = evolve.predict_round(
        st, now=datetime.now(UTC), client=object(), sources=[], base_rates={}
    )
    assert stats["predicted"] == 0
    assert st._conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == before
    assert (
        json.loads((db.parent / "latest_scoreboard.json").read_text(encoding="utf-8"))[
            "predicted_today"
        ]
        == before
    )
    st.close()


def test_whole_prediction_failure_never_logs_completion_or_leaks_exceptions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "db" / "old.db"
    st = Storage(str(db))
    st.create_schema()
    st.add_question(
        "未到期", (datetime.now(UTC) + timedelta(days=7)).astimezone(CN_TZ).replace(tzinfo=None)
    )

    def down(*args):
        raise TimeoutError("private-error-marker")

    monkeypatch.setattr(daily, "predict_with_websearch", down)
    result = daily._run(argparse.Namespace(db=str(db)), Settings(_env_file=None))
    assert result == 1
    logs = st.list_events()
    assert "round_failed" in {r["event_type"] for r in logs}
    assert "round_completed" not in {r["event_type"] for r in logs}
    assert "private-error-marker" not in str(logs)
    st.close()


def test_all_keeps_resolving_after_predict_fails_and_reports_nonzero(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "old.db"
    monkeypatch.setattr(sys, "argv", ["evolve.py", "all", "--db", str(db)])

    def down(*args, **kwargs):
        raise TimeoutError("not-for-log")

    monkeypatch.setattr(evolve, "predict_round", down)
    monkeypatch.setattr(evolve, "resolve_round", lambda *a, **kw: {"resolved": 0, "pending": 1})
    assert evolve.main() == 1
    st = Storage(str(db))
    events = st.list_events(types=["round_failed", "round_completed"])
    pairs = [(e["event_type"], json.loads(e["detail"])["round"]) for e in events]
    assert pairs == [("round_completed", "evolve_resolve"), ("round_failed", "evolve_predict")]
    assert "not-for-log" not in str(events)
    st.close()
    assert not (tmp_path / "evolve.lock").exists()
