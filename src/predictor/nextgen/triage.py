"""Read-only maintenance priorities for the caller's current transaction."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta

from . import carry, maintenance, polls, review
from .common import instant, iso
from .db import Tx
from .jobs import verification_due

# Display order also determines which manual tasks enter the short list.
_GROUPS = {
    "formal_review": ("正式争议", "manual", "按题号和复核编号检查原件与收据，保留隔离。"),
    "formal_overdue": (
        "正式核验逾期",
        "manual",
        "已到核验时间至少 24 小时，检查调度和来源，保持未决。",
    ),
    "formal_retry": ("正式待自动核验", "automatic", "已到核验时间，等待系统检查或重试，不补判。"),
    "formal_open": ("正式在途", "watch", "尚未到首次核验时间，继续观察。"),
    "legacy_conflict": ("旧标签冲突", "manual", "查旧标签、关联题或得分冲突，仅核对旧档。"),
    "legacy_market": ("旧合约待核", "manual", "核对原合约、时窗和市场终局，不能转为正式真值。"),
    "legacy_unknown": ("旧题状态异常", "manual", "旧题检查状态无法识别，核对原记录。"),
    "legacy_checked": ("旧档已核查", "reference", "保留原冲突和隔离。新证据或重新打开后再提示。"),
    "legacy_lead": ("旧题线索", "reference", "仅有标题线索，查用前核对原始公告和判据。"),
    "legacy_retry": ("旧题待重试", "automatic", "来源读取或校验失败，保留原轮询安排。"),
    "legacy_overdue": ("旧题已到期", "automatic", "追踪中的旧题到期，待来源复查，逾期不能判否。"),
    "legacy_watch": ("旧题观察中", "watch", "旧题尚未到期，按原计划观察。"),
    "legacy_reference": ("旧档待核", "reference", "旧题判据或独立凭证仍待核对，保留为隔离参考。"),
}
_BATCH_LIMIT = 5
_LEGACY_STATES = ("conflict", "settled_review", "changed", "lead", "retry", "review", "watching")
_CONFLICT_REASONS = {
    "pm_mismatch": "旧标签与市场结算相反，核对原合约和支付记录。",
    "logic_conflict": "关联题的旧标签存在逻辑冲突，核对阈值与时间窗。",
    "labeled_while_market_pending": "市场未决时已有旧标签，核对判定与结算时刻。",
    "inconsistent_resolution": "旧揭晓记录不一致，核对原始判定。",
    "multiple_resolution_logs": "存在多条旧揭晓日志，核对判定顺序。",
    "stored_score_issue": "旧得分记录异常，核对原预测和计分记录。",
}


def _formal(t: Tx, now: datetime, buckets: dict) -> int:
    cases = review.list_reviews(t)
    held = {}
    # list_reviews orders by creation time and ID. Prefer untouched records,
    # without acknowledging notes, handoffs or multiple holds on one question.
    for case in sorted(cases, key=lambda c: c["note_count"] > 0):
        qid = case["question_id"]
        if qid in held:
            held[qid]["review_count"] += 1
            continue
        held[qid] = dict(
            question_id=qid,
            review_id=case["review_id"],
            review_count=1,
            handed_off=case["handed_off"],
            reason=case["diagnosis"],
        )
    buckets["formal_review"].extend(held.values())

    # Match the scheduler's first eligible instant and the health check's
    # rolling 24-hour window. Repeated attempts are never separate tasks.
    rows = t.all(
        """SELECT q.id,q.deadline,q.rule_json FROM questions q
           WHERE q.cohort<>'replay' AND NOT EXISTS
           (SELECT 1 FROM resolutions r WHERE r.question_id=q.id)
           ORDER BY q.deadline,q.id"""
    )
    since = now - timedelta(days=1)
    recent = None
    for row in rows:
        qid = row["id"]
        if qid in held:
            continue
        deadline = instant(row["deadline"])
        if deadline > now or (eligible := verification_due(json.loads(row["rule_json"]))) > now:
            buckets["formal_open"].append(dict(question_id=qid))
            continue
        if max(deadline, eligible) <= since:
            if recent is None:
                recent = polls.recent(t, iso(since), iso(now))
            if not recent.get(qid, {}).get("valid_at"):
                reason = (
                    "近 24 小时的核验均缺合格证据，检查来源和时间戳。"
                    if qid in recent
                    else "近 24 小时没有核验回执，检查调度和任务状态。"
                )
                buckets["formal_overdue"].append(dict(question_id=qid, reason=reason))
                continue
        buckets["formal_retry"].append(dict(question_id=qid))
    return len(cases)


def _legacy_group(row: dict, meta: dict, had_lead: bool, now: datetime) -> str:
    status = row["status"]
    if status == "conflict" or meta["status"] == "conflict":
        return "legacy_conflict"
    if status in ("changed", "settled_review"):
        return "legacy_market"
    if status not in _LEGACY_STATES:
        return "legacy_unknown"
    if status == "lead" or had_lead:
        return "legacy_lead"
    if status == "retry":
        return "legacy_retry"
    if meta["monitor"] in ("pm", "rss") and instant(row["deadline"]) <= now:
        return "legacy_overdue"
    return "legacy_watch" if status == "watching" else "legacy_reference"


def _legacy(t: Tx, now: datetime, buckets: dict) -> dict:
    # The list folds each watch to its latest check. Recover original flags
    # and earlier leads without forwarding free-form reasons or private titles.
    watches = {
        r["id"]: r
        for r in t.all(
            """SELECT w.id,w.metadata,l.watch_id AS lead FROM watchlist w
               LEFT JOIN (SELECT DISTINCT watch_id FROM watch_checks WHERE status='lead') l
               ON l.watch_id=w.id WHERE w.origin='legacy' AND w.eligibility='legacy_only'"""
        )
    }
    rows = carry.list_reviews(t, limit=len(watches))
    inspected = maintenance.inspected(t, iso(now))
    statuses = dict.fromkeys(_LEGACY_STATES, 0)
    statuses["unknown"] = 0
    for row in rows:
        qid = row["question_id"]
        watch = watches[qid]
        meta = json.loads(watch["metadata"])
        status = row["status"] if row["status"] in _LEGACY_STATES else "unknown"
        statuses[status] += 1
        group = _legacy_group(row, meta, bool(watch["lead"]), now)
        if qid in inspected and group in ("legacy_conflict", "legacy_market"):
            group = "legacy_checked"
        item = dict(question_id=qid, status=status)
        if group == "legacy_conflict":
            flags = meta.get("flags", ())
            for flag, reason in _CONFLICT_REASONS.items():
                if flag in flags:
                    item["reason"] = reason
                    break
        elif group == "legacy_market":
            item["reason"] = (
                "市场已结算，旧题仍须核对判据和时窗。"
                if status == "settled_review"
                else "合约状态、规则或证据有变，核对原始快照。"
            )
        buckets[group].append(item)
    statuses["archived"] = len(watches) - len(rows)
    return statuses


def summary(t: Tx, as_of: str) -> dict:
    """Summarize the current snapshot. The clock is for due times, not historical replay.

    Each group counts questions, including unresolved formal questions and
    disputed exclusions, plus unarchived legacy watches. legacy_reviews follows
    the dashboard's original non-watching denominator. legacy_statuses counts
    latest states separately from priority groups. Each group previews up to
    three IDs. Only manual groups fill the first batch, with one actionable
    review pair per question. The full lists remain authoritative. The monthly
    target is not measured time.
    """
    now = instant(as_of)
    buckets = defaultdict(list)
    records = _formal(t, now, buckets)
    statuses = _legacy(t, now, buckets)
    legacy_total = sum(statuses.values())
    groups, batch = [], []
    manual = 0
    for name, (label, mode, reason) in _GROUPS.items():
        items = buckets[name]
        groups.append(
            dict(
                key=name,
                label=label,
                mode=mode,
                count=len(items),
                reason=reason,
                question_ids=[item["question_id"] for item in items[:3]],
            )
        )
        if mode == "manual":
            manual += len(items)
            for item in items[: _BATCH_LIMIT - len(batch)]:
                batch.append({"group": name, "review_id": None, "reason": reason, **item})
    effort = maintenance.totals(t, iso(now))
    return dict(
        as_of=iso(now),
        monthly_target_minutes=maintenance.MONTHLY_TARGET,
        maintenance={k: v for k, v in effort.items() if k != "ticket"},
        batch_limit=_BATCH_LIMIT,
        counts=dict(
            grouped_questions=sum(map(len, buckets.values())),
            formal_questions=sum(
                len(rows) for k, rows in buckets.items() if k.startswith("formal_")
            ),
            formal_review_records=records,
            formal_review_questions=len(buckets["formal_review"]),
            manual_questions=manual,
            legacy_total=legacy_total,
            legacy_reviews=legacy_total - statuses["watching"] - statuses["archived"],
            legacy_watching=statuses["watching"],
            legacy_archived=statuses["archived"],
            legacy_checked=len(buckets["legacy_checked"]),
        ),
        legacy_statuses=statuses,
        groups=groups,
        first_batch=batch,
    )
