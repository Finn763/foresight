"""Authenticated attempts and their clocks, independent of deduplicated adjudication rows."""

from __future__ import annotations

import json

from .common import dumps, instant, key
from .db import InvalidLedger, Tx
from .evidence import readable

KIND = "verification_attempt"


def source_receipt(t: Tx, eid: str, at: str) -> tuple[dict, dict]:
    """Bind an archived fact to a check that already existed at the decision time."""
    doc = readable(t, eid, instant(at), strict=True)
    if doc["trust"] != "official" or doc["retention"] != "facts":
        raise ValueError("只能引用待办所附的官方结构化原件")
    check = t.one(
        """SELECT * FROM checks WHERE evidence_id=? AND checked_at<=?
           ORDER BY checked_at DESC LIMIT 1""",
        [eid, at],
    )
    if (
        not check
        or check["checked_at"] < doc["fetched_at"]
        or check["id"] != key("check", eid, check["checked_at"])
        or check["snapshot"] != json.loads(doc["metadata"])["signature"]
        or eid != key("src", doc["url"], doc["version"], check["snapshot"])
    ):
        raise InvalidLedger("证据与原始收据不一致")
    return doc, check


def _check_result(qid: str, result: dict, current: dict | None):
    if result.get("question_id") != qid:
        raise InvalidLedger("核验回执与题号不符")
    if result["status"] in ("pending", "review"):
        if result.get("outcome") is not None:
            raise InvalidLedger("未决或复核回执不得提供标签")
        return
    if (
        result["status"] not in ("verified", "void")
        or not current
        or type(current["outcome"]) is not type(result.get("outcome"))
        or any(current[k] != result.get(k) for k in ("status", "outcome", "reason", "evidence_ids"))
    ):
        raise InvalidLedger("终态回执与独立判定不符")


def record(t: Tx, q: dict, stamp: str, result: dict, job_id: str | None, waiting: bool):
    status = result["status"]
    state = ("waiting" if waiting else "unavailable") if status == "pending" else status
    qid = q["id"]
    _check_result(qid, result, finalized(t, qid) if status in ("verified", "void") else None)
    if job_id:
        task = t.one("SELECT kind,payload FROM jobs WHERE id=?", [job_id])
        if not task or task["kind"] != "resolve" or json.loads(task["payload"]) != {"qid": qid}:
            raise InvalidLedger("核验回执未绑定原始任务")
    payload = dumps(
        dict(job_id=job_id, question_id=qid, rule_hash=q["rule_hash"], state=state, result=result)
    )
    receipt = key("poll", job_id) if job_id else key("poll_manual", stamp, payload)
    if not t.insert(
        "artifacts",
        id=receipt,
        kind=KIND,
        created_at=stamp,
        detail=payload,
        ignore=True,
    ):
        if (
            t.scalar("SELECT detail FROM artifacts WHERE id=? AND kind=?", [receipt, KIND])
            != payload
        ):
            raise InvalidLedger("同一核验任务收到不同结果")
    if job_id and status == "verified":
        # Publish the outbox along with the result. An abrupt worker exit
        # after commit can no longer strand the digest or the evaluation.
        from .jobs import enqueue

        enqueue(t, kind="evolve", payload={}, token="score:" + qid, now=stamp)
        enqueue(t, kind="digest", payload={}, token="result:" + qid, now=stamp)


def finalized(t: Tx, qid: str) -> dict | None:
    """The active disposition takes precedence over any historical job result."""
    row = t.one(
        """SELECT r.*,a.reason,a.evidence_ids,x.reason AS disputed,refs.detail AS linked
           FROM resolutions r JOIN adjudications a ON a.id=r.adjudication_id
           LEFT JOIN exclusions x ON x.resolution_id=r.id
           LEFT JOIN artifacts refs ON refs.id='evidence_'||x.id AND refs.kind='exclusion_evidence'
           WHERE r.question_id=?""",
        [qid],
    )
    if row:
        linked = row.pop("linked")
        if row["disputed"] is None:
            return {**row, "evidence_ids": json.loads(row["evidence_ids"]), "reused": True}
        reason = row["disputed"]
        stored = linked or row["evidence_ids"]
    else:
        hold = t.one(
            """SELECT reason,evidence_ids FROM adjudications WHERE question_id=? AND status='review'
               ORDER BY created_at DESC,id DESC LIMIT 1""",
            [qid],
        )
        if not hold:
            return None
        reason, stored = hold["reason"], hold["evidence_ids"]
    from .review import evidence_ids

    return dict(
        question_id=qid,
        status="review",
        outcome=None,
        reason=reason,
        evidence_ids=evidence_ids(stored, reason),
        scored=0,
        reused=True,
    )


def committed(t: Tx, job_id: str, qid: str) -> dict | None:
    saved = t.scalar(
        "SELECT detail FROM artifacts WHERE id=? AND kind=?", [key("poll", job_id), KIND]
    )
    if not saved:
        return None
    data = json.loads(saved)
    if (
        data["question_id"] != qid
        or data["job_id"] != job_id
        or data["result"]["question_id"] != qid
        or data["rule_hash"] != t.scalar("SELECT rule_hash FROM questions WHERE id=?", [qid])
    ):
        raise InvalidLedger("核验回执与原始判据不符")
    current = finalized(t, qid)
    if current and current["status"] == "review":
        return current
    _check_result(qid, data["result"], current)
    return data["result"]


def recent(t: Tx, since: str, now: str) -> dict:
    """One bounded time window for scheduling and monitoring all outstanding questions."""
    by_id = {}
    for row in t.all(
        """SELECT created_at,detail FROM artifacts WHERE kind=? AND created_at BETWEEN ? AND ?
           ORDER BY created_at,id""",
        [KIND, since, now],
    ):
        value = json.loads(row["detail"])
        item = by_id.setdefault(value["question_id"], {"valid_at": None, "invalid_since": None})
        item.update(last=row["created_at"], state=value["state"])
        if value["state"] == "unavailable":
            item["invalid_since"] = item["invalid_since"] or row["created_at"]
        else:
            item.update(valid_at=row["created_at"], invalid_since=None)
    return by_id


def pending_checks(t: Tx) -> str:
    """Match a pending adjudication to its latest real attempt, including repeated checks."""
    data = "CAST(p.detail AS jsonb)" if t.pg else "p.detail"
    return f"""
        SELECT {data} ->> 'question_id' AS question_id, {data} ->> 'rule_hash' AS rule_hash,
               {data} -> 'result' ->> 'reason' AS reason,
               {data} -> 'result' -> 'evidence_ids' AS evidence_ids,
               p.created_at,p.id
        FROM artifacts p WHERE p.kind='{KIND}' AND p.created_at<=?
          AND {data} ->> 'state' IN ('waiting','unavailable')
          AND {data} -> 'result' ->> 'status'='pending'
          AND {data} -> 'result' ->> 'question_id'={data} ->> 'question_id'
    """
