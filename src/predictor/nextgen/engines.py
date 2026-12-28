"""五领域独立预测及冻结后的概率融合。无 I/O，不读取系统时钟或全局随机源。"""

from __future__ import annotations

import hashlib
import json
import math
import operator as ops
import random
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import (
    ROUND_HALF_UP,
    Context,
    Decimal,
    DecimalException,
    InvalidOperation,
    localcontext,
)
from functools import wraps
from typing import Any

type Number = int | float | str | Decimal
type Record = dict[str, Any]

VERSION = "2.4.0"
_COMPARE = {"ge": ops.ge, "gt": ops.gt, "le": ops.le, "lt": ops.lt, "eq": ops.eq}


class Abstain(ValueError):
    """无法形成可用预测。调用方须记录拒答，不能将其转成中性概率。"""


def _number(value: Number, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise Abstain(f"{name}必须是有限数值")
    if isinstance(value, str) and not re.fullmatch(
        r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value
    ):
        raise Abstain(f"{name}必须是标准十进制数值")
    try:
        result = Decimal(str(value))
    except (ValueError, InvalidOperation) as exc:
        raise Abstain(f"{name}必须是有限数值") from exc
    if not result.is_finite() or (result and not -100 <= result.adjusted() <= 100):
        raise Abstain(f"{name}非有限或超出数值范围")
    return result


def _identifier(value: object, name: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        raise Abstain(f"{name}必须为非空文本，不能含控制字符或首尾空白")


def _utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise Abstain(f"{name}必须是带时区的 UTC 时间")
    return value


def _sequence(values: Sequence, name: str, count: int | None = None) -> None:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise Abstain(f"{name}必须为有序序列")
    if count is not None and len(values) != count:
        raise Abstain(f"{name}长度必须与历史一致")


def _digest(*inputs: Any) -> str:
    raw = json.dumps(inputs, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _record(probability: float, method: str, parameters: Record, rationale: str) -> Record:
    if not 0 <= probability <= 1:
        raise Abstain("计算得到无效概率")
    return dict(
        probability=probability,
        method=method,
        version=VERSION,
        parameters={"version": VERSION, **parameters},
        rationale=rationale,
    )


def duration_ticks(days: Number) -> Decimal:
    """Map elapsed days back to the ledger's integer microsecond grid before addition."""
    return (_number(days, "日数") * 86_400_000_000).to_integral_value()


def _event(
    history: list[Decimal],
    age: Decimal,
    horizon: Decimal,
    statuses: Sequence[str] | None,
    common: Record,
) -> dict[str, Record]:
    """在尚未出现任何终止事件的条件下估计目标事件的累积发生率。"""
    if age < 0 or any(x <= 0 for x in history):
        raise Abstain("已等待时间不能为负，事件间隔必须为正")
    if statuses is None:
        statuses = ["event"] * len(history)
    _sequence(statuses, "事件状态", len(history))
    if any(state not in ("event", "competing", "censored") for state in statuses):
        raise Abstain("历史状态须为目标事件、竞争终止或右删失")
    totals = Counter(statuses)
    if len(history) < 5 or not totals["event"]:
        raise Abstain("至少需要五个可比间隔和一个历史目标事件")
    # 与独立揭晓的 [window_start, window_end) 保持一致。
    to_time = duration_ticks if common.get("time_unit") == "days" else Decimal
    start = to_time(age)
    end = start + to_time(horizon)
    if end <= start:
        raise Abstain("预测窗小于时间精度")
    times: dict[Decimal, Counter] = {}
    for duration, state in zip(history, statuses, strict=True):
        tick = to_time(duration)
        if tick >= start:
            times.setdefault(tick, Counter())[state] += 1
    n = sum(c.total() for c in times.values())
    if n < 3:
        raise Abstain("当前已等待时长下仍在风险集的样本不足三个")
    remaining = n
    survival = 1.0
    incidence = 0.0
    for duration, counts in sorted(times.items()):
        if duration >= end:
            break
        # 同时刻先处理两种终止，后移除右删失，避免人为改变风险集。
        incidence += survival * counts["event"] / remaining
        survival *= 1 - (counts["event"] + counts["competing"]) / remaining
        remaining -= counts.total()
    if end > max(times) and survival > 0:
        raise Abstain("右删失后缺少覆盖预测终点的历史，无法估计尾部")
    exposure = float(sum(history) + age)
    exits = totals["event"] + totals["competing"]
    base = -math.expm1(-exits * float(horizon) / exposure) * totals["event"] / exits
    params = {
        **common,
        "age_steps": float(age),
        "horizon_steps": float(horizon),
        "events": totals["event"],
        "competing": totals["competing"],
        "censored": totals["censored"],
        "history_sha256": _digest(history, list(statuses)),
    }
    competing = totals["competing"] > 0
    # 完整随访时等价于 Jeffreys 二项后验均值。删失下仅作单调的边界正则化。
    specialist = (n * incidence + 0.5) / (n + 1)
    return {
        "baseline": _record(
            base,
            "constant_hazard",
            {**params, "exposure": exposure},
            f"历史及本次累计暴露 {exposure:g} 步，按恒定风险率估算，计入竞争终止。",
        ),
        "specialist": _record(
            specialist,
            "aalen_johansen" if competing else "kaplan_meier",
            {
                **params,
                "at_risk": n,
                "incidence": incidence,
                "survival": survival,
                "boundary_mass_each": 0.5,
            },
            f"已等待 {float(age):.6g} 步，仍在风险集的 {n} 个样本在 [{float(age):.6g}, {float(age + horizon):.6g}) 的"
            f"目标累积发生率为 {incidence:.2%}，两端各加半个样本作平滑。",
        ),
    }


def _rate(
    draws: Sequence[Decimal],
    common: Record,
    method: str,
    explanation: str = "",
    *,
    extra: Record | None = None,
) -> Record:
    target = Decimal(common["threshold"])
    compare = _COMPARE[common["operator"]]
    digits = common["precision"]
    if digits is not None:
        draws = [round_to_grid(x, digits) for x in draws]
    n = len(draws)
    hits = sum(compare(x, target) for x in draws)
    params = {**common, **(extra or {}), "hits": hits, "draws": n, "boundary_mass_each": 0.5}
    # 模拟次数只控制数值误差，平滑的分母以历史样本量为上限。
    mass = min(n, params.get("n_errors", n))
    params["smoothing_n"] = mass
    probability = (hits / n * mass + 0.5) / (mass + 1)
    if method == "filtered_block_bootstrap":
        rate = hits / n
        params["mc_standard_error"] = math.sqrt(rate * (1 - rate) / n)
        text = price_rationale(params, probability)
    else:
        text = f"{explanation}共 {n} 个样本，命中 {hits} 个，两端各加半个样本作平滑。"
    return _record(probability, method, params, text)


def price_rationale(params: Record, probability: float) -> str:
    """Explain a stored draw count and its smoothing weight, without resampling."""
    n, hits = params["draws"], params["hits"]
    history, mass = params["n_errors"], params["smoothing_n"]
    steps, skip = params["horizon_steps"], params.get("start_offset_steps", 0)
    kind = params["measurement"]
    if (
        any(type(v) is not int for v in (n, hits, history, mass, steps, skip))
        or not (0 <= hits <= n and 0 < mass == min(n, history) and 0 <= skip < steps)
        or params["boundary_mass_each"] != 0.5
        or (kind != "touch" and skip)
    ):
        raise ValueError("行情模拟的路径数、观察范围或平滑权重不符")
    raw = hits / n
    error = math.sqrt(raw * (1 - raw) / n)
    if (
        type(probability) not in (float, int)
        or not math.isclose(probability, (raw * mass + 0.5) / (mass + 1), rel_tol=1e-14)
        or not math.isclose(error, params["mc_standard_error"], rel_tol=1e-14)
    ):
        raise ValueError("封存的行情概率或抽样误差与路径记录不符")
    target = {
        "settlement": f"看第 {steps} 步的结算价",
        "close": f"看第 {steps} 步的收盘价",
        "value": f"看第 {steps} 步的期末值",
        "touch": f"按第 {skip + 1} 至 {steps} 步的同期极值判断触及",
    }[kind]
    scale = (
        f"{history} 个历史标准化收益"
        if mass == history
        else f"{history} 个历史标准化收益，上限 {mass}"
    )
    return (
        f"按逐期方差损失选择波动衰减，分块抽取标准化收益，{target}。"
        f"{n} 条模拟路径，命中 {hits}/{n}（{raw:.2%}）。"
        f"平滑权重取 {scale}，两端各加 0.5，"
        f"({hits}/{n} × {mass} + 0.5) / {mass + 1} = {probability:.2%}。"
        f"命中率的模拟标准误约 {error * 100:.2f} 个百分点，仅反映抽样误差。"
    )


def round_to_grid(x: Decimal, digits: int) -> Decimal:
    return x.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def _change_baseline(values: list[Decimal], h: int, common: Record, breaks=()) -> Record:
    """随机游走的经验变化分布。水平频率只保留为诊断字段。"""
    compare = _COMPARE[common["operator"]]
    threshold = Decimal(common["threshold"])
    level_hits = sum(compare(x, threshold) for x in values)
    n = len(values)
    return _rate(
        [
            values[-1] + (values[i] - values[i - h])
            for i in range(h, n)
            if not any(i - h < b <= i for b in breaks)
        ],
        common,
        "historical_change_replay",
        f"以当前值 {values[-1]} 为起点，重放历史每个 {h} 步净变化。",
        extra={
            "last_value": str(values[-1]),
            "historical_level_hits": level_hits,
            "historical_level_frequency": level_hits / n,
            "historical_level_probability": (level_hits + 0.5) / (n + 1),
        },
    )


def _policy_rate(values: list[Decimal], h: int, common: Record) -> Record:
    """按最近一次变化方向估计离散转移，保留零变动的概率质量。"""
    if len(values) < 2 * h + 8:
        raise Abstain("利率历史不足以覆盖同跨度转移")
    current = values[-1] - values[-2]
    state = "down" if current < 0 else "up" if current > 0 else "flat"
    counts = Counter()
    support = set()
    for i in range(len(values) - h):
        change = values[i + h] - values[i]
        support.add(change)
        if i:
            previous = values[i] - values[i - 1]
            if (previous > 0, previous < 0) == (current > 0, current < 0):
                counts[change] += 1
    if len(support) < 2 or counts.total() < 3:
        raise Abstain("政策利率没有足够的同方向转移或变化记录")
    compare = _COMPARE[common["operator"]]
    threshold = Decimal(common["threshold"])
    favorable = [step for step in support if compare(values[-1] + step, threshold)]
    hits = sum(counts[step] for step in favorable)
    # 在已观测变化量的离散支持集上使用多项 Jeffreys 先验。三种方向共用一份分布。
    p = (hits + 0.5 * len(favorable)) / (counts.total() + 0.5 * len(support))
    return _record(
        p,
        "policy_change_transition",
        {
            **common,
            "last_value": str(values[-1]),
            "state": state,
            "n_transitions": counts.total(),
            "hits": hits,
            "step_counts": {str(c): counts[c] for c in sorted(support)},
            "prior_per_step": 0.5,
        },
        f"按上期利率变动方向匹配 {counts.total()} 个历史转移，在已观测步幅上估计概率。"
        "若输入按月采样，月末转移只能近似会议结果，包含未开会月份。",
    )


def _macro(values: list[Decimal], h: int, common: Record, breaks=()) -> Record:
    """直接拟合第 h 期初值。扩展窗口每轮只加入届时已公布的因变量。"""
    # 用固定的首个已知观测做平移，避免较大共同水平在方差计算中抵消有效位。
    origin = values[0]
    sx = sy = sxx = sxy = Decimal(0)
    errors = []
    n = 0
    for i in range(h, len(values)):
        if any(i - h < b <= i for b in breaks):
            continue
        x, y = values[i - h] - origin, values[i] - origin
        sx += x
        sy += y
        sxx += x * x
        sxy += x * y
        n += 1
        denominator = n * sxx - sx * sx
        if n < 8 or not denominator:
            continue
        slope = (n * sxy - sx * sy) / denominator
        intercept = (sy - slope * sx) / n
        location = origin + (intercept + slope * y)
        if i + h < len(values) and not any(i < b <= i + h for b in breaks):
            errors.append(values[i + h] - location)
    if len(errors) < 8:
        raise Abstain("初值回归需要至少八个可估计的滚动样本外误差")
    location = origin + intercept + slope * (values[-1] - origin)
    return _rate(
        [location + err for err in errors],
        common,
        "direct_ar_first_release",
        f"初值对滞后 {h} 期的初值回归，点预测 {float(location):g}，叠加滚动预测误差。",
        extra={
            "n_errors": len(errors),
            "slope": float(slope),
            "intercept": float(intercept + origin * (1 - slope)),
            "location": float(location),
            "min_train_pairs": 8,
        },
    )


def _supply(values: list[Decimal], h: int, season: int | None, common: Record) -> Record:
    """当前水平加上前一周期同阶段增量，用历史同口径预测误差形成分布。"""
    if season is not None and (
        type(season) is not int or season < 2 or h > season or len(values) < 2 * season
    ):
        raise Abstain("季节周期至少两步，需两个完整周期且预测跨度不超过一周期")

    if season is None:

        def direction(i: int) -> int:
            return (values[i] > values[i - 1]) - (values[i] < values[i - 1])

        current = direction(len(values) - 1)
        changes = [
            values[i + h] - values[i] for i in range(1, len(values) - h) if direction(i) == current
        ]
        if len(changes) < 8:
            raise Abstain("供应序列同方向的可比历史不足八段")
        return _rate(
            [values[-1] + change for change in changes],
            common,
            "conditional_change",
            f"按最近一期变化方向分组，重放方向相同后的 {h} 步净变化。",
            extra={
                "n_errors": len(changes),
                "location": float(values[-1] + sum(changes) / len(changes)),
                "direction": current,
                "season_steps": None,
            },
        )

    def location(i: int) -> Decimal:
        return values[i] + (values[i + h - season] - values[i - season])

    center = location(len(values) - 1)
    errors = [values[i + h] - location(i) for i in range(season, len(values) - h)]
    if len(errors) < 8:
        raise Abstain("供应时间序列缺少八个同跨度滚动误差")
    return _rate(
        [center + err for err in errors],
        common,
        "seasonal_change",
        f"以上周期同期增量修正当前值，按历史 {h} 步预测误差构造分布。",
        extra={"n_errors": len(errors), "location": float(center), "season_steps": season},
    )


def _volatility(returns: list[float]) -> tuple[float, float, list[float]]:
    """按实际日历步长比较候选半衰期。各期的预测方差只看此前收益。"""
    squares = [r * r for r in returns]
    warmup = 8
    initial = sum(squares[:warmup]) / warmup
    if not initial:
        raise Abstain("起始行情没有可估计的波动")
    candidates = []
    for power in range(len(returns).bit_length()):
        decay = 0.5 ** (1 / (2**power))
        variance = initial
        losses = []
        scales = []
        for realized in squares[warmup:]:
            if variance <= 0:
                break
            scales.append(math.sqrt(variance))
            losses.append(math.log(variance) + realized / variance)
            variance = decay * variance + (1 - decay) * realized
        if len(losses) == len(returns) - warmup and variance > 0:
            candidates.append((sum(losses) / len(losses), decay, [*scales, math.sqrt(variance)]))
    if not candidates:
        raise Abstain("历史波动率退化，无法进行路径模拟")
    return min(candidates)


def _price(
    values: list[Decimal],
    h: int,
    highs: Sequence[Number] | None,
    lows: Sequence[Number] | None,
    common: Record,
    seed: int,
    start_offset_steps: int = 0,
) -> dict[str, Record]:
    n = len(values) - 1
    digits = common["precision"]
    if n < 24 or 3 * h > n or h > 366:
        raise Abstain("行情至少需要 24 个已完成收益和三段同跨度历史，单次最多 366 步")
    touch = common["measurement"] == "touch"
    common = {**common, "start_offset_steps": start_offset_steps}
    upper = common["operator"] in ("ge", "gt")
    extreme = max if upper else min
    marks = values
    if touch:
        if common["operator"] == "eq":
            raise Abstain("区间高低点无法证明指定价位有成交")
        _sequence(highs, "最高价", n + 1)
        _sequence(lows, "最低价", n + 1)
        high = [_number(v, "最高价") for v in highs]
        low = [_number(v, "最低价") for v in lows]
        for a, b, c in zip(low, values, high, strict=True):
            if (
                not 0 < a <= b <= c
                or round_to_grid(a, digits) != a
                or round_to_grid(c, digits) != c
            ):
                raise Abstain("最高价、最低价与收盘价或声明精度冲突")
        marks = high if upper else low
        common["history_sha256"] = _digest(values, high, low)
    if any(x.scaleb(digits) >= 10**15 for x in [*values, *marks]):
        raise Abstain("价格有效数字超出路径模拟精度")

    # 遍历环形历史的所有起点，避免随着跨度改变而丢掉靠近末尾的样本。
    baseline = []
    for start in range(n):
        path = []
        # 相对价格始终以原始起点为分母。偏移只改变观察区间。
        for k in range(start + start_offset_steps + 1, start + h + 1):
            rebased = values[-1] * marks[(k - 1) % n + 1] / values[start]
            if k > n:
                rebased *= values[-1] / values[0]
            path.append(rebased)
        baseline.append(extreme(path) if touch else path[-1])
    base = _rate(
        baseline,
        common,
        "circular_historical_returns",
        "以当前价格重放各历史起点之后的同跨度相对价格，末尾循环衔接。",
    )

    returns = [math.log(float(values[i] / values[i - 1])) for i in range(1, n + 1)]
    loss, decay, scales = _volatility(returns)
    sigma = scales.pop()
    m = len(scales)
    z = [r / s for r, s in zip(returns[-m:], scales, strict=True)]
    center = math.fsum(z) / m
    spread = math.sqrt(math.fsum((v - center) ** 2 for v in z) / m)
    if spread < 1e-12 or not math.isfinite(loss):
        raise Abstain("历史标准化收益无可用变化")
    increments = [(v - center) / spread for v in z]
    wick = [
        math.log(float(a / b)) / s / spread
        for a, b, s in zip(marks[-m:], values[-m:], scales, strict=True)
    ]
    block = round(m**0.25)
    draws = []
    for idx in range(4096):
        # 独立随机流使重设阈值和延长窗口都复用相同路径前缀。
        rng = random.Random(f"{seed}/{idx}")
        total = 0.0
        selected = None
        vol = sigma
        for j in range(h):
            k = rng.randrange(m) if j % block == 0 else (k + 1) % m
            move = increments[k]
            total += vol * move
            mark = total + vol * wick[k]
            if j >= start_offset_steps:
                selected = mark if not touch or selected is None else extreme(selected, mark)
            vol *= math.sqrt(decay + (1 - decay) * move * move)
        price = values[-1] * Decimal(str(math.exp(selected)))
        if price.scaleb(digits) >= 10**15 or round_to_grid(price, digits) <= 0:
            raise Abstain("模拟价格超出有效精度")
        draws.append(price)
    specialist = _rate(
        draws,
        common,
        "filtered_block_bootstrap",
        extra={
            "volatility": sigma,
            "qlike": loss,
            "decay": decay,
            "seed": seed,
            "block_length": block,
            "n_errors": m,
            "innovation_mean": center,
            "innovation_scale": spread,
        },
    )
    return {"baseline": base, "specialist": specialist}


def _isolated_precision(fn):
    """计算与调用方的十进制上下文无关，数值溢出时明确拒答。"""

    @wraps(fn)
    def checked(*args, **kwargs):
        try:
            with localcontext(Context(prec=60)):
                return fn(*args, **kwargs)
        except (DecimalException, OverflowError, ZeroDivisionError) as exc:
            raise Abstain("数值不稳定或精度不足，无法形成概率") from exc

    return checked


@_isolated_precision
def predict(
    domain: str,
    metric: str,
    operator: str,
    threshold: Number | None,
    measurement: str,
    history: Sequence[Number],
    horizon_steps: Number,
    *,
    age_steps: Number = 0,
    statuses: Sequence[str] | None = None,
    cutoff_at: datetime | None = None,
    available_at: Sequence[datetime] | None = None,
    history_measurement: str | None = None,
    precision: int | None = None,
    season_steps: int | None = None,
    highs: Sequence[Number] | None = None,
    lows: Sequence[Number] | None = None,
    seed: int = 0,
    start_offset_steps: int = 0,
    prior_segments: Sequence[Sequence[Number]] = (),
    time_unit: str | None = None,
) -> dict[str, Record]:
    """返回 baseline 和 specialist 两份审计记录。事件输入为时长，其余为升序观测。"""
    _identifier(metric, "指标名")
    _sequence(history, "历史")
    horizon = _number(horizon_steps, "预测步数")
    if horizon <= 0:
        raise Abstain("预测步数必须为正")
    if type(start_offset_steps) is not int or not 0 <= start_offset_steps < horizon:
        raise Abstain("起始偏移必须是非负整数且小于预测步数")
    if measurement != "touch" and start_offset_steps:
        raise Abstain("仅触及题可以延后观察起点")
    common = dict(
        domain=domain,
        metric=metric,
        measurement=measurement,
        operator=operator,
        threshold=None,
        n_obs=len(history),
        cutoff_at=None,
        availability_sha256=None,
    )
    if cutoff_at is not None:
        common["cutoff_at"] = _utc(cutoff_at, "预测截止").isoformat()
    if available_at is not None:
        _sequence(available_at, "可得时间", len(history) + sum(len(s) for s in prior_segments))
        if cutoff_at is None:
            raise Abstain("逐条校验可得时间需要预测截止时间")
        times = [_utc(t, "可得时间") for t in available_at]
        if times != sorted(times) or any(t > cutoff_at for t in times):
            raise Abstain("可得时间必须升序且不得晚于预测截止")
        common["availability_sha256"] = _digest([t.isoformat() for t in times])
    if history_measurement is not None and history_measurement != measurement:
        raise Abstain("历史观测与预测判定口径不同")
    if season_steps is not None and (domain != "supply" or measurement == "event"):
        raise Abstain("季节周期只适用于供应数值时间序列")
    if measurement != "touch" and (highs is not None or lows is not None):
        raise Abstain("仅触及题可以传入高低价序列")
    values = [_number(v, "历史观测") for v in history]
    breaks = []
    if prior_segments:
        if (
            domain != "macro"
            or metric == "DFEDTARU"
            or measurement != "first_release"
            or not values
        ):
            raise Abstain("历史分段仅用于月度初值")
        continuous = []
        for segment in prior_segments:
            _sequence(segment, "历史分段")
            if not segment:
                raise Abstain("不允许空分段")
            continuous.extend(_number(v, "初值") for v in segment)
            breaks.append(len(continuous))
        values = continuous + values
        common.update(
            n_obs=len(values), excluded_gap_indices=breaks, method_revision="monthly-segments-1"
        )
    if time_unit is not None:
        if time_unit != "days" or measurement != "event":
            raise Abstain("只允许事件使用按日计算的历史时长")
        common["time_unit"] = "days"
    if measurement == "event":
        if precision is not None:
            raise Abstain("事件题不能声明数值精度")
        if (
            domain not in ("tech", "corporate", "supply")
            or operator != "occurs"
            or threshold is not None
        ):
            raise Abstain("事件预测要求适用领域、occurs 运算及空阈值")
        return _event(values, _number(age_steps, "已等待时间"), horizon, statuses, common)
    if statuses is not None or _number(age_steps, "已等待时间") != 0:
        raise Abstain("只有事件预测可设置事件状态或等待时间")
    if not isinstance(operator, str) or operator not in _COMPARE:
        raise Abstain("数值题要求明确的阈值比较运算符")
    target = _number(threshold, "阈值")
    if horizon != int(horizon) or horizon >= len(values):
        raise Abstain("数值预测需要小于历史长度的正整数步数")
    h = int(horizon)
    if precision is not None:
        if type(precision) is not int or not 0 <= precision <= 12:
            raise Abstain("精度必须是 0 至 12 的整数小数位数")
        if round_to_grid(target, precision) != target:
            raise Abstain("阈值与判定精度不符")
        if any(round_to_grid(v, precision) != v for v in values):
            raise Abstain("历史数值与声明精度不符")
    if operator == "eq" and precision is None:
        raise Abstain("等于事件须声明精度且阈值落在有效刻度")
    common.update(
        threshold=str(target), horizon_steps=h, precision=precision, history_sha256=_digest(values)
    )
    if domain == "price" and measurement in ("close", "touch", "settlement", "value"):
        if measurement == "settlement" and history_measurement != "settlement":
            raise Abstain("结算题须明确提供历史结算价，不能用收盘价代替")
        if precision is None or target <= 0 or any(v <= 0 for v in values):
            raise Abstain("行情要求明确小数精度且阈值与历史价格均须为正")
        if type(seed) is not int:
            raise Abstain("随机种子必须为整数")
        return _price(values, h, highs, lows, common, seed, start_offset_steps)
    if domain == "macro" and measurement == "first_release":
        specialist = (
            _policy_rate(values, h, common)
            if metric == "DFEDTARU"
            else _macro(values, h, common, breaks)
        )
    elif domain == "supply" and measurement in ("first_release", "value", "close"):
        specialist = _supply(values, h, season_steps, common)
    else:
        raise Abstain("不支持该领域与测量方式的组合")
    results = {"baseline": _change_baseline(values, h, common, breaks), "specialist": specialist}
    if breaks:
        for row in results.values():
            row["version"] = VERSION + "-segments.1"
            row["rationale"] += " 已排除跨缺失月份的转移。"
    return results


@dataclass(frozen=True, slots=True)
class BlendPair:
    """同事件、同题、同预测期的一组已核验历史配对。事件只可入样一次。"""

    event_id: str
    independent: Number
    market: Number
    outcome: int | bool
    verified: bool
    blind: bool
    frozen_at: datetime
    market_read_at: datetime
    known_at: datetime
    verified_at: datetime


def _probability(value: Number) -> float:
    p = _number(value, "概率")
    if not 0 <= p <= 1:
        raise Abstain("概率必须在零和一之间")
    return float(p)


def _check_order(frozen_at: datetime, read_at: datetime) -> None:
    if _utc(frozen_at, "独立预测冻结时间") >= _utc(read_at, "报价读取时间"):
        raise Abstain("独立预测冻结后才允许读取市场报价")


def _fit_weight(training: Sequence[BlendPair], event_id: str, cutoff: datetime) -> Record:
    _sequence(training, "历史配对")
    if not training or event_id is None:
        raise Abstain("拟合融合权重需要历史配对及当前事件标识")
    used = {event_id}
    numerators, denominators = [], []
    for pair in training:
        if not isinstance(pair, BlendPair) or pair.blind is not True or pair.verified is not True:
            raise Abstain("只能使用已核验且有盲测证明的历史配对")
        _identifier(pair.event_id, "历史事件标识")
        if pair.event_id in used:
            raise Abstain("历史配对必须逐事件唯一且排除当前事件")
        used.add(pair.event_id)
        _check_order(pair.frozen_at, pair.market_read_at)
        if not (
            pair.market_read_at
            < _utc(pair.known_at, "真值可得时间")
            <= _utc(pair.verified_at, "真值核验时间")
            < cutoff
        ):
            raise Abstain("训练配对必须在真值可得前预测，且在当前冻结前完成核验")
        if type(pair.outcome) not in (int, bool) or pair.outcome not in (0, 1):
            raise Abstain("融合训练需要已核验的二元真值")
        a, b = _probability(pair.independent), _probability(pair.market)
        numerators.append((b - a) * (pair.outcome - a))
        denominators.append((b - a) ** 2)
    total = math.fsum(denominators)
    if not total:
        raise Abstain("历史配对两臂完全相同，权重不可识别")
    weight = min(1.0, max(0.0, math.fsum(numerators) / total))
    snapshot = [asdict(row) for row in sorted(training, key=lambda r: r.event_id)]
    return dict(
        market_weight=weight,
        training_events=len(training),
        training_sha256=_digest(snapshot),
        event_id=event_id,
    )


def blend(
    independent: Number,
    market: Number,
    *,
    frozen_at: datetime,
    market_read_at: datetime,
    market_as_of: datetime | None = None,
    max_quote_age: timedelta | None = None,
    training: Sequence[BlendPair] | None = None,
    event_id: str | None = None,
) -> Record:
    """冻结后同题线性池。默认等权对照，显式提供历史配对时才计算实验权重。"""
    _check_order(frozen_at, market_read_at)
    if event_id is not None:
        _identifier(event_id, "当前事件标识")
    if market_as_of is not None and _utc(market_as_of, "报价时刻") > market_read_at:
        raise Abstain("报价时刻不能晚于读取时间")
    if max_quote_age is not None and (
        not isinstance(max_quote_age, timedelta)
        or market_as_of is None
        or market_read_at - market_as_of > max_quote_age
    ):
        raise Abstain("缺少有效的报价时刻或报价已过期")
    a, b = _probability(independent), _probability(market)
    params = dict(
        independent=a,
        market=b,
        frozen_at=frozen_at.isoformat(),
        market_read_at=market_read_at.isoformat(),
        market_as_of=market_as_of.isoformat() if market_as_of else None,
        max_quote_age_seconds=max_quote_age.total_seconds() if max_quote_age is not None else None,
    )
    if training is None:
        params.update(market_weight=0.5, training_events=0, event_id=event_id)
        return _record(
            (a + b) / 2, "equal_linear_pool", params, "冻结后读取同题报价，等权线性融合对照。"
        )
    params.update(_fit_weight(training, event_id, frozen_at))
    w = params["market_weight"]
    return _record(
        (1 - w) * a + w * b,
        "experimental_brier_pool",
        params,
        f"用过去 {len(training)} 个不同事件的核验配对最小化 Brier，市场权重 {w:.2%}，仅供实验。",
    )
