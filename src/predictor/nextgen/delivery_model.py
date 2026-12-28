"""Paired diagnostic probabilities for a delayed seven-day delivery window."""

from bisect import bisect_left
from datetime import UTC, datetime, time, timedelta

from .engines import Abstain

__all__ = ["VERSION", "DESIGN", "predict"]

VERSION = "delivery-model-v2"
_WEEK = timedelta(weeks=1)
_LOOKBACK = 4 * _WEEK
_START = timedelta(days=8)
_END = _START + _WEEK
_LATEST_LAG = -(-_END // _WEEK)  # First weekday-aligned lag with a complete target.
_MIN_WINDOWS = 52
_RECENT = 26
_MIN_MATCHES = 4
_PENALTY = 52

DESIGN = dict(
    version=VERSION,
    purpose="diagnostic_only",
    input="retained official PyPI index of qualifying three-part releases; earlier removals may be invisible",
    times="first eligible file per version; upstream rejects duplicate timestamps, strictly increasing UTC",
    precision="microsecond",
    cutoff="retain only t < O after validating the entire list, O at UTC midnight",
    issue_days=[0, 1],
    clocks="caller records actual acquisition and issue times separately from O",
    target_days=[_START.days, _END.days],
    intervals="left closed, right open",
    label="any qualifying release in target, regardless of earlier releases",
    history=f"all H = O - {_WEEK.days}k days with H + {_END.days} days <= O "
    f"and H - {_LOOKBACK.days} days > first upload",
    latest_lag_weeks=_LATEST_LAG,
    state="any upload in the lookback ending strictly before H or O",
    lookback_days=_LOOKBACK.days,
    recent_windows=_RECENT,
    match="same state as O, restricted to the most recent complete origins before matching",
    min_windows=_MIN_WINDOWS,
    min_matched_windows=_MIN_MATCHES,
    insufficient="abstain both arms",
    penalty_weeks=_PENALTY,
    baseline="(hits + 0.5) / (windows + 1)",
    candidate="baseline + (windows * matched_hits - hits * matched_windows) / "
    "((windows + 1) * (matched_windows + penalty_weeks))",
)


def _utc(value: datetime) -> bool:
    # A local zone can have zero offset today and different historical offsets.
    try:
        return (
            isinstance(value, datetime)
            and value.tzinfo is not None
            and value.tzinfo.utcoffset(None) == value.utcoffset() == timedelta(0)
        )
    except (NotImplementedError, OverflowError, TypeError, ValueError):
        return False


def _past(times: list[datetime], origin: datetime) -> list[datetime]:
    if not _utc(origin) or origin.time() != time.min:
        raise Abstain("起点必须是 UTC 零点")
    if origin > datetime.max.replace(tzinfo=UTC) - _END:
        raise Abstain("目标窗口超过可表示的日期范围")
    if not isinstance(times, list):
        raise Abstain("发行时间必须是列表")
    history = []
    for i, at in enumerate(times):
        if not _utc(at) or (i and at <= times[i - 1]):
            raise Abstain("发行时间须为严格递增、不重复的 UTC 时间")
        if at < origin:
            history.append(at)
    return history


def _present(times: list[datetime], start: datetime, end: datetime) -> bool:
    index = bisect_left(times, start)
    return index < len(times) and times[index] < end


def predict(times: list[datetime], origin: datetime) -> dict:
    """Estimate both arms on the same fully observed, weekday-aligned origins."""
    history = _past(times, origin)
    if not history:
        raise Abstain("起点前没有可建立完整窗口的发行记录")
    # Even the *start* of a historical state must follow the first upload.
    oldest_lag = (origin - history[0] - _LOOKBACK - timedelta.resolution) // _WEEK
    windows = oldest_lag - _LATEST_LAG + 1
    if windows < _MIN_WINDOWS:
        raise Abstain(f"完整可比窗口少于 {_MIN_WINDOWS} 周")
    active = _present(history, origin - _LOOKBACK, origin)
    hits = matched_windows = matched_hits = 0
    for i in range(windows):
        anchor = origin - (_LATEST_LAG + i) * _WEEK
        hit = _present(history, anchor + _START, anchor + _END)
        hits += hit
        if i < _RECENT and _present(history, anchor - _LOOKBACK, anchor) == active:
            matched_windows += 1
            matched_hits += hit
    if matched_windows < _MIN_MATCHES:
        raise Abstain(f"最近 {_RECENT} 周中的同状态窗口少于 {_MIN_MATCHES} 个")

    # Shrink the same-state rate towards the pooled rate. Apply the identical
    # Jeffreys adjustment once, keeping the original number of distinct weeks.
    mass = matched_windows + _PENALTY
    weighted_hits = windows * matched_hits + _PENALTY * hits
    return dict(
        baseline=(hits + 0.5) / (windows + 1),
        candidate=(weighted_hits + 0.5 * mass) / (mass * (windows + 1)),
        parameters=dict(
            windows=windows,
            hits=hits,
            active_28d=active,
            matched_windows=matched_windows,
            matched_hits=matched_hits,
        ),
    )
