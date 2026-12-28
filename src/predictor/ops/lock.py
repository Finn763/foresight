"""旧轮次共用进程锁。保留 pid|unix_ts 标记，用操作系统文件锁串行化接管和释放。"""

import errno
import math
import os
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path


def pid_alive(pid: int) -> bool:
    """Windows 进程存活检查：OpenProcess 成功 ≠ 存活——被终止进程的对象在父链
    （venv stub / uv）句柄释放前仍可打开（实测 exitcode=15 已死但 handle 可开），
    GetExitCodeProcess 的 STILL_ACTIVE(259) 才是权威判据。

    brief 原写法 `os.path.exists(pid)` 在 Windows 上是检查"名为 pid 的文件"恒 False
    （锁永不生效），落地改用 GetExitCodeProcess：259=存活；已终止（含原生崩溃
    0xc0000005 后被父链收割）→ 接管，不等 6h stale。
    """
    if not 0 < pid <= 2**31 - 1:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False
    import ctypes

    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return k32.GetLastError() != 87  # 87=无此 pid（已死）；权限等 → 保守按存活
    code = ctypes.c_ulong()
    ok = k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
    k32.CloseHandle(ctypes.c_void_p(h))
    if not ok:
        return True  # 拿不到退出码 → 保守按存活（宁可拒绝也不双跑）
    return code.value == 259


def _marker_state(lock_path: Path, *, stale_seconds: int) -> str:
    """锁文件状态判定，返回 "none"/"active"/"stale"。

    锁文件格式 `pid|unix_ts`；判定规则与 acquire_lock 的接管判定严格一致：
    - 文件不存在 → "none"
    - 内容损坏/无法解析 pid|ts → "stale"
    - 时间戳超龄（age >= stale_seconds）→ "stale"
    - 持锁进程已死 → "stale"
    - 其余（未超龄且进程存活）→ "active"
    """
    if not lock_path.exists():
        return "none"
    try:
        pid, ts = lock_path.read_text(encoding="utf-8").strip().split("|")
        pid = int(pid)
        age = time.time() - float(ts)
    except (ValueError, OSError):
        return "stale"  # 锁内容损坏/时间戳不可解析 → 视为 stale，接管
    if not math.isfinite(age) or age >= stale_seconds:
        return "stale"
    if not pid_alive(pid):
        return "stale"
    return "active"


def _lock_holder(lock_path: Path) -> str:
    try:
        return str(int(lock_path.read_text(encoding="utf-8").split("|", 1)[0]))
    except (OSError, ValueError):
        return "未知"


def _release_marker(lock_path: Path, token: str) -> None:
    """A competing Windows reader may briefly deny deletion of the PID marker."""
    for attempt in range(6):
        try:
            # A different token is not ours to release, even after a sharing violation.
            if lock_path.read_text(encoding="utf-8") == token:
                lock_path.unlink(missing_ok=True)
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                raise
            time.sleep(0.025 * 2**attempt)


def _lock_guard(file) -> None:
    """文件关闭或进程崩溃时由内核释放。guard 不删除，避免新旧句柄指向不同文件。"""
    if os.name == "nt":
        import msvcrt

        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def lock_state(lock_path: Path, *, stale_seconds: int = 6 * 3600) -> str:
    """供备份和健康页只读探测。即使标记被覆盖或过期，内核锁持有期间仍为 active。"""
    state = _marker_state(lock_path, stale_seconds=stale_seconds)
    if state == "active":
        return state
    try:
        with lock_path.with_name(lock_path.name + ".guard").open("r+b") as guard:
            _lock_guard(guard)
    except FileNotFoundError:
        pass  # 兼容旧锁
    except OSError:
        return "active"  # 文件占用或无权验证时不要复制可能正在写入的数据库
    return state


@contextmanager
def acquire_lock(lock_path: Path, *, stale_seconds: int = 6 * 3600, caller: str = "evolve"):
    """互斥覆盖判定、写标记、执行业务和清理，兼容旧的 SystemExit 拒绝契约。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.with_name(lock_path.name + ".guard").open("a+b") as guard:
        try:
            _lock_guard(guard)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise SystemExit(f"{caller} 已在运行 (pid {_lock_holder(lock_path)})") from None
        if _marker_state(lock_path, stale_seconds=stale_seconds) == "active":
            raise SystemExit(f"{caller} 已在运行 (pid {_lock_holder(lock_path)})")
        token = f"{os.getpid()}|{time.time()}"
        lock_path.write_text(token, encoding="utf-8")
        try:
            yield True
        finally:
            _release_marker(lock_path, token)


class LockWaitTimeout(Exception):
    """排队等锁超时。"""


@contextmanager
def wait_acquire(
    lock_path: Path,
    *,
    timeout_seconds: float,
    poll_seconds: float = 20.0,
    stale_seconds: int = 6 * 3600,
    caller: str = "wait",
):
    """用单调时钟限制等待时间。只重试入场竞争，业务的 SystemExit 原样传播。"""
    if (
        not math.isfinite(timeout_seconds)
        or timeout_seconds < 0
        or not math.isfinite(poll_seconds)
        or poll_seconds <= 0
    ):
        raise ValueError("等锁时限必须非负，轮询间隔必须为正数")
    deadline = time.monotonic() + timeout_seconds
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(
                    acquire_lock(lock_path, stale_seconds=stale_seconds, caller=caller)
                )
                break
            except SystemExit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockWaitTimeout(
                        f"{caller} 等锁超时（{timeout_seconds:g}s），持有者 pid {_lock_holder(lock_path)}"
                    ) from None
                time.sleep(min(poll_seconds, remaining))
        yield True
