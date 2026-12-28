"""从无项目依赖的解释器启动，验证参数、退出码、日志和虚拟环境。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts/run_silent.py"


def _run(cwd, *args, wrapper=RUNNER):
    return subprocess.run(
        [sys._base_executable, "-I", "-S", "-X", "utf8", str(wrapper), *args],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )


def test_runner_relaunches_with_project_python_and_preserves_rc_and_unicode(tmp_path):
    target = tmp_path / "带 空格.py"
    target.write_text(
        "import json,sys,os,duckdb,httpx,pydantic_settings,predictor\n"
        "print(json.dumps([sys.prefix,os.getcwd(),sys.argv[1:],sys.flags.isolated]))\n"
        "print('中文诊断',file=sys.stderr)\n"
        "sys.exit(17)\n",
        encoding="utf-8",
    )
    log = tmp_path / "log file.log"
    result = _run(tmp_path, str(target), str(log), "两个 字", "--test", "A&B")
    assert result.returncode == 17
    lines = log.read_text(encoding="utf-8").splitlines()
    prefix, cwd, argv, isolated = json.loads(next(line for line in lines if line.startswith("[")))
    assert Path(prefix) == ROOT / ".venv" and Path(cwd) == ROOT
    assert isolated and argv == ["两个 字", "--test", "A&B"]
    assert "中文诊断" in lines
    assert "rc=17" in lines[-1]


def test_missing_venv_never_falls_back_to_host_even_when_target_has_no_imports(tmp_path):
    wrapper = tmp_path / "scripts/run_silent.py"
    wrapper.parent.mkdir()
    wrapper.write_bytes(RUNNER.read_bytes())
    target = tmp_path / "scripts/job.py"
    target.write_text("print('unexpected execution')", encoding="utf-8")
    log = tmp_path / "data/job.log"
    result = _run(wrapper.parent, "scripts/job.py", "data/job.log", wrapper=wrapper)
    assert result.returncode != 0 and log.is_file()
    text = log.read_text(encoding="utf-8")
    assert "unexpected execution" not in text and ".venv" in text


def test_runner_reports_missing_target_in_log(tmp_path):
    log = tmp_path / "missing.log"
    result = _run(tmp_path, str(tmp_path / "missing.py"), str(log))
    assert result.returncode == 2 and "missing.py" in log.read_text(encoding="utf-8")


def test_standalone_watchdog_can_still_run_if_inadvertently_wrapped(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("run_silent.py", "watchdog.py"):
        (scripts / name).write_bytes((ROOT / "scripts" / name).read_bytes())
    log = tmp_path / "data/watchdog.log"
    result = _run(
        scripts,
        "scripts/watchdog.py",
        "data/watchdog.log",
        "--json",
        wrapper=scripts / "run_silent.py",
    )
    assert result.returncode == 1
    assert "python_missing" in log.read_text(encoding="utf-8")
    assert list((tmp_path / "data/alerts").glob("alert-*.md"))


@pytest.mark.skipif(os.name != "nt", reason="Windows pythonw 无窗口入口")
def test_real_pythonw_runs_resolution_and_reports_missing_legacy_predictor(tmp_path):
    """真实的旧命令链路。空库揭晓不访问外部源，巡检显式禁用网络与计划任务查询。"""
    from predictor.data.storage import Storage

    pythonw = Path(sys._base_executable).with_name("pythonw.exe")
    db = tmp_path / "archive" / "legacy.db"
    log = tmp_path / "中文目录" / "job.log"

    def launch(target, *args):
        return subprocess.run(
            [str(pythonw), "-I", "-S", str(RUNNER), target, str(log), *args, "--db", str(db)],
            cwd=tmp_path,
            timeout=30,
        ).returncode

    assert launch("scripts/evolve.py", "resolve") == 0
    assert (db.parent / "resolutions.template.csv").is_file()
    assert (db.parent / "latest_scoreboard.json").is_file()
    st = Storage(str(db), read_only=True)
    try:
        (event,) = st.list_events(types=["round_completed"])
        assert json.loads(event["detail"])["round"] == "evolve_resolve"
    finally:
        st.close()
    assert (
        launch(
            "scripts/health_check.py",
            "--no-probe",
            "--no-notify",
            "--now",
            "2030-01-01T12:00:00Z",
        )
        == 1
    )
    (alert,) = (db.parent / "alerts").glob("alert-*.md")
    assert "预测轮" in alert.read_text(encoding="utf-8")
    content = log.read_text(encoding="utf-8")
    assert "rc=0" in content and "rc=1" in content
    assert not (db.parent / "evolve.lock").exists()
