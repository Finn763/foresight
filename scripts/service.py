"""Private wake-up handler. Both one-shot Task Scheduler and foreground service modes use this path."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path.cwd() if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(ROOT / "scripts"))


def postgres(home: Path) -> None:
    if os.name == "nt" and (home / "private" / "cluster.port").exists():
        from predictor.ops.lock import LockWaitTimeout, wait_acquire

        # A cold boot starts both roles together. Share only the short pg_ctl
        # section, never the cycle lock or any work that follows database startup.
        try:
            with wait_acquire(
                home / "private" / "cluster-start.lock",
                timeout_seconds=85,
                poll_seconds=0.25,
                stale_seconds=120,
                caller="private postgres",
            ):
                _start_postgres(home)
        except LockWaitTimeout:
            # This timeout is a database incident, not a successful competing cycle.
            raise RuntimeError("等待专用 PostgreSQL 启动超时") from None


def _start_postgres(home: Path) -> None:
    if getattr(sys, "frozen", False):
        import private_postgres

        code = private_postgres.run("start", home, 58765)
    else:
        code = subprocess.run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                str(ROOT / "scripts" / "private_postgres.py"),
                "start",
                "--home",
                str(home),
            ],
            stdin=subprocess.DEVNULL,
            timeout=85,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).returncode
    if code:
        raise RuntimeError("无法恢复专用 PostgreSQL")


def wake(*, seconds=240, limit=26, ensure_web=True, new=True, urgent=False) -> dict:
    from predictor.nextgen.common import Config
    from predictor.nextgen.db import Ledger
    from predictor.nextgen.operations import cycle
    from predictor.ops.lock import LockWaitTimeout, wait_acquire

    config = Config()
    if (config.home / "paused").exists():
        return {"paused": True, "jobs": []}
    marker = config.home / "active-protocol"
    if marker.exists() or marker.is_symlink():
        from predictor.ops.cutover import valid

        if not valid(marker):
            raise RuntimeError("部署标记异常")
    try:
        lock = "urgent.lock" if urgent else "cycle.lock"
        with wait_acquire(
            config.home / lock, timeout_seconds=1, poll_seconds=0.5, caller="foresight"
        ):
            if config.database_url is None:
                postgres(config.home)
            if urgent:
                from predictor.nextgen.operations import urgent_cycle

                return urgent_cycle(Ledger(config), limit=limit, seconds=seconds)
            web = None
            if ensure_web and os.name == "nt":
                import ensure_dashboard

                web = ensure_dashboard.ensure()
            result = cycle(Ledger(config), new=new, seconds=seconds, limit=limit)
            return {**result, "dashboard_rc": web}
    except LockWaitTimeout:
        return {"already_running": True}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--serve", action="store_true", help="持续运行，默认仅执行一次")
    p.add_argument("--interval", type=int, default=300)
    p.add_argument("--no-dashboard", action="store_true")
    p.add_argument("--urgent", action="store_true", help="仅核对到期真值和冻结后的同期报价")
    p.add_argument("--existing", action="store_true")
    p.add_argument("--limit", type=int, default=26)
    p.add_argument("--seconds", type=int, default=240)
    a = p.parse_args(argv)
    if not 30 <= a.interval <= 3600 or a.limit < 1 or a.seconds < 1:
        p.error("interval 30–3600, limit and seconds > 0")
    os.chdir(ROOT)
    while True:
        began = time.monotonic()
        try:
            result = wake(
                seconds=a.seconds,
                limit=a.limit,
                ensure_web=not a.no_dashboard,
                new=not a.existing,
                urgent=a.urgent,
            )
            rc = int(
                bool(result.get("dashboard_rc"))
                or any(j["status"] in ("retry", "failed") for j in result.get("jobs", []))
            )
        except Exception as exc:
            result = {"failure": type(exc).__name__, "at": datetime.now(UTC).isoformat()}
            rc = 1
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if not a.serve:
            return rc
        time.sleep(max(10, a.interval - (time.monotonic() - began)))


if __name__ == "__main__":
    raise SystemExit(main())
