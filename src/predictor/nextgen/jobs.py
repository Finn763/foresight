"""At-least-once durable queue. Lease ownership is checked again inside each critical write."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

from .common import dumps, instant, iso, key, safe_error, uid, write_json
from .db import InvalidLedger, Ledger, Tx

PRIORITY = {
    "resolve": 1,
    "evolve": 2,
    "hypotheses": 8,
    "calendar": 3,
    "calendar_check": 3,
    "backup": 3,
    "watch": 4,
    "refresh": 5,
    "research": 6,
    "quote": 7,
    "carry": 8,
    "panel": 9,
    "discover": 10,
    "analytics": 11,
    "digest": 12,
    "ablation": 8,
    "method_check": 8,
    "delivery_verify": 8,
    "delivery_issue": 13,
    "delivery_assess": 13,
}
BUSINESS = ("resolve", "evolve", "watch", "refresh", "research", "panel", "discover", "carry")
TERMINAL = ("done", "skipped", "failed")


class LostLease(RuntimeError):
    pass


def verification_due(rule: dict):
    """The first poll cannot precede the observation, even for a much earlier issue cutoff."""
    end = instant(rule["window_end"])
    if rule["measurement"] in ("close", "touch", "settlement"):
        return end + timedelta(minutes=2)
    return end


def _log(t: Tx, jid, stamp, status, detail):
    t.insert("job_log", id=uid("jl"), job_id=jid, at=stamp, status=status, detail=detail)


def enqueue(
    t: Tx,
    *,
    kind: str,
    payload: dict,
    token: str,
    now: str,
    due_at: str | None = None,
    max_attempts=3,
    priority: int | None = None,
) -> str:
    if kind not in PRIORITY or not 1 <= max_attempts <= 8 or not token:
        raise ValueError("invalid task")
    stamp = iso(now)
    jid = key("job", kind, token)
    data = dumps(payload)
    if t.insert(
        "jobs",
        id=jid,
        kind=kind,
        payload=data,
        status="queued",
        priority=priority or PRIORITY[kind],
        attempts=0,
        max_attempts=max_attempts,
        due_at=iso(due_at or now),
        created_at=stamp,
        updated_at=stamp,
        ignore=True,
    ):
        _log(t, jid, stamp, "queued", "任务已登记")
    elif t.scalar("SELECT payload FROM jobs WHERE id=?", [jid]) != data:
        raise ValueError("task token already bound to different parameters")
    return jid


def guard(db: Ledger, task: dict):
    def check(t: Tx):
        if not t.scalar(
            """SELECT id FROM jobs WHERE id=? AND status='running' AND lease=? AND lease_until>?""",
            [task["id"], task["lease"], db.now()],
        ):
            raise LostLease("任务已超时或租约已由其他进程接管")

    return check


def _committed(t: Tx, task: dict):
    """Acknowledge only a commit bound to this task, never an unrelated later result."""
    if task["kind"] in ("panel", "discover"):
        from .discovery import committed

        return committed(t, task)
    payload = json.loads(task["payload"])
    if task["kind"] in ("delivery_issue", "delivery_verify", "delivery_assess"):
        slot = payload.get("slot")
        if slot and t.scalar(
            "SELECT 1 FROM artifacts WHERE id=? AND kind=?",
            [key(task["kind"], slot), task["kind"]],
        ):
            return {"slot": slot, "reused": True}
    qid = payload.get("qid")
    if task["kind"] == "resolve" and qid:
        from .polls import committed

        return committed(t, task["id"], qid)
    if task["kind"] in ("research", "refresh") and qid:
        from .forecasting import _committed as issued

        return issued(t, task["id"], qid)
    if task["kind"] == "quote" and payload.get("freeze_id"):
        from .market import committed_attempt

        row = t.one(
            """SELECT q.id,q.contract FROM quotes q WHERE q.freeze_id=? AND
               (SELECT COUNT(*) FROM forecasts f WHERE f.freeze_id=q.freeze_id
               AND arm IN ('market','blend'))=2""",
            [payload["freeze_id"]],
        )
        if row:
            return dict(**row, status="matched", reused=True)
        return committed_attempt(t, payload["freeze_id"])
    return None


def _finish(t: Tx, jid: str, now: str, result: dict, reason=None):
    status = "skipped" if result.get("skipped") else "done"
    t.execute(
        """UPDATE jobs SET status=?,result=?,error=NULL,lease=NULL,lease_until=NULL,
                 updated_at=? WHERE id=?""",
        [status, dumps(result), now, jid],
    )
    _log(t, jid, now, status, reason or str(result.get("reason") or "任务完成")[:360])
    return status


def plan_panels(t: Tx, stamp: str, adapters, questions: list[dict]) -> list[str]:
    """Record today's checks inside the scheduler's serialized write transaction."""
    day = stamp[:10]
    tomorrow = iso(instant(stamp) + timedelta(days=1))[:10]
    # 'questions' are unresolved and sorted by deadline. Leave contracts expiring
    # today to the worker, which checks eligibility again at actual dispatch.
    tracking = {}
    for q in questions:
        if q["cohort"] == "benchmark" and q["created_at"] <= stamp and q["deadline"] >= tomorrow:
            tracking.setdefault(q["adapter"], q["id"])
    due = {key("job", "panel", a + ":" + day): a for a in adapters}
    if not due:
        return []
    marks = ",".join("?" for _ in due)
    # A retry, prior terminal result or lease owns its record. Never finalize
    # one using a different job's enrollment, even when that series is live.
    for row in t.all(f"SELECT id,kind,payload FROM jobs WHERE id IN ({marks})", list(due)):
        adapter = due.pop(row["id"])
        if row["kind"] != "panel" or row["payload"] != dumps({"adapter": adapter}):
            raise ValueError("task token already bound to different parameters")
    for jid, adapter in due.items():
        enqueue(t, kind="panel", payload={"adapter": adapter}, token=adapter + ":" + day, now=stamp)
        if qid := tracking.get(adapter):
            _finish(t, jid, stamp, dict(skipped=True, question_id=qid, reason="同一系列已在跟踪"))
    return list(due)


def _first_has_expense(t: Tx, task: dict) -> bool:
    # A reservation can represent a delivered request even without a receipt.
    if task["kind"] != "research" or not (qid := json.loads(task["payload"]).get("qid")):
        return False
    return bool(t.scalar("SELECT 1 FROM expenses WHERE question_id=? LIMIT 1", [qid]))


def _fail(t: Tx, task: dict, now: str, message: str, *, expired=False, retry_at: str | None = None):
    attempt = task["attempts"]
    status = "failed" if attempt >= task["max_attempts"] else "retry"
    title = f"{task['kind']} 任务重试耗尽"
    prior = None
    if task["kind"] in ("panel", "discover", "quote"):
        try:
            prior = _committed(t, task)
        except (InvalidLedger, ValueError, KeyError, TypeError):
            # claim() reaps every expired lease. One malformed receipt must not
            # prevent unrelated work or trigger another enrollment for this job.
            status = "failed"
            message = (
                "冻结后的报价回执异常，停止重采并要求核查"
                if task["kind"] == "quote"
                else "选题登记回执不完整或与原任务不符，需要核查"
            )
    elif task["kind"] == "resolve" and expired:
        # A stale pending receipt must not consume the first live poll after a restart.
        # Without a receipt, recover the lost poll even if the slot has not rolled yet.
        prior = _committed(t, task)
        if not prior and status == "failed":
            _resume(t, task, now, "核验租约失效且没有回执，按原任务恢复一次")
            return
    elif _first_has_expense(t, task):
        prior = _committed(t, task)
        status = "failed"
        title = "首次研究费用待核对"
        message = "首次研究已有费用预留，停止自动重放，需核对费用。" + message
    elif status == "failed":
        prior = _committed(t, task)
    if prior:
        _finish(t, task["id"], now, prior, "工作进程中断，已核对同一任务的持久回执")
        return
    due = iso(
        instant(now) + timedelta(seconds=0 if expired else min(3600, 25 * 2 ** min(attempt - 1, 8)))
    )
    if retry_at:
        due = max(due, iso(retry_at))
    t.execute(
        """UPDATE jobs SET status=?,error=?,lease=NULL,lease_until=NULL,due_at=?,updated_at=?
                 WHERE id=?""",
        [status, message, due, now, task["id"]],
    )
    _log(t, task["id"], now, status, message)
    if status == "failed":
        t.insert(
            "alerts",
            id=key("dead", task["id"]),
            ignore=True,
            level="error",
            title=title,
            detail=message,
            created_at=now,
        )


def _reap_expired(t: Tx, now: str):
    for item in t.all("SELECT * FROM jobs WHERE status='running' AND lease_until<=?", [now]):
        _fail(t, item, now, "任务中断或超时，租约已失效", expired=True)


def reconcile_polls(t: Tx, now: str):
    """A restore already converted lost leases into retries, possibly after commit."""
    _reap_expired(t, now)
    for task in t.all(
        "SELECT * FROM jobs WHERE kind='resolve' AND status='retry' AND due_at<=?", [now]
    ):
        if prior := _committed(t, task):
            _finish(t, task["id"], now, prior, "已核对恢复前同一核验任务的持久回执")


def claim(
    db: Ledger,
    *,
    jid: str | None = None,
    kinds: tuple[str, ...] | None = None,
    quote_turn: bool = False,
) -> dict | None:
    from .market import MAX_SKEW

    with db.tx(write=True) as t:
        now = db.now()
        _reap_expired(t, now)
        query = """SELECT * FROM jobs WHERE status IN ('queued','retry') AND due_at<=?
            AND (kind<>'quote' OR created_at<?)
            AND (kind NOT IN ('resolve','watch','research','refresh','quote','panel','discover',
                              'delivery_issue','delivery_verify','delivery_assess') OR NOT EXISTS (
                SELECT 1 FROM jobs x WHERE x.kind=jobs.kind AND x.payload=jobs.payload AND x.id<>jobs.id
                AND (x.status='running' OR (x.status IN ('retry','failed') AND x.due_at>?))
            ))"""
        params = [now, now, now]
        if kinds:
            query += " AND kind IN (" + ",".join("?" for _ in kinds) + ")"
            params.extend(kinds)
        if jid:
            query += " AND id=?"
            params.append(jid)
        # The quote outbox is timestamped in the same transaction as its freeze.
        # Give the first turn to verification, then alternate only with still-live quotes.
        query += """ ORDER BY CASE
            WHEN kind='quote' AND created_at>=? THEN ?
            WHEN kind='resolve' THEN 1 ELSE priority+2 END,
            CASE WHEN kind IN ('watch','resolve','quote') THEN created_at ELSE due_at END,
            due_at,created_at,id LIMIT 1"""
        params.extend([iso(instant(now) - MAX_SKEW), 0 if quote_turn else 2])
        job = t.one(query, params)
        if not job:
            return None
        lease = uid("lease")
        timeout = _timeout(db, job)
        until = iso(instant(now) + timedelta(seconds=timeout + 15))
        t.execute(
            """UPDATE jobs SET status='running',attempts=attempts+1,lease=?,lease_until=?,
                     updated_at=? WHERE id=?""",
            [lease, until, now, job["id"]],
        )
        _log(t, job["id"], now, "running", f"第 {job['attempts'] + 1} 次尝试")
        return t.one("SELECT * FROM jobs WHERE id=?", [job["id"]])


def finish(
    db: Ledger,
    task: dict,
    *,
    result: dict | None = None,
    error: str | None = None,
    retry_at: str | None = None,
) -> str:
    with db.tx(write=True) as t:
        guard(db, task)(t)
        now = db.now()
        if error or not isinstance(result, dict) or not result or result.get("ok") is False:
            _fail(t, task, now, error or "任务返回空结果或错误", retry_at=retry_at)
            return t.scalar("SELECT status FROM jobs WHERE id=?", [task["id"]])
        status = _finish(t, task["id"], now, result)
        if status == "done" and task["kind"] in ("watch", "resolve"):
            # Old schedulers could enqueue multiple slots during one outage.
            # A current poll covers those due slots, never a future poll.
            for duplicate in t.all(
                """SELECT * FROM jobs WHERE kind=? AND payload=? AND status IN ('queued','retry')
                   AND due_at<=?""",
                [task["kind"], task["payload"], task["updated_at"]],
            ):
                prior = _committed(t, duplicate) if duplicate["status"] == "retry" else None
                _finish(
                    t,
                    duplicate["id"],
                    now,
                    prior or {"skipped": True, "reason": "同一轮复查已完成"},
                )
        return status


def _resume(t: Tx, job: dict, now: str, reason: str):
    t.execute(
        """UPDATE jobs SET status='retry',due_at=?,updated_at=?,max_attempts=attempts+1,
           lease=NULL,lease_until=NULL WHERE id=?""",
        [max(now, job["due_at"]), now, job["id"]],
    )
    _log(t, job["id"], now, "retry", reason)


def recover_first(t: Tx, jid: str, now: str):
    """The scheduler has verified the question is open and has no terminal study."""
    job = t.one(
        "SELECT * FROM jobs WHERE id=? AND kind='research' AND status='failed' AND due_at<=?",
        [jid, now],
    )
    if job and not _first_has_expense(t, job):
        _resume(t, job, now, "首次研究冷却结束，按原任务补偿一次")


def compensate(db: Ledger, jid: str) -> str:
    """Retry a dead job through its original idempotency key. Never rewind the issue clock."""
    with db.tx(write=True) as t:
        job = t.one("SELECT * FROM jobs WHERE id=?", [jid])
        if not job or job["status"] != "failed":
            raise ValueError("仅支持补偿已失败的任务")
        now = db.now()
        _resume(t, job, now, "操作员发起补偿，不回填过期预测")
        return jid


def _export_root(db: Ledger, kind: str) -> Path:
    if kind == "backup":
        return db.config.backup_dir or db.home / "backups"
    return db.home / "analytics"


def _export_receipt(row: dict, now: str) -> tuple[dict | None, str | None]:
    """Only legacy receipts without a snapshot clock may use completion time."""
    try:
        data = json.loads(row["result"] or "{}")
    except (ValueError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    created = data.get("created_at", row["updated_at"])
    if not isinstance(created, str):
        return data, None
    try:
        snapshot = iso(created)
        finished = iso(row["updated_at"])
    except (ValueError, OverflowError):
        return data, None
    return data, snapshot if snapshot <= finished <= now else None


def _latest_export(
    t: Tx, kind: str, now: str, since: str = ""
) -> tuple[dict | None, str | None] | None:
    # Two exports can finish on the same clock tick. Compare their snapshot
    # times, keeping an invalid clock visible even if another receipt is valid.
    latest = None
    for row in t.execute(
        """SELECT result,updated_at FROM jobs WHERE kind=? AND status='done'
           AND updated_at=(SELECT MAX(updated_at) FROM jobs
                           WHERE kind=? AND status='done' AND updated_at>=?)
           ORDER BY id DESC""",
        [kind, kind, since],
    ):
        data, snapshot = _export_receipt(row, now)
        if snapshot is None:
            return data, None
        if latest is None or snapshot > latest[1]:
            latest = data, snapshot
    return latest


def _local_export(db: Ledger, kind: str, result: dict | None, *, t: Tx) -> bool:
    """A transferred receipt is not proof of an export in the current destination."""
    if not isinstance(result, dict) or result.get("verified") is not True:
        return False
    raw = result.get("path")
    if not isinstance(raw, str):
        return False
    try:
        path = Path(raw)
        root = _export_root(db, kind).resolve()
        if path.parent != root or path.suffix != (".zip" if kind == "backup" else ".duckdb"):
            return False
        if kind == "backup":
            from . import backup

            if "source" in result or "home" in result:
                if result.get("home") != backup._path_id(db.home) or result.get(
                    "source"
                ) != backup._source_id(t, db.home):
                    return False
            elif (db.home / "recovery.json").exists():
                # A pre-upgrade receipt copied by restore identifies only the
                # vault. It cannot satisfy the new installation's first backup.
                return False
        # Never probe another host's path from a restored job or open large files
        # under the scheduler lock. Full byte verification is a separate operation.
        return (
            path.name.startswith("foresight-")
            and not path.is_symlink()
            and path.is_file()
            and path.stat().st_size > 0
        )
    except (OSError, ValueError, RuntimeError):
        return False


def export_slot(t: Tx, db: Ledger, kind: str, day: str) -> str | None:
    if t.scalar(
        "SELECT 1 FROM jobs WHERE kind=? AND status IN ('queued','running','retry') LIMIT 1",
        [kind],
    ):
        return None
    latest = _latest_export(t, kind, db.now(), day)
    if latest is None:
        return day
    data, snapshot = latest
    if (
        snapshot
        and snapshot[:10] < day
        and not t.scalar("SELECT 1 FROM jobs WHERE id=?", [key("job", kind, day)])
    ):
        # Yesterday's export finished after midnight. Keep today's repair slot free.
        return day
    if snapshot and snapshot[:10] == day and _local_export(db, kind, data, t=t):
        return None
    # Permit one automatic repair per day and destination, even on the same
    # UTC day as a restore. Preserve old job IDs and all earlier receipts.
    return key("repair_export", day, str(db.home), str(_export_root(db, kind)))


def _export_health(t: Tx, stamp: str, db: Ledger) -> tuple[int, int, int, dict]:
    """A successful new snapshot and a failed rotation are different observations."""
    stale = skipped = missing = 0
    times = {}
    for kind in ("backup", "analytics"):
        latest = _latest_export(t, kind, stamp)
        if latest is not None:
            data, anchor = latest
            times[kind] = anchor
            missing += not _local_export(db, kind, data, t=t)
            count = data.get("rotation_skipped", 0) if isinstance(data, dict) else None
            skipped += count if type(count) is int and count >= 0 else 1
            if anchor is None:
                stale += 1
        else:
            times[kind] = None
            anchor = t.scalar("SELECT MIN(created_at) FROM jobs WHERE kind=?", [kind])
        if anchor and not timedelta() <= instant(stamp) - instant(anchor) <= timedelta(hours=26):
            stale += 1
    return skipped, stale, missing, times


def _unrecovered_failures(t: Tx) -> int:
    """Match each failure against the latest success for its exact serialized input."""
    failures: dict[str, dict[str, list[str]]] = {}
    for row in t.execute("SELECT kind,payload,updated_at FROM jobs WHERE status='failed'"):
        pending = failures.setdefault(row["kind"], {})
        pending.setdefault(row["payload"], []).append(row["updated_at"])

    dead = 0
    for kind, pending in failures.items():
        # One reverse index range per kind. Only retain failed inputs, even for
        # long histories of successes with large, distinct payloads.
        earliest = min(min(times) for times in pending.values())
        for row in t.stream(
            """SELECT payload,updated_at FROM jobs WHERE kind=? AND status='done'
               AND updated_at>? ORDER BY updated_at DESC""",
            [kind, earliest],
        ):
            if times := pending.pop(row["payload"], None):
                dead += sum(at >= row["updated_at"] for at in times)
                if not pending:
                    break
        dead += sum(len(times) for times in pending.values())
    return dead


def _calendar_health(t: Tx, db: Ledger, now: str) -> dict:
    """Count current unresolved contracts against archived evidence, without any network access."""
    from . import calendar_crosscheck

    summary = dict(checked=None, unknown=None, errors=0, checked_at=None, last_job_checked=None)
    try:
        raw = t.scalar(
            """SELECT result FROM jobs WHERE kind='calendar_check' AND status='done'
               AND updated_at<=? ORDER BY updated_at DESC,id DESC LIMIT 1""",
            [now],
        )
        if raw:
            previous = json.loads(raw)
            if type(previous.get("checked")) is int:
                summary["last_job_checked"] = previous["checked"]
        if not calendar_crosscheck._head(t, now):
            # A finished cross-check with no matching sealed source record is
            # not current evidence. A new empty installation has neither.
            summary["errors"] = int(bool(raw))
            return summary
        current = calendar_crosscheck.status(db, tx=t, as_of=now)
        summary.update(
            checked_at=current["checked_at"],
            checked=len(current["questions"]),
            unknown=current["unknown"],
            errors=current["errors"],
        )
    except (InvalidLedger, ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError):
        # Keep unrelated business and verifier health visible even when one
        # calendar object cannot be replayed. Never emit private error text.
        summary["errors"] = 1
    return summary


def progress(db: Ledger) -> dict:
    with db.tx() as t:
        # Pin the snapshot before sampling the clock. A future check already in
        # this snapshot remains a fault even if an older valid check exists.
        now = db.now()
        since = iso(instant(now) - timedelta(hours=24))
        results = {
            r["status"]: r["n"]
            for r in t.all(
                "SELECT status,count(*) AS n FROM jobs WHERE updated_at>=? GROUP BY status", [since]
            )
        }
        last = t.scalar(
            """SELECT max(updated_at) FROM jobs WHERE status='done' AND kind IN ("""
            + ",".join("?" for _ in BUSINESS)
            + ")",
            BUSINESS,
        )
        checked = t.scalar("""SELECT MAX(c.checked_at) FROM checks c JOIN evidence e ON c.evidence_id=e.id
                          WHERE e.trust IN ('official','primary')""")
        overdue = t.scalar(
            """SELECT count(*) FROM jobs WHERE (status='running' AND lease_until<=?)
                          OR (status IN ('retry','queued') AND due_at<=?)""",
            [now, iso(instant(now) - timedelta(hours=1))],
        )
        dead = _unrecovered_failures(t)
        counts = t.one(f"""SELECT count(*) AS total, count(DISTINCT f.question_id) AS answered
                 FROM questions q LEFT JOIN (SELECT DISTINCT question_id FROM forecasts
                 WHERE arm='official' AND {t.eligible("forecasts.freeze_id")}) f ON q.id=f.question_id WHERE q.cohort<>'replay'""")
        latest = t.all("""SELECT id,kind,status,attempts,updated_at,error,due_at FROM jobs
                     ORDER BY updated_at DESC,id LIMIT 40""")
        missing = t.all(
            """SELECT q.id FROM questions q WHERE (q.created_at<=? OR q.deadline<=?)
             AND NOT EXISTS(SELECT 1 FROM research s WHERE s.question_id=q.id
               AND s.decision IN ('forecast','refuse'))""",
            [iso(instant(now) - timedelta(hours=6)), now],
        )
        early = (
            {x["id"] for x in t.all("SELECT id FROM artifacts WHERE kind='observed_window'")}
            if missing
            else set()
        )
        early_misses = sum(key("observed", q["id"]) in early for q in missing)
        from . import polls

        awaiting = t.all(
            """SELECT q.id,q.rule_json FROM questions q WHERE q.deadline<=?
              AND NOT EXISTS(SELECT 1 FROM resolutions r WHERE r.question_id=q.id)
              AND NOT EXISTS(SELECT 1 FROM adjudications a WHERE a.question_id=q.id
              AND a.status='review')""",
            [since],
        )
        recent = polls.recent(t, since, now) if awaiting else {}
        due = [
            q["id"]
            for q in awaiting
            if verification_due(json.loads(q["rule_json"])) <= instant(since)
        ]
        unresolved = sum(qid not in recent for qid in due)
        unavailable = sum(qid in recent and not recent[qid]["valid_at"] for qid in due)
        critical = t.scalar("SELECT COUNT(*) FROM alerts WHERE level='critical'")
        rotation_skipped, stale_exports, missing_exports, export_times = _export_health(t, now, db)
        cross_status = _calendar_health(t, db, now)
        holds = t.scalar(
            """SELECT COUNT(*) FROM questions q WHERE q.adapter LIKE ? AND EXISTS
                     (SELECT 1 FROM artifacts a WHERE a.kind='calendar_hold' AND ("""
            + ("CAST(a.detail AS jsonb)" if t.pg else "a.detail")
            + """ ->> 'question_id')=q.id)
                     AND NOT EXISTS (SELECT 1 FROM resolutions r WHERE r.question_id=q.id)""",
            ["macro:%"],
        )
        stalled = t.scalar("SELECT COUNT(*) FROM jobs WHERE status='retry' AND attempts>=2")
        failures24 = t.one(
            """SELECT count(*) as attempts,count(DISTINCT CASE WHEN j.status='done' THEN j.id END) as recovered
                            FROM job_log l JOIN jobs j ON j.id=l.job_id
                            WHERE l.status='failed' AND l.at>=?""",
            [since],
        )
        stale = t.scalar(
            """SELECT COUNT(DISTINCT q.id) FROM questions q
            WHERE q.deadline>? AND q.created_at<? AND NOT EXISTS (
              SELECT 1 FROM timeline l JOIN evidence e ON e.id=l.evidence_id
              JOIN checks c ON c.evidence_id=e.id WHERE l.event_id=q.event_id AND l.kind='evidence'
              AND e.trust IN ('official','primary') AND c.checked_at BETWEEN ? AND ?)""",
            [now, iso(instant(now) - timedelta(hours=26)), since, now],
        )
        from .calendars import SOURCES, _head

        calendar_errors = sum(
            1
            for url in set(SOURCES.values())
            if (c := _head(t, url)) and "error" in json.loads(c["detail"])
        )
        needs_review = t.scalar("""SELECT COUNT(*) FROM questions q WHERE
                                EXISTS (SELECT 1 FROM adjudications a WHERE a.question_id=q.id AND a.status='review')
                                AND NOT EXISTS (SELECT 1 FROM resolutions r WHERE r.question_id=q.id)""")
    completed = results.get("done", 0)
    failures = results.get("failed", 0)
    elapsed = (instant(now) - instant(checked)).total_seconds() / 3600 if checked else None
    # Use the same blocking signals for the operator, the watchdog and the verdict.
    blocked = {
        "overdue": overdue,
        "missing_studies": len(missing) - early_misses,
        "missing_settlements": unresolved,
        "invalid_settlements": unavailable,
        "critical": critical,
        "stalled": stalled,
        "stale_sources": stale,
        "calendar_errors": calendar_errors,
        "calendar_holds": holds,
        "calendar_crosscheck_errors": cross_status.get("errors", 0),
        "rotation_skipped": rotation_skipped,
        "stale_exports": stale_exports,
        "missing_exports": missing_exports,
        "no_source_checks": int(elapsed is None),
        "source_clock_error": int(elapsed is not None and elapsed < 0),
        "source_checks_overdue": int(elapsed is not None and elapsed >= 26),
        "business_inactive": int(
            not last or not 0 <= (instant(now) - instant(last)).total_seconds() < 10800
        ),
    }
    healthy = not dead and not any(blocked.values())
    return dict(
        status="ok" if healthy else "degraded",
        updated_at=now,
        last_success_at=last,
        failed_jobs=dead,
        details={
            "dependencies_ok": True,
            **blocked,
            "counts_24h": results,
            "terminations_24h": failures24["attempts"],
            "recovered_24h": failures24["recovered"],
            "calendar_unknown": cross_status.get("unknown"),
            "calendar_checked": cross_status.get("checked"),
            "calendar_source_at": cross_status["checked_at"],
            "calendar_last_job_checked": cross_status["last_job_checked"],
            "export_times": export_times,
            "pending_review": needs_review,
            "observed_before_study": early_misses,
        },
        completion_rate=completed / (completed + failures) if completed + failures else None,
        freshness_hours=elapsed,
        coverage=counts["answered"] / counts["total"] if counts["total"] else None,
        jobs=latest,
    )


def heartbeat(db: Ledger) -> dict:
    stats = progress(db)
    payload = {
        k: stats[k] for k in ("status", "updated_at", "last_success_at", "failed_jobs", "details")
    }
    write_json(db.home / "heartbeat.json", payload)
    return payload


def worker(db: Ledger, jid: str, lease: str) -> int:
    try:
        return _worker(db, jid, lease)
    except LostLease:
        # Expiry is also possible during the initial check or while committing
        # the error of a late network response. Never retry with this lease.
        return 3


def _worker(db: Ledger, jid: str, lease: str) -> int:
    from .operations import dispatch
    from .sources import RateLimited

    prior = None
    blocked = False
    with db.tx() as t:
        task = t.one("SELECT * FROM jobs WHERE id=? AND lease=?", [jid, lease])
        if task is None:
            return 3
        guard(db, task)(t)
        if task["kind"] == "research" and (qid := json.loads(task["payload"]).get("qid")):
            # A retry restored from an older ledger may predate either record.
            if t.scalar(
                """SELECT 1 FROM research WHERE question_id=?
                   AND decision IN ('forecast','refuse') LIMIT 1""",
                [qid],
            ):
                prior = _committed(t, task) or {
                    "skipped": True,
                    "reason": "等待期间已有首次研究结果",
                }
            else:
                blocked = _first_has_expense(t, task)
    if blocked:
        finish(db, task, error="找不到该任务的首次研究回执")
        return 1
    try:
        result = prior or dispatch(db, task)
    except LostLease:
        raise
    except RateLimited as exc:
        status = finish(db, task, error=safe_error(exc), retry_at=exc.retry_at)
    except Exception as exc:
        status = finish(db, task, error=safe_error(exc))
    else:
        status = finish(db, task, result=result)
    return 0 if status in ("done", "skipped") else 1


def _timeout(db: Ledger, task: dict) -> int:
    limit = db.config.job_timeout
    return min(limit, 115) if task["kind"] in ("resolve", "quote", "watch") else limit


# A worker normally reports its business error under the same lease. These
# process-only codes cover failures before or while writing that receipt.
_EXIT_REASON = {
    2: "工作进程参数或后端选择不匹配",
    3: "任务租约已经失效",
    64: "工作进程配置无效",
    65: "运行依赖加载失败",
    66: "内存分配失败",
    67: "数据库访问失败",
    68: "账本完整性检查失败",
    69: "系统权限不足",
    70: "操作系统调用失败",
    71: "工作进程出现未处理异常",
}


def _exit_code(error: Exception, *, configuring=False) -> int:
    """Never send exception messages, tracebacks, prompts or configuration values to the parent."""
    if isinstance(error, MemoryError) or getattr(error, "winerror", None) in (8, 14, 1455):
        return 66
    if isinstance(error, ImportError):
        return 65
    if isinstance(error, InvalidLedger):
        return 68
    if type(error).__module__.partition(".")[0] in ("sqlite3", "psycopg"):
        return 67
    if isinstance(error, PermissionError):
        return 69
    if isinstance(error, OSError):
        return 70
    return 64 if configuring else 71


def worker_main(argv: list[str]) -> int:
    from .common import Config

    if len(argv) != 2:
        return 2
    try:
        config = Config(_env_file=None)
        db = Ledger(config)
    except Exception as exc:
        return _exit_code(exc, configuring=True)
    # Only the parent decides which database to use. Reopening the working
    # directory's .env might otherwise reattach an isolated job to production.
    if os.environ.get("FORESIGHT_WORKER_ENGINE") != ("postgresql" if db.pg else "sqlite"):
        return 2
    try:
        return worker(db, *argv)
    except Exception as exc:
        return _exit_code(exc)


def run_one(db: Ledger, task: dict, *, runner=None) -> dict:
    """Process isolation gives a real wall timeout even for hung libraries and network calls."""
    if runner is None:
        runner = subprocess.run
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("FORESIGHT_")}
    env.update(
        FORESIGHT_HOME=str(db.home), FORESIGHT_WORKER_ENGINE="postgresql" if db.pg else "sqlite"
    )
    if db.config.database_url:
        env["FORESIGHT_DATABASE_URL"] = db.config.database_url.get_secret_value()
    for name, value in db.config.model_dump(
        exclude={"home", "database_url"}, exclude_none=True
    ).items():
        env["FORESIGHT_" + name.upper()] = str(value)
    if getattr(sys, "frozen", False):
        args = [sys.executable, "job", task["id"], task["lease"]]
    else:
        args = [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            "-m",
            "predictor.nextgen.jobs",
            task["id"],
            task["lease"],
        ]
    timeout = _timeout(db, task)
    try:
        done = runner(
            args,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=timeout,
        )
        reason = _EXIT_REASON.get(done.returncode, "原因不明")
        message = f"子进程异常退出 {done.returncode}，{reason}，没有提交完成记录"
    except subprocess.TimeoutExpired:
        message = f"任务超时，已隔离子进程（{timeout} 秒）"
    except OSError as exc:
        message = "无法启动工作进程，" + _EXIT_REASON[_exit_code(exc)]
    with db.tx(write=True) as t:
        job = t.one("SELECT * FROM jobs WHERE id=?", [task["id"]])
        if job["status"] == "running" and job["lease"] == task["lease"]:
            _fail(t, job, db.now(), message)
            job = t.one("SELECT * FROM jobs WHERE id=?", [task["id"]])
        return {k: job[k] for k in ("id", "kind", "status", "attempts", "error")}


def drain(db: Ledger, *, limit=32, seconds=900, kinds=None) -> list[dict]:
    start = time.monotonic()
    finished = []
    while len(finished) < limit and time.monotonic() - start < seconds:
        task = claim(
            db, kinds=kinds, quote_turn=bool(finished and finished[-1]["kind"] == "resolve")
        )
        if not task:
            break
        finished.append(run_one(db, task))
        if not kinds:
            heartbeat(db)
    return finished


if __name__ == "__main__":
    raise SystemExit(worker_main(sys.argv[1:]))
