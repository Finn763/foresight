"""按需安装 Foresight 的 Windows x64 运行时。默认只读检查，不启动任何服务。"""

from __future__ import annotations

import argparse
import hashlib
import ntpath
import os
import shutil
import stat
import sys
import sysconfig
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path, PureWindowsPath
from zipfile import BadZipFile, ZipFile

DEFAULT_HOME = Path(__file__).resolve().parents[1] / "data" / "nextgen"
LLAMA = "https://github.com/ggml-org/llama.cpp/releases/download/b13729"
MODEL = "Qwen3.5-4B-Q4_K_M.gguf"
PG_DIRS = ("bin", "lib", "share")
BLOCK = 1024 * 1024


@dataclass(frozen=True)
class Package:
    target: str
    url: str
    size: int
    sha256: str
    tree: str = ""  # SHA256 of the selected ZIP members, independent of the local installation.

    @property
    def filename(self) -> str:
        return self.url.rsplit("/", 1)[1]


PACKAGES = {
    "postgres": Package(
        "pgsql",
        "https://get.enterprisedb.com/postgresql/postgresql-18.7-4-windows-x64-binaries.zip",
        389514203,
        "c9bf7cec5fc3943bd89a3212db22d23394b1b14fa021432395bd1cbd05e77347",
        "991bd55ca2e6b5a0f770c84791b68018ddf5c96a18ca163ef05752b168d1c210",
    ),
    "llama-cpu": Package(
        "llama-cpu",
        f"{LLAMA}/llama-b13729-bin-win-cpu-x64.zip",
        27791543,
        "3b6294cce190079e62d8d331557991d0ce88108451f1d34b4b187679eb6e1f4a",
        "5710fbaa1b7b769f85f5c23b0891e1b3f95e4e922354694bf8af64cda4b4f44b",
    ),
    "llama-vulkan": Package(
        "llama",
        f"{LLAMA}/llama-b13729-bin-win-vulkan-x64.zip",
        31196067,
        "7d44fb73f38344cdcf69d92e1617586d34074e32ac7ec53c9c27d924f772edb2",
        "b850e3643b9bde602fd344731375af42f5ae76fdba1e9a423268574fee24444f",
    ),
    "model": Package(
        MODEL,
        "https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/resolve/"
        f"e87f176479d0855a907a41277aca2f8ee7a09523/{MODEL}",
        2740937888,
        "00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4",
    ),
}


def _exists(path: Path) -> bool:
    """Reject links (including dangling links and Windows junctions) before following them."""
    if path.name.lower() == "private" or path.name.lower().startswith(".env"):
        raise ValueError(f"禁止访问保留路径 {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"拒绝链接或重解析点 {path}")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError(f"拒绝特殊文件 {path}")
    return True


def _directory(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    for parent in (*reversed(path.parents), path):
        if _exists(parent) and not parent.is_dir():
            raise NotADirectoryError(str(parent))
    return path


def _digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _tree_hash(files: dict[str, bytes]) -> str:
    """Stable across ZIP ordering, timestamps and Windows path separators."""
    result = hashlib.sha256()
    for name, digest in sorted(files.items()):
        result.update(name.encode("utf-8") + b"\0" + digest)
    return result.hexdigest()


def _tree_digest(root: Path) -> str:
    files = {}
    pending = [root]
    while pending:
        folder = pending.pop()
        for child in folder.iterdir():
            _exists(child)
            if child.is_dir():
                if root.name != "pgsql" or (folder == root and child.name not in PG_DIRS):
                    raise ValueError(f"运行时包含意外目录 {child}")
                pending.append(child)
            else:
                files[child.relative_to(root).as_posix()] = _digest(child)
    return _tree_hash(files)


def _check_hash(path: Path, actual: str, expected: str) -> None:
    if actual != expected:
        raise ValueError(f"SHA256 不符 {path} (实际 {actual})")


@contextmanager
def _verified_file(path: Path, expected: str, size: int | None = None):
    if not _exists(path) or not path.is_file():
        raise FileNotFoundError(f"缺少普通文件 {path}")
    with path.open("rb") as stream:
        if size is not None and os.fstat(stream.fileno()).st_size != size:
            raise ValueError(f"文件大小不符 {path}")
        _check_hash(path, hashlib.file_digest(stream, "sha256").hexdigest(), expected)
        stream.seek(0)
        yield stream


def _verify(path: Path, expected: str, *, tree: bool = False, size: int | None = None) -> None:
    if tree:
        if not _exists(path) or not path.is_dir():
            raise NotADirectoryError(f"缺少安装目录 {path}")
        _check_hash(path, _tree_digest(path), expected)
    else:
        with _verified_file(path, expected, size):
            pass


def _source(folder: Path, package: Package) -> Path:
    path = folder / package.filename
    if package.target == "pgsql" and not _exists(path):
        # Earlier installations kept the unmodified EDB archive under this shorter name.
        legacy = folder / "postgres-18.7.zip"
        if _exists(legacy):
            return legacy
    return path


class _HTTPSOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise ValueError("拒绝非 HTTPS 重定向")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(package: Package, path: Path) -> None:
    opener = urllib.request.build_opener(_HTTPSOnly())
    print(f"下载 {package.filename} ({package.size:,} bytes)", flush=True)
    try:
        with opener.open(package.url, timeout=60) as response, path.open("xb") as output:
            remaining = package.size
            while chunk := response.read(BLOCK):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError(f"下载超过固定大小 {package.filename}")
                output.write(chunk)
    except (OSError, HTTPException) as exc:
        # A CDN error can contain a signed redirect URL. Do not echo it.
        raise OSError(f"下载失败 {package.filename} ({type(exc).__name__})") from None


def _reserved(part: str) -> bool:
    if hasattr(ntpath, "isreserved"):  # Python 3.13+
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved() or part.endswith((" ", "."))


def _members(bundle: ZipFile, package: Package):
    """Select runtime members without letting the archive choose filesystem paths."""
    seen = set()
    for entry in bundle.infolist():
        name = entry.orig_filename
        parts = name.removesuffix("/").split("/")
        mode = stat.S_IFMT(entry.external_attr >> 16)
        if (
            "\\" in name
            or ":" in name
            or "\0" in name
            or any(p in ("", ".", "..") or _reserved(p) for p in parts)
            or mode not in (0, stat.S_IFREG, stat.S_IFDIR)
            or entry.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"非法 ZIP 条目 {name!r}")
        if entry.is_dir():
            continue
        if package.target == "pgsql":
            if len(parts) < 3 or parts[0] != "pgsql" or parts[1] not in PG_DIRS:
                continue
            parts = parts[1:]
        elif len(parts) != 1:
            raise ValueError(f"llama.cpp ZIP 层级不符 {name!r}")
        relative = "/".join(parts)
        if relative.casefold() in seen:
            raise ValueError(f"ZIP 路径重复 {name!r}")
        seen.add(relative.casefold())
        yield relative, entry


def _read_package(source: Path, package: Package, target: Path | None = None) -> None:
    """Verify before unpacking. Without a staging target, hash members directly from the ZIP."""
    files = {}
    with _verified_file(source, package.sha256, package.size) as verified:
        if not package.tree:
            if target is not None and source != target:
                with target.open("xb") as dest:
                    shutil.copyfileobj(verified, dest, BLOCK)
                _verify(target, package.sha256, size=package.size)
            return
        if target is not None:
            target.mkdir()
        with ZipFile(verified) as bundle:
            for name, entry in _members(bundle, package):
                with bundle.open(entry) as stream:
                    if target is None:
                        files[name] = hashlib.file_digest(stream, "sha256").digest()
                    else:
                        output = target / name
                        output.parent.mkdir(parents=True, exist_ok=True)
                        with output.open("xb") as dest:
                            shutil.copyfileobj(stream, dest, BLOCK)
    if target is None:
        _check_hash(source, _tree_hash(files), package.tree)


def _targets(names: list[str]) -> dict[str, Package]:
    targets = {PACKAGES[name].target: PACKAGES[name] for name in names}
    if "llama-cpu" in names:
        # local._start checks the primary executable before it considers the CPU fallback.
        targets.setdefault("llama", PACKAGES["llama-cpu"])
    return targets


def _inspect(runtime: Path, names: list[str], *, installing: bool) -> dict[str, Package]:
    missing = {}
    errors = []
    for name, package in _targets(names).items():
        path = runtime / name
        try:
            if installing and not _exists(path):
                missing[name] = package
                continue
            if (
                name == "llama"
                and package.target == "llama-cpu"
                and _exists(path)
                and _exists(path / "ggml-vulkan.dll")
            ):
                package = PACKAGES["llama-vulkan"]
            if package.tree:
                _verify(path, package.tree, tree=True)
            else:
                _verify(path, package.sha256, size=package.size)
            print(f"OK {name} SHA256 {package.tree or package.sha256}")
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
    if errors:
        raise ValueError("\n".join(errors))
    return missing


def _rename_checked(source: Path, target: Path, identity: os.stat_result, expected: str) -> None:
    """Handle a transient Windows sharing conflict without overwriting or trusting a changed tree."""
    for attempt in range(6):
        if attempt:
            _directory(source.parent)
            _directory(target.parent)
            if not _exists(source) or not os.path.samestat(identity, source.lstat()):
                raise ValueError(f"重试时原文件已更换 {source}")
            _verify(source, expected, tree=stat.S_ISDIR(identity.st_mode))
        if _exists(target):
            raise FileExistsError(f"拒绝覆盖 {target}")
        try:
            source.rename(target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(0.025 * 2**attempt)


def _publish(runtime: Path, staged: dict[Path, str]) -> None:
    """Windows rename fails on an existing destination. Undo only our own intact additions."""
    moved = []
    try:
        for source, expected in staged.items():
            target = runtime / source.name
            identity = source.lstat()
            _rename_checked(source, target, identity, expected)
            moved.append((source, target, identity, expected))
    except BaseException:
        failed = []
        for source, target, identity, expected in reversed(moved):
            try:
                if not os.path.samestat(identity, target.lstat()):
                    raise ValueError(f"发布后的目标被替换 {target}")
                _verify(target, expected, tree=stat.S_ISDIR(identity.st_mode))
                _rename_checked(target, source, identity, expected)
            except (OSError, ValueError) as exc:
                failed.append(str(exc))
        if failed:
            raise RuntimeError("回滚不完整，保留异常目标供检查\n" + "\n".join(failed)) from None
        raise


def _install(runtime: Path, names: list[str], cache: Path, download: bool) -> None:
    if sysconfig.get_platform() != "win-amd64":
        raise ValueError("安装仅支持 Windows x64 Python")
    runtime.mkdir(parents=True, exist_ok=True)
    # Exclusive creation doubles as an installer lock. Never reuse or clean another run's stage.
    stage = runtime / ".install-runtime.tmp"
    stage.mkdir()
    try:
        missing = _inspect(runtime, names, installing=True)
        staged = {}
        for name, package in missing.items():
            target = stage / name
            if name == "llama" and package.target == "llama-cpu":
                cpu = stage / "llama-cpu" if "llama-cpu" in missing else runtime / "llama-cpu"
                shutil.copytree(cpu, target, symlinks=True)
            else:
                source = _source(cache, package)
                if not _exists(source):
                    if not download:
                        raise FileNotFoundError(f"缺少 {source}，联网下载需要 --download")
                    source = stage / package.filename
                    _download(package, source)
                    if package.tree:
                        staged[source] = package.sha256
                _read_package(source, package, target)
            if package.tree:
                _verify(target, package.tree, tree=True)
            staged[target] = package.tree or package.sha256
        _publish(runtime, staged)
        for name in missing:
            print(f"已安装 {runtime / name}")
    finally:
        shutil.rmtree(stage)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="只读校验已安装文件（默认）")
    mode.add_argument("--check-downloads", action="store_true", help="只读校验 ZIP 和 GGUF")
    mode.add_argument("--install", action="store_true", help="仅安装缺少的选定组件")
    parser.add_argument(
        "--home", type=Path, default=DEFAULT_HOME, help="数据目录，默认 data/nextgen"
    )
    parser.add_argument("--source-dir", type=Path, help="离线文件目录，默认 <home>/runtime")
    parser.add_argument("--download", action="store_true", help="允许从固定来源下载缺少的包")
    parser.add_argument("--all", action="store_true", help="选择全部组件")
    for name, package in PACKAGES.items():
        parser.add_argument("--" + name, action="store_true", help=package.filename)
    args = parser.parse_args(argv)
    names = [name for name in PACKAGES if getattr(args, name.replace("-", "_"))]
    if args.install and not (names or args.all):
        parser.error("--install 需要显式选择组件或 --all")
    if args.download and (not args.install or args.source_dir):
        parser.error("--download 仅用于 --install，不能与 --source-dir 同用")
    if args.source_dir and not (args.install or args.check_downloads):
        parser.error("--source-dir 仅用于 --install 或 --check-downloads")
    if args.all or not names:
        names = list(PACKAGES)
    try:
        runtime = args.home / "runtime"
        if args.install:
            _install(
                _directory(runtime), names, _directory(args.source_dir or runtime), args.download
            )
        elif args.check_downloads:
            cache = _directory(args.source_dir or runtime)
            for name in names:
                package = PACKAGES[name]
                source = _source(cache, package)
                _read_package(source, package)
                print(f"OK {source.name} SHA256 {package.sha256}")
        else:
            _inspect(_directory(runtime), names, installing=False)
    except (OSError, ValueError, RuntimeError, BadZipFile) as exc:
        print(f"错误 {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
