"""Exercise cold, local-only installation separately from a warm uv cache."""

import hashlib
import io
import shutil
from pathlib import Path

import pytest
from test_linux_deployment import ROOT, release


@pytest.mark.parametrize("version", ["3.12", "3.13"])
def test_lock_contains_the_explicit_runtime_and_build_tools(version):
    plan = release._locked_wheels(ROOT, version)
    assert all(p["url"].startswith("https://files.pythonhosted.org/") for p in plan.values())
    assert not any(k.startswith(("colorama-", "pytest-", "ruff-")) for k in plan)
    assert any(k.startswith("hatchling-") for k in plan)
    for dep in ("pydantic_core", "duckdb", "psycopg_binary"):
        (wheel,) = [k for k in plan if k.startswith(dep + "-")]
        cp = "cp" + version.replace(".", "")
        assert ("-" + cp + "-" + cp + "-manylinux") in wheel and wheel.endswith("x86_64.whl")


@pytest.fixture
def fake(tmp_path, monkeypatch):
    pin = "typed-1-py3-none-any.whl"
    recorded = b"bytes in a simulated wheel"
    url = "https://files.pythonhosted.org/fixture/" + pin
    info = {pin: dict(sha256=hashlib.sha256(recorded).hexdigest(), url=url)}
    monkeypatch.setattr(release, "_locked_wheels", lambda *args: info)
    out = tmp_path / "offline inputs"
    requests = []

    class Reply(io.BytesIO):
        status = 200

        def geturl(self):
            return url

    def get(name, timeout):
        assert name == url and 0 < timeout < 120
        requests.append(name)
        return Reply(recorded)

    monkeypatch.setattr(release, "urlopen", get)
    release.download_wheels(ROOT, out, "3.12")
    return out, pin, requests


def test_completed_files_are_reused_and_offline_commands_reject_network(
    fake, tmp_path, monkeypatch
):
    out, pin, requests = fake
    release.download_wheels(ROOT, out, "3.12")
    assert len(requests) == 1
    commands = []

    def capture(*argv, cwd):
        assert (
            cwd == tmp_path
            and argv[0] == "uv"
            and "--offline" in argv
            and "--no-python-downloads" in argv
        )
        if "--find-links" in argv:
            copied = argv[argv.index("--find-links") + 1]
            assert copied != out and (copied / pin).read_bytes() == (out / pin).read_bytes()
            assert "--no-index" in argv
        commands.append(argv)

    monkeypatch.setattr(release, "command", capture)
    release._offline_install(tmp_path, out)
    assert [args[1] for args in commands] == ["export", "venv", "pip", "pip", "pip"]
    assert "--frozen" in commands[0] and "--no-dev" in commands[0]
    assert "--require-hashes" in commands[2] and "--only-binary" in commands[2]
    assert "--no-deps" in commands[3] and commands[-1][2] == "check"
    assert len(requests) == 1


@pytest.mark.parametrize("fault", ["changed", "extra", "missing", "during-copy"])
def test_mismatched_inputs_fail_before_any_install_command(fake, tmp_path, monkeypatch, fault):
    out, pin, requests = fake
    monkeypatch.setattr(
        release, "command", lambda *a, **k: pytest.fail("installation was attempted")
    )
    if fault == "changed":
        (out / pin).write_bytes(b"changed")
    elif fault == "extra":
        (out / "additional.whl").write_bytes(b"extra")
    elif fault == "missing":
        out = tmp_path / "empty"
        out.mkdir()
    else:
        original = shutil.copyfile

        def damaged(source, target):
            original(source, target)
            Path(target).write_bytes(b"damaged")

        monkeypatch.setattr(shutil, "copyfile", damaged)
    with pytest.raises(SystemExit, match="离线依赖"):
        release._offline_install(tmp_path, out)
    assert len(requests) == 1
