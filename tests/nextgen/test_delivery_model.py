"""Synthetic release calendars only. No snapshots, clock or network."""

import json
from datetime import UTC, datetime, timedelta, timezone, tzinfo

import pytest

from predictor.nextgen import delivery_model, engines

ORIGIN = datetime(2026, 12, 28, tzinfo=UTC)
US = timedelta(microseconds=1)
FIRST = datetime(2025, 11, 17, tzinfo=UTC) - US
NOV_9 = ORIGIN - timedelta(days=49)


def test_monday_issue_tuesday_targets_and_one_vote_per_week():
    times = [
        FIRST,
        datetime(2026, 11, 9, tzinfo=UTC),
        datetime(2026, 12, 7, tzinfo=UTC),
        datetime(2026, 12, 8, tzinfo=UTC),
        datetime(2026, 12, 15, tzinfo=UTC),
        datetime(2026, 12, 15, tzinfo=UTC) + US,
        datetime(2026, 12, 22, tzinfo=UTC) - US,
        datetime(2026, 12, 22, tzinfo=UTC),
    ]
    original = times.copy()
    result = delivery_model.predict(times, ORIGIN)
    # Nov 3, Dec 1, Dec 8 and Dec 15 are the four positive Tuesday starts.
    # The Nov 9 release makes precisely the last four Monday origins active.
    assert result == dict(
        baseline=9 / 106,
        candidate=7 / 53,
        parameters=dict(windows=52, hits=4, active_28d=True, matched_windows=4, matched_hits=3),
    )
    assert times == original
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_registered_design_and_sufficient_counts_reconstruct_both_probabilities():
    design = json.loads(json.dumps(delivery_model.DESIGN, allow_nan=False))
    assert design["version"] == delivery_model.VERSION
    result = delivery_model.predict([FIRST, NOV_9, ORIGIN - US], ORIGIN)
    counts = result["parameters"]
    n, y = counts["windows"], counts["hits"]
    m, z = counts["matched_windows"], counts["matched_hits"]
    weight = m / (m + design["penalty_weeks"])
    rate = (1 - weight) * y / n + weight * z / m
    assert result["baseline"] == (y + 0.5) / (n + 1)
    assert result["candidate"] == pytest.approx((n * rate + 0.5) / (n + 1), abs=1e-15)


@pytest.mark.parametrize("shift", range(7))
def test_registered_calendar_translates_across_leap_day_and_every_weekday(shift):
    design = delivery_model.DESIGN
    origin = datetime(2024, 2, 29, tzinfo=UTC) + timedelta(days=shift)
    latest = origin - timedelta(weeks=design["latest_lag_weeks"])
    oldest = latest - timedelta(weeks=design["min_windows"] - 1)
    lookback = timedelta(days=design["lookback_days"])
    start, end = (latest + timedelta(days=d) for d in design["target_days"])
    # The unshifted full weeks start on Fridays. The last two begin Feb 9 and 16.
    assert start == datetime(2024, 2, 16, tzinfo=UTC) + timedelta(days=shift)
    assert end == datetime(2024, 2, 23, tzinfo=UTC) + timedelta(days=shift)
    times = [oldest - lookback - US, latest - lookback, start - timedelta(weeks=1), start, end]
    result = delivery_model.predict(times, origin)
    assert result["parameters"] == dict(
        windows=52, hits=3, active_28d=True, matched_windows=4, matched_hits=2
    )
    assert result["baseline"] == 7 / 106
    assert result["candidate"] == 36 / 371


def test_cutoff_precedes_state_training_and_persistence():
    past = [FIRST, NOV_9]
    future = [ORIGIN, ORIGIN + US, ORIGIN + timedelta(days=8), ORIGIN + timedelta(days=15)]
    quiet = delivery_model.predict(past, ORIGIN)
    assert delivery_model.predict(past + future, ORIGIN) == quiet
    assert quiet["parameters"] == dict(
        windows=52, hits=1, active_28d=False, matched_windows=22, matched_hits=1
    )
    active = delivery_model.predict([*past, ORIGIN - US], ORIGIN)
    assert active["parameters"] == dict(
        windows=52, hits=1, active_28d=True, matched_windows=4, matched_hits=0
    )
    assert active["baseline"] == quiet["baseline"] == 3 / 106
    assert active["candidate"] == 80 / (56 * 53)
    assert active["candidate"] < active["baseline"] < quiet["candidate"]


def test_current_state_includes_exactly_the_left_edge():
    boundary = ORIGIN - timedelta(days=28)
    before = delivery_model.predict([FIRST, NOV_9, boundary - US], ORIGIN)
    at = delivery_model.predict([FIRST, NOV_9, boundary], ORIGIN)
    assert before["parameters"]["active_28d"] is False
    assert at["parameters"]["active_28d"] is True
    assert at["baseline"] == before["baseline"] == 5 / 106


def test_historical_state_excludes_anchor_and_gap_even_if_the_target_hits():
    anchor = ORIGIN - timedelta(days=21)
    target = anchor + timedelta(days=8)
    # June 1 covers June 15, 22 and 29. June 8 falls outside the recent 26.
    past = [FIRST, datetime(2026, 6, 1, tzinfo=UTC)]
    for at in (anchor, anchor + US, target - US, target):
        with pytest.raises(engines.Abstain, match="同状态"):
            delivery_model.predict([*past, at], ORIGIN)
    fourth = delivery_model.predict([*past, anchor - US, target], ORIGIN)["parameters"]
    assert fourth["matched_windows"] == 4
    assert fourth["matched_hits"] == 1
    counts = delivery_model.predict([FIRST, NOV_9, anchor - US, target], ORIGIN)["parameters"]
    assert counts["matched_windows"] == 4
    assert counts["matched_hits"] == 2
    shifted = delivery_model.predict([FIRST, NOV_9 - US, anchor - US, target], ORIGIN)
    assert shifted["parameters"]["matched_windows"] == 5
    assert shifted["parameters"]["matched_hits"] == 2


def test_adjacent_tuesday_labels_are_half_open_and_partial_week_is_discarded():
    previous = ORIGIN - timedelta(days=20)
    start = ORIGIN - timedelta(days=13)
    end = ORIGIN - timedelta(days=6)
    past = [FIRST, NOV_9, previous]
    before = delivery_model.predict([*past, start - US], ORIGIN)
    at = delivery_model.predict([*past, start], ORIGIN)
    assert before["parameters"]["hits"] == 2
    assert at["parameters"]["hits"] == 3
    assert delivery_model.predict([*past, end - US], ORIGIN) == at
    assert delivery_model.predict([*past, end, ORIGIN - US], ORIGIN) == before


def test_first_observable_target_and_recent_limit_are_calendar_based():
    start = datetime(2025, 12, 23, tzinfo=UTC)
    assert delivery_model.predict([FIRST, start - US], ORIGIN)["parameters"]["hits"] == 0
    assert delivery_model.predict([FIRST, start], ORIGIN)["parameters"]["hits"] == 1
    # First eligible recent origin is June 15. Its lookback starts on May 18.
    limit = datetime(2026, 5, 18, tzinfo=UTC)
    past = [FIRST - timedelta(weeks=52), ORIGIN - timedelta(days=500)]
    before = delivery_model.predict([*past, limit - US, NOV_9, ORIGIN - US], ORIGIN)
    at = delivery_model.predict([*past, limit, NOV_9, ORIGIN - US], ORIGIN)
    assert before["parameters"] == dict(
        windows=104, hits=3, active_28d=True, matched_windows=4, matched_hits=0
    )
    assert at["parameters"]["matched_windows"] == 5
    assert at["baseline"] == before["baseline"] == 1 / 30


def test_complete_constant_histories_preserve_jeffreys_smoothing_once():
    weekly = [ORIGIN - timedelta(days=370) + timedelta(weeks=i) for i in range(52)]
    for rows, expected in (([FIRST], 1 / 106), ([FIRST, *weekly], 105 / 106)):
        result = delivery_model.predict(rows, ORIGIN)
        assert result["parameters"]["matched_windows"] == 26
        assert result["baseline"] == result["candidate"] == expected


@pytest.mark.parametrize(
    "times", [[], [ORIGIN, ORIGIN + US], [ORIGIN - US], [FIRST + US], [FIRST + 2 * US]]
)
def test_incomplete_coverage_or_state_start_at_first_upload_abstains(times):
    with pytest.raises(engines.Abstain, match="完整"):
        delivery_model.predict(times, ORIGIN)


def test_short_coverage_at_datetime_min_cannot_underflow():
    early = datetime.min.replace(tzinfo=UTC)
    with pytest.raises(engines.Abstain, match="完整"):
        delivery_model.predict([early], early + timedelta(days=1))


class _VariableOffset(tzinfo):
    def utcoffset(self, dt):
        if dt is None:
            return None
        return timedelta(hours=0 if dt.month == 12 else 1)


@pytest.mark.parametrize(
    "origin",
    [
        None,
        ORIGIN.isoformat(),
        ORIGIN.date(),
        ORIGIN.replace(tzinfo=None),
        ORIGIN.replace(tzinfo=timezone(timedelta(hours=-1))),
        ORIGIN.replace(tzinfo=_VariableOffset()),
        ORIGIN.replace(tzinfo=tzinfo()),
        ORIGIN + timedelta(hours=1),
        ORIGIN + US,
        datetime(9999, 12, 17, tzinfo=UTC),
    ],
)
def test_origin_must_be_utc_midnight(origin):
    with pytest.raises(engines.Abstain):
        delivery_model.predict([FIRST, NOV_9], origin)


@pytest.mark.parametrize(
    "times",
    [
        None,
        (FIRST, NOV_9),
        [FIRST, None],
        [FIRST, NOV_9.isoformat()],
        [FIRST, NOV_9.date()],
        [FIRST, NOV_9.replace(tzinfo=None)],
        [FIRST, NOV_9.replace(tzinfo=timezone(timedelta(hours=8)))],
        [FIRST, NOV_9.replace(tzinfo=tzinfo())],
        [FIRST, ORIGIN.replace(tzinfo=_VariableOffset())],
        [FIRST, NOV_9, NOV_9],
        [FIRST, NOV_9, NOV_9 - US],
        [FIRST, ORIGIN, ORIGIN],
        [FIRST, ORIGIN, NOV_9],
    ],
)
def test_reject_invalid_projection_instead_of_sorting_or_merging(times):
    with pytest.raises(engines.Abstain):
        delivery_model.predict(times, ORIGIN)
