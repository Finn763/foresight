"""Frozen numeric shadow arm. Only the caller may supply observations and clocks."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from itertools import accumulate, chain, pairwise
from statistics import median

from . import engines
from .engines import Abstain, Number

VERSION = "numeric-shadow-1.0.0"
_CHANGE = ("CPI_MOM", "PAYEMS_CHANGE")
_SETTLEMENT = "shfe_ag2706_daily_settlement"
_SPOT = re.compile(r"[A-Z0-9]{2,10}-USD (?:60|300|900|3600|21600|86400)s")
# features omits unit. Admit only contracts whose units and grids are known.
_SERIES = {
    "UNRATE": ("macro", "first_release", 1, "%"),
    "CPIAUCSL": ("macro", "first_release", 3, "1982–84=100"),
    "PAYEMS": ("macro", "first_release", 0, "千人"),
    "CPI_MOM": ("macro", "first_release", 1, "%"),
    "PAYEMS_CHANGE": ("macro", "first_release", 0, "人"),
    "working_gas_lower48": ("supply", "first_release", 0, "Bcf"),
    "WCESTUS1": ("supply", "value", 0, "千桶"),
    "WCRIMUS2": ("supply", "value", 0, "千桶/日"),
    _SETTLEMENT: ("price", "settlement", 0, "元/千克"),
}
_LIMIT = 10**15


def _unit(domain, metric, measurement, precision, history_measurement) -> str:
    if not all(isinstance(x, str) for x in (domain, metric, measurement)):
        raise Abstain("缺少明确的领域、指标或判定口径")
    if type(precision) is not int:
        raise Abstain("必须声明合约精度")
    if history_measurement is not None and history_measurement != measurement:
        raise Abstain("历史与判定口径不一致")
    if measurement == "settlement" and history_measurement != "settlement":
        raise Abstain("结算必须明确使用同合约结算历史")
    if _SPOT.fullmatch(metric) and measurement in ("close", "touch"):
        spec = ("price", measurement, 2, "USD")
    else:
        spec = _SERIES.get(metric)
    if not spec or spec[:3] != (domain, measurement, precision):
        raise Abstain("不支持该指标、口径与精度的组合")
    return spec[3]


def _tick(value: Number, digits: int) -> int:
    x = engines._number(value, "观测或阈值")
    if not x:
        return 0
    if x.adjusted() + digits >= 15 or engines.round_to_grid(x, digits) != x:
        raise Abstain("观测或阈值超出范围或不在声明刻度")
    return int(x.scaleb(digits))


def _rate(
    values: list[int], weights: list[float], target: int, op: str, *, mass: int | None = None
) -> dict:
    """One-sided empirical rank regularization. Equality is the CDF jump."""
    total = math.fsum(weights)
    m = mass if mass is not None else total**2 / math.fsum(w * w for w in weights)
    compare = engines._COMPARE[op]
    hits = [w for x, w in zip(values, weights, strict=True) if compare(x, target)]
    q = math.fsum(hits) / total
    return dict(
        draws=len(values),
        hits=len(hits),
        raw_rate=q,
        smoothing_n=m,
        probability=(q * m + (0 if op == "eq" else 0.5)) / (m + 1),
    )


def _pool(
    broad: dict, local: dict | None, weight: float, support: list[int], target: int, op: str
) -> tuple[float, dict]:
    lo, hi = min(support), max(support)
    if not lo <= target <= hi:
        raise Abstain("阈值超出历史情景与当前值的范围")
    p = broad["probability"]
    if local is not None:
        p = (1 - weight) * p + weight * local["probability"]
    if not 0 < p < 1:
        raise Abstain("没有精确命中证据或概率退化")
    return p, dict(broad=broad, local=local, local_weight=weight, support_ticks=[lo, hi])


def _numeric(
    segments: list[list[int]], metric: str, weekly: bool, target: int, op: str
) -> tuple[float, dict]:
    """Work in integer reporting ticks. Never make a pair across a missing month."""
    history = segments[-1]
    last = history[-1]
    if weekly and len(history) < 104:
        raise Abstain("周报不足两个完整周期")
    if metric in _CHANGE:
        changes = segments
        origin = 0
    else:
        changes = [[b - a for a, b in pairwise(s)] for s in segments]
        origin = last
    z = list(chain.from_iterable(changes))
    if len(z) < 16 or len(set(z)) < 2:
        raise Abstain("至少需要 16 个可比变化和两种取值")
    broad = [origin + v for v in z]
    half_life = 104 if weekly else 24
    weights = [2 ** (-a / half_life) for a in reversed(range(len(z)))]
    base = _rate(broad, weights, target, op)

    local, w = [], []
    if metric == "WCRIMUS2":
        # Weekly flow levels can revert. Each past forecast uses only its own prefix.
        center = median(history[-13:])
        for i in range(13, len(history)):
            local.append(center + history[i] - median(history[i - 13 : i]))
            w.append(2 ** (-(len(history) - 1 - i) / 26))
    else:
        center = median(z)
        scale = max(
            1000 if metric == "PAYEMS_CHANGE" else 1, 1.4826 * median(abs(x - center) for x in z)
        )
        current = changes[-1]
        for i in range(1, len(current)):
            age = len(current) - 1 - i
            state = (current[i - 1] - current[-1]) / scale
            weight = 2 ** (-age / (52 if weekly else 6)) / (1 + state * state)
            if weekly:
                distance = (age + 1) % 52
                weight *= math.exp(-0.5 * (min(distance, 52 - distance) / 2) ** 2)
            local.append(origin + current[i])
            w.append(weight)

    conditional = _rate(local, w, target, op) if local else None
    m = conditional["smoothing_n"] if conditional else 0
    return _pool(base, conditional, 0.75 * m / (m + 8), [last, *broad, *local], target, op)


def _rebase(last: int, mark: int, start: int, exponent: float = 1.0) -> int:
    # Keep exact half-ticks exact for unfiltered ratios, including mirror paths.
    if exponent == 1:
        result = (2 * last * mark + start) // (2 * start)
    else:
        approx = last * (mark / start) ** exponent
        # Only use the fast path well clear of a half tick. For ratios in
        # [1e-15, 1e15] and powers in [0.5, 2], even the exponent's binary
        # representation matters near the boundary. Re-evaluate there at 60 digits.
        if abs(approx % 1 - 0.5) > 1e-12 * approx:
            result = math.floor(approx + 0.5)
        else:
            # Reduce BEFORE taking powers. Dividing first can round a rational
            # square root just below a tie, e.g. 7 * sqrt(25/196) = 2.5.
            common = math.gcd(mark, start)
            power = Decimal(str(exponent))
            scaled = last * Decimal(mark // common) ** power / Decimal(start // common) ** power
            result = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
    if not 0 < result < _LIMIT:
        raise Abstain("重放价格超出可表示的正刻度")
    return result


def _price(
    prices: list[int],
    h: int,
    target: int,
    op: str,
    offset: int,
    highs: list[int] | None,
    lows: list[int] | None,
    settlement: bool,
) -> tuple[float, dict]:
    n = len(prices) - 1
    span = min(2 if settlement else 8, (n - 8) // 8)
    if n < 24 or h > span:
        raise Abstain("行情不足 24 步收益或可比跨度太短")
    moves = [abs(math.log(b / a)) for a, b in pairwise(prices)]

    def volatility(i: int) -> float:
        return (median(moves[i - 8 : i]) + median(moves[max(0, i - 32) : i])) / 2

    now = volatility(n)
    if not now:
        raise Abstain("近期价格无可估波动")
    raw, filtered = [], []
    next_free = count = 0
    for i in range(8, n - span + 1):
        before = volatility(i)
        if not before:
            continue
        if i >= next_free:
            count += 1
            next_free = i + span
        b = min(2.0, max(0.5, now / before))
        if highs is not None and lows is not None:
            window = slice(i + offset + 1, i + h + 1)
            high, low = max(highs[window]), min(lows[window])
            mark, opposite = (high, low) if op in ("ge", "gt") else (low, high)
        else:
            mark = opposite = prices[i + h]
        raw.append(_rebase(prices[-1], mark, prices[i]))
        filtered.append(_rebase(prices[-1], mark, prices[i], b))
        filtered.append(_rebase(prices[-1], prices[i], opposite, b))
    if count < 8:
        raise Abstain("非零波动的非重叠路径不足八段")
    p, params = _pool(
        _rate(raw, [1.0] * len(raw), target, op, mass=count),
        _rate(filtered, [1.0] * len(filtered), target, op, mass=count),
        0.5,
        [prices[-1], *raw, *filtered],
        target,
        op,
    )
    params.update(max_horizon=span, volatility=now, disjoint_paths=count)
    return p, params


@engines._isolated_precision
def predict(
    *,
    domain: str | None = None,
    metric: str | None = None,
    measurement: str | None = None,
    operator: str | None = None,
    threshold: Number | None = None,
    precision: int | None = None,
    history: Sequence[Number] | None = None,
    horizon_steps: int | None = None,
    cutoff_at: datetime | None = None,
    available_at: Sequence[datetime] | None = None,
    prior_segments: Sequence[Sequence[Number]] = (),
    season_steps: int | None = None,
    history_measurement: str | None = None,
    highs: Sequence[Number] | None = None,
    lows: Sequence[Number] | None = None,
    start_offset_steps: int = 0,
    **unknown,
) -> dict:
    """Return one diagnostic arm, never an official prediction or a fallback."""
    if unknown:
        raise Abstain("仅接受数值合约特征与可得时刻")
    unit = _unit(domain, metric, measurement, precision, history_measurement)
    if not isinstance(operator, str) or operator not in engines._COMPARE:
        raise Abstain("缺少数值比较符")
    if (
        type(horizon_steps) is not int
        or horizon_steps < 1
        or (domain != "price" and horizon_steps != 1)
    ):
        raise Abstain("预测步数与数值合约不符")
    if domain == "supply":
        if type(season_steps) is not int or season_steps != 52:
            raise Abstain("供应周报须声明 52 周周期")
    elif season_steps is not None:
        raise Abstain("只有周报可设置周期")
    if (
        type(start_offset_steps) is not int
        or not 0 <= start_offset_steps < horizon_steps
        or (start_offset_steps and measurement != "touch")
    ):
        raise Abstain("无效的触及起始偏移")
    engines._sequence(prior_segments, "分段")
    if prior_segments and domain != "macro":
        raise Abstain("只有月度初值支持分段")
    segments = []
    for segment in (*prior_segments, history):
        engines._sequence(segment, "历史")
        if not segment:
            raise Abstain("缺少非空的连续历史")
        segments.append([_tick(x, precision) for x in segment])
    values = list(chain.from_iterable(segments))
    cutoff = engines._utc(cutoff_at, "截止")
    engines._sequence(available_at, "可得时间", len(values))
    stamps = [engines._utc(t, "可得时间") for t in available_at]
    if stamps[-1] > cutoff or any(a > b for a, b in pairwise(stamps)):
        raise Abstain("可得时间须非降且不晚于截止")

    target = _tick(threshold, precision)
    if metric == "PAYEMS_CHANGE" and any(v % 1000 for v in values):
        raise Abstain("同版非农变化须以人表示，历史为整千人")
    if metric == "UNRATE":
        if any(not 0 <= v <= 1000 for v in [target, *values]):
            raise Abstain("失业率须在 0 至 100% 之间")
    elif metric not in _CHANGE and min(target, *values) <= 0:
        raise Abstain("该水平与阈值必须为正")
    high = low = None
    if measurement == "touch":
        if operator == "eq":
            raise Abstain("高低价无法证明指定价位成交")
        engines._sequence(highs, "最高价", len(values))
        engines._sequence(lows, "最低价", len(values))
        high = [_tick(v, precision) for v in highs]
        low = [_tick(v, precision) for v in lows]
        if not all(0 < a <= b <= c for a, b, c in zip(low, values, high, strict=True)):
            raise Abstain("最高价、收盘价与最低价不一致")
    elif highs is not None or lows is not None:
        raise Abstain("只有触及使用高低价")

    if domain == "price":
        p, details = _price(
            values,
            horizon_steps,
            target,
            operator,
            start_offset_steps,
            high,
            low,
            measurement == "settlement",
        )
        method = "shadow_filtered_paths"
        reason = {
            "close": "只比较目标收盘价",
            "settlement": "只比较同合约目标交易日结算价",
            "touch": f"仅统计第 {start_offset_steps + 1} 至 {horizon_steps} 步成交极值",
        }[measurement]
        reason += f"，重放原始与波动调整镜像路径，非重叠路径 {details['disjoint_paths']} 段"
    else:
        p, details = _numeric(segments, metric, domain == "supply", target, operator)
        method = "shadow_conditional_changes"
        reason = "直接比较同版月变化" if metric in _CHANGE else "将段内历史增量加到最新水平"
        if metric == "WCRIMUS2":
            reason += "，并重放相对过去 13 周中位数的误差"
        elif domain == "supply":
            reason += "，按季节相位与前期变化加权"
        elif prior_segments:
            reason += "，断点不配对"
        reason += f"，局部分布占 {details['local_weight']:.1%}"
    params = dict(
        version=VERSION,
        diagnostic_only=True,
        production_eligible=False,
        domain=domain,
        metric=metric,
        unit=unit,
        precision=precision,
        measurement=measurement,
        history_measurement=history_measurement,
        operator=operator,
        threshold=str(Decimal(target).scaleb(-precision)),
        horizon_steps=horizon_steps,
        start_offset_steps=start_offset_steps,
        season_steps=season_steps,
        n_obs=len(values),
        excluded_gap_indices=list(accumulate(map(len, segments[:-1]))),
        history_sha256=engines._digest(segments, high, low),
        cutoff_at=cutoff.isoformat(),
        last_available_at=stamps[-1].isoformat(),
        availability_sha256=engines._digest([t.isoformat() for t in stamps]),
        **details,
    )
    return dict(
        probability=p,
        method=method,
        version=VERSION,
        parameters=params,
        rationale=f"仅供诊断。{reason}，按有限样本平滑后估计为 {p:.2%}。",
    )
