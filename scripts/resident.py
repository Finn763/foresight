"""Supervise the private queue or the independent monitor using only the standard library.

On Windows existing user-context launchers can call "host". No services, startup registry
keys or system privileges are needed. The monitor never imports the engine.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "nextgen"
ACTIVE = DATA / "active-protocol"
PAUSE = DATA / "paused"
VENV = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
WATCH = ROOT / "scripts" / "watchdog.py"
ROLES = ("worker", "watchdog")
LOG_BYTES = 1024 * 1024


def _pause() -> str | None:
    # A failed existence check is not evidence that a pause was removed.
    try:
        return "paused" if stat.S_ISREG(PAUSE.lstat().st_mode) else "pause_invalid"
    except FileNotFoundError:
        return None
    except OSError:
        return "pause_read_error"


def _marker() -> str:
    paused = _pause()
    if paused:
        return paused
    try:
        info = ACTIVE.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return "invalid"
        value = ACTIVE.read_text(encoding="utf-8-sig").strip(" \t\r\n")
    except FileNotFoundError:
        return "missing"
    except UnicodeError:
        return "invalid"
    except OSError:
        return "read_error"
    if value != "prospective-1":
        return "invalid"
    return _pause() or "active"


def _enabled():
    return _marker() == "active"


@contextlib.contextmanager
def held(role):
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / (role + ".guard")).open("a+b") as guard:
        guard.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _write(role, *, at=None, **info):
    path = DATA / f"{role}.json"
    data = dict(at=at or datetime.now(UTC).isoformat(), pid=os.getpid(), **info)
    f = tempfile.NamedTemporaryFile("w", dir=DATA, suffix=".part", delete=False, encoding="utf-8")
    tmp = Path(f.name)
    try:
        with f:
            json.dump(data, f)
        for n in range(4):
            try:
                tmp.replace(path)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or n == 3:
                    raise
                threading.Event().wait(0.01 * 2**n)
    finally:
        tmp.unlink(missing_ok=True)


def _log(role, chunk):
    """The parent owns the files. No Windows child keeps the rotation target open."""
    file = DATA / (role + ".log")
    while chunk:
        try:
            info = file.lstat()
        except FileNotFoundError:
            size = 0
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("unsafe log target")
            size = info.st_size
        if size >= LOG_BYTES:
            file.replace(file.with_suffix(".log.1"))
            size = 0
        room = LOG_BYTES - size
        with file.open("ab") as log:
            log.write(chunk[:room])
        chunk = chunk[room:]


def _collect(proc, role, timeout):
    # Python 3.12+ supports non-blocking Windows pipes. Do not wait indefinitely
    # for EOF from a descendant that inherited the pipe after the child exited.
    deadline = time.monotonic() + timeout
    os.set_blocking(proc.stdout.fileno(), False)
    chunk = ("\n" + datetime.now(UTC).isoformat() + "\n").encode()
    log_error = False
    while True:
        if chunk and not log_error:
            try:
                _log(role, chunk)
            except OSError:
                log_error = True  # continue draining so a locked .1 never wedges the worker
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        finished = proc.poll() is not None
        chunk = proc.stdout.read(64 * 1024)
        if chunk == b"" or (chunk is None and finished):
            return proc.wait(timeout=remaining) or (125 if log_error else 0)
        if chunk is None:
            time.sleep(min(0.02, remaining))


def _base():
    base = Path(getattr(sys, "_base_executable", None) or sys.executable)
    if os.name == "nt" and base.with_name("pythonw.exe").is_file():
        return str(base.with_name("pythonw.exe"))
    return str(base)


def _run(role):
    if role == "worker":
        args = [VENV, "-I", "-X", "utf8", "-u", ROOT / "scripts" / "service.py", "--seconds", "210"]
        timeout = 3000
    else:
        args = [
            _base(),
            "-I",
            "-S",
            "-X",
            "utf8",
            "-u",
            WATCH,
            "--json",
            "--max-age-seconds",
            "1200",
            "--max-success-age-seconds",
            "10800",
            "--alert-dir",
            DATA / "alerts",
        ]
        timeout = 40
    try:
        with subprocess.Popen(
            args,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as proc:
            try:
                return _collect(proc, role, timeout)
            except (subprocess.TimeoutExpired, OSError):
                proc.kill()
                raise
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 127


def _publish(role, **info):
    try:
        _write(role, **info)
        return True
    except OSError:
        return False


def _marker_alert(marker):
    # Standalone watchdog.py can see a healthy prior worker receipt or no worker
    # file yet. Report the marker independently using its existing daily deduplication.
    write_alert = getattr(_monitor(), "_write_alert", None)
    if write_alert is None:
        return False
    issue = {"code": "marker_" + marker, "message": "无法确认宿主启用标记，已阻止新业务派发"}
    try:
        write_alert(DATA / "alerts", datetime.now(UTC), [issue])
        return True
    except OSError:
        return False


def _can_run(role, marker):
    return marker == "active" or (role == "watchdog" and marker != "paused")


def _dispatch(role, marker, retrying):
    ready = _publish(role, state="checking", retrying=retrying or marker != "active", marker=marker)
    if not ready and role != "watchdog":
        return marker, 125
    # The status write can block on a sharing violation. Recheck before dispatch.
    current = _marker()
    if not _can_run(role, current):
        return current, None
    if current != marker:
        # Only the independent monitor can cross a change in marker health.
        # Its in-flight receipt must not certify an unhealthy host as ready.
        if current == "active":
            _marker_alert(marker)
        else:
            ready = _publish(role, state="checking", retrying=True, marker=current)
        if _pause() == "paused":
            return "paused", None
    return current, _run(role) or (0 if ready else 125)


def serve(role):
    with held(role) as acquired:
        return _poll(role, once=False) if acquired else 0


def _once(role, *, retrying=False):
    return _poll(role, once=True, retrying=retrying)


def _poll(role, *, once, retrying=False):
    target = time.monotonic()
    receipt = None
    reported = None
    logged = None
    while True:
        marker = _marker()
        before = time.monotonic()
        code = None
        if before >= target and _can_run(role, marker):
            marker, code = _dispatch(role, marker, retrying)
        if marker == "paused":
            _publish(role, state="stopped", marker=marker)
            return 0

        if code is not None or reported != marker:
            # A sharing violation may affect only this reader and clear before
            # the next watchdog check. Retain the category, never the file text.
            if marker == "active":
                logged = None
            elif role == "worker" and marker != logged:
                with contextlib.suppress(OSError):
                    _log(role, f"{datetime.now(UTC).isoformat()} marker_{marker}\n".encode("ascii"))
                    logged = marker
            alert_failed = role == "watchdog" and marker != "active" and not _marker_alert(marker)
            if code is not None:
                if alert_failed:
                    code = 2
                elif marker != "active":
                    code = code or 125
                receipt = dict(
                    state="failed" if code else "idle",
                    exit_code=code,
                    marker=marker,
                    at=datetime.now(UTC).isoformat(),
                )
            # A transient fault between runs must not advance the actual receipt's
            # timestamp. If the last check itself failed, wait for a fresh check.
            if receipt and receipt["marker"] == marker:
                state = receipt.copy()
            else:
                state = dict(state="waiting" if marker == "active" else "blocked", marker=marker)
            if alert_failed:
                state["alert_write_failed"] = True
            published = _publish(role, **state)
            reported = marker if published and not alert_failed else None
            if not published and code == 0:
                code = 125

        if once:
            return 125 if code is None else code
        if code is not None:
            retrying = bool(code)
            target = time.monotonic() + 60 if code else before + (180 if role == "worker" else 300)
            continue
        # Poll through failures with the guard held, preserving any existing retry delay.
        time.sleep(min(5, target - before) if before < target else 5)


def launch(role):
    with held(role) as free:
        if not free:
            return True
    args = [_base(), "-I", "-S", "-X", "utf8", str(Path(__file__).resolve()), role]
    kwargs = dict(
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:
            process = subprocess.Popen(
                args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs
            )
        except OSError:
            process = subprocess.Popen(args, creationflags=flags, **kwargs)
    else:
        process = subprocess.Popen(args, start_new_session=True, **kwargs)
    for _ in range(40):
        with held(role) as free:
            if not free:
                return True
        if process.poll() is not None:
            return False
        time.sleep(0.2)
    return False


def _monitor():
    # Also works under -I -S without adding the checkout or CWD to sys.path.
    spec = importlib.util.spec_from_file_location("foresight_watchdog", WATCH)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (ImportError, OSError, SyntaxError):
        return None
    return module


def _status() -> int:
    monitor = _monitor()
    marker = _marker()
    gate = {"enabled": marker == "active", "marker": marker}
    if monitor is None:
        print(
            json.dumps(
                {
                    **gate,
                    "worker": False,
                    "watchdog": False,
                    "issues": [{"code": "watchdog_missing", "message": "无法加载独立巡检程序"}],
                }
            )
        )
        return 1
    desktop = monitor.desktop_state(DATA)
    try:
        with (DATA / "heartbeat.json").open("rb") as f:
            raw = f.read(monitor.MAX_BYTES + 1)
    except OSError:
        raw = b""
    now = datetime.now(UTC)
    metrics = {}
    issues = []
    if desktop:
        issues = monitor.assess_host(DATA, now, include_watchdog=True)
        status = {
            name: not any(item["code"].startswith(name + "_") for item in issues)
            for name in (*ROLES, "supervisor", "web", "verifier")
        }
    else:
        status = {name: monitor.role_ready(DATA, name, now) for name in ROLES}
        issues.extend(
            {"code": name + "_unhealthy", "message": "角色缺少近期有效的执行回执"}
            for name, ready in status.items()
            if not ready
        )
    # Separate process receipts from overall readiness. A working host can
    # report a degraded upstream, which should not look like a dead worker.
    worker_receipt = status["worker"]
    heartbeat = monitor.assess_heartbeat(
        raw, now=now, max_age_seconds=1200, max_success_age_seconds=10800, metrics=metrics
    )
    status["worker"] &= gate["enabled"] and not heartbeat
    disk = monitor.assess_disk(DATA, metrics)
    status["disk_ok"] = not disk
    print(
        json.dumps(
            {
                **gate,
                **status,
                "worker_receipt_ok": worker_receipt,
                "issues": [*issues, *heartbeat, *disk],
                "metrics": metrics,
            }
        )
    )
    return int(not all(status.values()))


def host() -> int:
    """Start the project-local supervisor from a pre-existing interactive-user trigger."""
    node = shutil.which("node")
    script = ROOT / "scripts" / "supervisor.mjs"
    if not node or os.name != "nt" or _marker() == "paused" or not script.is_file():
        return 1
    monitor = _monitor()
    previous = monitor.read_state(DATA, "supervisor").get("at") if monitor else None
    args = [node, str(script), _base()]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    options = dict(
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    try:
        proc = subprocess.Popen(
            args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options
        )
    except OSError:
        proc = subprocess.Popen(args, creationflags=flags, **options)
    if monitor is None:
        return 1  # A broken monitor cannot certify the launch, but should not prevent it.
    # Observe at least two full ticks if a reader briefly holds the status file.
    # A stale owner's previous receipt is never accepted.
    for _ in range(48):
        code = proc.poll()
        if code not in (None, 0):
            return 1
        state = monitor.read_state(DATA, "supervisor")
        # A duplicate launcher can exit 0 on mutex contention. Require a new tick
        # from the actual owner instead of accepting a prior owner's file mtime.
        if (
            state.get("at") != previous
            and (code == 0 or state.get("pid") == proc.pid)
            and monitor.supervisor_ready(state, datetime.now(UTC))
            and _enabled()
        ):
            return 0
        time.sleep(0.25)
    return 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action",
        choices=[
            *ROLES,
            "once-worker",
            "once-watchdog",
            "enable",
            "host",
            "ensure",
            "stop",
            "status",
        ],
    )
    a = p.parse_args(argv)
    if a.action == "status":
        return _status()
    os.chdir(ROOT)
    DATA.mkdir(parents=True, exist_ok=True)
    if a.action in ROLES:
        return serve(a.action)
    if a.action.startswith("once-"):
        role = a.action.removeprefix("once-")
        with held(role) as acquired:
            if not acquired:
                return 0 if _marker() in ("active", "paused") else 125
            return _once(role)
    if a.action == "stop":
        # Keep the protocol marker so the retired scheduled paths cannot spring back to life.
        PAUSE.write_text(datetime.now(UTC).isoformat(), encoding="ascii")
        return 0
    if a.action == "enable":
        if not VENV.is_file() or not (DATA / "heartbeat.json").is_file():
            raise RuntimeError("Run a successful cycle before enabling the resident")
        ACTIVE.write_text("prospective-1\n", encoding="ascii")
        PAUSE.unlink(missing_ok=True)
    if os.name == "nt" and a.action in ("host", "enable", "ensure"):
        return host()
    if _marker() == "paused":
        return 1
    status = {role: launch(role) for role in ROLES}
    print(json.dumps(status))
    return int(not (all(status.values()) and _enabled()))


if __name__ == "__main__":
    raise SystemExit(main())
