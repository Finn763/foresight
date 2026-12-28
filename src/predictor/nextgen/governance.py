"""A preregistered veto layer, never an alternative success test or score."""

import json

from .common import dumps
from .db import InvalidLedger, Tx

REVIEW_ID = "deployment-safety-20261227"
REVIEW = {
    "protocol": "prospective-1",
    "scope": "publication and live deployment only, never alter scores or loosen a decision",
    "registered_day_ci": "lower above registered min_gain",
    "public_day_ci": "lower positive",
    "sequential": "one at a time by issued_at then event_id, wait for previous verification",
    "sequential_min": 8,
    "quarters_min": 3,
    "quarters_positive": 0.75,
    "leave_one_source_out": "positive gain outside most frequent source if multiple sources",
}


def register(t: Tx, stamp: str) -> None:
    t.insert(
        "artifacts",
        id=REVIEW_ID,
        kind="deployment_safety",
        detail=dumps(REVIEW),
        created_at=stamp,
        ignore=True,
    )
    if not enabled(t, stamp):
        raise InvalidLedger("部署门槛登记时刻异常")


def enabled(t: Tx, stamp: str) -> bool:
    record = t.one("SELECT * FROM artifacts WHERE id=? AND created_at<=?", [REVIEW_ID, stamp])
    if not record:
        return False
    if record["kind"] != "deployment_safety" or json.loads(record["detail"]) != REVIEW:
        raise InvalidLedger("部署审查方案变动，暂停晋升和优势声明")
    return True


def veto(timing: dict, min_gain: float, *, single_source=False) -> list[str]:
    """Use stress diagnostics only to withhold authorization. They add no alpha budget."""
    reasons = []
    for name, limit, title in (
        ("scheduled_day", min_gain, "计划截止日"),
        ("public_day", 0, "实际公开日"),
    ):
        ci = timing.get(name, {}).get("ci")
        if not ci or ci[0] <= limit:
            reasons.append(f"按{title}聚类后改善下界不足")
    serial = timing.get("sequential", {})
    if serial.get("events", 0) < REVIEW["sequential_min"] or (serial.get("gain") or 0) <= 0:
        reasons.append("依次等待前一事件核验的非重叠样本不足或没有正改善")
    quarters = timing.get("quarters", {})
    if (
        len(quarters) < REVIEW["quarters_min"]
        or sum(q["gain"] > 0 for q in quarters.values())
        < len(quarters) * REVIEW["quarters_positive"]
    ):
        reasons.append("分季度改善不够稳定")
    leave = timing.get("without_largest_source")
    if not single_source and (not leave or not leave["events"] or (leave["gain"] or 0) <= 0):
        reasons.append("剔除最大来源后缺少正改善，无法推广到其他来源")
    return reasons
