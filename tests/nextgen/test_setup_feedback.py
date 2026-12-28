"""Installer messages distinguish long-running steps, errors and successful completion."""

import subprocess
import threading

import pytest

from scripts import setup_pi as setup


def test_install_waits_for_the_real_exit_code_without_printing_arguments(tmp_path, monkeypatch):
    progress = threading.Event()
    messages = []

    def report(message, **kwargs):
        messages.append(message)
        if "仍在运行" in message:
            progress.set()

    def run(*args, **kwargs):
        assert not progress.is_set() or not any("完成" in s for s in messages)
        assert progress.wait(timeout=3)
        assert not any("完成" in s for s in messages)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(setup, "_PROGRESS_SECONDS", 0.01)
    monkeypatch.setattr(setup, "print", report, raising=False)
    monkeypatch.setattr(setup.subprocess, "run", run)
    setup._run(tmp_path, "npm", "ci", "synthetic-private-argument")
    assert "依赖" in messages[0] and "完成" in messages[-1]
    assert "synthetic-private-argument" not in str(messages)
    assert not any(t.name == "foresight-install-progress" for t in threading.enumerate())


def test_failed_build_never_prints_a_completion(tmp_path, monkeypatch, capsys):
    def run(*args, **kwargs):
        raise subprocess.CalledProcessError(19, ["fixture-private-command"])

    monkeypatch.setattr(setup.subprocess, "run", run)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        setup._run(tmp_path, "npm", "--offline", "run", "build:offline")
    output = capsys.readouterr().out
    assert "编译" in output and "失败" in output and "完成" not in output
    assert "fixture-private-command" not in output
    assert not any(t.name == "foresight-install-progress" for t in threading.enumerate())
