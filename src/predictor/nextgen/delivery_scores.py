"""提前一周的软件交付观察。只描述给定 UTC 截面的冻结记录。"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta

from . import metrics

_DAY = timedelta(days=1)
_EARLIEST = timedelta(hours=1)
_LATEST = timedelta(hours=48)
_ARMS = ("candidate", "baseline", "zero_shot")
_TIMES = ("opens_at", "cutoff", "start", "end", "issued_at", "verified_at")
_FIELDS = {"id", "project", *_TIMES, "outcome", *_ARMS, "refused", "review"}
_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)
_PHASES = (
    "future",
    "awaiting_issue",
    "awaiting_observation",
    "observing",
    "awaiting_verification",
    "review",
    "verified",
)


def _validate(raw: dict) -> dict:
    if type(raw) is not dict or raw.keys() != _FIELDS:
        raise ValueError("交付观察记录字段不完整或含有额外字段")
    metrics.check_id(raw["id"])
    metrics.check_id(raw["project"])
    row = raw.copy()
    row["project"] = re.sub(r"[-_.]+", "-", raw["project"].lower())
    for field in _TIMES:
        value = raw[field]
        if value is None and field in ("issued_at", "verified_at"):
            continue
        # fromisoformat 会静默截短微秒之后的尾数，边界比较前须先限制精度。
        if type(value) is not str or not _STAMP.fullmatch(value):
            raise ValueError(f"{field} 必须是精度不超过微秒的 UTC ISO 时间")
        row[field] = datetime.fromisoformat(value)

    opened = row["opens_at"]
    if (
        opened.time() != datetime.min.time()
        or row["cutoff"] - opened != _DAY
        or row["start"] - opened != 8 * _DAY
        or row["end"] - opened != 15 * _DAY
    ):
        raise ValueError("开窗须为 UTC 零点，截止、观察起止须分别相隔 1、8、15 天")
    issued = row["issued_at"]
    if issued is not None and not opened <= issued < row["cutoff"]:
        raise ValueError("签发必须在开窗当天且距目标开始超过七天")
    if type(row["refused"]) is not bool or type(row["review"]) is not bool:
        raise ValueError("拒答和复核标记必须为布尔值")
    for arm in _ARMS:
        p = row[arm]
        if p is not None and (type(p) is not float or not 0.0 <= p <= 1.0):
            raise ValueError(f"{arm} 必须为有效的浮点概率或空值")
    answered = row["candidate"] is not None
    if answered != (row["baseline"] is not None) or (answered and row["refused"]):
        raise ValueError("两个统计臂必须共同作答或共同缺失，拒答不能有统计概率")
    signed = answered or row["refused"] or row["zero_shot"] is not None
    if signed != (issued is not None):
        raise ValueError("实际签发时间与作答或明确拒答不一致")

    outcome, verified = row["outcome"], row["verified_at"]
    if (outcome is None) != (verified is None):
        raise ValueError("核验时间和结果必须同时存在或同时缺失")
    if verified is not None:
        if row["review"] or type(outcome) is not int or outcome not in (0, 1):
            raise ValueError("核验只接受无需复核的二元整数结果")
        if not _EARLIEST <= verified - row["end"] <= _LATEST:
            raise ValueError("核验时间必须在观察结束后 1 至 48 小时内")
    return row


def _phase(row: dict, as_of: datetime, issued: bool) -> str:
    if as_of < row["opens_at"]:
        return "future"
    if not issued and as_of < row["cutoff"]:
        return "awaiting_issue"
    if as_of < row["start"]:
        return "awaiting_observation"
    if as_of < row["end"]:
        return "observing"
    if row["review"]:
        return "review"
    if row["verified_at"] is not None and row["verified_at"] <= as_of:
        return "verified"
    return "awaiting_verification"


def _comparison(scored: list[dict], control: str) -> dict:
    paired = [r for r in scored if r["candidate"] is not None and r[control] is not None]
    candidate = metrics.score((r["candidate"], r["outcome"]) for r in paired)
    reference = metrics.score((r[control], r["outcome"]) for r in paired)
    skill = 1 - candidate["brier"] / reference["brier"] if reference["brier"] else None
    gains = [
        (r, (r[control] - r["outcome"]) ** 2 - (r["candidate"] - r["outcome"]) ** 2) for r in paired
    ]
    # 全部时间分组使用目标开始日。ISO 周含周年，星期几则跨周合并。
    group_by = {
        "event": lambda r: r["id"],
        "day": lambda r: r["start"].date().isoformat(),
        "week": lambda r: str(r["start"].isocalendar()[:2]),
        "weekday": lambda r: str(r["start"].isoweekday()),
        "month": lambda r: r["start"].isoformat()[:7],
        "project": lambda r: r["project"],
        "project_month": lambda r: r["project"] + "/" + r["start"].isoformat()[:7],
    }
    intervals = {}
    for dimension, group in group_by.items():
        result = metrics.clustered_test(((group(r), g) for r, g in gains), min_gain=0.0)
        intervals[dimension] = dict(groups=result["events"], gain=result["gain"], ci=result["ci"])
    return {
        "n": len(paired),
        "coverage": len(paired) / len(scored) if scored else None,
        "candidate": candidate,
        "reference": reference,
        "brier_skill": skill if skill is not None and math.isfinite(skill) else None,
        "intervals": intervals,
    }


def summarize(rows: list[dict], *, as_of: datetime) -> dict:
    """按实际签发和核验时刻截断，输入须保留无签发记录的日历目标。

    全表校验失败时抛出 ValueError。复核没有独立时间戳，调用方须提供对应截面的状态。
    counts 的七个阶段互斥。作答、拒答和缺失覆盖已冻结或已截止的题，missing 仅计
    统计臂非拒答缺失。overdue 是待核验中超出 48 小时的题数。coverage 只看已核验题。
    comparisons 只对同题实际作答配对，gain 为对照减候选的 Brier 损失，组间等权。
    """
    metrics.check_utc(as_of)
    if type(rows) is not list:
        raise ValueError("交付观察记录必须为列表")
    counts = dict.fromkeys(_PHASES, 0)
    counts.update(
        total=len(rows),
        issued=0,
        missed=0,
        statistical_answered=0,
        zero_shot_answered=0,
        refused=0,
        overdue=0,
    )
    seen = set()
    last_end = {}
    scored = []
    for row in sorted(map(_validate, rows), key=lambda r: (r["start"], r["id"])):
        project = row["project"]
        if row["id"] in seen or (project in last_end and row["start"] < last_end[project]):
            raise ValueError("目标标识重复或同一项目的观察期重叠")
        seen.add(row["id"])
        last_end[project] = row["end"]
        issued = row["issued_at"] is not None and row["issued_at"] <= as_of
        phase = _phase(row, as_of, issued)
        counts[phase] += 1
        if issued:
            counts["issued"] += 1
            counts["statistical_answered"] += row["candidate"] is not None
            counts["zero_shot_answered"] += row["zero_shot"] is not None
            counts["refused"] += row["refused"]
        elif as_of >= row["cutoff"]:
            counts["missed"] += 1
        if phase == "verified":
            scored.append(row)
        elif phase == "awaiting_verification" and as_of - row["end"] > _LATEST:
            counts["overdue"] += 1

    # 同批签发已冻结缺测情况。尚可签发且未签发时不能提前计缺失。
    frozen = counts["issued"] + counts["missed"]
    counts["missing"] = frozen - counts["statistical_answered"] - counts["refused"]
    counts["zero_shot_missing"] = frozen - counts["zero_shot_answered"]

    service, answered, coverage = {}, {}, {}
    n = len(scored)
    for arm in _ARMS:
        service[arm] = metrics.score(
            (r[arm] if r[arm] is not None else 0.5, r["outcome"]) for r in scored
        )
        answered[arm] = metrics.score((r[arm], r["outcome"]) for r in scored if r[arm] is not None)
        actual = answered[arm]["n"]
        refused = sum(r["refused"] for r in scored) if arm != "zero_shot" else 0
        coverage[arm] = dict(
            answered=actual,
            refused=refused,
            missing=n - actual - refused,
            substituted=n - actual,
            rate=actual / n if n else None,
            refusal_rate=refused / n if n else None,
        )

    return {
        "as_of": as_of.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "diagnostic_only": True,
        "official": False,
        "can_claim": False,
        "can_promote": False,
        "note": "仅作描述。目标不假定统计独立，区间不得用于优势声明或晋升。",
        "counts": counts,
        "service": service,
        "answered": answered,
        "coverage": coverage,
        "comparisons": {
            control: _comparison(scored, control) for control in ("baseline", "zero_shot")
        },
    }
