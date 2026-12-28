"""二元事件前瞻评测。输入只读，所有计时由调用方提供，输出可直接序列化为 JSON。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from statistics import fmean
from typing import Literal, TypedDict, get_args

type Arm = Literal[
    "baseline",
    "zero_shot",
    "agent",
    "specialist",
    "market",
    "blend",
    "raw",
    "calibrated",
    "official",
]
type Domain = Literal["tech", "macro", "corporate", "supply", "price"]
type Cohort = Literal["benchmark", "autonomous", "user", "replay"]
type Horizon = Literal["first", "30d", "7d", "1d", "final"]
type Outcome = bool | Literal[0, 1]
type CostLookup = Callable[[str, Arm, datetime, float | None], float | None]
ARMS = get_args(Arm.__value__)
DOMAINS = get_args(Domain.__value__)
COHORTS = get_args(Cohort.__value__)
HORIZONS = get_args(Horizon.__value__)
QUOTE_MAX_SKEW = timedelta(seconds=300)


def check_utc(value: datetime) -> None:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ValueError("时间必须带 UTC 时区")


def check_id(value: str) -> None:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or not value.isprintable()
    ):
        raise ValueError("标识符必须是非空字符串，不能有首尾空格或控制字符")


def check_number(value: float, low: float = 0, high: float = 1) -> None:
    if type(value) not in (float, int) or not low <= value <= high or not math.isfinite(value):
        raise ValueError(f"数值必须是 [{low}, {high}] 内的有限数")


def _outcome(value: Outcome) -> None:
    if type(value) not in (bool, int) or value not in (0, 1):
        raise ValueError("真值必须是已核验的二元结果")


class CalibrationBin(TypedDict):
    bin: int
    n: int
    mean_p: float
    observed: float


class Scores(TypedDict):
    n: int
    brier: float | None
    log_loss: float | None
    calibration: list[CalibrationBin]
    reliability: float | None
    resolution: float | None
    uncertainty: float | None
    binning_residual: float | None


def score(samples: Iterable[tuple[float, Outcome]]) -> Scores:
    """题等权。原始 Brier 与十分箱 Murphy 分解之间的差额单列。"""
    bins: dict[int, list[tuple[float, Outcome]]] = defaultdict(list)
    squared, logs = [], []
    for p, y in samples:
        check_number(p)
        _outcome(y)
        bins[min(9, int(10 * p))].append((p, y))
        squared.append((p - y) ** 2)
        logs.append(-math.log(max(1e-9, p if y else 1 - p)))
    n = len(squared)
    if not n:
        return Scores(
            n=0,
            brier=None,
            log_loss=None,
            calibration=[],
            reliability=None,
            resolution=None,
            uncertainty=None,
            binning_residual=None,
        )
    rate = sum(y for rows in bins.values() for _, y in rows) / n
    curve = []
    reliability = resolution = 0.0
    for k, rows in sorted(bins.items()):
        pred, obs = fmean(p for p, _ in rows), fmean(y for _, y in rows)
        curve.append(CalibrationBin(bin=k, n=len(rows), mean_p=pred, observed=obs))
        reliability += len(rows) / n * (pred - obs) ** 2
        resolution += len(rows) / n * (obs - rate) ** 2
    uncertainty = rate * (1 - rate)
    brier = fmean(squared)
    return Scores(
        n=n,
        brier=brier,
        log_loss=fmean(logs),
        calibration=curve,
        reliability=reliability,
        resolution=resolution,
        uncertainty=uncertainty,
        binning_residual=brier - (reliability - resolution + uncertainty),
    )


def trial_alpha(trial_index: int) -> float:
    """全局单调分配检验序号。1 / (i(i+1)) 的无穷和为 1。"""
    if type(trial_index) is not int or not 1 <= trial_index <= 2**63 - 1:
        raise ValueError("检验序号必须是从 1 开始的正整数")
    return 0.05 / (trial_index * (trial_index + 1))


class ClusterTest(TypedDict):
    events: int
    gain: float | None
    alpha: float
    min_gain: float
    ci: list[float] | None
    p_value: float | None


def clustered_test(
    samples: Iterable[tuple[str, float]], *, min_gain: float = 0.015, alpha: float = 0.05
) -> ClusterTest:
    """先在事件内平均 Brier 增益，再让每个事件投一票。正值为被测臂更好。

    Choe & Ramdas (2023) 定理 2、3。固定中心 0，c=2，有限 λ 网格走并集界。
    ci 为双侧界，p_value 针对增益不超过 min_gain 的单侧原假设。
    """
    check_number(min_gain, -1, 1)
    check_number(alpha, 1e-100, 0.05)
    by_event: dict[str, list[float]] = defaultdict(list)
    for event_id, gain in samples:
        check_id(event_id)
        check_number(gain, -1, 1)
        by_event[event_id].append(gain)
    values = [fmean(group) for group in by_event.values()]
    n = len(values)
    if not n:
        return ClusterTest(
            events=0, gain=None, alpha=alpha, min_gain=min_gain, ci=None, p_value=None
        )
    mean = fmean(values)
    variance = math.fsum(x * x for x in values)
    radius, p_value = _bernstein(n, variance, alpha, mean - min_gain)
    return ClusterTest(
        events=n,
        gain=mean,
        alpha=alpha,
        min_gain=min_gain,
        ci=[max(-1, mean - radius), min(1, mean + radius)],
        p_value=p_value,
    )


def _bernstein(n: int, variance: float, alpha: float, difference: float) -> tuple[float, float]:
    grid = (0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.4, 0.45, 0.49)
    radius = 2.0
    log_p = 0.0
    for lam in grid:
        penalty = (-math.log1p(-2 * lam) - 2 * lam) / 4 * variance
        radius = min(radius, (math.log(2 * len(grid) / alpha) + penalty) / (n * lam))
        log_p = min(log_p, math.log(len(grid)) + penalty - n * lam * difference)
    return radius, math.exp(max(-700, log_p))


def sensitivity_upper(
    complete: Mapping[str, float], incomplete: Mapping[str, float], *, alpha: float
) -> float:
    """不完整事件传入增益上界。均值和平方和分别放宽，覆盖每一种未知阈值的填法。"""
    check_number(alpha, 1e-100, 0.05)
    if not incomplete or complete.keys() & incomplete.keys():
        raise ValueError("敏感性检验需要独立的不完整事件")
    values = [*complete.values(), *incomplete.values()]
    for value in values:
        check_number(value, -1, 1)
    # 间隔半宽随 V 单调，但不随每个增益单调。部分漏答时不能把均值上界直接平方。
    variance = math.fsum(x * x for x in complete.values()) + len(incomplete)
    radius, _ = _bernstein(len(values), variance, alpha, 0.0)
    return min(1.0, fmean(values) + radius)


def _flags(*values: bool) -> None:
    if any(type(x) is not bool for x in values):
        raise ValueError("资格、核验、盲测和拒答标记必须为布尔值")


@dataclass(frozen=True, slots=True)
class Question:
    """登记表左侧，必须包含完全没有预测行的题。known_at 是结果首次公开的时刻。"""

    question_id: str
    event_id: str
    domain: Domain
    cohort: Cohort
    registered_at: datetime
    closes_at: datetime
    outcome: Outcome | None = None
    resolved_at: datetime | None = None
    verified: bool = False
    known_at: datetime | None = None
    source_id: str | None = None

    def __post_init__(self) -> None:
        check_id(self.question_id)
        check_id(self.event_id)
        if self.source_id is not None:
            check_id(self.source_id)
        _flags(self.verified)
        if self.domain not in DOMAINS or self.cohort not in COHORTS:
            raise ValueError("未知领域或队列")
        check_utc(self.registered_at)
        check_utc(self.closes_at)
        if self.registered_at >= self.closes_at:
            raise ValueError("登记必须早于截止时间")
        for t in (self.resolved_at, self.known_at):
            if t is not None:
                check_utc(t)
                if t <= self.registered_at:
                    raise ValueError("登记时结果已经可知")
        if self.known_at and self.resolved_at and self.known_at > self.resolved_at:
            raise ValueError("结果首次可知时间不能晚于核验时间")
        if self.outcome is not None:
            _outcome(self.outcome)
        if self.verified and (self.outcome is None or self.resolved_at is None):
            raise ValueError("已核验记录缺少真值或真实核验时间")

    @property
    def deadline(self) -> datetime:
        return min(self.closes_at, self.known_at or self.resolved_at or self.closes_at)

    def scorable(self, at: datetime) -> bool:
        return self.verified and self.resolved_at is not None and self.resolved_at <= at

    def on_time(
        self, issued: datetime, lead: timedelta, event_known_at: datetime | None = None
    ) -> bool:
        """先按登记日历选定一条，再用本题和同事件公开时刻否决，不能倒推另一条。"""
        deadline = self.deadline
        if event_known_at is not None:
            check_utc(event_known_at)
            deadline = min(deadline, event_known_at)
        return (
            (not lead or self.closes_at - lead <= self.deadline)
            and issued < deadline
            and deadline - issued >= lead
        )


def event_knowledge(
    questions: Iterable[Question],
    at: datetime,
    *,
    replay: bool = False,
    verified_only: bool = False,
) -> dict[str, datetime]:
    """取最早暴露时间，verified_only 时只取仍有效的核验。回放与真实前瞻各自隔离。"""
    known = {}
    for q in questions:
        if (q.cohort == "replay") != replay:
            continue
        # 必须有截至本窗的核验时钟。撤销使标签不可评分，不能抹去曾经核验的公开信息。
        if q.resolved_at is None or q.resolved_at > at or (verified_only and not q.verified):
            continue
        when = q.known_at or q.resolved_at
        known[q.event_id] = min(when, known.get(q.event_id, when))
    return known


def timing_sensitivity(
    rows: Iterable[tuple[Question, datetime, float]],
    *,
    alpha: float,
    min_gain: float,
    prior_events: Mapping[str, datetime] | None = None,
) -> dict:
    """先合并同事件。prior_events 只含截至该窗口已核验的同事件首公开时刻。"""
    events = defaultdict(list)
    for q, issued, gain in rows:
        events[q.event_id].append((q, issued, gain))
    days, endpoints, sources = [], [], defaultdict(list)
    issued_days, public_days = set(), set()
    months, quarters = defaultdict(list), defaultdict(list)
    revealed = []
    intervals = []
    for event, group in events.items():
        gain = fmean(g for _, _, g in group)
        due = max(q.closes_at for q, _, _ in group)
        start = min(t for _, t, _ in group)
        finish = max(q.resolved_at for q, _, _ in group)
        endpoints.extend(((start, 1), (finish, -1)))
        issued_days.add(start.date())
        public = min(q.known_at or q.resolved_at for q, _, _ in group)
        if prior_events is not None and event in prior_events:
            check_utc(prior_events[event])
            public = min(public, prior_events[event])
        public_days.add(public.date())
        revealed.append((public.date().isoformat(), gain))
        intervals.append((start, event, finish, gain))
        days.append((due.date().isoformat(), gain))
        months[due.strftime("%Y-%m")].append(gain)
        quarters[f"{due.year}-Q{(due.month - 1) // 3 + 1}"].append(gain)
        source = {q.source_id for q, _, _ in group}
        if None not in source and len(source) == 1:
            sources[next(iter(source))].append((event, gain))

    def summarize(groups):
        return {k: {"events": len(v), "gain": fmean(v)} for k, v in sorted(groups.items())}

    active = peak = 0
    for _, change in sorted(endpoints, key=lambda x: (x[0], -x[1])):
        active += change
        peak = max(peak, active)
    exclusion = None
    if sources and sum(map(len, sources.values())) == len(events):
        largest = min(sources, key=lambda k: (-len(sources[k]), k))
        kept = [g for k, group in sources.items() if k != largest for _, g in group]
        exclusion = {"removed": largest, "events": len(kept), "gain": fmean(kept) if kept else None}
    # A deterministic non-overlap check: in issuance order keep the first
    # event after the last selected one had been verified, irrespective of gain.
    last = None
    disjoint = []
    for start, _, finish, gain in sorted(intervals):
        if last is None or start > last:
            disjoint.append(gain)
            last = finish
    return {
        "exploratory": True,
        "issued_days": len(issued_days),
        "public_days": len(public_days),
        "max_overlapping_events": peak,
        "scheduled_day": clustered_test(days, alpha=alpha, min_gain=min_gain),
        "public_day": clustered_test(revealed, alpha=alpha, min_gain=min_gain),
        "sequential": {"events": len(disjoint), "gain": fmean(disjoint) if disjoint else None},
        "months": summarize(months),
        "quarters": summarize(quarters),
        "without_largest_source": exclusion,
    }


@dataclass(frozen=True, slots=True)
class Forecast:
    question_id: str
    group_id: str
    arm: Arm
    issued_at: datetime
    probability: float | None
    cost: float | None = None
    blind: bool = False
    cutoff_at: datetime | None = None
    method_version: str | None = None
    refused: bool = False
    eligible: bool = True
    blind_revoked: bool = False

    def __post_init__(self) -> None:
        check_id(self.question_id)
        check_id(self.group_id)
        if self.arm not in ARMS:
            raise ValueError("未知预测臂")
        _flags(self.blind, self.refused, self.eligible, self.blind_revoked)
        if self.blind and self.blind_revoked:
            raise ValueError("已撤销的盲测资格不能同时有效")
        check_utc(self.issued_at)
        if self.cutoff_at is not None:
            check_utc(self.cutoff_at)
            if self.cutoff_at > self.issued_at:
                raise ValueError("信息截止时间不能晚于预测冻结时间")
        if self.probability is not None:
            check_number(self.probability)
            if self.refused:
                raise ValueError("拒答不能同时提供预测")
        if self.cost is not None:
            check_number(self.cost, 0, 1e100)
        if self.method_version is not None:
            check_id(self.method_version)

    @property
    def cutoff(self) -> datetime:
        return self.cutoff_at or self.issued_at


@dataclass(frozen=True, slots=True)
class EvaluationPlan:
    """主检验只用一个预先登记的队列、提前量和对照。空题单允许探索但不可宣称。"""

    plan_id: str
    registered_at: datetime
    test_at: datetime
    cohort: Cohort
    arm: Arm = "official"
    reference: Arm = "baseline"
    horizon: Horizon = "7d"
    question_ids: tuple[str, ...] = ()
    training_event_ids: tuple[str, ...] | None = None
    strict_blind: bool = False
    trial_index: int | None = None
    min_events: int = 300
    min_gain: float = 0.015
    min_coverage: float = 0.95
    fallback: float = 0.5
    window_days: int = 30
    primary_metric: Literal["brier"] = "brier"
    arm_version: str | None = None
    reference_version: str | None = None

    def __post_init__(self) -> None:
        check_id(self.plan_id)
        _flags(self.strict_blind)
        check_utc(self.registered_at)
        check_utc(self.test_at)
        if self.test_at <= self.registered_at:
            raise ValueError("检验时间必须晚于登记")
        if (
            self.cohort not in COHORTS
            or self.horizon not in HORIZONS
            or self.primary_metric != "brier"
        ):
            raise ValueError("未知队列、提前量或主指标")
        if self.arm not in ARMS or self.reference not in ARMS or self.arm == self.reference:
            raise ValueError("被测臂与对照必须是不同的有效预测臂")
        if self.strict_blind and self.arm in ("market", "blend"):
            raise ValueError("市场或融合臂不可自称市场盲测")
        for version in (self.arm_version, self.reference_version):
            if version is not None:
                check_id(version)
        for ids in (
            self.question_ids,
            () if self.training_event_ids is None else self.training_event_ids,
        ):
            if not isinstance(ids, tuple):
                raise ValueError("登记清单必须为不可变元组")
            for item in ids:
                check_id(item)
            if len(ids) != len(set(ids)):
                raise ValueError("登记清单存在重复标识符")
        check_number(self.fallback)
        check_number(self.min_gain, 1e-9, 1)
        check_number(self.min_coverage, 0.5, 1)
        if type(self.min_events) is not int or self.min_events < 30:
            raise ValueError("主检验至少需要 30 个独立事件")
        _window(self.window_days)
        if self.trial_index is not None:
            trial_alpha(self.trial_index)

    def to_dict(self) -> dict:
        return {
            **asdict(self),
            "registered_at": self.registered_at.isoformat(),
            "test_at": self.test_at.isoformat(),
            "question_ids": list(self.question_ids),
            "training_event_ids": None
            if self.training_event_ids is None
            else list(self.training_event_ids),
        }

    @classmethod
    def from_dict(cls, payload: dict) -> EvaluationPlan:
        """还原已持久化的计划。JSON 数组必须重新冻结为元组。"""
        data = payload.copy()
        for field in ("registered_at", "test_at"):
            if not isinstance(data.get(field), str):
                raise ValueError("缺少检验计划的 UTC 时间")
            data[field] = datetime.fromisoformat(data[field])
        for field in ("question_ids", "training_event_ids"):
            if data.get(field) is not None:
                if not isinstance(data[field], list):
                    raise ValueError("计划中的题单与训练事件必须是数组")
                data[field] = tuple(data[field])
        return cls(**data)


def question_index(questions: Iterable[Question]) -> dict[str, Question]:
    result = {}
    for q in questions:
        if result.setdefault(q.question_id, q) != q:
            raise ValueError("同一题号的登记或真值冲突")
    return result


def _window(days: int) -> timedelta:
    if type(days) is not int or not 1 <= days <= 36500:
        raise ValueError("滚动窗口天数必须是 1 至 36500 的整数")
    return timedelta(days=days)


class Fold(TypedDict):
    start: str
    stop: str
    train: list[str]
    test: list[str]


def rolling_splits(
    questions: Iterable[Question],
    *,
    cohort: Cohort,
    start: datetime,
    stop: datetime,
    window_days: int = 30,
) -> list[Fold]:
    """按登记时间向前扩展，训练标签必须早于窗口起点，再剔除测试期同事件的全部阈值。"""
    check_utc(start)
    check_utc(stop)
    if cohort not in COHORTS or start > stop:
        raise ValueError("无效的滚动队列或时间区间")
    window = _window(window_days)
    qs = [q for q in question_index(questions).values() if q.cohort == cohort]
    buckets: dict[int, list[Question]] = defaultdict(list)
    for q in qs:
        if start <= q.registered_at < stop:
            buckets[(q.registered_at - start) // window].append(q)
    folds = []
    for i, group in sorted(buckets.items()):
        left = start + i * window
        right = left + min(window, stop - left)
        purge = {q.event_id for q in group}
        train = sorted(
            q.question_id
            for q in qs
            if q.verified and q.resolved_at < left and q.event_id not in purge
        )
        folds.append(
            Fold(
                start=left.isoformat(),
                stop=right.isoformat(),
                train=train,
                test=sorted(q.question_id for q in group),
            )
        )
    return folds


@dataclass(frozen=True, slots=True)
class _Sample:
    question_id: str
    event_id: str
    domain: Domain
    outcome: Outcome
    p: float
    status: Literal["answered", "refused", "missing", "disqualified"]
    ref: float | None
    cost: float | None
    ref_cost: float | None
    group_id: str | None
    cutoff_at: str | None
    selected_issued_at: datetime | None
    method_version: str | None
    reference_version: str | None
    selected_reference_issued_at: datetime | None
    event_known_at: datetime
    timing_vetoes: tuple[Arm, ...]
    market_clock: str | None

    def audit(self, exposed_at: datetime) -> dict:
        loss = (self.p - self.outcome) ** 2
        comparator = (self.ref - self.outcome) ** 2 if self.ref is not None else None
        issued = self.selected_issued_at.isoformat() if self.selected_issued_at else None
        reference = (
            self.selected_reference_issued_at.isoformat()
            if self.selected_reference_issued_at
            else None
        )
        return {
            **asdict(self),
            "selected_issued_at": issued,
            "selected_reference_issued_at": reference,
            "event_known_at": self.event_known_at.isoformat(),
            "event_exposed_at": exposed_at.isoformat(),
            "timing_vetoes": list(self.timing_vetoes),
            # 旧字段只表示实际计分的签发，否决和拒答的原始时钟另列。
            "issued_at": issued if self.status == "answered" else None,
            "reference_issued_at": reference if self.ref is not None else None,
            "brier": loss,
            "reference_brier": comparator,
            "gain": comparator - loss if comparator is not None else None,
            "extra_cost": self.cost - self.ref_cost
            if self.ref is not None and self.cost is not None and self.ref_cost is not None
            else None,
        }


def _cost(rows: list[Forecast], until: datetime) -> float | None:
    costs = [f.cost for f in rows if f.issued_at <= until]
    return math.fsum(costs) if costs and None not in costs else None


def _same_clock(anchor: Forecast | None, ref: Forecast) -> bool:
    """普通臂同时封存。独立臂先封存，随后才允许读取并写入报价。"""
    quoted = ("market", "blend")
    if anchor is None:
        return ref.arm not in quoted
    if (anchor.group_id, anchor.cutoff) != (ref.group_id, ref.cutoff):
        return False
    if (anchor.arm in quoted) == (ref.arm in quoted):
        return anchor.issued_at == ref.issued_at
    independent, quote = (ref, anchor) if anchor.arm in quoted else (anchor, ref)
    if not independent.blind or independent.probability is None or not quote.method_version:
        return False
    # 旧内存接口未传 cutoff_at 时，issued_at 同时就是已对齐的共同截面。
    # 账本总是显式传两个时钟，绝不走无独立读取时钟的兼容路径。
    if independent.cutoff_at is None and quote.cutoff_at is None:
        return independent.issued_at == quote.issued_at
    return (
        independent.cutoff_at is not None
        and quote.cutoff_at is not None
        and timedelta(0) < quote.issued_at - independent.issued_at <= QUOTE_MAX_SKEW
    )


def select_answer(
    rows: Iterable[Forecast], *, strict: bool, version: str | None, first: bool = False
) -> Forecast | None:
    """从同一截面的指定流中选版本。撤销只否决已选记录，不能事后改选另一轮。"""
    choose = min if first else max
    return choose(
        (
            f
            for f in rows
            if f.probability is not None
            and (version is None or version == f.method_version)
            and (
                not strict
                or f.arm in ("market", "blend")
                or ((f.blind or f.blind_revoked) and f.method_version)
            )
        ),
        key=lambda f: (f.issued_at, f.group_id),
        default=None,
    )


@dataclass(frozen=True, slots=True)
class Selection:
    """A version choice has no outcome, fallback probability or loss."""

    status: Literal["answered", "refused", "missing", "disqualified"]
    answer: Forecast | None
    reference: Forecast | None
    source: Forecast | None
    terminal: Forecast | None
    reference_issued: datetime | None
    timing_vetoes: tuple[Arm, ...]
    cost: float | None
    ref_cost: float | None
    market_pair: bool


def select_versions(
    plan: EvaluationPlan,
    q: Question,
    rows: list[Forecast],
    horizon: Horizon,
    lead: timedelta,
    event_known_at: datetime | None,
    *,
    cost_lookup: CostLookup | None = None,
) -> Selection:
    """Use the visible rows for this question, ordered by issue time and group ID."""
    cutoff = q.closes_at - lead
    included = [
        f
        for f in rows
        if q.registered_at <= f.cutoff and f.issued_at <= cutoff and f.issued_at < q.deadline
    ]
    own = [f for f in included if f.arm == plan.arm]
    refs = [f for f in included if f.arm == plan.reference]
    first = horizon == "first"
    arm = select_answer(own, strict=plan.strict_blind, version=plan.arm_version, first=first)
    anchor = arm
    if anchor is None and own:
        # 仅在无答案时用实际拒答配对。延期、失败等尝试保留费用，不能替换终态的组。
        answers = [f for f in own if f.probability is not None]
        refusals = [f for f in own if f.refused]
        anchor = (answers or refusals or own)[0 if first else -1]
    market_pair = {plan.arm, plan.reference}.intersection(("market", "blend"))
    ref = select_answer(
        (f for f in refs if _same_clock(anchor, f)),
        strict=plan.strict_blind,
        version=plan.reference_version,
        first=first,
    )
    # 直到两侧的版本均已锁定才检查实际提前量。不能用事件公开时间重选冻结组。
    terminal = anchor if anchor and (anchor.probability is not None or anchor.refused) else None
    vetoes = tuple(
        f.arm for f in (terminal, ref) if f and not q.on_time(f.issued_at, lead, event_known_at)
    )
    source = anchor or ref
    reference_issued = ref.issued_at if ref else None
    if terminal and (
        not terminal.eligible
        or (plan.strict_blind and terminal.blind_revoked)
        or terminal.arm in vetoes
    ):
        arm = None
        status = "disqualified"
    elif arm:
        status = "answered"
    elif terminal and terminal.refused:
        status = "refused"
    elif terminal or any(not f.eligible for f in own):
        status = "disqualified"
    else:
        status = "missing"
    if ref and (
        not ref.eligible
        or (plan.strict_blind and ref.blind_revoked)
        or ref.arm in vetoes
        or (market_pair and not arm)
    ):
        ref = None
    # 首次预测只承担首答前的尝试成本，其他截面承担截至该时的全部增量费用。
    own_until = ref_until = cutoff
    if first:
        # When only one side was issued, its clock bounds both cost streams.
        own_until = terminal.issued_at if terminal else reference_issued or cutoff
        ref_until = reference_issued or own_until
    own_cost = _cost(own, own_until)
    ref_cost = _cost(refs, ref_until)
    if cost_lookup is not None:
        own_cost = cost_lookup(q.question_id, plan.arm, own_until, own_cost)
        ref_cost = cost_lookup(q.question_id, plan.reference, ref_until, ref_cost)
    return Selection(
        status,
        arm,
        ref,
        source,
        terminal,
        reference_issued,
        vetoes,
        own_cost,
        ref_cost,
        bool(market_pair),
    )


def _select(
    plan: EvaluationPlan,
    q: Question,
    rows: list[Forecast],
    horizon: Horizon,
    lead: timedelta,
    event_known_at: datetime,
    cost_lookup: CostLookup | None = None,
) -> _Sample:
    choice = select_versions(plan, q, rows, horizon, lead, event_known_at, cost_lookup=cost_lookup)
    arm, ref = choice.answer, choice.reference
    source, terminal = choice.source, choice.terminal
    return _Sample(
        question_id=q.question_id,
        event_id=q.event_id,
        domain=q.domain,
        outcome=q.outcome,
        p=arm.probability if arm else plan.fallback,
        status=choice.status,
        ref=ref.probability if ref else None,
        cost=choice.cost,
        ref_cost=choice.ref_cost,
        group_id=source.group_id if source else None,
        cutoff_at=source.cutoff.isoformat() if source else None,
        selected_issued_at=terminal.issued_at if terminal else None,
        method_version=arm.method_version if arm else None,
        reference_version=ref.method_version if ref else None,
        selected_reference_issued_at=choice.reference_issued,
        event_known_at=event_known_at,
        timing_vetoes=choice.timing_vetoes,
        market_clock=(
            ("aligned_only" if arm.cutoff_at is None else "issued_at")
            if arm and ref and choice.market_pair
            else None
        ),
    )


class Paired(ClusterTest):
    n: int
    brier: float | None
    reference_brier: float | None
    brier_skill: float | None
    extra_cost: float | None
    gain_per_extra_cost: float | None


def _paired(samples: list[_Sample], plan: EvaluationPlan, alpha: float) -> Paired:
    losses: dict[str, list[float]] = defaultdict(list)
    controls: dict[str, list[float]] = defaultdict(list)
    costs: dict[str, list[float]] = defaultdict(list)
    complete_costs = True
    for r in samples:
        if r.ref is None:
            continue
        losses[r.event_id].append((r.p - r.outcome) ** 2)
        controls[r.event_id].append((r.ref - r.outcome) ** 2)
        if r.cost is None or r.ref_cost is None:
            complete_costs = False
        else:
            costs[r.event_id].append(r.cost - r.ref_cost)
    test = clustered_test(
        ((k, fmean(controls[k]) - fmean(v)) for k, v in losses.items()),
        min_gain=plan.min_gain,
        alpha=alpha,
    )
    own = fmean(map(fmean, losses.values())) if losses else None
    ref = fmean(map(fmean, controls.values())) if controls else None
    extra = fmean(map(fmean, costs.values())) if complete_costs and costs else None
    skill = 1 - own / ref if ref else None
    ratio = test["gain"] / extra if extra and extra > 0 else None
    return Paired(
        **test,
        n=sum(map(len, losses.values())),
        brier=own,
        reference_brier=ref,
        brier_skill=skill if skill is not None and math.isfinite(skill) else None,
        extra_cost=extra,
        gain_per_extra_cost=ratio if ratio is not None and math.isfinite(ratio) else None,
    )


class HorizonReport(TypedDict):
    eligible: int
    pending: int
    missing: int
    refused: int
    disqualified: int
    substituted: int
    coverage: float | None
    event_coverage: float | None
    refusal_rate: float | None
    cost_per_question: float | None
    service: Scores
    answered: Scores
    service_paired: Paired
    paired: Paired
    oos: Scores
    oos_paired: Paired
    delta_vs_half: float | None


def _summary(
    plan: EvaluationPlan, samples: list[_Sample], eligible: int, seen: set[str]
) -> HorizonReport:
    n = len(samples)
    actual = [r for r in samples if r.status == "answered"]
    coverage: dict[str, list[bool]] = defaultdict(list)
    for r in samples:
        coverage[r.event_id].append(r.status == "answered")
    oos = [
        r
        for r in samples
        if plan.training_event_ids is not None
        and r.event_id not in seen
        and r.status != "disqualified"
    ]
    refused = sum(r.status == "refused" for r in samples)
    disqualified = sum(r.status == "disqualified" for r in samples)
    alpha = trial_alpha(plan.trial_index) if plan.trial_index is not None else 0.05
    costs = [r.cost for r in samples]
    service = score((r.p, r.outcome) for r in samples)
    return HorizonReport(
        eligible=eligible,
        pending=eligible - n,
        missing=n - len(actual) - refused - disqualified,
        refused=refused,
        disqualified=disqualified,
        substituted=n - len(actual),
        coverage=len(actual) / n if n else None,
        event_coverage=fmean(map(fmean, coverage.values())) if coverage else None,
        refusal_rate=refused / n if n else None,
        cost_per_question=fmean(costs) if costs and None not in costs else None,
        service=service,
        answered=score((r.p, r.outcome) for r in actual),
        service_paired=_paired(samples, plan, alpha),
        paired=_paired(actual, plan, alpha),
        oos=score((r.p, r.outcome) for r in oos),
        oos_paired=_paired(oos, plan, alpha),
        delta_vs_half=0.25 - service["brier"] if n else None,
    )


class EvaluationReport(TypedDict):
    plan: dict
    as_of: str
    registered: int
    horizons: dict[str, HorizonReport]
    exclusions: dict[str, dict[str, int]]
    primary: HorizonReport
    primary_rows: list[dict]
    domains: dict[str, HorizonReport]
    rolling: list[dict]
    can_claim: bool
    can_claim_market: bool
    timing_sensitivity: dict
    reasons: list[str]


def _claim_barriers(
    plan: EvaluationPlan,
    primary: HorizonReport,
    samples: list[_Sample],
    as_of: datetime,
    registered: int,
    early_outcome: int,
) -> list[str]:
    paired = primary["service_paired"]
    n = primary["service"]["n"]
    checks = [
        (as_of >= plan.test_at, "未达登记的检验时间"),
        (plan.cohort == "benchmark", "仅独立前瞻评测队列可作正式优势声明"),
        (plan.horizon in ("30d", "7d", "1d"), "首次及最终截面仅作描述"),
        (
            bool(plan.question_ids) and registered == len(plan.question_ids),
            "未冻结完整题单或登记题有缺失",
        ),
        (not early_outcome and not primary["pending"], "存在未决或提前揭晓致主截面不可用的题"),
        (plan.trial_index is not None, "缺少全局检验序号"),
        (plan.training_event_ids is not None and primary["oos"]["n"] == n, "未证明全部事件样本外"),
        (paired["n"] == n and n > 0, "缺少同题同组同截面的对照"),
        (not primary["disqualified"], "存在未通过资格、盲测或方法版本检查的预测"),
        (plan.reference != "market" or plan.strict_blind, "对市场的独立优势须证明盲测隔离"),
        (
            all(
                (r.status != "answered" or r.method_version) and r.reference_version
                for r in samples
            ),
            "预测或对照缺少方法版本",
        ),
        ((primary["coverage"] or 0) >= max(0.95, plan.min_coverage), "实际回答覆盖率不足"),
        ((primary["event_coverage"] or 0) >= max(0.95, plan.min_coverage), "事件等权覆盖率不足"),
        (paired["events"] >= max(300, plan.min_events), "独立事件数不足"),
        (
            paired["ci"] is not None and paired["ci"][0] > max(0.015, plan.min_gain),
            "事件聚类置信下界未超过预设的实质改善幅度",
        ),
    ]
    return [reason for passed, reason in checks if not passed]


def evaluate(
    plan: EvaluationPlan,
    questions: Iterable[Question],
    forecasts: Iterable[Forecast],
    *,
    as_of: datetime,
    prior_events: Mapping[str, datetime] | None = None,
    verified_events: Mapping[str, datetime] | None = None,
    cost_lookup: CostLookup | None = None,
) -> EvaluationReport:
    """从完整登记题表取分母。两张事件表分别表示历史暴露和仍有效的首次公开时间。

    账本须按检验日截断核验和撤销。仅传 prior_events 的旧接口保留单时钟语义。
    """
    check_utc(as_of)
    stop = min(as_of, plan.test_at)
    roster = set(plan.question_ids)
    registry = question_index(questions)
    replay = plan.cohort == "replay"
    exposed = event_knowledge(registry.values(), stop, replay=replay)
    known = event_knowledge(registry.values(), stop, replay=replay, verified_only=True)
    for event, when in (prior_events or {}).items():
        check_utc(when)
        if when <= stop:
            exposed[event] = min(when, exposed.get(event, when))
            if verified_events is None:
                # 旧调用方只提供一个已核验的事件时钟，仍按完整输入中的最早值检查。
                known[event] = exposed[event]
    for event, when in (verified_events or {}).items():
        check_utc(when)
        if when <= stop:
            known[event] = min(when, known.get(event, when))
            exposed[event] = min(when, exposed.get(event, when))
    qs = {
        i: q
        for i, q in registry.items()
        if q.cohort == plan.cohort
        and plan.registered_at <= q.registered_at < stop
        and (not roster or i in roster)
    }
    by_question: dict[str, dict[tuple[str, Arm], Forecast]] = defaultdict(dict)
    for f in forecasts:
        if f.question_id not in qs or f.arm not in (plan.arm, plan.reference) or f.issued_at > stop:
            continue
        if by_question[f.question_id].setdefault((f.group_id, f.arm), f) != f:
            raise ValueError("同一题同组同臂出现冲突预测")
    rows = {
        i: sorted(group.values(), key=lambda f: (f.issued_at, f.group_id))
        for i, group in by_question.items()
    }
    reports, exclusions = {}, {}
    eligible: set[str] = set()
    selected: dict[str, _Sample] = {}
    primary_seen = set()
    for horizon in HORIZONS:
        lead = timedelta(days=int(horizon[:-1])) if horizon.endswith("d") else timedelta(0)
        ids, samples = set(), []
        seen = set(plan.training_event_ids or ())
        excluded = {"too_short": 0, "due_after_test": 0, "early_outcome": 0}
        for q in qs.values():
            # 前两项由建题时已知的日历决定。不能只纳入原定检验日后到期却提前揭晓的题。
            if q.closes_at > plan.test_at:
                excluded["due_after_test"] += 1
                continue
            if q.closes_at - q.registered_at < lead:
                excluded["too_short"] += 1
                continue
            if q.scorable(stop) and lead and q.deadline <= q.closes_at - lead:
                # 提前揭晓不改变服务分母。截面已过去时只记替代分，禁止该批作主张。
                excluded["early_outcome"] += 1
            ids.add(q.question_id)
            if q.scorable(stop):
                public = known[q.event_id]
                sample = _select(
                    plan, q, rows.get(q.question_id, []), horizon, lead, public, cost_lookup
                )
                samples.append(sample)
                # 被否决的签发仍能证明同事件在当时已公开，不能让同簇其余题重新成为样本外。
                if exposed[q.event_id] <= max(
                    q.registered_at,
                    sample.selected_issued_at or q.registered_at,
                    sample.selected_reference_issued_at or q.registered_at,
                ):
                    seen.add(q.event_id)
        exclusions[horizon] = excluded
        reports[horizon] = _summary(plan, samples, len(ids), seen)
        if horizon == plan.horizon:
            primary_seen = seen
            eligible, selected = ids, {s.question_id: s for s in samples}

    def subset(ids: Iterable[str]) -> HorizonReport:
        keys = sorted(eligible.intersection(ids))
        return _summary(plan, [selected[k] for k in keys if k in selected], len(keys), primary_seen)

    domains = {
        d: subset(i for i, q in qs.items() if q.domain == d)
        for d in sorted({q.domain for q in qs.values()})
    }
    rolling = []
    if stop > plan.registered_at:
        for fold in rolling_splits(
            qs.values(),
            cohort=plan.cohort,
            start=plan.registered_at,
            stop=stop,
            window_days=plan.window_days,
        ):
            rolling.append({**fold, **subset(fold["test"])})
    primary = reports[plan.horizon]
    reasons = _claim_barriers(
        plan,
        primary,
        list(selected.values()),
        as_of,
        len(qs),
        exclusions[plan.horizon]["early_outcome"],
    )
    return EvaluationReport(
        plan=plan.to_dict(),
        as_of=stop.isoformat(),
        registered=len(qs),
        horizons=reports,
        exclusions=exclusions,
        primary=primary,
        domains=domains,
        rolling=rolling,
        primary_rows=[selected[k].audit(exposed[selected[k].event_id]) for k in sorted(selected)],
        can_claim=not reasons,
        # 内存数组的统计检验不证明真实报价读取顺序。只有审计读取收据的账本层能授权。
        can_claim_market=False,
        timing_sensitivity=timing_sensitivity(
            (
                (
                    qs[k],
                    r.selected_issued_at or r.selected_reference_issued_at,
                    (r.ref - r.outcome) ** 2 - (r.p - r.outcome) ** 2,
                )
                for k, r in selected.items()
                if r.ref is not None
            ),
            alpha=primary["service_paired"]["alpha"],
            min_gain=plan.min_gain,
            prior_events=known,
        ),
        reasons=reasons,
    )
