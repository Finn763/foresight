"""Shadow-only conditional incidence for releases, filings, registries and policy events."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from fractions import Fraction

from . import engines
from .engines import Abstain, Number

VERSION = "event-shadow-1"
_DAY_US = 86_400_000_000
_HALF_LIFE = 16
_LIMIT = 128
_ANCHOR_MASS = 4


def _time(value: Decimal, days: bool) -> int | Fraction:
    # Even a one-microsecond difference matters at the right endpoint. Convert
    # each operand independently, without inheriting the caller's Decimal context.
    x = Fraction(value) if value else Fraction(0)
    return round(x * _DAY_US) if days else x


def _check_registry(domain, days, age, horizon, times, states):
    """Delayed listings use complete civil-day windows, never the age of the last listing."""
    if domain != "corporate" or not days or age or horizon % _DAY_US:
        raise Abstain("登记库须使用完整美东日窗口，未收录不能当作已等待")
    for t, state in zip(times, states, strict=True):
        if state == "censored" and t == horizon:
            continue
        if state != "event" or t >= horizon or t % _DAY_US != _DAY_US // 2:
            raise Abstain("登记库历史须为窗口内首个命中日中点或窗口末端删失")


def _estimate(times, states, start, width):
    """Discount in observation order before forming the conditional risk set."""
    weights = [2 ** (-j / _HALF_LIFE) for j in reversed(range(len(times)))]
    exits = Counter()
    risk = defaultdict(Counter)
    n = 0
    for t, state, w in zip(times, states, weights, strict=True):
        exits[state] += w
        if t >= start:
            risk[t][state] += w
            n += 1
    if len(times) < 5 or not exits["event"]:
        raise Abstain("近期至少需要五个可比样本及一次目标事件")
    if n < 3:
        raise Abstain("当前起点的风险集不足三条")

    end = start + width
    last = max(risk)
    if last < end and risk[last]["censored"]:
        raise Abstain("最远随访仍有右删失，无法识别窗口尾部")
    # Earlier losses inform the risk denominators but do not add the confidence
    # of a complete trajectory. Keep this mass fixed across forecast horizons.
    mass = math.fsum(r["event"] + r["competing"] for r in risk.values()) + risk[last]["censored"]
    if mass < 2:
        raise Abstain("扣除陈旧和提前删失样本后的在险权重不足两份")

    # Backward Aalen–Johansen recursion. The fraction surviving the jump is
    # (later + tied censors) / Y. Accumulating Y avoids subtractive cancellation.
    later = incidence = 0.0
    survival = 1.0
    for t in sorted(risk, reverse=True):
        counts = risk[t]
        continuing = later + counts["censored"]
        at_risk = continuing + counts["event"] + counts["competing"]
        if t < end:
            incidence = (counts["event"] + continuing * incidence) / at_risk
            survival *= continuing / at_risk
        later = at_risk

    # Integrate constant total hazard with a Gamma(shape=terminations, rate=exposure)
    # reference distribution, then allocate the target's share of the exits.
    total = exits["event"] + exits["competing"]
    exposure = float(start) + math.fsum(float(t) * w for t, w in zip(times, weights, strict=True))
    anchor = exits["event"] / total * -math.expm1(-total * math.log1p(float(width) / exposure))
    probability = (mass * incidence + _ANCHOR_MASS * anchor + 0.5) / (mass + _ANCHOR_MASS + 1)
    if not 0 < probability < 1:
        raise Abstain("事件时间计算不稳定")
    return probability, dict(
        at_risk=n,
        risk_mass=mass,
        incidence=incidence,
        survival=survival,
        anchor=anchor,
        target_weight=exits["event"],
        exit_weight=total,
        exposure=exposure,
    )


@engines._isolated_precision  # Decimal exponent formatting also enters history_sha256.
def predict(
    *,
    domain: str,
    metric: str,
    operator: str,
    threshold: Number | None,
    measurement: str,
    history: Sequence[Number],
    horizon_steps: Number,
    age_steps: Number = 0,
    statuses: Sequence[str] | None = None,
    time_unit: str | None = None,
    precision: int | None = None,
    history_measurement: str | None = None,
    cutoff_at: datetime | None = None,
    available_at: Sequence[datetime] | None = None,
    **unsupported,
) -> dict:
    """Return one diagnostic arm. Caller supplies an as-of snapshot and one receipt per gap."""
    if (
        unsupported
        or domain not in ("tech", "corporate", "supply")
        or measurement != "event"
        or operator != "occurs"
        or threshold is not None
        or precision is not None
        or history_measurement not in (None, "event")
        or time_unit not in (None, "days")
    ):
        raise Abstain("候选仅适用于同口径发行、企业或政策事件的发生窗口")
    engines._identifier(metric, "指标")
    engines._sequence(history, "历史")
    cutoff = engines._utc(cutoff_at, "预测截止")
    engines._sequence(available_at, "可得时间", len(history))
    receipts = [engines._utc(t, "可得时间") for t in available_at]
    if receipts != sorted(receipts) or any(t > cutoff for t in receipts):
        raise Abstain("可得时间必须非降序且不能晚于预测截止")
    if statuses is None:
        statuses = ["event"] * len(history)
    engines._sequence(statuses, "事件状态", len(history))
    states = list(statuses)
    if any(state not in ("event", "competing", "censored") for state in states):
        raise Abstain("仅接受目标事件、竞争终止和右删失")

    days = time_unit == "days"
    values = [engines._number(t, "随访时长") for t in history]
    age = engines._number(age_steps, "已等待时间")
    horizon = engines._number(horizon_steps, "窗口跨度")
    times = [_time(t, days) for t in values]
    start, width = _time(age, days), _time(horizon, days)
    if age < 0 or width <= 0 or any(t <= 0 for t in times):
        raise Abstain("已等待时间不能为负，随访时长和跨度至少为一个有效刻度")
    if metric in ("fda_original_pma_approval", "fdic_unassisted_merger_10_branches"):
        _check_registry(domain, days, age, width, times, states)

    recent = states[-_LIMIT:]
    p, details = _estimate(times[-_LIMIT:], recent, start, width)
    if days:
        details.update(start_us=start, end_us=start + width)
        details["exposure"] /= _DAY_US
    return dict(
        probability=p,
        method="discounted_aj_hazard_pool",
        version=VERSION,
        parameters=dict(
            version=VERSION,
            shadow_only=True,
            production_eligible=False,
            domain=domain,
            metric=metric,
            operator=operator,
            measurement=measurement,
            threshold=None,
            time_unit=time_unit,
            age_steps=float(age),
            horizon_steps=float(horizon),
            cutoff_at=cutoff.isoformat(),
            availability_sha256=engines._digest([t.isoformat() for t in receipts]),
            history_sha256=engines._digest(values, states),
            n_obs=len(values),
            n_used=len(recent),
            events=recent.count("event"),
            competing=recent.count("competing"),
            censored=recent.count("censored"),
            history_limit=_LIMIT,
            half_life=_HALF_LIFE,
            anchor_mass=_ANCHOR_MASS,
            boundary_mass_each=0.5,
            **details,
        ),
        rationale=(
            f"仅供影子诊断。起点在险 {details['at_risk']} 条，折扣后用于收缩的权重"
            f"为 {details['risk_mass']:.2f}。左闭右开窗内目标累积发生率"
            f"为 {details['incidence']:.2%}，结合全程暴露参照 {details['anchor']:.2%} 并平滑两端。"
        ),
    )
