"""独立巡检必须在项目依赖失效时仍能告警。所有输入、输出均在临时目录。"""

import json
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WATCHDOG = ROOT / "scripts" / "watchdog.py"


def _heartbeat(**changes):
    stamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return {
        "updated_at": stamp,
        "last_success_at": stamp,
        "status": "ok",
        "failed_jobs": 0,
        "details": {"private": "do-not-log"},
        **changes,
    }


def test_empty_offline_install_describes_the_real_reason_for_degradation(tmp_path):
    from predictor.nextgen.common import Config
    from predictor.nextgen.db import Ledger
    from predictor.nextgen.jobs import heartbeat
    from predictor.nextgen.presentation import grounded_answer

    db = Ledger(Config.model_construct(home=tmp_path, offline=True, provider="none"))
    assert not db.pg and db.init()
    payload = heartbeat(db)
    assert payload["status"] == "degraded"
    assert payload["details"]["no_source_checks"] == 1
    assert payload["details"]["business_inactive"] == 1
    assert payload["details"]["source_checks_overdue"] == 0
    assert payload["details"]["source_clock_error"] == 0
    answer = grounded_answer(["health"], [{"result": payload}], "")
    assert "尚无官方或一手来源核查记录" in answer and "近三小时" in answer


def _run(tmp_path, *args, script=WATCHDOG):
    return subprocess.run(
        [
            sys._base_executable,
            "-I",
            "-S",
            "-X",
            "utf8",
            str(script),
            "--alert-dir",
            str(tmp_path / "alerts"),
            "--json",
            *args,
        ],
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )


def test_without_site_or_project_can_still_report_broken_venv(tmp_path):
    # 整个项目消失，只留下独立脚本，且 base Python 完全禁用 site-packages。
    script = tmp_path / "scripts" / "watchdog.py"
    script.parent.mkdir()
    assert WATCHDOG.is_file()
    script.write_bytes(WATCHDOG.read_bytes())
    result = _run(tmp_path, script=script)
    assert result.returncode == 1, result
    codes = {item["code"] for item in json.loads(result.stdout)["issues"]}
    assert {"heartbeat_missing", "python_missing"} <= codes
    (alert,) = (tmp_path / "alerts").glob("alert-*.md")
    text = alert.read_text(encoding="utf-8")
    assert "心跳" in text and "Python" in text and "## 告警" in text


def test_imports_are_executed_in_actual_target_python(tmp_path):
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps(_heartbeat()), encoding="utf-8")
    result = _run(tmp_path, "--heartbeat", str(path), "--python", sys.executable)
    assert result.returncode == 0, result
    report = json.loads(result.stdout)
    assert report["status"] == "ok" and report["dependencies"] == "ok"
    assert not list((tmp_path / "alerts").glob("alert-*.md"))
    assert "do-not-log" not in result.stdout


def test_default_allows_keepalive_cadence_and_tighter_explicit_deadline(tmp_path):
    path = tmp_path / "heartbeat.json"
    stamp = (datetime.now(UTC) - timedelta(minutes=32)).isoformat()
    path.write_text(
        json.dumps(_heartbeat(updated_at=stamp, last_success_at=stamp)), encoding="utf-8"
    )
    result = _run(tmp_path, "--heartbeat", str(path), "--skip-deps")
    assert result.returncode == 0
    assert json.loads(result.stdout)["age_seconds"] >= 32 * 60
    strict = _run(tmp_path, "--heartbeat", str(path), "--skip-deps", "--max-age-seconds", "300")
    assert strict.returncode == 1 and "heartbeat_stale" in strict.stdout


def test_malformed_json_overflow_and_duplicate_keys_are_not_accepted():
    from scripts.watchdog import assess_heartbeat

    body = json.dumps(_heartbeat()).encode()
    malformed = (
        body[:-1] + b',"failed_jobs":0}',
        body[:-1] + b',"extra":NaN}',
        body + b" " * 65536,
        b"\xff\xff",
    )
    for raw in malformed:
        result = assess_heartbeat(
            raw, now=datetime.now(UTC), max_age_seconds=10, max_success_age_seconds=20
        )
        assert result and result[0]["code"] == "heartbeat_invalid"


@pytest.mark.parametrize(
    "url",
    [
        "file:///secret",
        "https://user:private-marker@example.org/heartbeat",
        "https://example.org/heartbeat?key=private-marker",
        "http://example.org/heartbeat",
    ],
)
def test_no_redirectable_or_credential_bearing_addresses(tmp_path, url):
    result = _run(tmp_path, "--url", url)
    assert result.returncode == 2
    assert "private-marker" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"status": "failed"}, "unhealthy"),
        ({"failed_jobs": 1}, "failed_jobs"),
        ({"failed_jobs": True}, "heartbeat_invalid"),
        ({"failed_jobs": -1}, "heartbeat_invalid"),
        ({"last_success_at": None}, "no_success"),
        ({"updated_at": "2026-11-05T10:00:00"}, "heartbeat_invalid"),
        ({"last_success_at": "2026-11-05T10:00:00+08:00"}, "heartbeat_invalid"),
        ({"updated_at": "2000-01-01T00:00:00Z"}, "heartbeat_stale"),
        ({"last_success_at": "2000-01-01T00:00:00Z"}, "success_stale"),
        ({"updated_at": "2099-01-01T00:00:00Z"}, "clock_skew"),
        ({"details": {"dependencies_ok": False}}, "dependency_failed"),
        ({"details": {"no_source_checks": 1}}, "unhealthy"),
        ({"details": {"source_clock_error": 1}}, "unhealthy"),
        ({"details": {"source_checks_overdue": 1}}, "unhealthy"),
        ({"details": {"business_inactive": 1}}, "unhealthy"),
    ],
)
def test_bad_heartbeat_never_reports_success(tmp_path, changes, code):
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps(_heartbeat(**changes)), encoding="utf-8")
    result = _run(tmp_path, "--heartbeat", str(path), "--skip-deps")
    assert result.returncode == 1, result
    report = json.loads(result.stdout)
    assert code in {item["code"] for item in report["issues"]}
    assert datetime.fromisoformat(report["checked_at"]).utcoffset() == timedelta(0)
    assert "do-not-log" not in result.stdout
    (alert,) = (tmp_path / "alerts").glob("alert-*.md")
    assert "do-not-log" not in alert.read_text(encoding="utf-8")


def test_same_day_corrupt_input_deduplicates_but_ack_allows_recurrence(tmp_path):
    path = tmp_path / "heartbeat.json"
    path.write_bytes(b'{"status": "do-not-log",')
    for _ in range(2):
        result = _run(tmp_path, "--heartbeat", str(path), "--skip-deps")
        assert result.returncode == 1 and "heartbeat_invalid" in result.stdout
    (alert,) = (tmp_path / "alerts").glob("alert-*.md")
    archived = alert.rename(alert.with_suffix(".ack.md"))
    assert _run(tmp_path, "--heartbeat", str(path), "--skip-deps").returncode == 1
    assert archived.exists() and len(list(archived.parent.glob("alert-*.md"))) == 2


def test_alert_disk_error_distinguishable_from_normal_incident(tmp_path):
    (tmp_path / "alerts").write_bytes(b"keep")
    result = _run(tmp_path, "--heartbeat", "missing", "--skip-deps")
    assert result.returncode == 2
    assert "alert_write_failed" in result.stdout and "heartbeat_missing" in result.stdout
    assert (tmp_path / "alerts").read_bytes() == b"keep"


def test_remote_has_no_local_dependency_and_fails_on_network_outage(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(_heartbeat()).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/heartbeat.json"
        try:
            ok = _run(tmp_path, "--url", url)
            assert ok.returncode == 0, ok
            assert json.loads(ok.stdout)["dependencies"] == "skipped"
        finally:
            server.shutdown()
            thread.join()
    bad = _run(tmp_path, "--url", url, "--timeout", "5")
    assert bad.returncode == 1 and "heartbeat_unreachable" in bad.stdout


def test_empty_virtualenv_is_not_confused_with_watchdogs_python(tmp_path):
    import os
    import venv

    empty = tmp_path / "empty"
    venv.EnvBuilder(with_pip=False).create(empty)
    python = empty / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps(_heartbeat()), encoding="utf-8")
    result = _run(tmp_path, "--heartbeat", str(path), "--python", str(python))
    assert result.returncode == 1, result
    report = json.loads(result.stdout)
    assert report["dependencies"] == "error"
    assert all(name in result.stdout for name in ("pydantic_settings", "httpx", "duckdb"))


def test_timeout_of_slow_heartbeat_still_writes_local_alert(tmp_path, monkeypatch):
    from scripts import watchdog

    gate = threading.Event()
    monkeypatch.setattr(watchdog, "_read", lambda *a: gate.wait(5))
    out = tmp_path / "alerts"
    try:
        code = watchdog.main(["--timeout", "0.05", "--skip-deps", "--alert-dir", str(out)])
        assert code == 1
        (alert,) = out.glob("alert-*.md")
        assert "heartbeat_timeout" in alert.read_text(encoding="utf-8")
    finally:
        gate.set()


def test_import_probe_timeout_and_invalid_exit_are_not_success(tmp_path, monkeypatch):
    from scripts import watchdog

    path = tmp_path / "heartbeat.json"
    path.write_text(json.dumps(_heartbeat()), encoding="utf-8")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 1)

    for probe in (timeout, lambda *a, **kw: subprocess.CompletedProcess([], 0, b"")):
        monkeypatch.setattr(subprocess, "run", probe)
        rc = watchdog.main(["--heartbeat", str(path), "--alert-dir", str(tmp_path / "alerts")])
        assert rc == 1
    assert list((tmp_path / "alerts").glob("alert-*.md"))
