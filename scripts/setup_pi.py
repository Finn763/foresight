"""在全新目录安装 Foresight 个人终端或 Windows 私有宿主。默认只检查。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterable
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PI = Path("shell/pi")
PACKAGES = "telemetry chord tui codemode mcp ai durable env agent coding-agent".split()
PYTHON = ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
ENTRY = "foresight.ps1" if os.name == "nt" else "foresight"
BRIDGE = (
    "scripts/pi_agent.py",
    "scripts/agent_common.py",
    ".foresight/SYSTEM.md",
    ".foresight/APPEND_SYSTEM.md",
    ".foresight/extensions/foresight-tools.ts",
    ".foresight/extensions/lib/protocol.ts",
)
INSTALL_FILES = (
    "scripts/setup_pi.py",
    "scripts/install_runtime.py",
    "docs/pi-install-v2.md",
    "docs/runtime-v2.md",
)
# Explicit list. Do not sweep the documentation tree, which can contain private working notes.
HOST_GUIDES = (
    "docs/additional-replay-v2.md",
    "docs/agent-quality-review-v2.md",
    "docs/bls-changes-v2.md",
    "docs/carry-v2.md",
    "docs/commitments-v2.md",
    "docs/compute-v2.md",
    "docs/delivery-model-v2.md",
    "docs/delivery-v2.md",
    "docs/energy-conditions-v2.md",
    "docs/event-challenger-v2.md",
    "docs/feasibility-v2.md",
    "docs/forecastbench-v2.md",
    "docs/hypotheses-v2.md",
    "docs/legacy-paths-review.md",
    "docs/legacy-v2.md",
    "docs/linux-v2.md",
    "docs/metric-clocks-v2.md",
    "docs/numeric-challenger-v2.md",
    "docs/operations-audit-v2.md",
    "docs/owner-review-v2.md",
    "docs/panel-v2.md",
    "docs/peer-release-v2.md",
    "docs/price-consistency-v2.md",
    "docs/radar-v2.md",
    "docs/rail-v2.md",
    "docs/reliability-review.md",
    "docs/replay-v2.md",
    "docs/research-basis-v2.md",
    "docs/resolution-v2.md",
    "docs/runtime-switch-v2.md",
    "docs/science-audit-v2.md",
    "docs/science-corrections-v2.md",
    "docs/science-review.md",
    "docs/science-v2.md",
    "docs/settlement-price-v2.md",
    "docs/transport-v2.md",
    "docs/truth-audit-v2.md",
)

DIAGRAM_FILES = (
    "docs/diagrams/runtime-architecture.architecture.json",
    "docs/diagrams/runtime-architecture.html",
    "docs/diagrams/runtime-architecture.svg",
    "docs/diagrams/forecasting-loop.workflow.json",
    "docs/diagrams/forecasting-loop.html",
    "docs/diagrams/forecasting-loop.svg",
)

# 只携带 Windows 宿主及其运维工具。旧任务和迁移计划任务的脚本不属于新部署。
HOST_FILES = (
    *HOST_GUIDES,
    *DIAGRAM_FILES,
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
    "README.md",
    "README.zh-CN.md",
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
)
HOST_LAUNCHERS = ("open_dashboard.bat", "open_foresight.bat", "foresight.ps1")


def _safe(path: Path) -> Path:
    """拒绝链接和 Windows 联接。对不存在的安装目标也检查各级父目录。"""
    path = Path(os.path.abspath(path))
    for item in (*reversed(path.parents), path):
        if item.name.lower() == "private" or item.name.lower().startswith(".env"):
            raise ValueError(f"拒绝保留路径 {item}")
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"拒绝链接或特殊文件 {item}")
    return path


def _sources():
    # 只带构建输入。仓库可能含全局 npm 联接、未跟踪配置、上次的模型目录和构建产物。
    for name in (
        *BRIDGE,
        *INSTALL_FILES,
        "pyproject.toml",
        "uv.lock",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
    ):
        yield Path(name)
    for name in (
        "LICENSE",
        "package.json",
        "package-lock.json",
        "tsconfig.base.json",
        "nix/model-catalog.json",
        "scripts/build-coding-agent-bundle.mjs",
        "packages/ai/scripts/hydrate-model-catalog.ts",
        "packages/ai/scripts/model-data.ts",
        "packages/ai/scripts/check-model-data.ts",
        "packages/coding-agent/README.md",
        "packages/coding-agent/CHANGELOG.md",
    ):
        yield PI / name
    for package in PACKAGES:
        folder = PI / "packages" / package
        yield folder / "package.json"
        yield folder / "tsconfig.build.json"
        yield from _tree(folder / "src", {".ts", ".js", ".css", ".html", ".png", ".json"})
    yield from _tree(PI / "packages/tui/native", {".node"})
    yield from _tree(Path("src/predictor"), {".py", ".sql", ".css", ".js", ".html", ".svg"})


def _tree(folder: Path, suffixes: set[str]):
    for source in _safe(ROOT / folder).iterdir():
        if source.name.startswith(".") or source.name.lower() in {
            "private",
            "dist",
            "node_modules",
            "__pycache__",
        }:
            continue
        if source == ROOT / PI / "packages/ai/src/providers/data":
            continue
        if _safe(source).is_dir():
            yield from _tree(source.relative_to(ROOT), suffixes)
        elif source.suffix in suffixes:
            yield source.relative_to(ROOT)


def _copy(dest: Path, names: Iterable[str | Path], *, installed=False) -> None:
    for name in names:
        source = _safe(ROOT / name)
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as src, target.open("xb") as dst:
            if installed and name in HOST_GUIDES:
                # Tests and other platform packages live in the full checkout.
                # Preserve references as readable source paths in the installed copy.
                text = re.sub(
                    r"\[([^\]\n]+)\]\(\.\./((?:tests/|deploy/)[^)]+)\)",
                    lambda m: f"{m[1]}（完整源码中的 `{m[2]}`）",
                    src.read().decode("utf-8"),
                )
                dst.write(text.encode("utf-8"))
            else:
                shutil.copyfileobj(src, dst)


def _catalog(pi: Path, source: Path | None) -> Path:
    # 与 fork 的 nix/package.nix 使用相同固定版本、原始字节和校验值。
    pin = json.loads((pi / "nix/model-catalog.json").read_bytes())["revision"]
    if not re.fullmatch(r"sha256-[0-9a-f]{64}", pin):
        raise ValueError("模型目录版本无效")
    url = f"https://pi.dev/api/models/revisions/{pin}?types=chat,image,classifier"
    with _safe(source).open("rb") if source else urllib.request.urlopen(url, timeout=60) as f:
        data = f.read(32 * 1024 * 1024)
    if "sha256-" + hashlib.sha256(data).hexdigest() != pin:
        raise ValueError("模型目录 SHA256 不符")
    target = pi / "models.all.json"
    with target.open("xb") as f:
        f.write(data)
    return target


def _env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PROGRAMDATA",
            "TEMP",
            "TMP",
            "TMPDIR",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
            "HOME",
            "LANG",
            "LC_ALL",
            "XDG_CACHE_HOME",
            "UV_CACHE_DIR",
            "NPM_CONFIG_CACHE",
        }
    }
    if os.name == "nt":
        # npm prepends node_modules/.bin for every parent on each nested script.
        # A long inherited PATH can then exceed cmd.exe's environment limit.
        # Resolve tools in the caller's environment once. Never modify that environment.
        bins = [
            str(Path(exe).parent)
            for name in ("node.exe", "npm.cmd", "uv.exe", "git.exe")
            if (exe := shutil.which(name))
        ]
        root = Path(os.environ["SystemRoot"])
        bins.extend(
            [
                str(Path(getattr(sys, "_base_executable", sys.executable)).parent),
                str(root / "System32"),
                str(root),
            ]
        )
        env = {k: v for k, v in env.items() if k.upper() != "PATH"}
        env["PATH"] = os.pathsep.join(dict.fromkeys(bins))
    env.update(
        NPM_CONFIG_USERCONFIG=os.devnull,
        NPM_CONFIG_IGNORE_SCRIPTS="true",
        NPM_CONFIG_UPDATE_NOTIFIER="false",
        HUSKY="0",
    )
    return env


_PROGRESS_SECONDS = 60
_STAGES = {
    "sync": "安装 Python 依赖",
    "ci": "安装 pi 依赖",
    "build:offline": "编译 pi",
    "scripts/install_runtime.py": "安装本机模型和推理程序",
}


@contextmanager
def _progress(stage: str | None):
    if stage is None:
        yield
        return
    began = time.monotonic()
    stop = threading.Event()

    def notify():
        while not stop.wait(_PROGRESS_SECONDS):
            print(f"{stage}仍在运行，已等待 {time.monotonic() - began:.0f} 秒。", flush=True)

    print(f"开始{stage}。", flush=True)
    notifier = threading.Thread(target=notify, name="foresight-install-progress", daemon=True)
    notifier.start()
    try:
        yield
    except (OSError, subprocess.CalledProcessError) as exc:
        code = exc.returncode if isinstance(exc, subprocess.CalledProcessError) else exc.errno
        print(f"{stage}失败，用时 {time.monotonic() - began:.1f} 秒。", flush=True)
        raise ValueError(f"{stage}未成功，错误码 {code}") from None
    finally:
        stop.set()
        notifier.join()
    print(f"{stage}完成，用时 {time.monotonic() - began:.1f} 秒。", flush=True)


def _run(cwd: Path, *cmd: str | Path, quiet: bool = False) -> None:
    label = next((label for arg, label in _STAGES.items() if arg in cmd), None)
    with _progress(None if quiet else label):
        subprocess.run(
            cmd,
            cwd=cwd,
            env=_env(),
            check=True,
            shell=False,
            stdout=subprocess.DEVNULL if quiet else None,
        )


def _check_host(root: Path) -> None:
    # 先检查完整清单，避免构建和安装模型之后才发现源码里缺少启动器。
    for name in (*INSTALL_FILES, *HOST_FILES, *HOST_LAUNCHERS):
        if not _safe(root / name).is_file():
            raise ValueError(f"缺少 {name}")
    _run(root, "node", "--check", "scripts/supervisor.mjs")


def _check(dest: Path) -> None:
    for name in (*BRIDGE, PYTHON, PI / "packages/coding-agent/dist/cli.js"):
        if not (dest / name).is_file():
            raise ValueError(f"缺少 {name}")
    py = (dest / PYTHON, "-I", "-B", "-X", "utf8")
    _run(dest, *py, "scripts/pi_agent.py", "--help", quiet=True)
    # 只导入工厂，不构造应用、配置或账本。cli 的 --help 在读取配置前退出。
    _run(
        dest,
        *py,
        "-c",
        """
from pathlib import Path
import predictor
import psycopg, uvicorn
from predictor.nextgen import cli, interaction, operations
from predictor.nextgen.db import MIGRATIONS
from predictor.web.server import STATIC_DIR, create_app

if not Path(predictor.__file__).resolve().is_relative_to(Path.cwd().resolve()):
    raise ValueError("虚拟环境加载了安装目录外的 predictor")
if not MIGRATIONS or not all(sql.strip() for sql in MIGRATIONS.values()):
    raise ValueError("SQL 迁移缺失或为空")
for name in ("next.html", "next.js", "next.css", "next-mark.svg"):
    if not (STATIC_DIR / name).is_file():
        raise ValueError(f"缺少看板资源 {name}")
cli.main(["--help"])
""",
        quiet=True,
    )
    # 裸 pi 即使 --version 也会加载用户设置。直接用项目 loader 检验实际注册的工具。
    _run(
        dest / PI / "packages/coding-agent",
        "node",
        "--input-type=module",
        "-e",
        """
import {Text} from "@earendil-works/pi-tui";
import {Text as WorkspaceText} from "../tui/dist/index.js";
import {loadExtensions} from "./dist/core/extensions/loader.js";
import {APP_NAME, VERSION} from "./dist/config.js";
process.env.FORESIGHT_PI_PROFILE = "v2";
const {extensions, errors} = await loadExtensions(
    [".foresight/extensions/foresight-tools.ts"], process.argv[1]
);
const tools = extensions[0]?.tools;
if (APP_NAME !== "foresight" || errors.length || extensions.length !== 1
    || tools?.size !== 1 || !tools.has("foresight")) {
    throw new Error("未能加载唯一的 foresight 工具，请检查 fork 和项目扩展");
}
const view = tools.get("foresight").definition.renderResult(
    {content: [{type: "text", text: "Foresight"}]}, {}, {}
);
// The fork's extension loader resolves the workspace before npm's installed
// copy. Windows can materialize two copies with distinct prototype identities.
if (!(view instanceof Text || view instanceof WorkspaceText)
    || view.render(24)[0].trim() !== "Foresight"
    || new Text("Foresight",0,0).render(24)[0] !== view.render(24)[0]) {
    throw new Error("@earendil-works/pi-tui 无法渲染 foresight 工具结果");
}
console.log("Foresight pi " + VERSION + " · v2 · foresight · pi-tui");
""",
        dest,
    )


def _launcher(dest: Path) -> None:
    # 仅影响此次调用。自定义数据目录或配置可直接用原 scripts/pi_agent.py。
    windows = r"""$saved = @{}
foreach ($name in 'FORESIGHT_PROVIDER','FORESIGHT_HOME','FORESIGHT_LOCAL_HOME','FORESIGHT_DATABASE_URL') {
    $saved[$name] = [Environment]::GetEnvironmentVariable($name)
}
try {
    $env:FORESIGHT_PROVIDER = 'local'
    $env:FORESIGHT_HOME = "$PSScriptRoot/data/nextgen"
    $env:FORESIGHT_LOCAL_HOME = $env:FORESIGHT_HOME
    $env:FORESIGHT_DATABASE_URL = $null
    & "$PSScriptRoot/.venv/Scripts/python.exe" -I -X utf8 "$PSScriptRoot/scripts/pi_agent.py" @args
    exit $LASTEXITCODE
} finally {
    foreach ($name in $saved.Keys) {
        if ($null -eq $saved[$name]) {
            Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($name, $saved[$name])
        }
    }
}
"""
    unix = """#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
unset FORESIGHT_DATABASE_URL
export FORESIGHT_PROVIDER=local FORESIGHT_HOME="$root/data/nextgen" FORESIGHT_LOCAL_HOME="$root/data/nextgen"
exec "$root/.venv/bin/python" -I -X utf8 "$root/scripts/pi_agent.py" "$@"
"""
    entry = dest / ENTRY
    with entry.open("x", encoding="utf-8", newline="\n") as f:
        f.write(windows if os.name == "nt" else unix)
    if os.name != "nt":
        entry.chmod(0o755)


def _install(dest: Path, args: argparse.Namespace) -> None:
    if args.with_host and os.name != "nt":
        raise ValueError("--with-host 仅支持 Windows")
    if dest.is_relative_to(ROOT):
        raise ValueError("请使用源码树以外的新目录")
    if dest.exists():
        raise ValueError("目标已存在，请另选新目录。不会覆盖或清理原目录")
    if args.runtime_dir and not _safe(args.runtime_dir).is_dir():
        raise ValueError("找不到本地模型文件目录")
    if args.catalog and not _safe(args.catalog).is_file():
        raise ValueError("找不到本地模型目录 JSON")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm or not shutil.which("node") or not shutil.which("uv"):
        raise ValueError("需要 uv、Node.js >= 22.19 和 npm")
    _run(
        ROOT,
        "node",
        "-e",
        """
const [major,minor] = process.versions.node.split(".").map(Number);
if (major < 22 || (major === 22 && minor < 19)) throw new Error("Node.js >= 22.19 required");
""",
    )
    if args.with_host:
        _check_host(ROOT)
    dest.mkdir(parents=True, mode=0o700)
    _copy(dest, _sources())
    if args.with_host:
        _copy(dest, HOST_FILES, installed=True)
    pi = dest / PI
    catalog = _catalog(pi, args.catalog)
    offline = ["--offline"] if args.offline else []
    _run(dest, "uv", "sync", "--locked", "--no-dev", "--no-config", "--link-mode=copy", *offline)
    _run(
        pi,
        npm,
        "ci",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        "--include-workspace-root",
        *(f"--workspace=packages/{name}" for name in PACKAGES),
        *(offline or ["--prefer-offline"]),
    )
    _run(pi, "node", "packages/ai/scripts/hydrate-model-catalog.ts", catalog)
    _run(pi, npm, "--offline", "run", "build:offline")
    _check(dest)
    py = (dest / PYTHON, "-I", "-X", "utf8")
    home = dest / "data/nextgen"
    # private_postgres.py init 拒绝已有 ledger.sqlite3 的 home，必须先由用户选库。
    if not args.with_host:
        _run(dest, *py, "-m", "predictor.nextgen.cli", "--home", home, "init", quiet=True)
        print("已初始化本机空账本。", flush=True)
    if args.runtime_dir or args.download_model:
        runtime_args = (
            ["--source-dir", _safe(args.runtime_dir)] if args.runtime_dir else ["--download"]
        )
        _run(
            dest,
            *py,
            "scripts/install_runtime.py",
            "--install",
            "--llama-cpu",
            "--model",
            *runtime_args,
        )
        # 复用 local.ensure 的密钥格式。安装期间不启动服务，不接触已有认证或端口。
        auth = home / "private"
        auth.mkdir(mode=0o700, parents=True)
        with os.fdopen(
            os.open(auth / "llama.key", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
            "w",
            encoding="ascii",
        ) as f:
            f.write(secrets.token_hex(32) + "\n")
    elif not args.with_host:
        print("仅安装终端和空账本。尚需安装并初始化本机模型，详见 docs/pi-install-v2.md。")
    if args.with_host:
        # 保留宿主的项目目录和数据库配置语义。检查和可选模型安装成功后才发布入口。
        _copy(dest, HOST_LAUNCHERS)
        print(f"Windows 私有宿主已安装到 {dest}。未建账、未启动服务。")
        print("请先按 docs/pi-install-v2.md 初始化 PostgreSQL 或 SQLite，再启动宿主。")
        return
    _launcher(dest)
    print(f"本机预测终端 {dest / ENTRY}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--install", type=Path, metavar="DIR", help="仅安装到源码树外不存在的新目录")
    mode.add_argument("--check", type=Path, metavar="DIR", help="只读检查安装，默认检查本项目")
    parser.add_argument(
        "--with-host", action="store_true", help="配合 --install 安装 Windows 私有宿主，暂不建账"
    )
    parser.add_argument("--catalog", type=Path, help="与 fork 固定摘要一致的 models.all.json")
    parser.add_argument("--offline", action="store_true", help="只用 uv/npm 缓存和 --catalog")
    model = parser.add_mutually_exclusive_group()
    model.add_argument("--runtime-dir", type=Path, help="带有 CPU ZIP 和 GGUF 的本地目录")
    model.add_argument(
        "--download-model", action="store_true", help="下载并安装 CPU 推理程序与 GGUF"
    )
    args = parser.parse_args(argv)
    if not args.install and (
        args.with_host or args.catalog or args.offline or args.runtime_dir or args.download_model
    ):
        parser.error("安装选项需要 --install DIR")
    if args.offline and (not args.catalog or args.download_model):
        parser.error("--offline 需要 --catalog 且不可与 --download-model 同用")
    try:
        if args.install:
            _install(_safe(args.install), args)
        else:
            dest = _safe(args.check or ROOT)
            if dest != ROOT and not (dest / ENTRY).is_file():
                raise ValueError(f"未完成安装，缺少 {ENTRY}")
            host_entries = (
                "scripts/resident.py",
                "scripts/supervisor.mjs",
                "open_dashboard.bat",
                "open_foresight.bat",
            )
            if any((dest / name).is_file() for name in host_entries):
                _check_host(dest)
            _check(dest)
            print("安装入口检查通过。未连接模型或账本。")
    except (OSError, ValueError, KeyError, HTTPException, subprocess.CalledProcessError) as exc:
        print(f"错误 {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
