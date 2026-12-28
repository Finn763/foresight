"""Synthetic checks for the shadow arm. No connected service or ledger is required."""

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_UP, Decimal, Inexact, localcontext
from itertools import product
from math import fsum

import pytest

from predictor.nextgen import engines, event_challenger

T = datetime(2026, 1, 1, tzinfo=UTC)


def forecast(**changes):
    x = dict(
        domain="tech",
        metric="stable_release",
        operator="occurs",
        threshold=None,
        measurement="event",
        precision=None,
        history=[7, 9, 5, 8, 10, 6, 12, 7],
        age_steps=6,
        horizon_steps=3,
        time_unit="days",
        cutoff_at=T,
    )
    x.update(changes)
    x.setdefault("available_at", [T] * len(x["history"]))
    return event_challenger.predict(**x)


def test_weight_before_conditioning_and_count_ongoing_wait_once():
    arm = forecast()
    assert set(arm) == {"probability", "method", "version", "parameters", "rationale"}
    assert json.loads(json.dumps(arm, allow_nan=False)) == arm
    p = arm["parameters"]
    assert arm["method"] and arm["rationale"] and arm["version"] == p["version"]
    assert p["shadow_only"] and not p["production_eligible"]
    # 5 is out of risk but keeps its place in the discount. 6 counts, 9 does not.
    assert p["at_risk"] == 7
    assert p["risk_mass"] == pytest.approx(6.103148305017329)
    assert p["incidence"] == pytest.approx(0.5728704853122864)
    assert p["anchor"] == pytest.approx(0.2798676816843333)
    assert arm["probability"] == pytest.approx(0.460750781456619)


def test_tied_exits_precede_censoring_and_competition_reduces_future_incidence():
    x = dict(
        domain="corporate",
        metric="transaction_closed",
        history=[3, 3, 3, 4, 5, 6, 7],
        statuses=["event", "competing", "censored", "event", "event", "censored", "censored"],
        age_steps=3,
    )
    arm = forecast(**x)
    p = arm["parameters"]
    # The first jump divides by all 7 weights. At 4 only the last 4 remain.
    # The two early censors support exposure but add no confidence mass.
    assert p["risk_mass"] == pytest.approx(4.371480702069919)
    assert p["incidence"] == pytest.approx(0.4811166985791704)
    assert p["anchor"] == pytest.approx(0.20318357852200047)
    assert arm["probability"] == pytest.approx(0.3645023434360746)
    x["statuses"][1] = "censored"
    assert forecast(**x)["parameters"]["incidence"] > p["incidence"]


def test_reverse_recursion_matches_forward_jumps_for_all_five_middle_statuses():
    # No early censor or competing exit in the retained panel. Vary the causes
    # at tied times and check the product integral directly in chronological order.
    times = [1, 2, 2, 2, 3, 4, 5, 5, 6]
    weights = [2 ** ((i - 8) / 16) for i in range(9)]
    for middle in product(("event", "competing", "censored"), repeat=5):
        states = ("event", *middle, "competing", "event", "censored")
        records = list(zip(times, states, weights, strict=True))
        for start in (0, 2, 3, 5):
            x = dict(history=times, statuses=states, age_steps=start)
            survival, incidence, previous = 1.0, 0.0, 0.0
            for t in range(start, 6):
                risk = fsum(w for u, _, w in records if u >= t)
                target = fsum(w for u, s, w in records if u == t and s == "event")
                exits = fsum(w for u, s, w in records if u == t and s != "censored")
                incidence += survival * target / risk
                survival *= 1 - exits / risk
                arm = forecast(**x, horizon_steps=t + 1 - start)
                assert arm["parameters"]["incidence"] == pytest.approx(incidence, abs=1e-14)
                assert arm["parameters"]["survival"] == pytest.approx(survival, abs=1e-14)
                assert previous <= arm["probability"] < 1
                previous = arm["probability"]
            with pytest.raises(engines.Abstain):
                forecast(**x, horizon_steps=7 - start)


def test_integer_microseconds_before_addition_and_distinct_right_endpoint():
    us = 1 / 86_400_000_000
    x = dict(history=[us, 2 * us, 3 * us, 4 * us, 5 * us], age_steps=1.4 * us)
    # Rounding the sum would wrongly include the second record (1.4+1.4 -> 3).
    p = forecast(**x, horizon_steps=1.4 * us)["parameters"]
    assert (p["start_us"], p["end_us"]) == (1, 2)
    assert p["incidence"] == pytest.approx(1 / sum(2 ** (i / 16) for i in range(5)))
    day = 86_400_000_000
    delayed = forecast(
        age_steps=1, horizon_steps=us, history=[(day + i) / day for i in (-1, 0, 1, 2, 3)]
    )["parameters"]
    assert delayed["at_risk"] == 4
    assert delayed["end_us"] == day + 1
    assert delayed["incidence"] == pytest.approx(1 / sum(2 ** (i / 16) for i in range(4)))


def test_generic_fractional_steps_and_caller_decimal_settings_do_not_shift_boundary():
    x = dict(history=[0.1, "0.3", Decimal("0.300"), 0.4, 0.5], age_steps=0.1, horizon_steps=0.2)
    expected = forecast(**x, time_unit=None)
    with localcontext() as ctx:
        ctx.prec, ctx.rounding, ctx.traps[Inexact] = 2, ROUND_UP, True
        assert forecast(**x, time_unit=None) == expected
        assert forecast(**x)["probability"] == pytest.approx(expected["probability"])
    assert expected["parameters"]["incidence"] == pytest.approx(
        1 / sum(2 ** (i / 16) for i in range(5))
    )


def test_decimal_exponent_case_cannot_change_the_audit_record():
    x = dict(history=[Decimal("1E+1")] * 5)
    with localcontext(capitals=1):
        first = forecast(**x)
    with localcontext(capitals=0):
        assert forecast(**x) == first


def test_half_microseconds_round_to_even_in_both_directions():
    # A day divided by 2**14 is exactly 5,273,437.5 microseconds.
    step = 1 / 16_384
    p = forecast(age_steps=3 * step, horizon_steps=step)["parameters"]
    assert p["start_us"] == 15_820_312
    assert p["end_us"] == 21_093_750


def test_follow_up_ends_with_censoring_even_if_a_terminal_event_is_tied():
    x = dict(history=[7, 8, 9, 10, 10], statuses=["event"] * 4 + ["censored"])
    assert 0 < forecast(**x, horizon_steps=4)["probability"] < 1
    with pytest.raises(engines.Abstain):
        forecast(**x, horizon_steps=4 + 1 / 86_400_000_000)


@pytest.mark.parametrize(
    "metric", ["fda_original_pma_approval", "fdic_unassisted_merger_10_branches"]
)
def test_registry_nonpublication_does_not_imply_survival(metric):
    x = dict(
        domain="corporate",
        metric=metric,
        history=[0.5, 14, 1.5, 14, 13.5],
        statuses=["event", "censored", "event", "censored", "event"],
        age_steps=0,
        horizon_steps=14,
    )
    p = forecast(**x)["probability"]
    assert forecast(**x, cutoff_at=T + timedelta(days=3))["probability"] == p
    for wrong in (
        {"age_steps": 3},
        {"horizon_steps": 11},
        {"statuses": None},
        {"history": [0.5, 8, 1.5, 14, 13.5]},
        {"history": [0.5, 14, 1.5, 14, 14]},
    ):
        with pytest.raises(engines.Abstain):
            forecast(**(x | wrong))


def test_discount_drift_small_risk_and_overconfidence():
    x = dict(domain="supply", metric="Federal Register BIS Rule", age_steps=0, horizon_steps=10)
    slower = [2] * 16 + [20] * 16
    fast = forecast(**x, history=slower[::-1])
    slow = forecast(**x, history=slower)
    assert slow["probability"] < 0.5 < fast["probability"]
    assert slow["parameters"]["incidence"] == pytest.approx(1 / 3)
    # Same horizon and no misses. Three at risk must not imply near-certainty.
    small = forecast(history=[1, 2, 6, 7, 8])
    assert small["parameters"]["incidence"] == pytest.approx(1)
    assert 0.5 < small["probability"] < 0.9
    assert small["probability"] < forecast(history=[6, 7, 8] * 100)["probability"] < 1
    with pytest.raises(engines.Abstain):
        forecast(history=[7, 8, 9] + [1] * 32)


def test_monotone_horizons_and_only_recent_128_records_affect_probability():
    x = dict(history=[10, 12, 15, 18] * 32)
    probs = [forecast(**x, horizon_steps=h)["probability"] for h in range(1, 18)]
    assert all(0 < a <= b < 1 for a, b in zip(probs, probs[1:]))
    assert forecast(history=[200] + x["history"])["probability"] == probs[2]
    with pytest.raises(engines.Abstain):
        forecast(history=[-1] + x["history"])
    with pytest.raises(engines.Abstain):
        forecast(history=[7] * 129, statuses=["event"] + ["competing"] * 128)


def test_pure_input_and_output_are_independent_of_caller_mutation_and_receipt_delay():
    times = [T - timedelta(days=i) for i in range(7, -1, -1)]
    history = [7, 9, 5, 8, 10, 6, 12, 7]
    first = forecast(history=history, available_at=times)
    assert history == [7, 9, 5, 8, 10, 6, 12, 7] and times[-1] == T
    assert first["probability"] == forecast()["probability"]
    assert (
        first["parameters"]["availability_sha256"]
        != forecast()["parameters"]["availability_sha256"]
    )
    assert (
        first["parameters"]["history_sha256"]
        != forecast(history=history[::-1])["parameters"]["history_sha256"]
    )
    first["parameters"].clear()
    assert forecast(history=history, available_at=times)["parameters"]["cutoff_at"] == T.isoformat()


@pytest.mark.parametrize(
    "invalid",
    [
        {"domain": "macro"},
        {"measurement": "value"},
        {"threshold": 0},
        {"operator": "gt"},
        {"metric": " "},
        {"history_measurement": "value"},
        {"precision": 1},
        {"time_unit": "hours"},
        {"start_offset_steps": 1},
        {"market": 0.8},
        {"season_steps": 52},
        {"history": [7] * 4},
        {"history": [1, 2, 3, 7, 8]},
        {"history": [True] * 5},
        {"history": [0] * 5},
        {"history": [1e-15] * 5},
        {"history": [float("nan")] * 5},
        {"history": ["Infinity"] * 5},
        {"history": "99999"},
        {"age_steps": -1e-16},
        {"horizon_steps": False},
        {"horizon_steps": 0},
        {"horizon_steps": 1e-15},
        {"statuses": ["competing"] * 8},
        {"statuses": ["event"] * 7},
        {"statuses": ["late"] * 8},
        {"cutoff_at": None},
        {"cutoff_at": T.replace(tzinfo=None)},
        {"available_at": None},
        {"available_at": [T] * 7},
        {"available_at": [T.replace(tzinfo=None)] * 8},
        {"available_at": [T.astimezone(timezone(timedelta(hours=1)))] * 8},
        {"available_at": [T] * 7 + [T - timedelta(seconds=1)]},
        {"available_at": [T] * 7 + [T + timedelta(microseconds=1)]},
    ],
)
def test_invalid_or_unobservable_evidence_abstains(invalid):
    with pytest.raises(engines.Abstain):
        forecast(**invalid)
