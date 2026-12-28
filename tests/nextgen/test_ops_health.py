"""健康巡检必须在坏依赖、空库、错误事件和探针故障下保持可观察性。"""

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from predictor.data.storage import Storage
from predictor.ops import probes
from predictor.ops.facts import build_facts
from predictor.ops.health import assess
from predictor.ops.legacy import db_time
from scripts import health_check

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 11, 11, 0, tzinfo=UTC)  # 北京 19:00，两个宽限窗口均已结束


def _seed(tmp_path):
    db = tmp_path / "test.db"
    st = Storage(str(db))
    st.create_schema()
    for key in ("daily_predict", "evolve_predict", "evolve_resolve"):
        for what in ("round_started", "round_completed"):
            st.log_evolution(what, json.dumps({"round": key}))
    st._conn.execute("UPDATE evolution_log SET ts = ?", [db_time(NOW)])
    (tmp_path / "latest_scoreboard.json").write_text('{"date":"2026-12-11"}', encoding="utf-8")
    return st


def _args(path):
    return ["--db", str(path), "--no-probe", "--no-notify", "--now", NOW.isoformat()]


def test_completed_resolution_after_grace_is_green_and_failed_retry_overrides(tmp_path):
    st = _seed(tmp_path)
    report = assess(build_facts(st, NOW), NOW)
    assert report["status"] == "ok"
    assert datetime.fromisoformat(report["checked_at"]) == NOW
    st.log_evolution("round_started", '{"round":"evolve_resolve"}')
    st.log_evolution("round_failed", '{"round":"evolve_resolve"}')
    st._conn.execute("UPDATE evolution_log SET ts = ?", [db_time(NOW)])
    report = assess(build_facts(st, NOW), NOW)
    assert next(c for c in report["checks"] if c["key"] == "resolve")["status"] == "error"
    st.close()


def test_health_opens_actual_readonly_connection_and_never_bootstraps_schema(tmp_path):
    st = _seed(tmp_path)
    st.close()
    path = tmp_path / "test.db"
    before = path.read_bytes()
    reader = health_check._open_storage_with_retry(str(path), attempts=1)
    try:
        with pytest.raises(Exception, match="(?i)read.only"):
            reader._conn.execute("CREATE TABLE forbidden (x INT)")
    finally:
        reader.close()
    assert health_check.main(_args(path)) == 0
    assert path.read_bytes() == before


def test_missing_db_is_reported_without_creating_one(tmp_path):
    path = tmp_path / "missing.db"
    assert health_check.main(_args(path)) == 1
    assert not path.exists()
    (alert,) = (tmp_path / "alerts").glob("alert-*.md")
    assert "FileNotFoundError" in alert.read_text(encoding="utf-8")


def test_legacy_alert_write_failure_is_visible_to_outer_monitor(tmp_path, capsys):
    out = tmp_path / "alerts"
    out.write_bytes(b"keep")
    assert health_check.main(_args(tmp_path / "missing.db")) == 2
    assert "无法写入" in capsys.readouterr().err
    assert out.read_bytes() == b"keep"


def test_bad_storage_read_does_not_silently_clear_incident(tmp_path, monkeypatch):
    st = _seed(tmp_path)
    st.close()

    def broken_read(*args):
        raise RuntimeError("private-marker")

    monkeypatch.setattr(health_check, "_prediction_gap", broken_read)
    assert health_check.main(_args(tmp_path / "test.db")) == 1
    (alert,) = (tmp_path / "alerts").glob("alert-*.md")
    text = alert.read_text(encoding="utf-8")
    assert "RuntimeError" in text and "private-marker" not in text
    assert not (tmp_path / "evolve.lock").exists()


def test_bootstrap_dependency_failure_still_writes_alert(tmp_path):
    st = _seed(tmp_path)
    st.close()
    proc = subprocess.run(
        [
            sys._base_executable,
            "-I",
            "-S",
            "-X",
            "utf8",
            str(ROOT / "scripts/health_check.py"),
            *_args(tmp_path / "test.db"),
        ],
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    assert proc.returncode == 1
    (alert,) = (tmp_path / "alerts").glob("alert-*.md")
    assert "ModuleNotFoundError" in alert.read_text(encoding="utf-8")
    assert not (tmp_path / "evolve.lock").exists()


def test_api_and_write_failures_survive_pagination_but_waiting_is_not_failure(tmp_path):
    st = _seed(tmp_path)
    st.log_evolution("llm_resolve_failed", '{"detail":"api_error: private-error-marker"}')
    st.log_evolution("resolution_failed", '{"detail":"resolve write failed: test"}')
    for _ in range(210):
        st.log_evolution("resolution_failed", '{"detail":"waiting data window"}')
    st._conn.execute("UPDATE evolution_log SET ts = ?", [db_time(NOW)])
    alerts, _ = health_check.collect(st, NOW, refresh=False)
    assert any("LLM 揭晓调用失败 1 次" in a for a in alerts)
    assert any("揭晓执行失败 1 次" in a for a in alerts)
    assert "private-error-marker" not in str(alerts) and len(alerts) == 2
    st.close()


def test_no_silent_success_when_probe_refresh_raises(tmp_path, monkeypatch):
    st = _seed(tmp_path)
    st.close()

    def down():
        raise RuntimeError("private-error-marker")

    monkeypatch.setattr(probes, "refresh_probes", down)
    args = _args(tmp_path / "test.db")
    args.remove("--no-probe")
    assert health_check.main(args) == 1
    (alert,) = (tmp_path / "alerts").glob("alert-*.md")
    assert "private-error-marker" not in alert.read_text(encoding="utf-8")


@pytest.mark.parametrize("chat,search", [("  ", [{"title": "ok"}]), ("pong", [{}])])
def test_llm_probe_rejects_empty_output(monkeypatch, chat, search):
    class Empty:
        def __init__(self, **kwargs):
            pass

        def chat(self, *args, **kwargs):
            return chat

        def search(self, *args, **kwargs):
            return search

    monkeypatch.setattr(probes, "LLMClient", Empty)
    assert probes._probe_llm()["ok"] is False


def test_scheduler_probe_does_not_hide_health_crash_or_malformed_exit(monkeypatch):
    monkeypatch.setattr(probes.sys, "platform", "win32")
    for rc in ("2", "0xC0000142", "unknown"):
        data = f'"TaskName","Status","Last Result"\n"\\Foresight-Health","Ready","{rc}"\n'.encode()
        monkeypatch.setattr(
            probes.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess([], 0, data, b""),
        )
        assert probes._probe_scheduler()["ok"] is False
