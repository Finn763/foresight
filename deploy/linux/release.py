"""在开发机打包源码和可选的离线依赖。服务器发布不启动服务、不修改账本。"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
BASE = Path("/opt/foresight")
CURRENT = BASE / "current"
RELEASES = BASE / "releases"
CONFIG = Path("/etc/foresight/foresight.conf")
STATE = Path("/var/lib/foresight")
SYSTEMD = Path("/etc/systemd/system")
UNITS = (
    "foresight.service",
    "foresight-urgent.service",
    "foresight-dashboard.service",
    "foresight-watchdog.service",
    "foresight-watchdog.timer",
)
PACKAGE = (
    "pyproject.toml",
    "uv.lock",
    "scripts/service.py",
    "scripts/watchdog.py",
    "docs/linux-v2.md",
    "docs/recovery-v2.md",
    "docs/metering-v2.md",
    "docs/ops-v2.md",
    "deploy/linux/README.md",
    "deploy/linux/build-wheels.json",
    "deploy/linux/admin.py",
    "deploy/linux/verify.py",
    "deploy/linux/release.py",
    "deploy/linux/foresight.conf.example",
    "deploy/linux/free-feeds.conf",
    *("deploy/linux/systemd/" + name for name in UNITS),
)
ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/root",
    "UV_CACHE_DIR": "/var/cache/foresight-uv",
}


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def source_files(root):
    # 白名单也适用于尚未提交的新协议源码。不遍历数据目录，拒绝源文件链接。
    for name in PACKAGE:
        path = root / name
        require(path.resolve() == path and path.is_file(), f"缺失或链接文件 {name}")
        yield path
    src = root / "src/predictor"
    require(src.resolve() == src and src.is_dir(), "缺失或链接源码树")
    for folder, dirs, files in src.walk():
        dirs[:] = sorted(
            d for d in dirs if d.isidentifier() and d.lower() not in {"private", "__pycache__"}
        )
        for name in dirs:
            path = folder / name
            require(not path.is_symlink() and not path.is_junction(), "源码目录不能是链接")
        for name in sorted(files):
            path = folder / name
            static = folder == src / "web/static" and path.suffix in {
                ".css",
                ".html",
                ".js",
                ".svg",
            }
            if name.startswith(".") or not (static or path.suffix in {".py", ".sql"}):
                continue
            require(not path.is_symlink() and path.is_file(), "源码文件不能是链接")
            yield path


def pack(root, output):
    with tarfile.open(output, "x:gz") as bundle:
        for source in source_files(root):
            bundle.add(source, arcname=source.relative_to(root).as_posix(), recursive=False)
    with output.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _locked_wheels(root, python):
    """Resolve this project's CPython x86-64 wheel set, without executing package code."""
    require(python in ("3.12", "3.13"), "只支持 CPython 3.12 或 3.13")
    tag = "cp" + python.replace(".", "")
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    packages = {p["name"]: p for p in lock["package"]}
    require(len(packages) == len(lock["package"]), "依赖出现条件式多版本，需复核锁文件")
    pending = list(packages["predictor"]["dependencies"])
    selected = {}
    while pending:
        ref = pending.pop()
        if ref.get("marker") == "sys_platform == 'win32'":
            continue
        package = packages[ref["name"]]
        for feature in ref.get("extra", []):
            pending.extend(package["optional-dependencies"][feature])
        if package["name"] in selected:
            continue
        options = [
            w
            for w in package["wheels"]
            if w["url"].endswith(("py3-none-any.whl", "py2.py3-none-any.whl"))
            or re.search(rf"-{tag}-{tag}-manylinux[a-z0-9_.]+_x86_64\.whl$", w["url"])
        ]
        require(len(options) == 1, f"缺少唯一匹配的 Linux wheel，包名 {package['name']}")
        selected[package["name"]] = dict(
            url=options[0]["url"], sha256=options[0]["hash"].removeprefix("sha256:")
        )
        pending.extend(package.get("dependencies", []))
    build = json.loads((root / "deploy/linux/build-wheels.json").read_bytes())
    wheels = {}
    for item in [*selected.values(), *build]:
        url = item["url"]
        uri = urlsplit(url)
        name = uri.path.rsplit("/", 1)[-1]
        require(
            uri.scheme == "https"
            and uri.netloc == "files.pythonhosted.org"
            and not uri.query
            and not uri.fragment
            and re.fullmatch(r"[a-zA-Z0-9_.+-]+\.whl", name)
            and re.fullmatch("[a-f0-9]{64}", item["sha256"])
            and name not in wheels,
            "离线依赖文件名、来源或摘要无效",
        )
        wheels[name] = item
    return wheels


def _verified_wheels(root, directory, python):
    directory = Path(directory).absolute()
    require(directory.resolve() == directory and directory.is_dir(), "离线依赖目录无效")
    wheels = _locked_wheels(root, python)
    require(
        {p.name for p in directory.iterdir()} == set(wheels), "离线依赖包列表不完整或存在额外文件"
    )
    for name, entry in wheels.items():
        path = directory / name
        require(path.is_file() and not path.is_symlink(), "离线依赖必须为普通文件")
        with path.open("rb") as stream:
            require(
                hashlib.file_digest(stream, "sha256").hexdigest() == entry["sha256"],
                f"离线依赖摘要不符 {name}",
            )
    return directory


def download_wheels(root, dest, python):
    """Only this explicit preparation step accesses PyPI. Survive interrupted downloads."""
    dest = dest.absolute()
    require(dest.resolve() == dest, "拒绝链接依赖目录")
    wheels = _locked_wheels(root, python)
    dest.mkdir(parents=True, exist_ok=True)
    for name, entry in sorted(wheels.items()):
        path = dest / name
        if path.exists():
            continue
        with tempfile.TemporaryDirectory(dir=dest) as tmp:
            stage = Path(tmp) / name
            with urlopen(entry["url"], timeout=90) as reply, stage.open("xb") as w:
                require(
                    reply.geturl() == entry["url"] and reply.status == 200, "下载来源或状态不符"
                )
                shutil.copyfileobj(reply, w)
            with stage.open("rb") as raw:
                require(
                    hashlib.file_digest(raw, "sha256").hexdigest() == entry["sha256"],
                    f"下载的 wheel 与锁定摘要不符 {name}",
                )
            with path.open("xb") as out, stage.open("rb") as raw:
                shutil.copyfileobj(raw, out)
    _verified_wheels(root, dest, python)
    print(f"Linux x86-64 CPython {python} 的 {len(wheels)} 个安装包已核对。")


def command(*argv, cwd=None):
    subprocess.run(argv, check=True, cwd=cwd, env=ENV, stdin=subprocess.DEVNULL)


def _offline_install(target, wheelhouse):
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    # Copy only checked filenames to a private staging area. Validate the copies
    # that uv actually reads, including the separate build backend and its tools.
    source = _verified_wheels(target, wheelhouse, python)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmpdir:
        tmp = Path(tmpdir)
        wheels = tmp / "wheels"
        wheels.mkdir()
        for name in _locked_wheels(target, python):
            shutil.copyfile(source / name, wheels / name)
        _verified_wheels(target, wheels, python)
        req = tmp / "runtime.txt"
        flags = ("--offline", "--no-config", "--no-managed-python", "--no-python-downloads")
        command(
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-header",
            "--no-annotate",
            "--quiet",
            "--output-file",
            req,
            *flags,
            cwd=target,
        )
        command("uv", "venv", "--python", "/usr/bin/python3", *flags, cwd=target)
        common = (
            *flags,
            "--no-index",
            "--find-links",
            wheels,
            "--python",
            target / ".venv/bin/python",
            "--link-mode",
            "copy",
        )
        command(
            "uv",
            "pip",
            "sync",
            "--require-hashes",
            "--only-binary",
            ":all:",
            *common,
            req,
            cwd=target,
        )
        command("uv", "pip", "install", "--no-deps", *common, ".", cwd=target)
        command("uv", "pip", "check", *flags, "--python", target / ".venv/bin/python", cwd=target)


def prepare(root, target, fetch, wheelhouse=None):
    target.mkdir()
    for source in source_files(root):
        dest = target / source.relative_to(root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    args = [
        "uv",
        "sync",
        "--frozen",
        "--no-dev",
        "--no-config",
        "--no-python-downloads",
        "--no-managed-python",
        "--python",
        "/usr/bin/python3",
        "--link-mode",
        "copy",
    ]
    if not fetch:
        args.append("--offline")
    if wheelhouse is None:
        command(*args, cwd=target)
    else:
        require(not fetch, "不能同时指定外部下载和离线依赖")
        _offline_install(target, wheelhouse)
    # Warm the installed package during the import check. Service users are
    # read-only and run with -B, but they can load the installer's .pyc files.
    command(
        target / ".venv/bin/python",
        "-I",
        "-X",
        "utf8",
        "-c",
        "from predictor.nextgen import cli, operations, backup, models, views; "
        "from predictor.web.server import STATIC_DIR; import psycopg, uvicorn, duckdb, xlrd; "
        "assert all((STATIC_DIR/name).is_file() for name in ('next.html','next.js','next.css'))",
        cwd=target,
    )
    (target / ".prepared").touch(exist_ok=False)


def managed(target):
    # 巡检副本不经过 current，也不依赖业务 venv。
    files = {SYSTEMD / name: target / "deploy/linux/systemd" / name for name in UNITS}
    files[BASE / "monitor/scripts/watchdog.py"] = target / "scripts/watchdog.py"
    files[BASE / "monitor/verify.py"] = target / "deploy/linux/verify.py"
    return files


def publish(target):
    for dest, source in managed(target).items():
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as staging:
            staged = Path(staging) / dest.name
            shutil.copyfile(source, staged)
            staged.replace(dest)
    with tempfile.TemporaryDirectory(dir=BASE) as staging:
        link = Path(staging) / "current"
        link.symlink_to(target, target_is_directory=True)
        link.replace(CURRENT)


def check_stopped():
    result = subprocess.run(
        [
            "systemctl",
            "list-units",
            "--all",
            "--no-legend",
            "--plain",
            "--no-pager",
            "--state=active,activating,reloading,deactivating",
            *UNITS,
        ],
        check=True,
        capture_output=True,
        env=ENV,
    )
    require(not result.stdout.strip(), "请先停止主调度、紧急核验、看板和巡检 timer/service")


def switch(action, version, fetch, wheelhouse=None):
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", version), "版本名不合法")
    target = RELEASES / version
    require(target.resolve() == target, "拒绝链接版本目录")
    old = None
    if action == "install":
        for path in (CURRENT, CONFIG, STATE, *managed(target)):
            require(not path.exists() and not path.is_symlink(), f"拒绝覆盖已有路径 {path}")
    else:
        require(CURRENT.is_symlink() and CONFIG.is_file(), "没有可切换的已安装版本")
        old = CURRENT.resolve(strict=True)
        require(old.parent == RELEASES and old != target, "当前版本不符或重复")
        for dest, source in managed(old).items():
            require(
                not dest.is_symlink() and dest.read_bytes() == source.read_bytes(),
                f"受管文件已改动，请核对并改用 drop-in {dest}",
            )
    check_stopped()
    if action == "rollback":
        require(
            (target / ".prepared").is_file() and (target / ".venv/bin/python").is_file(),
            "只能回滚到已准备好的本机版本",
        )
    else:
        prepare(ROOT, target, fetch, wheelhouse)
        check_stopped()
    if action == "install":
        command(
            "install",
            "-d",
            "-o",
            "foresight",
            "-g",
            "foresight",
            "-m",
            "0700",
            STATE,
            STATE / "backups",
            STATE / "nextgen",
        )
        command(
            "install",
            "-D",
            "-o",
            "root",
            "-g",
            "foresight",
            "-m",
            "0640",
            target / "deploy/linux/foresight.conf.example",
            CONFIG,
        )
    try:
        publish(target)
        command("systemd-analyze", "verify", *(SYSTEMD / name for name in UNITS))
        command("systemctl", "daemon-reload")
    except BaseException:
        if old:
            publish(old)
            command("systemctl", "daemon-reload")
        raise
    print(f"已切换到 {version}，未启动或启用服务。请按 docs/linux-v2.md 核对账本。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("pack").add_argument("output", type=Path)
    wheels = commands.add_parser(
        "wheels", allow_abbrev=False, help="从 PyPI 准备并校验 Linux x86-64 离线安装包"
    )
    wheels.add_argument("output", type=Path)
    wheels.add_argument("--python", choices=("3.12", "3.13"), required=True)
    for name in ("install", "update", "rollback"):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.add_argument("version")
        if name != "rollback":
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--fetch", action="store_true", help="允许 uv 下载锁定环境所需依赖")
            mode.add_argument(
                "--wheelhouse", type=Path, help="使用已核对的 Linux x86-64 离线安装包目录"
            )
    args = parser.parse_args()
    if args.action == "pack":
        print(pack(ROOT, args.output))
        return
    if args.action == "wheels":
        download_wheels(ROOT, args.output, args.python)
        return
    require(sys.platform == "linux" and os.geteuid() == 0, "仅供 Linux 服务器管理员显式执行")
    require((3, 12) <= sys.version_info[:2] < (3, 14), "需要系统 Python 3.12 或 3.13")
    import fcntl

    os.umask(0o022)
    require(RELEASES.resolve() == RELEASES, "拒绝链接安装目录")
    RELEASES.mkdir(parents=True, exist_ok=True)
    for directory in (BASE, RELEASES):
        info = directory.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022, "发布目录必须由 root 独占写入")
    with (BASE / "release.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        switch(
            args.action,
            args.version,
            getattr(args, "fetch", False),
            getattr(args, "wheelhouse", None),
        )


if __name__ == "__main__":
    main()
