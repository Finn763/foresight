"""Read-only capacity and timing checks for existing registered seven-day assessments.

The published assessment alone owns each decision. The calculations here do
not allocate trials, adjust the selected issuance or consume any error budget.
"""

from __future__ import annotations

import json
from datetime import timedelta

from . import feasibility_math as limits
from .common import instant, iso
from .db import Ledger, Tx
from .metrics import trial_alpha

LEAD = timedelta(days=7)


def _observed(t: Tx, stamp: str, rows: list[dict]) -> dict[str, str]:
    needed = {row["question_id"] for row in rows if "observed" in row["holds"]}
    if not needed:
        return {}
    result = {}
    for item in t.all(
        """SELECT detail,created_at FROM artifacts WHERE kind='observed_window'
           AND created_at<=? ORDER BY created_at,id""",
        [stamp],
    ):
        qid = json.loads(item["detail"])["question_id"]
        if qid in needed:
            result.setdefault(qid, item["created_at"])
    return result


def _pending(t: Tx, progress: dict) -> list[dict]:
    seen = _observed(t, progress["as_of"], progress["rows"])
    result = []
    for row in progress["rows"]:
        registered_cut = instant(row["cutoff"])
        issued = instant(row["issued_at"]) if row["issued_at"] else None
        earliest = iso(issued + LEAD) if issued else None
        at = seen.get(row["question_id"])
        early = bool(at and at <= row["cutoff"])
        short = bool(at and earliest and at < earliest)
        result.append(
            dict(
                question_id=row["question_id"],
                adapter=row["adapter"],
                source_window_id=row["source_window_id"],
                market_window_id=row["market_window_id"],
                status=row["status"],
                deadline=row["deadline"],
                cutoff=row["cutoff"],
                frozen=row["locked"],
                issued_at=row["issued_at"],
                freeze_id=row["freeze_id"],
                slack_seconds=(registered_cut - issued).total_seconds() if issued else None,
                minimum_public_at=earliest,
                observed_at=at,
                observed_before_cutoff=early,
                observed_within_lead=short,
                early_risk=early or short,
                holds=row["holds"],
                baseline=row["baseline_pair"],
                zero_shot=row["zero_shot_pair"],
                market=row["market_pair"],
            )
        )
    return result


def _match(rows: list[dict], cid: str, reference: str) -> list[dict]:
    owner = "market_window_id" if reference == "market" else "source_window_id"
    return [r for r in rows if r[owner] == cid and r[reference] is not None]


def _risks(rows: list[dict], reference: str) -> dict:
    return dict(
        locked_without_pair=sum(r["frozen"] and not r[reference] for r in rows),
        observed_before_cutoff=sum(r["observed_before_cutoff"] for r in rows),
        observed_within_lead=sum(r["observed_within_lead"] for r in rows),
        early_risks=sum(r["early_risk"] for r in rows),
        clock_risks=sum(
            "event_clock" in r["holds"] or "prior_exposure" in r["holds"] for r in rows
        ),
    )


def _required(gain: float, alpha: float, floor: int, margin: float) -> int | None:
    n = limits.minimum_count(gain, alpha, margin)
    return max(floor, n) if n is not None else None


def open_summary(t: Tx, view, progress: dict) -> list[dict]:
    """Short diagnostic for pi and dashboard, using their original read transaction."""
    if progress["horizon"] != "7d":
        return []
    pending = _pending(t, progress)
    result = []
    for row in progress["windows"]:
        cid = row["id"]
        w = view.windows[cid]
        spec = w["plan"]
        if spec["horizon"] != "7d":
            continue
        group = _match(pending, cid, "baseline")
        result.append(
            dict(
                selection=row["selection"],
                test_at=row["test_at"],
                pending_events=row["pending_events"],
                event_floor=spec["min_events"],
                events_at_gain_03=_required(
                    0.03, trial_alpha(w["trial_index"]), spec["min_events"], spec["min_gain"]
                ),
                **_risks(group, "baseline"),
            )
        )
    return result


def _window(view, cid: str, item: dict, pending: list[dict]) -> dict:
    plan, alpha, p = item["plan"], item["alpha"], item["primary"]
    begin, stop = instant(plan["registered_at"]), instant(plan["test_at"])
    snapshot = view.closed.get(stop, view)
    reference = plan["reference"]
    dated = _match(pending, cid, reference)
    ids = set(plan["question_ids"])
    candidates = [
        q
        for qid, q in snapshot.questions.items()
        if qid in ids
        and q.closes_at <= stop
        and q.registered_at + LEAD <= q.closes_at
        and qid not in snapshot.voided
    ]
    by_event = {}
    for q in candidates:
        by_event[q.event_id] = max(by_event.get(q.event_id, q.closes_at), q.closes_at)
    due_days = {dt.date() for dt in by_event.values()}
    # Events with the same scheduled day provide only one unit in that test.
    # The absolute calendar envelope assumes at least one due event every day.
    day_count = (stop.date() - (begin + LEAD).date()).days + 1
    floor, margin = plan["min_events"], plan["min_gain"]
    closed = view.now > stop - LEAD
    count = len(by_event)
    paired = p["service_paired"]["events"]
    sensitivity = item["timing_sensitivity"]
    conditions = dict(
        event_floor=floor,
        margin=margin,
        minimum_coverage=plan["min_coverage"],
        gain_at_event_floor=limits.minimum_gain(floor, alpha, margin),
        events_at_gain_03=_required(0.03, alpha, floor, margin),
        events_at_gain_05=_required(0.05, alpha, floor, margin),
        days_at_gain_03=limits.minimum_count(0.03, alpha, margin),
        absolute_minimum_scheduled_days=limits.minimum_count(1.0, alpha, margin),
        absolute_minimum_public_days=limits.minimum_count(1.0, alpha, 0.0),
        calendar_days=day_count,
        gain_if_daily=limits.minimum_gain(day_count, alpha, margin),
        gain_at_current_scheduled_days=limits.minimum_gain(len(due_days), alpha, margin)
        if due_days
        else None,
        best_lower_at_registered_count_gain_03=limits.best_lower(count, 0.03, alpha)
        if count
        else None,
    )
    return dict(
        cohort_id=cid,
        selection=item["selection"],
        trial_index=plan["trial_index"],
        nominated_source=reference,
        alpha=alpha,
        as_of=item["as_of"],
        registered_at=plan["registered_at"],
        test_at=plan["test_at"],
        registration_limit=iso(stop - LEAD),
        enrollment_closed=closed,
        test_closed=view.now >= stop,
        enrolled=item["registered"],
        eligible=p["eligible"],
        pending=p["pending"],
        verified=p["service"]["n"],
        actual_answers=p["answered"]["n"],
        paired_events=paired,
        actual_paired_events=p["paired"]["events"],
        registered_events=count,
        registered_scheduled_days=len(due_days),
        scored_scheduled_days=sensitivity["scheduled_day"]["events"],
        scored_public_days=sensitivity["public_day"]["events"],
        paired_gap=max(0, floor - paired),
        not_yet_registered_gap=max(0, floor - count),
        closed_count_shortfall=closed and count < floor,
        excluded=item["exclusions"]["7d"],
        official_can_claim=item["can_claim"],
        official_reasons=item["reasons"],
        conditions=conditions,
        **_risks(dated, reference),
    )


def report(db: Ledger) -> dict:
    """Use the official roster and its own as-of clocks, including closed windows."""
    from . import checkpoints, science

    with db.tx() as t:
        now = instant(db.now())
        view = science._report_view(t, now, "benchmark")
        assessment = science._assess(view, "benchmark", "7d", "baseline", True, "official")
        progress = checkpoints.snapshot(t, view, "7d")
        pending = _pending(t, progress)
        windows = []
        for principal in assessment["annual"]:
            for trial in (principal, *principal.get("independent_tests", {}).values()):
                if trial["test_kind"] in ("primary", "independent") and trial["alpha"] is not None:
                    windows.append(_window(view, principal["cohort_id"], trial, pending))
    return dict(
        as_of=iso(now),
        diagnostic=True,
        can_claim=False,
        can_promote=False,
        horizon="7d",
        cohort="benchmark",
        windows=windows,
        pending=pending,
        calendar_example=limits.annual_scenario(),
        strategy_example=limits.candidate_limits(),
        interpretation=[
            "仅复述正式报告的决定。当前未决数、暂缺事件和条件算例都不产生分数、晋升或优势声明。",
            "逐窗去重。配对缺口以服务配对计算，含协议替代项；另列真实配对。未来新增事件可能缩小缺口。",
            "停报时间是账本记录时间。只有独立核验才能确定首次公开。实际公开须晚于计划截面并距签发至少七天。",
            "条件算例假定各等权事件的改善完全一致。事件数和聚类日数分别计算，事件平均不能代替日平均。",
            "所需样本数是特定均值下的乐观必要条件。现实波动、覆盖不足和部署保护可能要求更多证据。",
            "空的数值边界表示没有可计算样本，或指定样本数与门槛下没有可行的改善值。",
        ],
    )
