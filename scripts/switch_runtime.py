"""Select a verified, side-by-side private release. Rollback never edits the ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "nextgen"
EXE = "ForesightLab/ForesightLab.exe"
INTERNAL = "ForesightLab/_internal/"
SIDECAR = "release.files.json"
REQUIRED = {
    EXE,
    *(
        INTERNAL + "predictor/web/static/" + name
        for name in ("next.html", "next.js", "next.css", "next-mark.svg")
    ),
    INTERNAL + "predictor/nextgen/event_challenger.py",
    INTERNAL + "predictor/nextgen/numeric_challenger.py",
}


def _check_version(version: str) -> None:
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}", version):
        raise ValueError("invalid version")


def _kind(path: Path, *, optional: bool = False) -> str | None:
    """Inspect each component before descending, including Windows junctions."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise ValueError("missing runtime file or directory") from None
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("runtime reparse points are not supported")
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return "file"
    raise ValueError("runtime links and special files are not supported")


def _directory(root: Path, *parts: str) -> Path:
    for part in parts:
        root = root / part
        if _kind(root) != "dir":
            raise ValueError("expected a runtime directory")
    return root


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _inventory(base: Path, version: str, *, staged: bool = False) -> dict:
    # Discover paths from disk only. Never open a path supplied by the JSON file.
    expected = {"ForesightLab"} if staged else {"ForesightLab", "release.json", SIDECAR}
    if {path.name for path in base.iterdir()} != expected:
        raise ValueError("unexpected release directory contents")
    files = {}
    pending = [_directory(base, "ForesightLab")]
    while pending:
        for path in pending.pop().iterdir():
            name = path.name.casefold()
            if name == "private" or name == ".env" or name.startswith(".env."):
                raise ValueError("private configuration in runtime package")
            if _kind(path) == "dir":
                pending.append(path)
            else:
                files[path.relative_to(base).as_posix()] = _digest(path)
    extensions = {key for key in files if key.startswith(INTERNAL) and key.lower().endswith(".pyd")}
    if not REQUIRED <= files.keys() or not extensions:
        raise ValueError("incomplete runtime package")
    empty = hashlib.sha256(b"").hexdigest()
    if any(files[key] == empty for key in REQUIRED | extensions):
        raise ValueError("empty runtime resource")
    return {"schema": "foresight-runtime-files-v1", "version": version, "files": files}


def _unique(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _json(raw: bytes | None) -> dict:
    if raw is None:
        raise ValueError("missing JSON document")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _read(path: Path, *, optional: bool = False) -> bytes | None:
    kind = _kind(path, optional=optional)
    if kind is None:
        return None
    if kind != "file":
        raise ValueError("expected a runtime file")
    return path.read_bytes()


def _verify(version: str, data: Path, *, allow_legacy: bool = False) -> tuple[Path, dict]:
    _check_version(version)
    base = _directory(data, "releases", version)
    descriptor = _json(_read(base / "release.json"))
    sidecar = _read(base / SIDECAR, optional=allow_legacy)
    if sidecar is None:
        # Only selected() may resolve a pre-inventory release already in service.
        _directory(base, "ForesightLab")
        if _kind(base / EXE) != "file":
            raise ValueError("invalid executable")
        digest = _digest(base / EXE)
        inventory = {}
    else:
        inventory = _json(sidecar)
        if inventory != _inventory(base, version):
            raise ValueError("release file inventory mismatch")
        digest = inventory["files"][EXE]
    if descriptor != {"version": version, "sha256": digest}:
        raise ValueError("version checksum mismatch")
    return base / EXE, inventory


def executable(version: str, *, data: Path = DATA) -> Path:
    return _verify(version, data)[0]


def _doctor(exe: Path) -> None:
    try:
        proc = subprocess.run(
            [exe, "doctor"],
            cwd=ROOT,
            capture_output=True,
            timeout=55,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        info = _json(proc.stdout) if not proc.returncode else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise ValueError("release failed self-test") from None
    if info.get("ok") is not True or info.get("packaged") is not True:
        raise ValueError("release failed self-test")
    if info.get("dashboard_identity") != "home-sha256-24":
        raise ValueError("此版本不支持 X-Foresight-Instance 实例校验。当前选择保持不变。")


def prepare(version: str, data: Path = DATA) -> None:
    """Seal a new, unpublished PyInstaller output. Never backfill a live release."""
    _check_version(version)
    base = _directory(data, "build", version, "dist")
    inventory = _inventory(base, version, staged=True)
    _doctor(base / EXE)
    if inventory != _inventory(base, version, staged=True):
        raise ValueError("release changed during self-test")
    descriptor = {"version": version, "sha256": inventory["files"][EXE]}
    for name, value in ((SIDECAR, inventory), ("release.json", descriptor)):
        with (base / name).open("x", encoding="ascii", newline="\n") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")


def selected(data: Path = DATA) -> Path | None:
    raw = _read(data / "runtime.version", optional=True)
    version = raw.decode("ascii").strip() if raw is not None else "source"
    return None if version == "source" else _verify(version, data, allow_legacy=True)[0]


def _commit(
    data: Path, version: str, old: str, current: bytes | None, history: bytes | None
) -> None:
    """Serialize writers, staging all bytes before replacing the active marker last."""
    marker = data / "runtime.version"
    previous = data / "previous.version"
    lock = data / "runtime.switch.lock"
    _kind(lock, optional=True)
    with lock.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _read(marker, optional=True) != current or _read(previous, optional=True) != history:
            raise ValueError("runtime selection changed during verification")
        with tempfile.TemporaryDirectory(dir=data, prefix=".switch-") as folder:
            new, prior, backup = (Path(folder) / name for name in ("new", "prior", "backup"))
            new.write_bytes((version + "\n").encode("ascii"))
            prior.write_bytes((old + "\n").encode("ascii"))
            if history is not None:
                backup.write_bytes(history)
            prior.replace(previous)
            try:
                new.replace(marker)
            except OSError:
                if history is None:
                    previous.replace(prior)
                else:
                    backup.replace(previous)
                raise


def select(version: str, data: Path = DATA) -> dict:
    current = _read(data / "runtime.version", optional=True)
    history = _read(data / "previous.version", optional=True)
    old = current.decode("ascii").strip() if current is not None else "source"
    if old != "source":
        _check_version(old)
    if version == "rollback":
        if history is None:
            raise ValueError("no previous runtime")
        version = history.decode("ascii").strip()
    if version != "source":
        exe, inventory = _verify(version, data)
        _doctor(exe)
        if _verify(version, data)[1] != inventory:
            raise ValueError("release changed during self-test")
    elif not (ROOT / ".venv" / "Scripts" / "python.exe").is_file():
        raise ValueError("restore .venv before switching to source")
    if version != old:
        _commit(data, version, old, current, history)
    return dict(previous=old, current=version)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="seal a new staged build only")
    mode.add_argument(
        "--verify", action="store_true", help="check release bytes without running it"
    )
    parser.add_argument("version", help="YYYYMMDD-HHMMSS, source or rollback")
    args = parser.parse_args()
    try:
        result = {"version": args.version, "ok": True}
        if args.prepare:
            prepare(args.version)
        elif args.verify:
            executable(args.version)
        else:
            result = select(args.version)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result))
