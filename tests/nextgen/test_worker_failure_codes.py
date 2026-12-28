"""A missing child receipt should carry a diagnosis without exporting process output."""

import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from predictor.nextgen import common, jobs
from predictor.nextgen.db import InvalidLedger, Ledger

PRIVATE = "fixture-private-request-内容"


@pytest.fixture
def db(tmp_path, monkeypatch):
    value = Ledger(
        common.Config.model_construct(
            home=tmp_path, database_url=None, provider="none", model_enabled=False, offline=True
        )
    )
    assert not value.pg and value.init()
    monkeypatch.setattr(common, "Config", lambda **kw: value.config)
    monkeypatch.setenv("FORESIGHT_WORKER_ENGINE", "sqlite")
    return value


def _claim(db):
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="digest", payload={}, token="sample", now=db.now())
    return jobs.claim(db, jid=jid)


@pytest.mark.parametrize(
    "error,category",
    [
        (MemoryError, "内存"),
        (ImportError, "依赖"),
        (ModuleNotFoundError, "依赖"),
        (PermissionError, "权限"),
        (sqlite3.OperationalError, "数据库"),
        (InvalidLedger, "账本"),
        (OSError, "系统"),
        (ValueError, "未处理"),
    ],
)
def test_unhandled_child_exit_is_diagnosed_without_recording_exceptions(
    db, monkeypatch, error, category, capsys
):
    task = _claim(db)

    def crash(*args, **kwargs):
        raise error(PRIVATE)

    monkeypatch.setattr(jobs, "worker", crash)

    def run(args, **kwargs):
        code = jobs.worker_main(args[-2:])
        assert code not in (0, 1, 2, 3)
        return SimpleNamespace(returncode=code, stderr=PRIVATE.encode(), stdout=PRIVATE.encode())

    row = jobs.run_one(db, task, runner=run)
    assert row["status"] == "retry" and row["attempts"] == 1
    assert category in row["error"] and PRIVATE not in row["error"]
    with db.tx() as tx:
        log = tx.one("SELECT * FROM job_log WHERE job_id=? AND status='retry'", [task["id"]])
        assert log["detail"] == row["error"]
    captured = capsys.readouterr()
    assert not captured.out and not captured.err


def test_process_start_failure_does_not_reveal_the_full_command(db):
    def blocked(*args, **kwargs):
        raise PermissionError(13, PRIVATE)

    row = jobs.run_one(db, _claim(db), runner=blocked)
    assert row["status"] == "retry" and "权限" in row["error"] and PRIVATE not in row["error"]


def test_unknown_exit_does_not_guess_a_cause_from_arbitrary_model_output(db):
    def stop(*args, **kwargs):
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        return SimpleNamespace(returncode=1, stderr=b"MemoryError: " + PRIVATE.encode())

    row = jobs.run_one(db, _claim(db), runner=stop)
    assert row["status"] == "retry"
    assert "内存" not in row["error"] and PRIVATE not in row["error"]


def test_actual_child_rejects_invalid_configuration_without_printing_the_input(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("FORESIGHT_")}
    env.update(
        FORESIGHT_HOME=str(tmp_path),
        FORESIGHT_WORKER_ENGINE="sqlite",
        FORESIGHT_JOB_TIMEOUT=PRIVATE,
    )
    failed = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-m", "predictor.nextgen.jobs", "job", "lease"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert failed.returncode == 64
    assert not failed.stdout and not failed.stderr
    assert not (tmp_path / "ledger.sqlite3").exists()
