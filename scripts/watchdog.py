"""可单文件复制到另一台机器。用独立 Python -I -S 执行，一次检查后退出。"""

import argparse
import hashlib
import http.client
import json
import math
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent if SCRIPT_DIR.name == "scripts" else SCRIPT_DIR
DEFAULT_PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
MAX_BYTES = 64 * 1024
MIN_FREE_BYTES = 1024**3
CHECK_SECONDS = {"worker": 3000, "verifier": 180, "watchdog": 60}
EXPORT_NAME = re.compile(r"foresight-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{32}\.(zip|duckdb)")
MODULES = (
    "pydantic_settings",
    "httpx",
    "duckdb",
    "fastapi",
    "uvicorn",
    "psycopg",
    "tzdata",
    "defusedxml",
    "xlrd",
    "predictor.nextgen",
)
# 实际 import 会执行模块初始化，可检测损坏的二进制扩展。只回传模块名，不输出异常内容。
_IMPORT_CHECK = """
import importlib, json, sys
bad = []
for name in sys.argv[1:]:
    try:
        importlib.import_module(name)
    except Exception:
        bad.append(name)
print(json.dumps({"failed": bad, "python": (3, 12) <= sys.version_info[:2] < (3, 14)}))
"""


def _issue(code: str, message: str) -> dict:
    return {"code": code, "message": message}


def check_dependencies(python: Path, timeout: float) -> list[dict]:
    """子进程与 watchdog 的 sys.path 隔离，主环境错误不会阻止巡检。"""
    try:
        if not python.is_file():
            return [_issue("python_missing", "缺少主环境 Python，请检查 .venv 和解释器路径")]
        proc = subprocess.run(
            [str(python.absolute()), "-I", "-B", "-X", "utf8", "-c", _IMPORT_CHECK, *MODULES],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=timeout,
        )
        if proc.returncode:
            return [_issue("dependency_failed", f"主环境 Python 导入探测退出码 {proc.returncode}")]
        result = json.loads(proc.stdout)
        if not isinstance(result, dict) or not isinstance(result.get("failed"), list):
            raise ValueError
        if result.get("python") is not True:
            return [_issue("python_version", "主环境 Python 需符合项目版本范围 3.12–3.13")]
        failed = result["failed"]
        if any(name not in MODULES for name in failed):
            raise ValueError
        if failed:
            return [_issue("dependency_failed", "主环境无法导入 " + "、".join(failed))]
        return []
    except subprocess.TimeoutExpired:
        return [_issue("dependency_timeout", "主环境 Python 导入超时")]
    except (OSError, ValueError, RecursionError):
        return [_issue("dependency_failed", "主环境 Python 启动失败或未返回有效导入结果")]


def _read(path: Path, url: str | None, timeout: float) -> bytes:
    if url is None:
        with path.open("rb") as stream:
            return stream.read(MAX_BYTES + 1)
    parsed = urlsplit(url)
    # 私网按指定地址直连，不使用代理、不跟随重定向、不转发凭证。
    client = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = client(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request("GET", parsed.path or "/", headers={"Cache-Control": "no-cache"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise OSError("HTTP status")
            return response.read(MAX_BYTES + 1)
    finally:
        conn.close()


def _bounded(timeout: float, probe, *args):
    """给每组只读探测设总时限。慢响应或失联的卷不能阻塞告警。"""
    results = queue.Queue(maxsize=1)

    def read_once():
        try:
            results.put(probe(*args))
        except Exception as exc:
            results.put(exc)

    threading.Thread(target=read_once, daemon=True).start()
    try:
        data = results.get(timeout=timeout)
    except queue.Empty:
        raise TimeoutError from None
    if isinstance(data, Exception):
        raise data
    return data


def _fetch(path: Path, url: str | None, timeout: float) -> bytes:
    return _bounded(timeout, _read, path, url, timeout)


def _timestamp(value) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError
    return stamp.astimezone(UTC)


def _unique_object(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _reject_constant(value: str):
    raise ValueError("非有限 JSON 数值")


def _object(raw: bytes) -> dict:
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise ValueError
    obj = json.loads(
        raw.decode("utf-8-sig"), object_pairs_hook=_unique_object, parse_constant=_reject_constant
    )
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def read_state(home: Path, name: str) -> dict:
    """Only fixed local filenames. A missing or garbled status is never evidence of health."""
    try:
        path = home / (name + ".json")
        if not stat.S_ISREG(path.lstat().st_mode):
            return {}
        with path.open("rb") as stream:
            return _object(stream.read(MAX_BYTES + 1))
    except (OSError, ValueError, RecursionError, OverflowError):
        return {}


def _recent(state: dict, now: datetime, seconds: int, field="at") -> bool:
    try:
        return 0 <= (now - _timestamp(state.get(field))).total_seconds() <= seconds
    except (ValueError, OverflowError):
        return False


def _alive(pid) -> bool:
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        return False
    if os.name == "nt":
        # os.kill(pid, 0) can terminate a Windows process. Wait on a read-only handle.
        import ctypes

        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x100000, False, pid))  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def supervisor_ready(state: dict, now: datetime) -> bool:
    return (
        state.get("running") is True
        and _recent(state, now, 30)
        and _alive(state.get("pid"))
        and state.get("faults", []) == []
    )


def role_ready(home: Path, name: str, now: datetime) -> bool:
    state = read_state(home, name)
    if state.get("state") == "checking":
        return (
            _recent(state, now, CHECK_SECONDS[name])
            and _alive(state.get("pid"))
            and not state.get("retrying")
        )
    return (
        state.get("state") == "idle"
        and type(state.get("exit_code")) is int
        and state["exit_code"] == 0
        and _recent(state, now, 180 if name == "verifier" else 420)
    )


def _web_ready(home: Path, now: datetime, version: str | None, *, health="ok") -> bool:
    state = read_state(home, "web")
    try:
        with (home / "dashboard.port").open("rb") as f:
            raw = f.read(32)
            if len(raw) == 32:
                return False
            port = int(raw)
    except (OSError, ValueError):
        return False
    return (
        state.get("state") == "running"
        and state.get("health") == health
        and state.get("version") == version
        and ("pid" not in state or _alive(state["pid"]))
        and port in (8765, 18765, 28765)
        and type(state.get("port")) is int
        and state.get("port") == port
        and _recent(state, now, 30)
    )


def desktop_state(home: Path) -> bool:
    # Worker and watchdog are also used without Node. Only Node writes these three.
    return any((home / name).exists() for name in ("supervisor.json", "web.json", "verifier.json"))


def assess_host(home: Path, now: datetime, *, include_watchdog: bool) -> list[dict]:
    """Check desktop roles independently. Never let a watchdog certify its own exit."""
    issues = []
    supervisor = read_state(home, "supervisor")
    if not supervisor_ready(supervisor, now):
        issues.append(
            _issue("supervisor_unhealthy", "监管进程失联或报告运行时、日志或状态写入故障")
        )
    for role, label in (("worker", "主循环"), ("verifier", "紧急核验"), ("watchdog", "巡检")):
        if role == "watchdog" and not include_watchdog:
            continue
        if not role_ready(home, role, now):
            message = label + "进程失败、超时或状态无效"
            if role == "watchdog":
                prior = read_state(home, role)
                if (
                    prior.get("state") == "failed"
                    and type(prior.get("exit_code")) is int
                    and prior["exit_code"] == 1
                    and _recent(prior, now, 420)
                ):
                    message = "上次独立巡检已报告异常，请核对具体告警"
            issues.append(_issue(role + "_unhealthy", message))
    if not _web_ready(home, now, supervisor.get("version")):
        message = (
            "看板已响应，业务健康检查报告降级"
            if _web_ready(home, now, supervisor.get("version"), health="degraded")
            else "看板探测失败或进程、版本、端口记录不一致"
        )
        issues.append(_issue("web_unhealthy", message))
    # A busy cycle lock can return exit 0 without a verifier round actually finishing.
    cycle = read_state(home, "verifier-cycle")
    jobs = cycle.get("jobs")
    if not isinstance(jobs, list) or not isinstance(cycle.get("finished_at"), str):
        issues.append(_issue("verifier_invalid", "紧急核验回执缺失或无效"))
    elif not _recent(cycle, now, 300, "finished_at"):
        issues.append(_issue("verifier_stale", "紧急核验回执超过 300 秒或时间异常"))
    elif any(
        not isinstance(job, dict)
        or job.get("kind") not in ("resolve", "quote")
        or job.get("status") not in ("done", "skipped")
        for job in jobs
    ):
        issues.append(_issue("verifier_failed", "紧急核验有未完成任务或异常回执"))
    return issues


def _exports(directory: Path, suffix: str) -> tuple[int, int, int]:
    """Sizes only, never open an archive or follow an alias to a different directory."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return 0, 0, 0
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OSError("non-local export directory")
    count = total = largest = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            match = EXPORT_NAME.fullmatch(entry.name)
            if not match or match[1] != suffix:
                continue
            try:
                item = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue  # A verified backup may have just rotated out.
            if stat.S_ISREG(item.st_mode):
                count += 1
                total += item.st_size
                largest = max(largest, item.st_size)
    return count, total, largest


def assess_disk(home: Path, metrics: dict) -> list[dict]:
    try:
        free = shutil.disk_usage(home).free
    except OSError:
        return [_issue("disk_unavailable", "无法读取数据卷可用空间")]
    metrics["disk_free_bytes"] = free
    issues = []
    reserve = MIN_FREE_BYTES
    for folder, suffix in (("analytics", "duckdb"), ("backups", "zip")):
        try:
            count, total, largest = _exports(home / folder, suffix)
        except OSError:
            issues.append(_issue(folder + "_unavailable", "无法统计本机导出目录，请检查路径和权限"))
            continue
        metrics[folder + "_files"] = count
        metrics[folder + "_bytes"] = total
        reserve += largest
    metrics["disk_reserve_bytes"] = reserve
    if free < reserve:
        issues.append(_issue("disk_low", f"数据卷仅余 {free // 2**20} MiB，低于导出和日志预警线"))
    return issues


def _local_checks(home: Path, args) -> tuple[list[dict], dict]:
    # Return an isolated result so a late I/O completion cannot mutate an issued report.
    issues = []
    metrics = {}
    storage = args.storage_dir
    if args.heartbeat is None:
        now = datetime.now(UTC)
        desktop = args.check_host or desktop_state(home)
        if desktop:
            issues.extend(assess_host(home, now, include_watchdog=not args.check_host))
        elif (home / "worker.json").exists() and not role_ready(home, "worker", now):
            issues.append(_issue("worker_unhealthy", "主循环进程失败、超时或状态无效"))
        if desktop or (home / "active-protocol").exists():
            storage = storage or home
    if storage is not None:
        issues.extend(assess_disk(storage, metrics))
    return issues, metrics


def assess_heartbeat(
    raw: bytes,
    *,
    now: datetime,
    max_age_seconds: float,
    max_success_age_seconds: float,
    metrics: dict | None = None,
) -> list[dict]:
    """只读取约定的信号，绝不把原始心跳、异常栈、私有 URL 或 details 回显到告警。"""
    if now.utcoffset() != timedelta(0):
        raise ValueError("检查时间必须为 UTC")
    try:
        data = _object(raw)
        updated = _timestamp(data["updated_at"])
        success = None if data["last_success_at"] is None else _timestamp(data["last_success_at"])
        failed = data["failed_jobs"]
        status = data["status"]
        details = data["details"]
        if type(failed) is not int or failed < 0:
            raise ValueError
        if not isinstance(status, str) or not isinstance(details, dict):
            raise ValueError
    except (ValueError, KeyError, RecursionError, OverflowError):
        return [_issue("heartbeat_invalid", "心跳格式异常，请检查必填字段、UTC 时间和文件完整性")]

    issues = []
    age = (now - updated).total_seconds()
    if metrics is not None:
        metrics.update(
            age_seconds=int(age),
            success_age_seconds=int((now - success).total_seconds()) if success else None,
            failed_jobs=failed,
        )
    if age > max_age_seconds:
        issues.append(_issue("heartbeat_stale", f"心跳已中断 {int(age)} 秒，检查主机与调度进程"))
    if age < -60 or (success and (success > updated or success > now + timedelta(seconds=60))):
        issues.append(_issue("clock_skew", "心跳时钟超前或成功时间晚于心跳，请检查时钟和写入顺序"))
    if success is None:
        issues.append(_issue("no_success", "尚无成功任务，检查工作进程和队列"))
    elif (elapsed := (now - success).total_seconds()) > max_success_age_seconds:
        issues.append(_issue("success_stale", f"已连续 {int(elapsed)} 秒无成功任务"))
    # Mirror the blocking counters in jobs.progress, never copy arbitrary details.
    fields = {
        "no_source_checks": "尚无官方或一手来源核查记录",
        "source_clock_error": "来源核查时间晚于系统时钟",
        "source_checks_overdue": "已连续 26 小时没有新的来源核查",
        "business_inactive": "近三小时无有效业务成功记录",
        "calendar_errors": "官方日历未更新",
        "calendar_crosscheck_errors": "独立日期核对源异常",
        "calendar_holds": "有证据提示首发日期冲突",
        "rotation_skipped": "备份或分析快照轮转异常",
        "stale_exports": "超过 26 小时未完成备份或分析快照",
        "missing_exports": "当前目录缺少已完成的备份或分析快照",
        "stalled": "任务连续重试",
        "overdue": "任务逾期",
        "missing_studies": "应研究未研究",
        "missing_settlements": "应核验未核验",
        "invalid_settlements": "核验持续缺少合格来源",
        "stale_sources": "过期来源",
        "critical": "关键告警",
    }
    causes = [
        f"{label} {details[key]} 项"
        if type(details[key]) is int and 0 < details[key] <= 10_000_000
        else label + "计数异常"
        for key, label in fields.items()
        if key in details and (type(details[key]) is not int or details[key] != 0)
    ]
    if causes or status.lower() not in {"ok", "healthy", "running", "success", "idle"}:
        issues.append(_issue("unhealthy", "，".join(causes) or "主系统报告异常或未知状态"))
    if failed:
        issues.append(_issue("failed_jobs", f"仍有 {failed} 个失败任务，请核查队列"))
    if details.get("dependencies_ok", True) is not True:
        issues.append(_issue("dependency_failed", "主系统报告依赖异常"))
    return issues


def _write_alert(directory: Path, now: datetime, issues: list[dict]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    # A persistent calendar warning must not swallow a newly missing backup.
    # Keep changing counts together, but preserve distinct causes for review.
    classes = set()
    for item in issues:
        category = item["code"]
        if category == "unhealthy":
            category += "/" + re.sub(r" [0-9]+ 项", "", item["message"])
        classes.add(category)
    signature = "|".join(sorted(classes))
    tag = hashlib.sha256(signature.encode()).hexdigest()[:12]
    name = f"alert-{now:%Y%m%d-%H%M%S}-watchdog-{tag}.md"
    # 已确认的 *.ack.md 不合并，同日同类故障刷新上次检出时间。
    path = next(directory.glob(f"alert-{now:%Y%m%d}-*-watchdog-{tag}.md"), directory / name)
    if path.with_suffix(".ack.md").exists():
        # A new incident can arrive in the same second as an acknowledgement.
        from uuid import uuid4

        path = directory / f"alert-{now:%Y%m%d-%H%M%S%f}-{uuid4().hex[:8]}-watchdog-{tag}.md"
    lines = ["# Foresight 独立巡检告警", "", f"检出时间：{now.isoformat()}", "", "## 告警", ""]
    lines.extend(f"- [{item['code']}] {item['message']}" for item in issues)
    f = tempfile.NamedTemporaryFile("w", dir=directory, delete=False, encoding="utf-8")
    tmp = Path(f.name)
    try:
        with f:
            f.write("\n".join(lines) + "\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _positive(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("必须是有限正数")
    return number


def _url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        loopback = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
        if (
            (parsed.scheme == "https" or loopback)
            and parsed.hostname
            and parsed.port != 0
            and parsed.username is None
            and not parsed.query
            and not parsed.fragment
            and value.isascii()
        ):
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("请使用不含凭证和查询参数的 HTTPS 地址，HTTP 仅限本机")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--heartbeat", type=Path, help="指定独立心跳文件，不探测相邻的宿主状态")
    source.add_argument("--url", type=_url, help="另机探测心跳 JSON，默认跳过本地依赖检查")
    source.add_argument(
        "--check-host", action="store_true", help="由 Windows 监管进程执行本机联合巡检"
    )
    deps = parser.add_mutually_exclusive_group()
    deps.add_argument("--python", type=Path, help="待检主环境 Python，默认项目 .venv")
    deps.add_argument("--skip-deps", action="store_true", help="跳过本机主环境导入检查")
    parser.add_argument("--storage-dir", type=Path, help="显式检查本地数据卷和默认导出目录")
    parser.add_argument("--alert-dir", type=Path, default=ROOT / "data/alerts")
    parser.add_argument("--timeout", type=_positive, default=10, help="每项探测超时秒数")
    parser.add_argument(
        "--max-age-seconds", type=_positive, default=4500, help="心跳过期限额，默认 75 分钟"
    )
    parser.add_argument(
        "--max-success-age-seconds",
        type=_positive,
        default=26 * 3600,
        help="最后成功过期限额，默认 26 小时",
    )
    parser.add_argument("--json", action="store_true", help="输出一行 JSON")
    args = parser.parse_args(argv)
    if args.timeout > 3600:
        parser.error("单项探测超时不得超过一小时")
    if args.url and args.storage_dir:
        parser.error("远程 URL 巡检不能同时检查本机数据卷")

    metrics = {}
    skip = args.skip_deps or (args.url is not None and args.python is None)
    issues = [] if skip else check_dependencies(args.python or DEFAULT_PYTHON, args.timeout)
    dependencies = "skipped" if skip else ("error" if issues else "ok")
    home = ROOT / "data/nextgen"
    local = args.url is None and (args.heartbeat is None or args.storage_dir is not None)
    try:
        data = _fetch(args.heartbeat or home / "heartbeat.json", args.url, args.timeout)
    except FileNotFoundError:
        issues.append(_issue("heartbeat_missing", "未找到心跳，请检查调度是否启动及心跳路径"))
    except TimeoutError:
        issues.append(_issue("heartbeat_timeout", "心跳读取超时，检查主机、网络或共享盘"))
        local = False  # Do not re-enter a volume that already missed its deadline.
    except (OSError, http.client.HTTPException, ValueError):
        issues.append(_issue("heartbeat_unreachable", "心跳不可读取，检查主机、网络、证书和权限"))
    else:
        issues.extend(
            assess_heartbeat(
                data,
                now=datetime.now(UTC),
                max_age_seconds=args.max_age_seconds,
                max_success_age_seconds=args.max_success_age_seconds,
                metrics=metrics,
            )
        )

    if local:
        try:
            local_issues, local_metrics = _bounded(args.timeout, _local_checks, home, args)
        except TimeoutError:
            issues.append(_issue("host_timeout", "宿主状态或磁盘统计超时"))
        except OSError:
            issues.append(_issue("host_unavailable", "无法读取宿主状态或磁盘统计"))
        else:
            issues.extend(local_issues)
            metrics.update(local_metrics)
    now = datetime.now(UTC)
    rc = 0
    if issues:
        rc = 1
        try:
            _write_alert(args.alert_dir, now, issues)
        except OSError:
            issues.append(_issue("alert_write_failed", "无法写入本地告警，请检查空间和写权限"))
            rc = 2
    if args.json:
        print(
            json.dumps(
                {
                    "checked_at": now.isoformat(),
                    "status": "error" if issues else "ok",
                    "dependencies": dependencies,
                    "issues": issues,
                    **metrics,
                }
            )
        )
    elif issues:
        for item in issues:
            print(f"[{item['code']}] {item['message']}", file=sys.stderr)
    else:
        print(f"巡检正常 {now.isoformat()}，主环境依赖检查 {dependencies}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
