"""独立复算冻结区间、严格不等式和首年度条件算例。无需账本。"""

import json
import math
from datetime import datetime, timedelta

import pytest

from predictor.nextgen import evolution, metrics
from predictor.nextgen import feasibility_math as fm


def _lower(n, gain, alpha):
    rows = ((str(i), gain) for i in range(n))
    return metrics.clustered_test(rows, alpha=alpha)["ci"][0]


@pytest.mark.parametrize(
    "n,gain,alpha",
    [(1, -1, 0.05), (300, 0.03, 0.025), (1027, 0.03, 0.0025), (359, 0.25, 0.0025)],
)
def test_best_lower_reproduces_constant_cluster_gains(n, gain, alpha):
    assert fm.best_lower(n, gain, alpha) == pytest.approx(_lower(n, gain, alpha), abs=1e-14)


def test_equal_event_mean_with_dispersion_has_wider_interval():
    rows = [(str(i), 0.5 if i % 2 else -0.25) for i in range(300)]
    # Repeating one threshold does not change its event's weight.
    result = metrics.clustered_test(rows + rows[:1], alpha=0.0025)
    assert result["gain"] == 0.125
    assert result["ci"][0] < fm.best_lower(300, result["gain"], result["alpha"])


@pytest.mark.parametrize(
    "gain,alpha,margin,count",
    [
        (0.03, metrics.trial_alpha(1), 0.015, 1000),
        (0.03, metrics.trial_alpha(4), 0.015, 1344),
        (0.03, metrics.trial_alpha(6), 0.015, 1455),
        (0.03, metrics.trial_alpha(2) / 2, 0.015, 1267),
        (0.25, 0.0025, 0.015, 108),
        (0.25, 0.0025, 0, 100),
        (1, 0.0025, 0.015, 42),
        (1, 0.0025, 0, 41),
        (1 / 28, metrics.trial_alpha(2) / 8, 0.015, 1071),
    ],
)
def test_minimum_count_straddles_the_actual_frozen_test(gain, alpha, margin, count):
    assert fm.minimum_count(gain, alpha, margin) == count
    assert _lower(count - 1, gain, alpha) <= margin < _lower(count, gain, alpha)


def test_equal_lower_endpoint_is_insufficient_and_near_margin_can_be_unreachable():
    margin = fm.best_lower(300, 0.25, 0.0025)
    assert fm.minimum_count(0.25, 0.0025, margin) == 301
    assert fm.minimum_count(0.015, 0.025, 0.015) is None
    # The smallest frozen lambda still charges a nonzero quadratic penalty.
    assert fm.minimum_count(0.01500001, 0.025, 0.015) is None
    assert fm.minimum_count(0, 0.025, 0) is None
    assert fm.minimum_count(-0.01, 0.025, 0) is None


def test_counts_have_no_annual_or_artificial_search_limit():
    # No allocation of individual events for a small positive target.
    n = fm.minimum_count(1e-6, 0.025, 0)
    assert n > 10_000_000
    assert fm.best_lower(n - 1, 1e-6, 0.025) <= 0 < fm.best_lower(n, 1e-6, 0.025)


@pytest.mark.parametrize(
    "n,alpha,margin,expected",
    [
        (41, 0.0025, 0.015, None),
        (42, 0.0025, 0.015, 0.98291657),
        (359, 0.0025, 0.015, 0.07436174),
        (359, 0.0025, 0, 0.05573702),
        (300, 0.025, 0.015, 0.06723621),
        (300, 0.05, 1, None),
    ],
)
def test_minimum_gain_is_on_the_passing_side(n, alpha, margin, expected):
    gain = fm.minimum_gain(n, alpha, margin)
    if expected is None:
        assert gain is None
        assert _lower(n, 1, alpha) <= margin
        return
    assert gain == pytest.approx(expected, abs=5e-9)
    assert fm.best_lower(n, math.nextafter(gain, 0), alpha) <= margin
    assert fm.best_lower(n, gain, alpha) > margin
    assert _lower(n, gain - 1e-8, alpha) <= margin < _lower(n, gain + 1e-8, alpha)


@pytest.mark.parametrize("bad", [True, 0, -2, 1.5])
def test_cluster_count_must_be_a_positive_integer(bad):
    with pytest.raises(ValueError):
        fm.best_lower(bad, 0.2, 0.025)
    with pytest.raises(ValueError):
        fm.minimum_gain(bad, 0.025, 0)


@pytest.mark.parametrize("bad", [True, 0, -0.01, 0.051, 1e-101, math.nan, math.inf])
def test_invalid_alpha_is_rejected_even_when_gain_is_insufficient(bad):
    with pytest.raises(ValueError):
        fm.minimum_count(0, bad, 0)
    with pytest.raises(ValueError):
        fm.minimum_gain(300, bad, 0)


@pytest.mark.parametrize("bad", [False, math.nan, math.inf, 1.01, -1.01])
def test_bad_gains_and_margins(bad):
    with pytest.raises(ValueError):
        fm.best_lower(300, bad, 0.025)
    with pytest.raises(ValueError):
        fm.minimum_count(bad, 0.025, 0.015)
    with pytest.raises(ValueError):
        fm.minimum_gain(300, 0.025, bad)


def test_nominal_scenario_is_explicitly_conditional_and_has_independent_clocks():
    result = fm.annual_scenario()
    assert result["label"] == "条件算例" and result["assumptions"]
    assert result["original"] == dict(
        tech=36, corporate=18, macro=43, supply=88, price=104, total=289
    )
    assert result["extension"] == dict(
        tech=803, corporate=172, macro=0, supply=52, price=0, total=1027
    )
    for name, time in (("original", "07:18:06"), ("extension", "08:40:33")):
        window = result["windows"][name]
        registered = datetime.fromisoformat(window["registered_at"])
        assert registered == datetime.fromisoformat(f"2026-12-27T{time}Z")
        assert datetime.fromisoformat(window["test_at"]) == registered + timedelta(days=365)
    json.dumps(result, allow_nan=False)
    result["original"]["total"] = 0
    assert fm.annual_scenario()["original"]["total"] == 289


def test_weekly_lead_is_separate_from_membership_in_the_first_cohort():
    result = fm.annual_scenario()
    assert datetime.fromisoformat(result["windows"]["extension"]["last_launch_at"]) == (
        datetime.fromisoformat("2026-12-28T00:20:33Z")
    )
    original = result["calendar"]["original"]
    extension = result["calendar"]["extension"]
    assert original["weekly_before_rollover_filter"]["supply:gas"] == [
        "2027-11-18",
        "2027-12-02",
    ]
    assert extension["weekly_before_rollover_filter"]["supply:eia:crude"] == [
        "2027-01-21",
        "2027-02-18",
        "2027-06-03",
        "2027-07-08",
        "2027-09-09",
        "2027-10-14",
    ]
    # The 45-day series rolls over on Nov 13. The Nov 18 report was already
    # registered on Nov 10. Only the Dec 2 report, enrolled Nov 24, moves.
    assert original["successor_at"] == "2027-11-13T18:00:00+00:00"
    assert original["weekly_release_dates"]["supply:gas"] == ["2027-11-18"]
    assert extension["weekly_release_dates"] == extension["weekly_before_rollover_filter"]
    assert original["total"] == 31 + 16 + 43 + 31 + 82
    assert extension["total"] == 682 + 152 + 6
    assert extension["scheduled_days"] == 104
    assert fm.best_lower(extension["scheduled_days"], 0.25, 0.0025) < 0.015
    for name, panel in result["calendar"].items():
        assert panel["total"] == sum(panel[d] for d in metrics.DOMAINS)
        assert 0 < panel["scheduled_days"] <= min(359, panel["total"])
        assert panel["too_short"] > 0
        assert panel["successor_at"] < result["windows"][name]["test_at"]
        assert panel["total"] < result[name]["total"]


def test_initial_policy_caps_and_first_statistical_look_use_separate_budgets():
    report = fm.candidate_limits()
    assert report["incumbent"] == "identity"
    assert report["promotion_alpha"] == metrics.trial_alpha(2) / 2
    assert report["first_look_alpha"] == metrics.trial_alpha(2) / 8
    methods = report["candidates"]
    assert methods["base-v1"] == dict(
        max_gain=0.64, max_harm=0.25, scheduled_days=51, public_days=49, first_look_events=118
    )
    assert methods["shrink-v1"] == dict(
        max_gain=0.234375,
        max_harm=1 / 28,
        scheduled_days=107,
        public_days=99,
        first_look_events=1071,
    )
    assert methods["expert-v1"]["scheduled_days"] is None
    assert methods["expert-v1"]["first_look_events"] is None
    assert methods["temper-v1"]["max_gain"] == 0.25
    assert methods["temper-v1"]["max_harm"] == pytest.approx(0.07199070580051281)
    assert fm.candidate_limits(10)["candidates"]["shrink-v1"]["scheduled_days"] == 144
    with pytest.raises(ValueError):
        fm.candidate_limits(4)
    json.dumps(report, allow_nan=False)


def test_candidate_extrema_against_the_frozen_transformations():
    methods = fm.candidate_limits()["candidates"]
    assert set(methods) == {name for name, _ in evolution._RULES.values()}
    # By symmetry use outcome 0. For base-v1 the two baseline endpoints
    # give the extreme squared errors at any fixed raw probability.
    for name, bounds in methods.items():
        gains = []
        for x in [3 / 14, 3 / 8, *(i / 400 for i in range(401))]:
            for b in (0.0, 1.0):
                p = evolution.predict_strategy(
                    f"{name}:tech", x, domain="tech", baseline=b, specialist=x
                )
                gains.append(x**2 - p**2)
        for observed, key in ((max(gains), "max_gain"), (-min(gains), "max_harm")):
            assert observed <= bounds[key] + 1e-14
            assert observed == pytest.approx(bounds[key], abs=5e-5)
