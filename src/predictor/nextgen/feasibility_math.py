"""前瞻检验的只读条件算例。只计算数值边界，不判定资格、功效概率或授权。"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta

from . import metrics

# The frozen radius uses floating point products with n. Avoid an arbitrary
# planning horizon when inverting it, including for tiny but positive gains.
_MAX_COUNT = int(sys.float_info.max)


def best_lower(n: int, gain: float, alpha: float) -> float:
    """给定 n 个等权簇和平均 Brier 改善，返回最乐观的双侧区间下界。

    簇可为事件或聚类日，均值须按同一单位计算。固定均值 g 时，平方和
    V >= n*g²，等号对应零簇间方差。实际离散度只会扩大冻结区间。
    alpha 为分配到本次检验的预算，函数不再拆分。
    """
    if type(n) is not int or not 1 <= n <= _MAX_COUNT:
        raise ValueError("簇数必须为可用于浮点计算的正整数")
    metrics.check_number(gain, -1, 1)
    metrics.check_number(alpha, 1e-100, 0.05)
    # The fourth argument only affects the unused one-sided p-value.
    radius, _ = metrics._bernstein(n, n * (gain * gain), alpha, 0.0)
    return max(-1.0, gain - radius)


def minimum_count(gain: float, alpha: float, margin: float) -> int | None:
    """固定平均 Brier 改善，求最优下界严格超过非负门槛的最少等权簇数。

    不含协议另设的最低事件数。即使均值略高于门槛，固定 λ 网格的
    二次项也可能使所有可计算的样本量均不通过，此时返回 None。
    """
    metrics.check_number(margin)
    if best_lower(_MAX_COUNT, gain, alpha) <= margin:
        return None
    low, high = 0, 1
    while best_lower(high, gain, alpha) <= margin:
        low, high = high, min(high * 2, _MAX_COUNT)
    while high - low > 1:
        mid = (low + high) // 2
        if best_lower(mid, gain, alpha) > margin:
            high = mid
        else:
            low = mid
    return high


def minimum_gain(n: int, alpha: float, margin: float) -> float | None:
    """求 n 个等权簇在零簇间方差下刚能过关的平均 Brier 改善。

    返回浮点边界中严格通过的一侧。若 [0, 1] 内无可行改善则返回 None。
    适用于现有网格及非负门槛，不能用事件均值替代日均值。
    """
    metrics.check_number(margin)
    # Passing means max_l [l*(g-margin) - psi(l)*g²] > log(20/alpha)/n.
    # On [0,1] the only grid parabolas that turn down (.4, .45, .49)
    # already lose to .3 at and beyond their vertices for margin >= 0.
    low, high = float(margin), 1.0
    if best_lower(n, high, alpha) <= margin:
        return None
    while low < (mid := (low + high) / 2) < high:
        if best_lower(n, mid, alpha) > margin:
            high = mid
        else:
            low = mid
    return high


def _temper_harm() -> float:
    """Maximum excess Brier loss of temper-v1 relative to identity."""
    # Raw error t²/(1+t²), transformed error t/(1+t). Harm is positive on
    # (0,1) and its sole stationary point there satisfies t³+t²+t=1.
    low, high = 0.0, 1.0
    while low < (mid := (low + high) / 2) < high:
        if mid**3 + mid**2 + mid < 1:
            low = mid
        else:
            high = mid
    return (high / (1 + high)) ** 2 - (high**2 / (1 + high**2)) ** 2


def candidate_limits(trial_index: int = 2) -> dict:
    """以 identity 为前任，给出初始变换的单题 Brier 幅度和首窗所需簇数。

    输入概率允许覆盖 [0, 1]，raw 与 specialist 相同。计数假设每簇都
    达到同一极值且完整配对，单独计算区间门槛，不含策略支持或部署许可。
    列出变换不代表能触发该候选的错误归因。temper-v1 极值为浮点近似。
    """
    alpha = metrics.trial_alpha(trial_index) / 2
    if trial_index % 8 != 2:
        raise ValueError("新策略试验编号须为 8k+2")
    first_look = alpha / 4  # first look spends half, split again for period/cumulative
    # For raw absolute error x, shrink error is .75*x+.125. Maximum harm
    # occurs at x=3/14. With a fully wrong baseline, base peaks at x=3/8.
    limits = {
        "base-v1": (1 - 0.6**2, 0.25),
        "shrink-v1": (1 - 0.875**2, 1 / 28),
        # 1/4 - gain = [(t³-3t²-t-1) / (2(1+t)(1+t²))]², with a root in (3,4).
        "temper-v1": (0.25, _temper_harm()),
        "expert-v1": (0.0, 0.0),
    }
    return dict(
        incumbent="identity",
        trial_index=trial_index,
        promotion_alpha=alpha,
        first_look_alpha=first_look,
        margin=0.015,
        candidates={
            name: dict(
                max_gain=gain,
                max_harm=harm,
                scheduled_days=minimum_count(gain, alpha, 0.015),
                public_days=minimum_count(gain, alpha, 0),
                first_look_events=minimum_count(harm, first_look, 0.015),
            )
            for name, (gain, harm) in limits.items()
        },
    )


_DAY = timedelta(days=1)
# Opening clocks from docs/delivery-v2.md §7, to the reported UTC second.
_ORIGINAL = datetime(2026, 12, 27, 7, 18, 6, tzinfo=UTC)
_EXTENSION = datetime(2026, 12, 27, 8, 40, 33, tzinfo=UTC)


def _next_check(available: datetime) -> datetime:
    """One hypothetical daily UTC check after the initial staggered launch."""
    check = available.replace(hour=18, minute=0, second=0, microsecond=0)
    return check if available <= check else check + _DAY


def _first_year_releases() -> dict[str, list[datetime]]:
    """Use only the local schedules covering these first windows, never extrapolate 2027."""
    from . import contracts, expansion, sources

    def monthly(days):
        return [
            sources._day(date(2027, month, day).isoformat(), 8, 30)
            for month, day in enumerate(days, 1)
        ]

    # The first target survey week ends in 2026. Include the first weekly
    # release past the clock as it can open the successor before year end.
    weeks = [date(2026, 12, 25) + i * 7 * _DAY for i in range(53)]
    employment = monthly(contracts.EMPLOYMENT_2027)
    return {
        "macro:UNRATE": employment,
        "macro:PAYEMS": employment,
        "macro:CPIAUCSL": monthly(contracts.CPI_2027),
        "macro:DFEDTARU": [sources._day("2027-" + d, 14) for d in contracts.FED_2027],
        "supply:gas": [sources.gas_release(w) for w in weeks],
        expansion.CRUDE: [expansion._schedule(w) for w in weeks],
    }


def _cycles(adapter, params, start, stop, releases):
    """Generate registration and deadline pairs, including short and rollover questions."""
    from . import expansion, sources

    registered = start
    if adapter in releases:
        for published in releases[adapter]:
            if published <= registered:
                continue
            if adapter.startswith("macro:"):
                due = published - timedelta(minutes=1)
            else:
                local_day = published.astimezone(sources.NY).date()
                due = sources._day(local_day.isoformat())
            if registered + timedelta(minutes=2) < due:
                yield registered, due
            # Next-period facts become available at publication, not at midnight.
            registered = _next_check(published)
        return

    while registered < stop:
        if adapter.startswith("price:"):
            # Both frozen spot series use daily bars, with the last complete close.
            last = registered.replace(hour=0, minute=0, second=0, microsecond=0)
            due = last + params["steps"] * _DAY
        elif adapter in ("supply:bis", expansion.FDA, expansion.FDIC):
            first = registered.astimezone(sources.NY).date() + _DAY
            due = sources._day((first + params["days"] * _DAY).isoformat())
        else:
            first = registered.replace(second=0, microsecond=0) + timedelta(minutes=1)
            due = first + params["days"] * _DAY
        yield registered, due
        registered = _next_check(due)


def _panel_scenario(panel, plan, opening, stagger, releases):
    days = plan["test_days"]
    stop = opening + days * _DAY
    lead = int(plan["horizon"][:-1])
    nominal = dict.fromkeys(metrics.DOMAINS, 0)
    calendar = nominal.copy()
    attempts = []
    for index, (adapter, params) in enumerate(panel.items()):
        domain = adapter.partition(":")[0]
        # Same deliberately relaxed arithmetic as the original capacity test.
        slots = days // max(lead, params.get("days", lead))
        if domain == "macro":
            slots = min(slots, len(releases[adapter]))
        nominal[domain] += slots
        launch = opening + index * stagger
        for registered, due in _cycles(adapter, params, launch, stop, releases):
            if registered < stop:
                attempts.append((registered, index, adapter, due))

    # events.register selects the newest already-open matching cohort. Once a
    # long question starts the next one, later short questions also go there.
    weekly = {name: [] for name in panel if name.startswith("supply:") and name in releases}
    opportunities = {name: [] for name in weekly}
    rollover = None
    too_short = 0
    dates = set()
    for registered, _, adapter, due in sorted(attempts):
        enough_lead = due - registered >= lead * _DAY
        if adapter in weekly and enough_lead and due <= stop:
            opportunities[adapter].append(due.date().isoformat())
        if rollover is not None:
            continue
        if due > stop:
            rollover = registered
            continue
        if not enough_lead:
            too_short += 1
            continue
        calendar[adapter.partition(":")[0]] += 1
        dates.add(due.date())
        if adapter in weekly:
            weekly[adapter].append(due.date().isoformat())

    nominal["total"] = sum(nominal.values())
    calendar["total"] = sum(calendar.values())
    window = dict(
        registered_at=opening.isoformat(),
        test_at=stop.isoformat(),
        last_launch_at=(opening + (len(panel) - 1) * stagger).isoformat(),
    )
    return (
        nominal,
        window,
        dict(
            **calendar,
            scheduled_days=len(dates),
            too_short=too_short,
            weekly_before_rollover_filter=opportunities,
            weekly_release_dates=weekly,
            successor_at=rollover.isoformat() if rollover else None,
        ),
    )


def annual_scenario() -> dict:
    """首年条件算例。两组数字均为题次，不视为独立事件或真实可评分数。

    original 与 extension 沿用名义频次以便核对历史审查。calendar 单列
    一种具体的每日检查假设。两者都不读取账本，不推断实际签发、核验或授权。
    """
    from . import discovery, events

    releases = _first_year_releases()
    result = dict(
        label="条件算例",
        conditional=True,
        assumptions=[
            "仅适用文档记录的两个首年窗口。各自按 UTC 计时 365 天，不能合并或外推到其他年度。",
            "名义题次按无空档、无漏轮、每轮新事件计算。周报和八步日线均放宽为每七天一次。",
            "calendar 假设原系列同时启动，扩展按清单每隔 20 分钟启动，之后每日 UTC 18 时检查一次。",
            "同系列只跟踪一题。同刻按清单顺序登记，首个跨期截止触发换批，其后新题归下一批。",
            "采用代码中的首年静态日程，假设当期发布即有资料。宏观仅计 2027 年已列日程。",
            "周报先列整个 365 天内可留足七天的发布日，再列其中仍归首批的日期。",
            "按登记到截止满七天筛选，未模拟首次公开、重复事件、拒答、核验滞后及部署否决。",
            "两种条件算例均不构成无条件上界，也不能据此认定年度检验通过或失败。",
        ],
        windows={},
        calendar={},
    )
    for name, panel, plan, start, stagger in (
        ("original", discovery.ORIGINAL_PANEL, events.PLAN, _ORIGINAL, timedelta()),
        ("extension", discovery.EXTENSION, events.PANEL_PLAN, _EXTENSION, timedelta(minutes=20)),
    ):
        counts, window, calendar = _panel_scenario(panel, plan, start, stagger, releases)
        result[name] = counts
        result["windows"][name] = window
        result["calendar"][name] = calendar
    return result
