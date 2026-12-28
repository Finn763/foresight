"""只读检查本机监听、两种健康信号及紧急队列。只输出稳定的错误码。"""

import http.client
import json
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

BASIC = "/api/health"
HEALTH = "/api/v2/health"
VERIFIER = Path("/var/lib/foresight/nextgen/verifier-cycle.json")
MAX_BYTES = 512 * 1024


def read_json(stream):
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        return {}
    obj = json.loads(data)
    return obj if isinstance(obj, dict) else {}


def fetch(path):
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", 8765, timeout=8)) as conn:
            conn.request("GET", path, headers={"Cache-Control": "no-cache"})
            with conn.getresponse() as response:
                if response.status != 200:
                    return {}
                if path == BASIC and response.getheader("X-Foresight") != "private-v2":
                    return {}
                return read_json(response)
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        return {}


def loopback_only():
    try:
        result = subprocess.run(
            ["ss", "-H", "-ltn", "sport = :8765"],
            capture_output=True,
            timeout=5,
            check=True,
            text=True,
        )
        return [line.split()[3] for line in result.stdout.splitlines()] == ["127.0.0.1:8765"]
    except (OSError, subprocess.SubprocessError, IndexError, UnicodeError):
        return False


def assess(basic, health, verifier, now):
    faults = []
    if basic.get("status") != "ok":
        faults.append("DASHBOARD_DEGRADED")
    if health.get("database") != "PostgreSQL":
        faults.append("DATABASE_INVALID")
    age = health.get("age_seconds")
    if health.get("status") != "ok" or type(age) not in (int, float) or not 0 <= age < 1200:
        faults.append("HEALTH_DEGRADED")
    for key in ("cap", "month_cap"):
        if type(health.get(key)) not in (int, float) or health[key] != 0:
            faults.append("BUDGET_INVALID")
            break
    if health.get("blocked") is not False or health.get("recovery_blocked") is not False:
        faults.append("COST_REVIEW_REQUIRED")
    try:
        finished = datetime.fromisoformat(verifier["finished_at"])
        if finished.utcoffset() != timedelta(0) or not 0 <= (now - finished).total_seconds() <= 300:
            faults.append("VERIFIER_STALE")
    except (KeyError, TypeError, ValueError, OverflowError):
        faults.append("VERIFIER_MISSING_OR_INVALID")
    jobs = verifier.get("jobs")
    if not isinstance(jobs, list) or any(
        not isinstance(job, dict)
        or job.get("kind") not in ("resolve", "quote")
        or job.get("status") not in ("done", "skipped")
        for job in jobs
    ):
        faults.append("VERIFIER_JOBS_INVALID_OR_FAILED")
    return faults


def main():
    try:
        with VERIFIER.open("rb") as stream:
            verifier = read_json(stream)
    except (OSError, ValueError, RecursionError):
        verifier = {}
    faults = assess(fetch(BASIC), fetch(HEALTH), verifier, datetime.now(UTC))
    if not loopback_only():
        faults.append("LISTENER_INVALID")
    print(json.dumps({"ok": not faults, "issues": faults}))
    return int(bool(faults))


if __name__ == "__main__":
    raise SystemExit(main())
