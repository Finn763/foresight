"""Windows 宿主的安装契约。只用临时副本，模拟构建和运行时安装，不启动任何业务。"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sysconfig
import venv
from pathlib import Path

import pytest

from scripts import setup_pi as setup

LAUNCHERS = ("foresight.ps1", "open_foresight.bat", "open_dashboard.bat")
HOST = (
    *LAUNCHERS,
    "README.md",
    "README.zh-CN.md",
    "scripts/resident.py",
    "scripts/supervisor.mjs",
    "scripts/service.py",
    "scripts/watchdog.py",
    "scripts/run_silent.py",
    "scripts/ensure_dashboard.py",
    "scripts/build-runtime.ps1",
    "scripts/release_entry.py",
    "scripts/switch_runtime.py",
    "scripts/web_server.py",
    "scripts/private_postgres.py",
    "scripts/verify_recovery.py",
    "scripts/verify_offline_scores.py",
    "docs/architecture-v2.md",
    "docs/operations-guide.md",
    "docs/calendars-v2.md",
    "docs/calendar-crosscheck-v2.md",
    "docs/host-recovery-v2.md",
    "docs/ops-v2.md",
    "docs/recovery-v2.md",
    "docs/metering-v2.md",
    "docs/models-v2.md",
    "docs/pi-v2.md",
    "docs/diagrams/runtime-architecture.architecture.json",
    "docs/diagrams/runtime-architecture.html",
    "docs/diagrams/runtime-architecture.svg",
    "docs/diagrams/forecasting-loop.workflow.json",
    "docs/diagrams/forecasting-loop.html",
    "docs/diagrams/forecasting-loop.svg",
)


@pytest.mark.parametrize("args", [[], ["--check", "x"], ["--install", "x", "--offline"]])
def test_host_needs_install_and_offline_needs_catalog(args, monkeypatch):
    monkeypatch.setattr(setup, "_run", lambda *a, **kw: pytest.fail("不应启动子进程"))
    with pytest.raises(SystemExit) as exc:
        setup.main(["--with-host", *args])
    assert exc.value.code == 2


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("宿主安装仅支持 Windows")
    root = tmp_path / "源码 副本"
    dest = tmp_path / "全新 宿主"
    catalog = tmp_path / "catalog.json"
    catalog.write_bytes(b'{"fixture":[]}')
    # 保留真实清单和脚本，仅省略递归的 pi 工作区文件。构建由下方的子进程替身接管。
    tree = setup._tree
    monkeypatch.setattr(
        setup,
        "_tree",
        lambda path, suffixes: () if path.is_relative_to(setup.PI) else tree(path, suffixes),
    )
    for name in (*setup._sources(), *HOST, *setup.HOST_GUIDES):
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(setup.ROOT / name, file)
    revision = "sha256-" + hashlib.sha256(catalog.read_bytes()).hexdigest()
    (root / setup.PI / "nix/model-catalog.json").write_text(json.dumps({"revision": revision}))
    for name in (
        "scripts/daily.py",
        "scripts/deploy-windows.ps1",
        "scripts/local.mjs",
        "docs/draft.md",
        ".foresight/settings.json",
        "data/nextgen/ledger.sqlite3",
        "data/nextgen/active-protocol",
        "data/nextgen/runtime/model.gguf",
        "other.bat",
    ):
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"excluded")
    monkeypatch.setattr(setup, "ROOT", root)
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(setup.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("联网"))
    for name in (
        "FORESIGHT_DATABASE_URL",
        "FORESIGHT_PROVIDER",
        "DEEPSEEK_API_KEY",
        "NODE_OPTIONS",
    ):
        monkeypatch.setenv(name, "do-not-inherit")
    calls = []

    def run(cmd, *, cwd, env, check, shell, **kwargs):
        assert check and not shell and "do-not-inherit" not in env.values()
        assert not any((dest / name).exists() for name in LAUNCHERS)
        if "sync" in cmd:
            python = dest / setup.PYTHON
            python.parent.mkdir(parents=True)
            python.touch()
        if "build:offline" in cmd:
            cli = dest / setup.PI / "packages/coding-agent/dist/cli.js"
            cli.parent.mkdir(parents=True)
            cli.touch()
        calls.append(tuple(map(str, cmd)))

    monkeypatch.setattr(subprocess, "run", run)
    args = ["--install", str(dest), "--with-host", "--offline", "--catalog", str(catalog)]
    return dest, args, calls


@pytest.mark.parametrize("model", [False, True])
def test_host_copies_only_runtime_files_and_leaves_postgres_first(checkout, model, capsys):
    dest, args, calls = checkout
    bundle = dest.parent / "离线 模型"
    if model:
        bundle.mkdir()
        args.extend(["--runtime-dir", str(bundle)])
    assert setup.main(args) == 0
    assert "PostgreSQL" in capsys.readouterr().out
    for name in HOST:
        assert (dest / name).read_bytes() == (setup.ROOT / name).read_bytes()
    for name in ("001.sql", "002.sql", "003.sql", "cli.py"):
        assert (dest / "src/predictor/nextgen" / name).is_file()
    for name in ("next.html", "next.css", "next.js", "next-mark.svg"):
        assert (dest / "src/predictor/web/static" / name).is_file()
    assert not any(f.read_bytes() == b"excluded" for f in dest.rglob("*") if f.is_file())
    assert not (dest / ".env").exists()
    home = dest / "data/nextgen"
    assert not (home / "ledger.sqlite3").exists()
    assert not (home / "private/database.url").exists()
    assert not (home / "active-protocol").exists()
    runtime = [cmd for cmd in calls if "scripts/install_runtime.py" in cmd]
    if model:
        assert len(runtime) == 1
        assert runtime[0][5:] == (
            "--install",
            "--llama-cpu",
            "--model",
            "--source-dir",
            str(bundle),
        )
        assert (home / "private/llama.key").is_file()
    else:
        assert not runtime and not (dest / "data").exists()
    assert all("--offline" in cmd for cmd in calls if "sync" in cmd or "ci" in cmd)
    for name in setup.HOST_GUIDES:
        assert (dest / name).is_file()
    for doc in (*dest.glob("README*.md"), *(dest / "docs").glob("*.md")):
        for link in re.findall(r"\]\(([^#\s)]+)", doc.read_text(encoding="utf-8")):
            if link.startswith(("https://", "http://", "mailto:")):
                continue
            path = (doc.parent / link).resolve()
            assert path.is_relative_to(dest) and path.is_file(), (doc.name, link)
    assert not (dest / "tests").exists() and not (dest / "deploy").exists()
    for cmd in calls:
        assert not {"init", "--download", "enable", "host", "start", "--open"} & set(cmd)
        assert cmd[0] in {"uv", "node", "npm.cmd", "npm", str(dest / setup.PYTHON)}
        if "scripts/supervisor.mjs" in cmd:
            assert cmd == ("node", "--check", "scripts/supervisor.mjs")
        if cmd[0] == str(dest / setup.PYTHON):
            assert "-c" in cmd or "--help" in cmd or cmd in runtime
    before = list(calls)
    assert setup.main(args) == 1
    assert calls == before


def test_missing_launcher_stops_before_build_and_publication(checkout):
    dest, args, calls = checkout
    (setup.ROOT / "foresight.ps1").unlink()
    assert setup.main(args) == 1
    assert not dest.exists()
    assert not any("sync" in cmd or "ci" in cmd for cmd in calls)


def test_personal_install_does_not_acquire_windows_host_files(checkout):
    dest, args, calls = checkout
    args.remove("--with-host")
    assert setup.main(args) == 0
    assert (dest / setup.ENTRY).is_file()
    assert not any((dest / name).exists() for name in HOST if name != setup.ENTRY)
    assert calls[-1][-4:] == ("predictor.nextgen.cli", "--home", str(dest / "data/nextgen"), "init")


def test_host_failed_check_does_not_publish_launchers_or_install_model(checkout, monkeypatch):
    dest, args, calls = checkout
    original = setup._run

    def fail_probe(cwd, *cmd, **kwargs):
        if "-c" in cmd and cmd[0] == dest / setup.PYTHON:
            raise subprocess.CalledProcessError(1, cmd)
        original(cwd, *cmd, **kwargs)

    monkeypatch.setattr(setup, "_run", fail_probe)
    assert setup.main([*args, "--runtime-dir", str(dest.parent)]) == 1
    assert any("build:offline" in cmd for cmd in calls)
    assert not any("scripts/install_runtime.py" in cmd for cmd in calls)
    assert not any((dest / name).exists() for name in LAUNCHERS)
    assert not (dest / "data").exists()


@pytest.fixture
def installed_host(checkout, monkeypatch):
    dest, args, _ = checkout
    assert setup.main(args) == 0
    monkeypatch.setattr(setup, "_run", lambda *a, **kw: None)
    assert setup.main(["--check", str(dest)]) == 0
    return dest


def test_host_check_reports_missing_dashboard_dependency(installed_host, capsys):
    (installed_host / "scripts/switch_runtime.py").unlink()
    assert setup.main(["--check", str(installed_host)]) == 1
    assert "switch_runtime.py" in capsys.readouterr().err
    assert not (installed_host / "data").exists()


@pytest.mark.parametrize("missing", ["scripts/install_runtime.py", "open_dashboard.bat"])
def test_host_check_reports_missing_install_tool_or_launcher(installed_host, capsys, missing):
    (installed_host / missing).unlink()
    assert setup.main(["--check", str(installed_host)]) == 1
    assert Path(missing).name in capsys.readouterr().err
    assert not (installed_host / "data").exists()


def test_damaged_host_is_not_mistaken_for_personal_install(installed_host):
    (installed_host / "scripts/resident.py").unlink()
    (installed_host / "open_dashboard.bat").unlink()
    assert setup.main(["--check", str(installed_host)]) == 1


def test_real_checks_reject_broken_tui_and_sql_without_opening_ledger(tmp_path, monkeypatch):
    # 借用已构建的 fork 和已安装的依赖，加载临时目录自己的扩展、应用和 SQL。
    pi = setup.ROOT / setup.PI
    if not shutil.which("node") or not (pi / "packages/coding-agent/dist/cli.js").is_file():
        pytest.skip("集成检查需要 Node 和已构建的项目 fork")
    dest = tmp_path / "检查 入口"
    for name in (
        *setup.BRIDGE,
        *setup._tree(Path("src/predictor"), {".py", ".sql", ".html", ".css", ".js", ".svg"}),
    ):
        file = dest / name
        file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(setup.ROOT / name, file)
    venv.EnvBuilder(with_pip=False).create(dest / ".venv")
    packages = Path(
        subprocess.check_output(
            [
                dest / setup.PYTHON,
                "-I",
                "-X",
                "utf8",
                "-c",
                "import sysconfig;print(sysconfig.get_path('purelib'))",
            ],
            encoding="utf8",
        ).strip()
    )
    paths = packages / "fixture.pth"
    deps = sysconfig.get_path("purelib")
    paths.write_text(f"{dest / 'src'}\n{deps}\n", encoding="utf8")
    monkeypatch.setattr(setup, "PI", pi)
    setup._launcher(dest)
    assert setup.main(["--check", str(dest)]) == 0
    tool = dest / ".foresight/extensions/foresight-tools.ts"
    original = tool.read_text(encoding="utf8")
    tool.write_text(
        'export default pi => pi.registerTool({name:"foresight",parameters:{},'
        'renderResult(){throw Error("render failed")}});',
        encoding="utf8",
    )
    assert setup.main(["--check", str(dest)]) == 1
    tool.write_text(original, encoding="utf8")
    (dest / "src/predictor/nextgen/003.sql").write_bytes(b"")
    assert setup.main(["--check", str(dest)]) == 1
    # 即使旧源码的迁移完好，也不能用它来证明新目录可用。
    paths.write_text(f"{setup.ROOT / 'src'}\n{deps}\n", encoding="utf8")
    assert setup.main(["--check", str(dest)]) == 1
    assert not (dest / "data").exists()
