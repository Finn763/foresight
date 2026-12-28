"""只在已授权概率变换之间进行前瞻实验。此模块不读取时钟、模型、数据库或配置。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from statistics import fmean
from typing import Literal, TypedDict

from .metrics import (
    COHORTS,
    DOMAINS,
    Cohort,
    Domain,
    Question,
    check_id,
    check_number,
    check_utc,
    clustered_test,
    event_knowledge,
    question_index,
    sensitivity_upper,
    timing_sensitivity,
    trial_alpha,
)

type Cause = Literal[
    "insufficient_lead",
    "data_missing",
    "source_error",
    "time_leakage",
    "definition_error",
    "reasoning_error",
    "base_rate_error",
    "model_bias",
    "calibration_error",
    "resolution_error",
    "randomness",
    "pending",
    "ok",
]
type Status = Literal["registered", "testing", "promoted", "retired", "rolled_back"]

# 候选和决策只能引用此处的版本。不得从模型返回值加载权重、提示词、工具或代码。
_RULES = {
    "model_bias": ("shrink-v1", "把系统输出向中性概率收缩 25%"),
    "calibration_error": ("temper-v1", "将概率的对数几率减半"),
    "base_rate_error": ("base-v1", "给同截面基准率 40% 权重"),
    "reasoning_error": ("expert-v1", "给同截面领域模型 30% 权重"),
}
_STRATEGIES = {f"{name}:{domain}" for name, _ in _RULES.values() for domain in DOMAINS}


def _digest(obj: object) -> str:
    data = json.dumps(obj, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _instant(stamp: str) -> datetime:
    if not isinstance(stamp, str):
        raise ValueError("落库时间必须是 UTC ISO 字符串")
    value = datetime.fromisoformat(stamp)
    check_utc(value)
    return value


class Attribution(TypedDict):
    question_id: str
    event_id: str
    domain: Domain
    cohort: Cohort
    resolved_at: str | None
    cause: Cause
    detail: str
    loss: float | None
    eligible: bool


def attribute_error(
    question: Question,
    probability: float | None,
    *,
    baseline: float | None = None,
    raw: float | None = None,
    specialist: float | None = None,
    evidence_count: int | None = None,
    cutoff_at: datetime | None = None,
    latest_evidence_at: datetime | None = None,
    source_error: bool = False,
    definition_error: bool = False,
    resolution_error: bool = False,
    reasoning_error: bool = False,
) -> Attribution:
    """诊断提供可复核的候选解释，不从单题反推因果。审计标志必须来自独立检查。"""
    q = question
    for p in (probability, baseline, raw, specialist):
        if p is not None:
            check_number(p)
    if any(
        type(f) is not bool
        for f in (source_error, definition_error, resolution_error, reasoning_error)
    ):
        raise ValueError("审计标记必须为布尔值")
    if evidence_count is not None and (type(evidence_count) is not int or evidence_count < 0):
        raise ValueError("证据数必须为非负整数")
    if cutoff_at is not None:
        check_utc(cutoff_at)
    if latest_evidence_at is not None:
        check_utc(latest_evidence_at)
        if cutoff_at is None:
            raise ValueError("核对证据可得时间需要信息截止时间")
    loss = None
    cause: Cause
    if resolution_error:
        cause, detail = "resolution_error", "揭晓存在争议或已被排除，禁止用于训练"
    elif not q.verified:
        cause, detail = "pending", "未获独立核验，暂不归因"
    elif definition_error:
        cause, detail = "definition_error", "问题定义或判定规则存在缺陷"
    elif cutoff_at and (
        not q.registered_at <= cutoff_at < q.deadline
        or (latest_evidence_at and latest_evidence_at > cutoff_at)
    ):
        cause, detail = "time_leakage", "信息截面在允许区间外，或证据晚于信息截止时刻"
    elif source_error:
        cause, detail = "source_error", "来源校验失败，隔离本条记录"
    elif probability is None or evidence_count == 0:
        cause, detail = "data_missing", "缺少预测或有效证据"
    else:
        loss = (probability - q.outcome) ** 2

        def better(alt: float | None) -> bool:
            return alt is not None and loss - (alt - q.outcome) ** 2 >= 0.015

        if loss < 0.25:
            cause, detail = "ok", "本题未触发方向错误诊断"
        elif reasoning_error:
            cause, detail = "reasoning_error", "独立检查发现论证缺陷"
        elif better(raw):
            cause, detail = "calibration_error", "校准使本题 Brier 损失增加，待跨事件验证"
        elif better(baseline):
            cause, detail = "base_rate_error", "同期简单基准优于系统，可能低估了基准率的价值"
        elif better(specialist):
            cause, detail = "reasoning_error", "同期领域模型更优，需复核研究与推理"
        elif abs(probability - 0.5) >= 0.2:
            cause, detail = "model_bias", "高置信方向错误，疑似过度自信"
        else:
            cause, detail = "randomness", "缺乏可区分的系统性失误证据，保留随机性解释"
    return Attribution(
        question_id=q.question_id,
        event_id=q.event_id,
        domain=q.domain,
        cohort=q.cohort,
        resolved_at=q.resolved_at.isoformat() if q.resolved_at else None,
        cause=cause,
        detail=detail,
        loss=loss,
        eligible=cause in _RULES,
    )


class Candidate(TypedDict):
    candidate_id: str
    status: Literal["candidate"]
    hypothesis: str
    cause: Cause
    strategy: str
    domain: Domain
    support_event_ids: list[str]
    training_event_ids: list[str]
    trained_through: str
    isolated: bool


def _candidate(
    cause: Cause,
    domain: Domain,
    support: list[str],
    training: list[str],
    through: str,
    isolated: bool,
) -> Candidate:
    if cause not in _RULES or domain not in DOMAINS or type(isolated) is not bool:
        raise ValueError("候选不在授权列表")
    for event in training + support:
        check_id(event)
    if (
        len(support) < 3
        or sorted(set(support)) != support
        or sorted(set(training)) != training
        or not set(support).issubset(training)
    ):
        raise ValueError("候选需要至少三个独立事件，并登记完整训练事件")
    _instant(through)
    name, action = _RULES[cause]
    strategy = f"{name}:{domain}"
    return Candidate(
        candidate_id=_digest([strategy, support, training, through, isolated]),
        status="candidate",
        strategy=strategy,
        cause=cause,
        domain=domain,
        support_event_ids=support,
        training_event_ids=training,
        trained_through=through,
        isolated=isolated,
        hypothesis=f"在 {domain} 领域{action}，未来独立事件的配对 Brier 增益应超过登记门槛",
    )


def propose_candidates(
    attributions: Iterable[Attribution], *, isolated: bool = False
) -> list[Candidate]:
    """只按去重后的失败事件数排序。所有看过结果的事件均从后续样本外验证中剔除。"""
    support: dict[tuple[Domain, Cause], set[str]] = defaultdict(set)
    training, times = set(), []
    for a in attributions:
        if a["cohort"] not in COHORTS or a["domain"] not in DOMAINS:
            raise ValueError("未知归因领域或队列")
        if (a["cohort"] == "replay") != isolated or a["resolved_at"] is None:
            continue
        check_id(a["event_id"])
        times.append(_instant(a["resolved_at"]))
        training.add(a["event_id"])
        if a["eligible"] is True and a["cause"] in _RULES and a["loss"] is not None:
            check_number(a["loss"])
            if a["loss"] >= 0.25:
                support[a["domain"], a["cause"]].add(a["event_id"])
    return [
        _candidate(cause, domain, sorted(ids), sorted(training), max(times).isoformat(), isolated)
        for (domain, cause), ids in sorted(support.items(), key=lambda x: (-len(x[1]), x[0]))
        if len(ids) >= 3
    ]


def predict_strategy(
    strategy: str,
    probability: float,
    *,
    domain: Domain,
    baseline: float | None = None,
    specialist: float | None = None,
) -> float:
    """授权变换只读取冻结时可用的概率。缺少相应输入或超出领域时保持原值。"""
    check_number(probability)
    for p in (baseline, specialist):
        if p is not None:
            check_number(p)
    if domain not in DOMAINS or not isinstance(strategy, str):
        raise ValueError("领域或策略标识无效")
    if strategy == "identity":
        return probability
    if strategy not in _STRATEGIES:
        raise ValueError("禁止执行未授权的策略")
    name, scope = strategy.split(":")
    if domain != scope:
        return probability
    if name == "shrink-v1":
        return 0.75 * probability + 0.125
    if name == "temper-v1":
        a = math.sqrt(probability)
        return a / (a + math.sqrt(1 - probability))
    if name == "base-v1" and baseline is not None:
        return 0.6 * probability + 0.4 * baseline
    if name == "expert-v1" and specialist is not None:
        return 0.7 * probability + 0.3 * specialist
    return probability


class Decision(TypedDict):
    status: Status
    at: str
    reason: str
    stats: dict


class Evidence(TypedDict):
    event_id: str
    group_id: str
    issued_at: str
    label: str
    pair_digest: str
    look: int


class _Plan(TypedDict):
    experiment_id: str
    hypothesis: str
    strategy: str
    incumbent: str
    domain: Domain
    cohort: Cohort
    candidate: Candidate
    registered_at: str
    test_at: str
    trial_index: int
    alpha: float
    horizon: str
    min_events: int
    min_gain: float
    monitor_days: int
    min_monitor_events: int
    rollback_margin: float
    isolated: bool


class Experiment(_Plan):
    plan_hash: str
    status: Status
    active_strategy: str
    history: list[Decision]
    reason: str
    stats: dict
    promoted_at: str | None
    excluded_event_ids: list[str]
    validation_snapshot: str | None
    validation_labels: dict[str, str]
    monitor_gains: dict[str, float]
    evidence: dict[str, Evidence]
    monitor_bounds: dict[str, float]
    prior_events: dict[str, str]
    look: int
    last_at: str
    digest: str


def _seal(state: Experiment) -> Experiment:
    state["digest"] = _digest({k: v for k, v in state.items() if k != "digest"})
    return state


def _verify(state: Experiment) -> None:
    if state.get("digest") != _digest({k: v for k, v in state.items() if k != "digest"}):
        raise ValueError("实验内容已变更，请从不可变决策日志重载")
    if (
        state["plan_hash"] != _digest({k: state[k] for k in _Plan.__required_keys__})
        or state["alpha"] != trial_alpha(state["trial_index"]) / 2
    ):
        raise ValueError("实验决策与冻结的检验计划不一致")
    if state["active_strategy"] != (
        state["strategy"] if state["status"] == "promoted" else state["incumbent"]
    ):
        raise ValueError("实验状态与活动策略不一致")


def _record(state: Experiment, status: Status, at: datetime, reason: str, stats: dict) -> None:
    state["history"].append(Decision(status=status, at=at.isoformat(), reason=reason, stats=stats))
    state["status"], state["reason"], state["stats"] = status, reason, stats
    state["active_strategy"] = state["strategy"] if status == "promoted" else state["incumbent"]


def register_experiment(
    candidate: Candidate,
    *,
    experiment_id: str,
    registered_at: datetime,
    test_at: datetime,
    trial_index: int,
    cohort: Cohort = "benchmark",
    incumbent: str = "identity",
    horizon: Literal["1d", "7d", "30d"] = "1d",
    min_events: int = 300,
    min_gain: float = 0.015,
    monitor_days: int = 90,
    min_monitor_events: int = 50,
    rollback_margin: float = 0.015,
) -> Experiment:
    """一次性冻结晋升检验。给此试验的错误预算一半用于晋升，另一半分配给后续监测。"""
    check_id(experiment_id)
    check_utc(registered_at)
    check_utc(test_at)
    if candidate != _candidate(
        candidate["cause"],
        candidate["domain"],
        candidate["support_event_ids"],
        candidate["training_event_ids"],
        candidate["trained_through"],
        candidate["isolated"],
    ):
        raise ValueError("候选定义已被改写")
    if registered_at <= _instant(candidate["trained_through"]) or test_at <= registered_at:
        raise ValueError("训练揭晓、注册、检验时间必须严格递增")
    isolated = candidate["isolated"]
    if (
        cohort not in COHORTS
        or isolated != (cohort == "replay")
        or isolated != experiment_id.startswith("demo:")
    ):
        raise ValueError("演练只能使用 demo: 命名空间和隔离的 replay 队列")
    domain = candidate["domain"]
    if incumbent != "identity" and (
        incumbent not in _STRATEGIES or not incumbent.endswith(":" + domain)
    ):
        raise ValueError("现役策略超出授权领域")
    if incumbent == candidate["strategy"]:
        raise ValueError("候选与现役策略相同")
    if horizon not in ("1d", "7d", "30d"):
        raise ValueError("实验须登记固定提前量")
    if type(min_events) is not int or min_events < 300:
        raise ValueError("晋升至少需要 300 个独立事件")
    if type(min_monitor_events) is not int or min_monitor_events < 30:
        raise ValueError("回退检验至少需要 30 个独立事件")
    if type(monitor_days) is not int or not 1 <= monitor_days <= 3650:
        raise ValueError("监测窗口天数超出范围")
    check_number(min_gain, 0.015, 1)
    check_number(rollback_margin, 1e-9, 1)
    stamp = registered_at.isoformat()
    plan = dict(
        experiment_id=experiment_id,
        hypothesis=candidate["hypothesis"],
        strategy=candidate["strategy"],
        incumbent=incumbent,
        domain=domain,
        cohort=cohort,
        candidate=deepcopy(candidate),
        registered_at=stamp,
        test_at=test_at.isoformat(),
        trial_index=trial_index,
        alpha=trial_alpha(trial_index) / 2,
        horizon=horizon,
        min_events=min_events,
        min_gain=min_gain,
        monitor_days=monitor_days,
        min_monitor_events=min_monitor_events,
        rollback_margin=rollback_margin,
        isolated=isolated,
    )
    state = Experiment(
        **plan,
        plan_hash=_digest(plan),
        status="registered",
        active_strategy=incumbent,
        history=[],
        reason="",
        stats={},
        promoted_at=None,
        look=0,
        last_at=stamp,
        excluded_event_ids=candidate["training_event_ids"].copy(),
        validation_snapshot=None,
        validation_labels={},
        monitor_gains={},
        evidence={},
        monitor_bounds={},
        prior_events={},
        digest="",
    )
    _record(state, "registered", registered_at, "已冻结候选、对照、样本外规则与检验计划", {})
    return _seal(state)


class ShadowPair(TypedDict):
    experiment_id: str
    plan_hash: str
    isolated: bool
    phase: Literal["validation", "monitor"]
    question_id: str
    event_id: str
    group_id: str
    registered_at: str
    closes_at: str
    issued_at: str
    cutoff_at: str
    probability: float
    baseline: float | None
    specialist: float | None
    incumbent_p: float
    candidate_p: float


def _lead(state: Experiment) -> timedelta:
    return timedelta(days=int(state["horizon"][:-1]))


def _meets_lead(issued: datetime, lead: timedelta, public: datetime | None) -> bool:
    """只否决已选签发，不能根据后来核实的公开时刻改选早一轮。"""
    return public is None or (issued < public and public - issued >= lead)


def _scope(
    state: Experiment, q: Question, start: datetime, end: datetime | None, excluded: set[str]
) -> bool:
    return (
        q.cohort == state["cohort"]
        and q.domain == state["domain"]
        and start <= q.registered_at <= q.closes_at - _lead(state)
        and (end is None or q.closes_at <= end)
        and q.event_id not in excluded
    )


def _make_pair(
    state: Experiment,
    q: Question,
    group_id: str,
    issued_at: datetime,
    cutoff: datetime,
    probability: float,
    baseline: float | None,
    specialist: float | None,
    phase: Literal["validation", "monitor"],
) -> ShadowPair:
    check_id(group_id)
    check_utc(issued_at)
    check_utc(cutoff)
    if not q.registered_at <= cutoff <= issued_at <= q.closes_at - _lead(state):
        raise ValueError("配对信息截止或冻结时刻不在已登记的预测窗口内")

    def predict(strategy: str) -> float:
        return predict_strategy(
            strategy, probability, domain=q.domain, baseline=baseline, specialist=specialist
        )

    return ShadowPair(
        experiment_id=state["experiment_id"],
        plan_hash=state["plan_hash"],
        phase=phase,
        isolated=state["isolated"],
        question_id=q.question_id,
        event_id=q.event_id,
        registered_at=q.registered_at.isoformat(),
        closes_at=q.closes_at.isoformat(),
        group_id=group_id,
        issued_at=issued_at.isoformat(),
        cutoff_at=cutoff.isoformat(),
        probability=probability,
        baseline=baseline,
        specialist=specialist,
        incumbent_p=predict(state["incumbent"]),
        candidate_p=predict(state["strategy"]),
    )


def shadow_pair(
    state: Experiment,
    question: Question,
    *,
    group_id: str,
    issued_at: datetime,
    probability: float,
    baseline: float | None = None,
    specialist: float | None = None,
    cutoff_at: datetime | None = None,
) -> ShadowPair | None:
    """在冻结轮生成背景配对，超出实验范围返回 None，绝不在已揭晓题上补算实验预测。"""
    _verify(state)
    check_utc(issued_at)
    q = question
    if q.outcome is not None or q.resolved_at or q.known_at:
        raise ValueError("只能在尚未知晓结果时冻结实验配对")
    if state["status"] in ("retired", "rolled_back"):
        return None
    monitoring = state["status"] == "promoted"
    start = _instant(state["promoted_at"] or state["registered_at"])
    end = None if monitoring else _instant(state["test_at"])
    if not _scope(
        state, q, start, end, set(state["excluded_event_ids"])
    ) or issued_at > q.closes_at - _lead(state):
        return None
    if issued_at < _instant(state["last_at"]):
        raise ValueError("禁止倒填早于最近决策时间的配对")
    return _make_pair(
        state,
        q,
        group_id,
        issued_at,
        cutoff_at or issued_at,
        probability,
        baseline,
        specialist,
        "monitor" if monitoring else "validation",
    )


def _pairs_by_question(
    state: Experiment, pairs: Iterable[ShadowPair], qs: dict[str, Question], as_of: datetime
) -> dict[str, list[ShadowPair]]:
    """重放白名单函数验证每个封存对，不接受外部送入的自报得分。"""
    rows: dict[str, dict[str, ShadowPair]] = defaultdict(dict)
    training = set(state["candidate"]["training_event_ids"])
    for pair in pairs:
        issued = _instant(pair["issued_at"])
        if issued > as_of:
            continue
        q = qs.get(pair["question_id"])
        if q is None:
            raise ValueError("实验配对缺少对应的登记题")
        phase = pair["phase"]
        if phase == "validation":
            start, end = _instant(state["registered_at"]), _instant(state["test_at"])
        elif phase == "monitor" and state["promoted_at"]:
            start, end = _instant(state["promoted_at"]), None
        else:
            raise ValueError("实验阶段不匹配")
        if not _scope(state, q, start, end, training):
            raise ValueError("实验配对超出登记范围")
        expected = _make_pair(
            state,
            q,
            pair["group_id"],
            issued,
            _instant(pair["cutoff_at"]),
            pair["probability"],
            pair["baseline"],
            pair["specialist"],
            phase,
        )
        if pair != expected or rows[q.question_id].setdefault(pair["group_id"], pair) != pair:
            raise ValueError("实验配对与冻结记录不符或存在冲突")
    return {i: list(group.values()) for i, group in rows.items()}


def _label(q: Question) -> str:
    return _digest(
        [
            q.event_id,
            q.domain,
            q.cohort,
            q.registered_at.isoformat(),
            q.closes_at.isoformat(),
            q.deadline.isoformat(),
            q.verified,
            int(q.outcome) if q.verified else None,
            q.resolved_at.isoformat() if q.resolved_at else None,
        ]
    )


def _snapshot(eligible: list[Question], groups: dict[str, list[ShadowPair]], at: datetime) -> str:
    """比较此前已见的登记、原始配对和真值。只允许其后新登记、预测或核验的增量。"""
    rows = []
    for q in eligible:
        if q.registered_at > at:
            continue
        labels = _label(q) if q.scorable(at) else None
        frozen = sorted(
            (r["group_id"], _digest(r))
            for r in groups.get(q.question_id, ())
            if _instant(r["issued_at"]) <= at
        )
        rows.append(
            (
                q.question_id,
                q.event_id,
                q.registered_at.isoformat(),
                q.closes_at.isoformat(),
                labels,
                frozen,
            )
        )
    return _digest(sorted(rows))


def _harm_test(gains: Iterable[tuple[str, float]], margin: float, alpha: float) -> dict:
    test = clustered_test(((i, -g) for i, g in gains), min_gain=margin, alpha=alpha)
    if test["ci"]:
        # 输出保持「正数为新策略更好」的约定。单侧 p 值检验的是损害。
        test["ci"] = [-test["ci"][1], -test["ci"][0]]
        test["gain"] = -test["gain"]
    return test


def _chosen(rows: list[ShadowPair]) -> ShadowPair | None:
    # _make_pair 已逐条验证日历上界。先选一轮，再验揭晓时点，绝不向前回找。
    return max(rows, key=lambda r: (_instant(r["issued_at"]), r["group_id"]), default=None)


def _complete_inputs(state: Experiment, pair: ShadowPair) -> bool:
    for strategy in (state["incumbent"], state["strategy"]):
        if strategy.startswith("base-v1:") and pair["baseline"] is None:
            return False
        if strategy.startswith("expert-v1:") and pair["specialist"] is None:
            return False
    return True


def _statistics(
    state: Experiment,
    eligible: list[Question],
    groups: dict[str, list[ShadowPair]],
    at: datetime,
    known: dict[str, datetime],
    *,
    verified: dict[str, datetime],
    monitoring: bool,
    inspect: bool = True,
) -> dict:
    selected = {q.question_id: _chosen(groups.get(q.question_id, [])) for q in eligible}
    stats = {
        "eligible": len(eligible),
        "pairs": sum(row is not None for row in selected.values()),
        "checked_at": at.isoformat(),
    }
    if not inspect:
        return stats
    lead = _lead(state)
    contaminated = {}
    for q in eligible:
        row = selected[q.question_id]
        issued = _instant(row["issued_at"]) if row else q.registered_at
        # 撤销不能抹去签发时已公开的信息。计分的完整提前量只由仍有效的核验确定。
        exposure = known.get(q.event_id)
        public = verified.get(q.event_id)
        if exposure and exposure <= issued:
            contaminated[q.event_id] = exposure.isoformat()
        elif public and not _meets_lead(issued, lead, public):
            contaminated[q.event_id] = public.isoformat()

    gains, absent, evidence, timed = [], [], {}, []
    for q in eligible:
        row = selected[q.question_id]
        if (
            not row
            or not _complete_inputs(state, row)
            or not q.scorable(at)
            or q.event_id in contaminated
            or q.deadline <= q.closes_at - lead
            or not q.on_time(_instant(row["issued_at"]), lead)
        ):
            absent.append(q.event_id)
            continue
        gain = (row["incumbent_p"] - q.outcome) ** 2 - (row["candidate_p"] - q.outcome) ** 2
        gains.append((q.event_id, gain))
        timed.append((q, _instant(row["issued_at"]), gain))
        evidence[q.question_id] = Evidence(
            event_id=q.event_id,
            group_id=row["group_id"],
            issued_at=row["issued_at"],
            label=_label(q),
            pair_digest=_digest(row),
            look=state["look"],
        )
    stats["known_events"] = contaminated
    alpha = state["alpha"]
    if monitoring:
        # 每次预算平分给本期和累计检验。未决、漏答或不可比样本只在敏感性界中取 +1。
        alpha /= 2 * state["look"] * (state["look"] + 1)
        margin = state["rollback_margin"]
        test = _harm_test(gains, margin, alpha)
        grouped = defaultdict(list)
        for event, gain in gains:
            grouped[event].append(gain)
        missing = set(absent)
        for event in absent:
            grouped[event].append(1.0)
        complete = {k: fmean(v) for k, v in grouped.items() if k not in missing}
        bounds = {k: fmean(grouped[k]) for k in missing}
        state["monitor_gains"].update(complete)
        state["monitor_bounds"].update(bounds)
        stats["complete_events"] = len(complete)
        if missing:
            stats["best_case_upper"] = sensitivity_upper(complete, bounds, alpha=alpha)
        cumulative = _harm_test(state["monitor_gains"].items(), margin, alpha)
        if state["monitor_bounds"]:
            cumulative["p_value"] = None
            cumulative["best_case_upper"] = sensitivity_upper(
                state["monitor_gains"], state["monitor_bounds"], alpha=alpha
            )
        stats["cumulative"] = cumulative
    else:
        test = clustered_test(gains, min_gain=state["min_gain"], alpha=alpha)
    if absent:
        test["p_value"] = None
    stats["timing_sensitivity"] = timing_sensitivity(
        timed, alpha=alpha, min_gain=state["min_gain"], prior_events=verified
    )
    # 仅保存能影响后续授权或监测的证据。验证中间态不公开得分。
    if monitoring or len(gains) == len(eligible):
        state["evidence"].update(evidence)
    return {**stats, "scored": len(gains), "direction": "harm" if monitoring else "gain", **test}


def _validate(
    state: Experiment,
    qs: dict[str, Question],
    groups: dict[str, list[ShadowPair]],
    as_of: datetime,
    known: dict[str, datetime],
    current: dict[str, datetime],
) -> None:
    start, end = _instant(state["registered_at"]), _instant(state["test_at"])
    excluded = set(state["excluded_event_ids"])
    eligible = [
        q
        for q in qs.values()
        if q.registered_at <= as_of and _scope(state, q, start, end, excluded)
    ]
    previous = state["validation_snapshot"]
    if previous and previous != _snapshot(eligible, groups, _instant(state["last_at"])):
        raise ValueError("实验历史快照发生变化，须核查缺题、回填、标签撤销或配对改写")
    state["validation_snapshot"] = _snapshot(eligible, groups, min(as_of, end))
    if as_of < end and state["validation_snapshot"] == previous:
        return
    at = min(as_of, end)
    stats = _statistics(
        state,
        eligible,
        groups,
        at,
        known,
        verified=event_knowledge(qs.values(), at, replay=state["isolated"], verified_only=True),
        monitoring=False,
        inspect=as_of >= end,
    )
    state["stats"] = stats
    if as_of < end:
        if stats["pairs"] and state["status"] == "registered":
            _record(state, "testing", as_of, "已冻结背景配对，等待预定样本外检验", stats)
        return
    if stats["known_events"]:
        reason = "签发距同事件首次公开不足登记提前量，样本外资格失效，禁止晋升"
    elif stats["scored"] != stats["eligible"]:
        reason = "存在漏配对、提前揭晓、过晚预测或未核验真值，禁止晋升"
    elif stats["events"] < state["min_events"]:
        reason = "检验日独立样本外事件不足，结束本轮实验"
    elif stats["ci"][0] <= state["min_gain"]:
        reason = "配对 Brier 增益置信下界未超过预设门槛"
    elif invalid := _invalidated(state, qs, groups, current, True):
        # 迟到或被撤销的公开记录不能被用于放宽授权。保持检验日统计，另记安全否决。
        reason = "同事件历史暴露不满足登记提前量，禁止晋升"
        stats = {**stats, "invalidated_question_ids": invalid, "safety_stop": True}
    else:
        state["promoted_at"] = as_of.isoformat()
        state["validation_labels"] = {q.question_id: _label(q) for q in eligible}
        state["excluded_event_ids"] = sorted(excluded.union(q.event_id for q in eligible))
        _record(state, "promoted", as_of, "独立事件样本外检验通过，保留前任策略并开始监测", stats)
        return
    _record(state, "retired", as_of, reason, stats)


def _invalidated(
    state: Experiment,
    qs: dict[str, Question],
    groups: dict[str, list[ShadowPair]],
    known: dict[str, datetime],
    complete: bool,
) -> list[str]:
    """账本传入全量快照。独立内存调用也可逐个批次追加，重送批次必须完整。"""
    evidence = state["evidence"]
    lead = _lead(state)
    replayed = {r["look"] for i, r in evidence.items() if i in qs}
    invalid = []
    for qid, r in evidence.items():
        q = qs.get(qid)
        when = known.get(r["event_id"])
        if not _meets_lead(_instant(r["issued_at"]), lead, when):
            invalid.append(qid)
        elif not q and not complete and r["look"] not in replayed:
            continue
        elif (
            not q
            or _label(q) != r["label"]
            or _digest(_chosen(groups.get(qid, []))) != r["pair_digest"]
        ):
            invalid.append(qid)
    return sorted(invalid)


def _look_ends(state: Experiment, as_of: datetime) -> Iterator[datetime]:
    start = _instant(state["promoted_at"])
    window = timedelta(days=state["monitor_days"])
    for look in range(state["look"] + 1, (as_of - start) // window + 1):
        yield start + look * window


def _monitor(
    state: Experiment,
    qs: dict[str, Question],
    groups: dict[str, list[ShadowPair]],
    as_of: datetime,
    complete: bool,
    knowledge: Callable[[datetime], dict[str, datetime]],
) -> None:
    start = _instant(state["promoted_at"])

    def stopped(known: dict[str, datetime]) -> bool:
        invalidated = _invalidated(state, qs, groups, known, complete)
        if not invalidated and state["evidence"]:
            return False
        state["monitor_gains"].clear()
        state["monitor_bounds"].clear()
        _record(
            state,
            "rolled_back",
            as_of,
            "晋升或监测的标签、事件资格或冻结配对失效，保护性恢复前任策略",
            {"invalidated_question_ids": invalidated, "safety_stop": True},
        )
        return True

    window = timedelta(days=state["monitor_days"])
    excluded = set(state["excluded_event_ids"])
    # 分组只使用预先可知的原定截止时间。核验延迟或提前揭晓不能改变风险集。
    for right in _look_ends(state, as_of):
        known = knowledge(right)
        if stopped(known):
            return
        left = right - window
        state["look"] += 1
        eligible = [
            q
            for q in qs.values()
            if left < q.closes_at <= right and _scope(state, q, start, None, excluded)
        ]
        stats = _statistics(
            state,
            eligible,
            groups,
            right,
            known,
            verified=event_knowledge(
                qs.values(), right, replay=state["isolated"], verified_only=True
            ),
            monitoring=True,
        )
        excluded.update(q.event_id for q in eligible)
        state["excluded_event_ids"] = sorted(excluded)
        sufficient = [
            s
            for s in (stats, stats["cumulative"])
            if s.get("complete_events", s["events"]) >= state["min_monitor_events"]
        ]
        for s in sufficient:
            upper = s["best_case_upper"] if "best_case_upper" in s else s["ci"][1]
            if upper < -state["rollback_margin"]:
                reason = (
                    "未知增益按最有利情形处理仍越过损害门槛，恢复前任策略"
                    if "best_case_upper" in s
                    else "新增事件证实表现退步，自动恢复前任策略"
                )
                _record(state, "rolled_back", as_of, reason, stats)
                return
        if stats["scored"] < stats["eligible"]:
            reason = "本期存在未决或漏配对，保留告警，未越过保守回退门槛"
        elif not sufficient:
            reason = "本期和累计独立事件不足，不作退步结论"
        else:
            reason = "本期未达到预设回退门槛"
        _record(state, "promoted", as_of, reason, stats)
    # 非检验日也要立即撤销。补跑时首窗新采纳的证据可能在末窗后才失效。
    stopped(knowledge(as_of))


def advance_experiment(
    state: Experiment,
    pairs: Iterable[ShadowPair],
    questions: Iterable[Question],
    *,
    as_of: datetime,
    complete_ledger: bool = False,
) -> Experiment:
    """输入完整账本快照，返回新状态。对相同输入幂等。终态不允许重新检验。"""
    _verify(state)
    check_utc(as_of)
    if as_of < _instant(state["last_at"]):
        raise ValueError("实验时钟不能倒退")
    result = deepcopy(state)
    if state["status"] in ("retired", "rolled_back"):
        return result
    # 旧决策可读。缺少可追溯监测证据的旧晋升不得继续生效。
    result.setdefault("evidence", {})
    result.setdefault("monitor_bounds", {})
    previous = result.setdefault("prior_events", {})
    qs = question_index(questions)
    groups = _pairs_by_question(state, pairs, qs, as_of)

    def knowledge(at: datetime) -> dict[str, datetime]:
        known = event_knowledge(qs.values(), at, replay=state["isolated"])
        # 仅合并本轮开始前已见的暴露。末次查询才可核验的记录不能倒灌至早期窗口。
        for event, stamp in previous.items():
            prior = _instant(stamp)
            known[event] = min(known.get(event, prior), prior)
        return known

    known = knowledge(as_of)
    if state["status"] == "promoted":
        _monitor(result, qs, groups, as_of, complete_ledger, knowledge)
    else:
        end = _instant(state["test_at"])
        _validate(result, qs, groups, as_of, known if as_of <= end else knowledge(end), known)
    # 只记已见的暴露时刻，不保存同事件的答案。后续撤销或漏送不能恢复样本外资格。
    for q in qs.values():
        when = known.get(q.event_id)
        if (
            when
            and q.domain == state["domain"]
            and q.cohort == state["cohort"]
            and q.registered_at <= as_of
            and when < q.deadline
        ):
            previous[q.event_id] = when.isoformat()
    if result == state:
        return result
    result["last_at"] = as_of.isoformat()
    return _seal(result)


def run_demo() -> dict:
    """隔离演练。只返回状态变化与合成样本的检验摘要，不暴露可部署状态。"""
    from . import governance

    origin = datetime(2000, 1, 1, tzinfo=UTC)
    day = timedelta(days=1)
    registration = 20
    decision = registration + 365

    def example(key: str, start: int) -> Question:
        return Question(
            "demo:q:" + key,
            "demo:e:" + key,
            "tech",
            "replay",
            origin + start * day,
            origin + (start + 10) * day,
            source_id="demo:source:" + str(int(key.rsplit("-", 1)[1]) % 5),
        )

    def reveal(q: Question, y: bool) -> Question:
        return replace(q, outcome=y, resolved_at=q.closes_at + day, verified=True)

    history = [
        attribute_error(reveal(example(f"train-{i}", 0), True), 0.1, baseline=0.9) for i in range(4)
    ]
    candidate = propose_candidates(history, isolated=True)[0]

    def register(i: int) -> Experiment:
        return register_experiment(
            candidate,
            experiment_id=f"demo:{i}",
            cohort="replay",
            registered_at=origin + registration * day,
            test_at=origin + decision * day,
            trial_index=i,
            horizon="7d",
        )

    def synthetic_batch(
        state: Experiment, start: int, favor: bool
    ) -> tuple[list[ShadowPair], list[Question]]:
        rows, questions = [], []
        for i in range(360):
            span = 72 if start > decision else 350
            q = example(f"{state['experiment_id']}-{start}-{i}", start + i * span // 360)
            p = 0.1 if i % 2 else 0.9
            pair = shadow_pair(
                state,
                q,
                group_id=f"demo:freeze:{q.question_id}",
                issued_at=q.registered_at + day,
                probability=p,
                baseline=1 - p,
            )
            if pair is None:
                raise RuntimeError("演练配对意外超出登记范围")
            rows.append(pair)
            questions.append(reveal(q, (p < 0.5) == favor))
        return rows, questions

    first = register(1)
    pairs, outcomes = synthetic_batch(first, 21, True)
    open_questions = [replace(q, outcome=None, resolved_at=None, verified=False) for q in outcomes]
    first_check = origin + 25 * day
    testing = advance_experiment(
        first,
        [p for p in pairs if _instant(p["issued_at"]) <= first_check],
        [q for q in open_questions if q.registered_at <= first_check],
        as_of=first_check,
    )
    promoted = advance_experiment(testing, pairs, outcomes, as_of=origin + decision * day)
    barriers = governance.veto(promoted["stats"]["timing_sensitivity"], promoted["min_gain"])
    if barriers or promoted["status"] != "promoted":
        raise RuntimeError("隔离演练未满足部署审查")
    rolled = advance_experiment(
        promoted,
        *synthetic_batch(promoted, decision + 1, False),
        as_of=origin + (decision + 90) * day,
    )
    second = register(2)
    retired = advance_experiment(
        second, *synthetic_batch(second, 21, False), as_of=origin + decision * day
    )
    if rolled["status"] != "rolled_back" or retired["status"] != "retired":
        raise RuntimeError("演练未按预设路径完成，禁止记录为成功")
    return {
        "isolated": True,
        "official": False,
        "cohort": "replay",
        "deployment_review": {"id": governance.REVIEW_ID, "vetoes": barriers},
        "notice": "仅用于验证状态转换的合成演练，不代表真实预测能力，不得并入正式成绩",
        "transitions": ["candidate"] + [d["status"] for d in rolled["history"]],
        "hypothesis": candidate["hypothesis"],
        "promotion": promoted["history"][-1],
        "rollback": rolled["history"][-1],
        "rejected": retired["history"][-1],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="内存隔离演练，不连接真实账本或外部服务")
    parser.add_argument("action", choices=["demo"])
    parser.parse_args()
    print(json.dumps(run_demo(), ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
