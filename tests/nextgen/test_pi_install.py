"""安装边界及实际命令转发。常规测试不联网、不启动服务、不运行 npm。"""

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import venv
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import setup_pi as setup


def test_source_inputs_have_no_build_products_or_local_profiles():
    files = set(setup._sources())
    assert all((setup.ROOT / item).is_file() for item in files)
    assert {Path(item) for item in setup.BRIDGE} <= files
    for name in (
        "pyproject.toml",
        "uv.lock",
        "scripts/setup_pi.py",
        "scripts/install_runtime.py",
        "docs/pi-install-v2.md",
        "docs/runtime-v2.md",
        "src/predictor/nextgen/001.sql",
        "shell/pi/LICENSE",
        "shell/pi/package-lock.json",
        "shell/pi/nix/model-catalog.json",
        "shell/pi/packages/ai/scripts/check-model-data.ts",
        "shell/pi/packages/coding-agent/src/cli.ts",
    ):
        assert Path(name) in files
    for file in files:
        assert not set(file.parts) & {"private", ".git", "node_modules", "dist", ".venv"}
        assert not file.name.startswith(".env")
        assert not file.as_posix().startswith(("data/", "shell/pi/packages/ai/src/providers/data/"))
        if file.parts[0] == ".foresight":
            assert file.as_posix() in setup.BRIDGE


def test_existing_install_and_source_tree_remain_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "ROOT", tmp_path / "源码")
    monkeypatch.setattr(setup, "_run", lambda *a, **kw: pytest.fail("不应启动子进程"))
    target = tmp_path / "已有 终端"
    target.mkdir()
    for name in (
        "shell/pi/node_modules/custom",
        "shell/pi/packages/coding-agent/dist/cli.js",
        ".foresight/settings.json",
        setup.ENTRY,
    ):
        file = target / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("用户改过", encoding="utf8")
    before = {f: f.read_bytes() for f in target.rglob("*") if f.is_file()}
    assert setup.main(["--install", str(target)]) == 1
    assert setup.main(["--install", str(setup.ROOT / "嵌套")]) == 1
    assert not setup.ROOT.exists()
    assert before == {f: f.read_bytes() for f in target.rglob("*") if f.is_file()}


def test_forbid_reserved_paths_and_junction_parents(tmp_path, monkeypatch):
    for part in ("private", ".env", ".env.local", "PRIVATE"):
        with pytest.raises(ValueError, match="保留路径"):
            setup._safe(tmp_path / part / "target")
    original = Path.lstat
    junction = tmp_path / "redirect"

    def lstat(path):
        if path == junction:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(ValueError, match="链接"):
        setup._safe(junction / "install")


@pytest.mark.parametrize(
    "args",
    [
        ["--offline", "--install", "x"],
        ["--download-model", "--install", "x", "--offline", "--catalog", "catalog"],
        ["--runtime-dir", "x"],
        ["--check", "x", "--install", "y"],
        ["--install", "x", "--runtime-dir", "z", "--download-model"],
    ],
)
def test_reject_conflicting_options_before_io(args, monkeypatch):
    monkeypatch.setattr(setup, "_install", lambda *a: pytest.fail("不应安装"))
    with pytest.raises(SystemExit) as error:
        setup.main(args)
    assert error.value.code == 2


@pytest.fixture
def source(tmp_path, monkeypatch):
    root = tmp_path / "源码 空格"
    catalog = tmp_path / "模型 目录.json"
    catalog.write_bytes(b'{"fixture":[]}')
    pin = setup.PI / "nix/model-catalog.json"
    (root / pin).parent.mkdir(parents=True)
    revision = "sha256-" + hashlib.sha256(catalog.read_bytes()).hexdigest()
    (root / pin).write_text(json.dumps({"revision": revision}), encoding="utf8")
    for name in setup.BRIDGE:
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    monkeypatch.setattr(setup, "ROOT", root)
    monkeypatch.setattr(setup, "_sources", lambda: [pin, *map(Path, setup.BRIDGE)])
    monkeypatch.setattr(shutil, "which", lambda name: name)
    monkeypatch.setattr(setup.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("联网"))
    return catalog, tmp_path / "安装 在这里"


def test_offline_install_uses_locked_workspaces_and_local_bridge(source, monkeypatch):
    catalog, dest = source
    calls = []
    for name in (
        "NODE_OPTIONS",
        "NODE_PATH",
        "NPM_CONFIG_PREFIX",
        "UV_PROJECT_ENVIRONMENT",
        "FORESIGHT_DATABASE_URL",
        "FORESIGHT_HOME",
        "FORESIGHT_LOCAL_HOME",
        "FORESIGHT_PI_PROFILE",
        "FORESIGHT_PROVIDER",
        "OPENAI_API_KEY",
    ):
        monkeypatch.setenv(name, "do-not-inherit")

    def run(cmd, *, cwd, env, check, shell, **kwargs):
        assert check and shell is False
        assert "do-not-inherit" not in env.values()
        assert env["NPM_CONFIG_IGNORE_SCRIPTS"] == "true"
        if "sync" in cmd:
            py = dest / setup.PYTHON
            py.parent.mkdir(parents=True)
            py.touch()
        if "build:offline" in cmd:
            dist = dest / setup.PI / "packages/coding-agent/dist"
            dist.mkdir(parents=True)
            (dist / "cli.js").touch()
        calls.append((cwd, tuple(map(str, cmd))))

    monkeypatch.setattr(subprocess, "run", run)
    args = ["--install", str(dest), "--offline", "--catalog", str(catalog)]
    assert setup.main(args) == 0
    assert (dest / setup.ENTRY).is_file()
    assert (dest / setup.PI / "models.all.json").read_bytes() == catalog.read_bytes()
    assert not (dest / "data").exists()  # 模拟的 init 不创建账本，安装器自身不写默认凭据。
    (sync,) = [cmd for cwd, cmd in calls if cwd == dest and "sync" in cmd]
    assert {"--locked", "--no-dev", "--offline", "--no-config"} <= set(sync)
    ci, hydrate, build = [cmd for cwd, cmd in calls if cwd == dest / setup.PI]
    assert {"ci", "--offline", "--ignore-scripts", "--no-audit", "--include-workspace-root"} <= set(
        ci
    )
    assert "--workspace=packages/coding-agent" in ci
    assert "--workspace=packages/evals" not in ci
    assert hydrate[1:] == (
        "packages/ai/scripts/hydrate-model-catalog.ts",
        str(dest / setup.PI / "models.all.json"),
    )
    assert build[1:] == ("--offline", "run", "build:offline")
    assert calls[-1][1][-4:] == (
        "predictor.nextgen.cli",
        "--home",
        str(dest / "data/nextgen"),
        "init",
    )
    assert all(
        not {"link", "publish", "-g", "--force", "--download"} & set(cmd) for _, cmd in calls
    )
    assert setup.main(args) == 1


def test_bad_catalog_and_failed_build_never_publish_an_entry(source, monkeypatch):
    catalog, dest = source
    original = catalog.read_bytes()
    catalog.write_bytes(original + b" ")
    args = ["--install", str(dest), "--offline", "--catalog", str(catalog)]
    calls = []

    def run(cwd, *cmd, **kwargs):
        calls.append(cmd)
        if "build:offline" in cmd:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(setup, "_run", run)
    assert setup.main(args) == 1
    assert not (dest / setup.ENTRY).exists()
    assert not any("sync" in cmd or "ci" in cmd for cmd in calls)
    catalog.write_bytes(original)
    second = dest.with_name("另一个 新目录")
    assert setup.main(["--install", str(second), *args[2:]]) == 1
    assert "build:offline" in calls[-1]
    assert not (second / setup.ENTRY).exists()
    assert setup.main(["--check", str(second)]) == 1


def test_invalid_model_inputs_stop_before_install(source, monkeypatch):
    catalog, dest = source
    monkeypatch.setattr(setup, "_run", lambda *a, **kw: pytest.fail("不应构建"))
    for options in (
        ["--runtime-dir", str(catalog)],
        ["--runtime-dir", str(dest.parent / "private")],
        ["--catalog", str(dest.parent / ".env")],
        ["--catalog", str(dest.parent / "missing.json")],
    ):
        assert setup.main(["--install", str(dest), *options]) == 1
        assert not dest.exists()


@pytest.mark.parametrize("download", [True, False])
def test_only_explicit_runtime_setup_creates_new_auth(source, monkeypatch, download):
    catalog, dest = source
    bundle = dest.parent / "本机 推理包"
    bundle.mkdir()
    opts = ["--download-model"] if download else ["--runtime-dir", str(bundle), "--offline"]
    calls = []
    generated = []

    def run(cwd, *cmd, **kwargs):
        if "init" in cmd:
            (dest / "data/nextgen").mkdir(parents=True)
        if "scripts/install_runtime.py" in cmd:
            assert cwd == dest and not (dest / setup.ENTRY).exists()
            calls.append(cmd)

    def test_token(size):
        generated.append(size)
        return "inert" * 13

    monkeypatch.setattr(setup, "_run", run)
    monkeypatch.setattr(setup, "_check", lambda dest: None)
    monkeypatch.setattr(setup.secrets, "token_hex", test_token)
    assert setup.main(["--install", str(dest), "--catalog", str(catalog), *opts]) == 0
    (runtime,) = calls
    assert runtime[:4] == (dest / setup.PYTHON, "-I", "-X", "utf8")
    assert runtime[4:8] == ("scripts/install_runtime.py", "--install", "--llama-cpu", "--model")
    assert runtime[8:] == (("--download",) if download else ("--source-dir", bundle))
    assert generated == [32]
    assert (dest / setup.ENTRY).is_file()


def test_launcher_forwards_unicode_args_exit_status_and_isolates_config(tmp_path):
    app = tmp_path / "中文 预测终端"
    venv.EnvBuilder(with_pip=False).create(app / ".venv")
    (app / "scripts").mkdir()
    # 只在临时目录用观测参数的脚本代替入口，避免接触用户实际配置和运行中的模型。
    (app / "scripts/pi_agent.py").write_text(
        """import json,os,sys
assert sys.flags.isolated and sys.flags.utf8_mode
from pathlib import Path
root = Path(__file__).resolve().parents[1]
assert os.environ["FORESIGHT_PROVIDER"] == "local"
assert "FORESIGHT_DATABASE_URL" not in os.environ
for name in ("FORESIGHT_HOME", "FORESIGHT_LOCAL_HOME"):
    assert Path(os.environ[name]) == root / "data/nextgen"
print(json.dumps(sys.argv[1:]))
sys.exit(17)
""",
        encoding="utf8",
    )
    setup._launcher(app)
    with pytest.raises(FileExistsError):
        setup._launcher(app)
    command = [str(app / setup.ENTRY)]
    if os.name == "nt":
        command = [shutil.which("pwsh") or "powershell.exe", "-NoProfile", "-File", *command]
    env = dict(
        setup._env(),
        FORESIGHT_PROVIDER="deepseek",
        FORESIGHT_HOME="stale",
        FORESIGHT_LOCAL_HOME="stale",
        FORESIGHT_DATABASE_URL="postgresql://invalid",
    )
    for args in (
        [],
        ["-p", "@中文 & 最近的事件？ --ops --yolo", "--json"],
        ["--archive", "-p", "档案"],
    ):
        result = subprocess.run(
            [*command, *args], cwd=tmp_path, env=env, capture_output=True, timeout=20
        )
        assert result.returncode == 17, result.stderr
        assert json.loads(result.stdout) == args

    if os.name == "nt":
        # 在同一 PowerShell 进程中区分原本不存在和已有值，避免给下一条命令留下空串。
        env.pop("FORESIGHT_HOME")
        env.pop("FORESIGHT_DATABASE_URL")
        env["TEST_ENTRY"] = str(app / setup.ENTRY)
        script = """
& $env:TEST_ENTRY
if ($LASTEXITCODE -ne 17) { exit 1 }
if (Test-Path Env:FORESIGHT_HOME) { exit 2 }
if (Test-Path Env:FORESIGHT_DATABASE_URL) { exit 3 }
if ($env:FORESIGHT_PROVIDER -ne 'deepseek') { exit 4 }
if ($env:FORESIGHT_LOCAL_HOME -ne 'stale') { exit 5 }
exit 0
"""
        result = subprocess.run(
            [command[0], "-NoProfile", "-Command", script],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr


def test_installer_cli_is_standalone_and_read_only_on_check(tmp_path):
    dest = tmp_path / "中文 空目录"
    dest.mkdir()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            setup.ROOT / "scripts/setup_pi.py",
            "--check",
            dest,
        ],
        cwd=tmp_path,
        capture_output=True,
        encoding="utf8",
        timeout=20,
    )
    assert result.returncode == 1 and "缺少" in result.stderr
    assert not list(dest.iterdir())
