"""无窗口运行项目脚本，保留 pythonw run_silent.py target.py [log] [args...] 入口。

相对路径基于项目根。宿主只负责启动、重定向、记录退出码，业务代码只在项目
虚拟环境中执行。独立 watchdog 例外，它必须能诊断主环境自身的故障。
"""

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

LOG_MAX_BYTES = 1024 * 1024  # 日志轮转上限：超过后原文件改 .1 后缀重开（评审 §3.6）


def rotate_log_if_needed(log_path: Path, max_bytes: int = LOG_MAX_BYTES) -> bool:
    """日志超限轮转：原文件改名 .1（丢弃旧的 .1），随后按 append 语义重开新文件。

    轮转失败（文件被其他进程占用等）静默返回 False——宁可继续 append 原文件，
    也不阻断定时任务本身。返回值供测试断言。
    """
    try:
        size = log_path.stat().st_size
    except OSError:
        return False
    if size < max_bytes:
        return False
    rotated = log_path.with_name(log_path.name + ".1")
    try:
        log_path.replace(rotated)
    except OSError:
        return False
    return True


# -I 隔离宿主的 PYTHONPATH、用户包和当前目录，仅为旧脚本补回可信的源码路径。
# 解释器自行处理虚拟环境、二进制依赖和 .pth，无须移植其他版本的 site-packages。
_BOOTSTRAP = """
import runpy, sys
from pathlib import Path
root = Path.cwd()
if Path(sys.prefix).resolve() != (root / ".venv").resolve():
    sys.exit("主 Python 未加载项目 .venv，拒绝执行")
sys.argv = sys.argv[1:]
sys.path[:0] = [str(root / "src"), str(root), str(Path(sys.argv[0]).parent)]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("用法 run_silent.py target.py [log] [args...]", file=sys.stderr)
        return 2
    target = (ROOT / args[0]).resolve()
    log_path = (ROOT / args[1]).resolve() if len(args) >= 2 else target.with_suffix(".out.log")
    active = ROOT / "data" / "nextgen" / "active-protocol"
    if target.parent == ROOT / "scripts" and (active.exists() or active.is_symlink()):
        from predictor.ops.cutover import require_scratch, valid

        if not valid(active):
            return 2
        extra = args[2:]
        if (active.parent / "paused").exists() and target.name not in (
            "watchdog.py",
            "health_check.py",
        ):
            return 0
        scratch = False
        if "--db" in extra and extra.index("--db") + 1 < len(extra):
            value = extra[extra.index("--db") + 1]
        else:
            value = next((v.split("=", 1)[1] for v in extra if v.startswith("--db=")), None)
        if value:
            try:
                require_scratch(ROOT / value, root=ROOT)
                scratch = True
            except PermissionError:
                pass
        old = target.name.casefold()
        safe = scratch and (
            (old == "evolve.py" and extra[:1] == ["resolve"])
            or (old == "health_check.py" and {"--no-probe", "--no-notify"} <= set(extra))
        )
        business = {
            "agent_daily.py",
            "autopick.py",
            "autopick_ingest.py",
            "daily.py",
            "evolve.py",
            "schedule_questions.py",
        }
        retired = {
            "pm_fetch.py",
            "pm_resolve.py",
            "backup_db.py",
            "health_check.py",
            "fb_submit.py",
            "agent_smoke.py",
            "truthset_replay.py",
            "predict_cli.py",
            "resolve.py",
            "backlog_b_review.py",
            "pilot_b_resolve.py",
        }
        if not safe and old in business | retired and "--dry-run" in extra:
            return 0
        if not safe and old in business:
            target = ROOT / "scripts" / "resident.py"
            args = [str(target), str(log_path), "host" if os.name == "nt" else "ensure"]
        elif not safe and old in retired:
            # Retired triggers do not read user model credentials or reopen the DuckDB archive.
            target = ROOT / "scripts" / "watchdog.py"
            args = [
                str(target),
                str(log_path),
                "--json",
                "--alert-dir",
                str(active.parent / "alerts"),
            ]
    if target == log_path:
        return 2
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotate_log_if_needed(log_path)
    with log_path.open("a", buffering=1, encoding="utf-8", errors="replace") as log:
        print(f"\n===== run_silent {datetime.now(UTC).isoformat()} → {target.name} =====", file=log)
        if not target.is_file():
            print(f"找不到目标脚本 {target}", file=log)
            return 2
        if target in (ROOT / "scripts/watchdog.py", ROOT / "scripts/resident.py"):
            command = [sys.executable, "-I", "-S", "-X", "utf8", "-u"]
        else:
            if not PYTHON.is_file() or not (ROOT / ".venv/pyvenv.cfg").is_file():
                print(
                    f"项目 .venv 不完整，缺少 {PYTHON} 或 pyvenv.cfg，请检查 uv sync --locked",
                    file=log,
                )
                return 1
            command = [str(PYTHON), "-I", "-X", "utf8", "-u", "-c", _BOOTSTRAP]
        try:
            result = subprocess.run(
                [*command, str(target), *args[2:]],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            print(f"启动失败 {type(exc).__name__} errno={exc.errno}", file=log)
            return 1
        print(f"===== 结束 {datetime.now(UTC).isoformat()} rc={result.returncode} =====", file=log)
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
