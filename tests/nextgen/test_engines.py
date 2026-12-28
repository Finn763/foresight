"""不联网的手算检查。所有示例均为合成输入。"""

import json
import math
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from predictor.nextgen import engines

T = datetime(2026, 2, 1, tzinfo=UTC)
GAPS = [7, 9, 5, 8, 10, 6, 12, 7]


def event(**updates):
    return engines.predict(
        **{
            "domain": "tech",
            "metric": "stable_release",
            "operator": "occurs",
            "threshold": None,
            "measurement": "event",
            "history": GAPS,
            "horizon_steps": 5,
            "age_steps": 3,
            **updates,
        }
    )


def test_ongoing_exposure_and_closed_left_open_right_release_interval():
    result = event(age_steps=6, horizon_steps=3)
    # 与 Rule 的 [window_start, window_end) 相同。余下 7 个中有 6、7、7、8 落在 [6, 9)。
    assert result["specialist"]["probability"] == pytest.approx(4.5 / 8)
    assert result["specialist"]["parameters"]["at_risk"] == 7
    assert result["baseline"]["probability"] == pytest.approx(1 - math.exp(-24 / 70))
    assert set(result) == {"baseline", "specialist"}
    for part in result.values():
        assert part["version"] and part["method"] and part["rationale"]
        assert part["parameters"]["metric"] == "stable_release"
        assert part["parameters"]["horizon_steps"] == 3
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_competing_termination_is_not_treated_as_right_censoring():
    result = event(
        domain="corporate",
        metric="close_after_announcement",
        history=[1, 1, 2, 3, 4, 5],
        age_steps=0,
        horizon_steps=4,
        statuses=["event", "competing", "censored", "event", "event", "event"],
    )
    # t=1 时交割和放弃各一宗。t=2 右删失一宗。t=3 风险集中仍有三宗。
    assert result["specialist"]["parameters"]["incidence"] == pytest.approx(1 / 6 + (4 / 6) / 3)
    assert result["baseline"]["probability"] == pytest.approx(4 / 5 * (1 - math.exp(-20 / 16)))


def test_fractional_time_and_policy_events_are_not_quantitative_supply():
    result = event(
        domain="supply",
        metric="export_ban",
        history=[0.2, 0.3, 0.4, 0.5, 0.9],
        age_steps=0.1,
        horizon_steps=0.2,
    )
    assert result["specialist"]["probability"] == pytest.approx(1.5 / 6)
    assert result["specialist"]["parameters"]["measurement"] == "event"


@pytest.mark.parametrize(
    "updates",
    [
        {"domain": "unknown"},
        {"domain": "price"},
        {"metric": " "},
        {"operator": "eq"},
        {"measurement": "close"},
        {"threshold": 0.5},
        {"history": []},
        {"history": [1, 2]},
        {"history": GAPS + [0]},
        {"precision": 0},
        {"history": GAPS + [True]},
        {"history": GAPS + [math.nan]},
        {"history": GAPS + [math.inf]},
        {"history": GAPS + [None]},
        {"age_steps": 10},
        {"age_steps": -1},
        {"age_steps": True},
        {"horizon_steps": False},
        {"horizon_steps": 0},
        {"horizon_steps": -1},
        {"statuses": ["censored"] * 8},
        {"statuses": ["event"] * 7},
        {"statuses": ["withdrawn"] * 8},
        {
            "history": [1, 2, 3, 4, 5, 6],
            "statuses": ["event"] * 2 + ["censored"] * 4,
            "age_steps": 0,
            "horizon_steps": 7,
        },
    ],
)
def test_bad_or_unsupported_event_data_abstain(updates):
    with pytest.raises(engines.Abstain, match="[一-龥]"):
        event(**updates)


def test_cutoff_allows_equal_but_not_later_or_non_utc_available_time():
    times = [T - timedelta(days=i) for i in range(7, -1, -1)]
    result = event(cutoff_at=T, available_at=times)
    assert result["baseline"]["parameters"]["cutoff_at"] == T.isoformat()
    for bad in [
        times[:-1],
        list(reversed(times)),
        times[:-1] + [T + timedelta(microseconds=1)],
        times[:-1] + [T.replace(tzinfo=None)],
        times[:-1] + [T.astimezone(timezone(timedelta(hours=1)))],
    ]:
        with pytest.raises(engines.Abstain):
            event(cutoff_at=T, available_at=bad)
    with pytest.raises(engines.Abstain):
        event(available_at=times)


def test_supplying_market_to_independent_model_fails_closed():
    with pytest.raises(TypeError):
        event(market=0.75)


def test_uncertain_event_input_is_not_mutated_and_auditable():
    history = [Decimal("5.00"), 8, 6, 7, 9]
    before = list(history)
    p1 = event(history=history)
    p2 = event(history=history[::-1])
    assert p1["baseline"]["probability"] == p2["baseline"]["probability"]
    assert (
        p1["baseline"]["parameters"]["history_sha256"]
        != p2["baseline"]["parameters"]["history_sha256"]
    )
    assert history == before
    assert p1 == event(history=history)


def numeric(**updates):
    return engines.predict(
        **{
            "domain": "macro",
            "metric": "payroll_change",
            "operator": "ge",
            "threshold": 2,
            "measurement": "first_release",
            "history": [1, 2, 4, 3, 0] * 8,
            "horizon_steps": 1,
            "precision": 0,
            **updates,
        }
    )


def test_macro_uses_first_print_level_and_direct_regression_by_horizon():
    # 线性初值序列 y(t)=t，y(t+2)=t+2。若减为一步或直接用末值则失败。
    pair = numeric(history=list(range(1, 41)), horizon_steps=2, threshold=42)
    assert pair["baseline"]["probability"] == pytest.approx(38.5 / 39)
    assert pair["baseline"]["parameters"]["historical_level_probability"] == pytest.approx(0.5 / 41)
    params = pair["specialist"]["parameters"]
    assert params["slope"] == pytest.approx(1)
    assert params["intercept"] == pytest.approx(2)
    assert params["location"] == pytest.approx(42)
    assert params["n_errors"] == 29  # 40 - 2*2 - 8 + 1
    assert pair["specialist"]["probability"] > 0.95
    assert (
        numeric(history=list(range(1, 41)), horizon_steps=2, threshold=42, operator="gt")[
            "specialist"
        ]["probability"]
        < 0.05
    )


def test_macro_rounding_supports_negative_and_exact_prints_without_revision_proxies():
    data = ["-0.3", "0.1", "0.2", "-0.1"] * 10
    result = numeric(operator="eq", threshold="-0.3", history=data, precision=1)
    assert result["baseline"]["parameters"]["historical_level_hits"] == 10
    assert result["baseline"]["parameters"]["hits"] == 9
    assert result["specialist"]["parameters"]["precision"] == 1
    assert result == numeric(operator="eq", threshold=Decimal("-0.3"), history=data, precision=1)
    assert result["baseline"]["parameters"]["measurement"] == "first_release"
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize(
    "updates",
    [
        {"history_measurement": "revised"},
        {"measurement": "value"},
        {"operator": "occurs"},
        {"threshold": None},
        {"threshold": float("nan")},
        {"threshold": True},
        {"history": [1] * 20},
        {"history": [1, 2, 3]},
        {"horizon_steps": 50},
        {"horizon_steps": 1.1},
        {"age_steps": 1},
        {"statuses": ["event"] * 40},
        {"precision": True},
        {"precision": -1},
        {"precision": 200},
        {"operator": "eq", "threshold": 1.1},
        {"operator": "eq", "precision": None},
        {"threshold": 1.1},
        {"history": [0.123, 2] * 15, "precision": 1},
        {"measurement": "settlement"},
        {"season_steps": 2},
    ],
)
def test_numeric_inputs_must_match_target_and_have_out_of_sample_residuals(updates):
    with pytest.raises(engines.Abstain, match="[一-龥]"):
        numeric(**updates)


def test_supply_forecasts_signed_value_change_with_seasonal_analogues():
    levels = [7, 13, 20, 4] * 10
    pair = numeric(
        domain="supply",
        metric="inventory",
        measurement="value",
        season_steps=4,
        threshold=10,
        history=levels,
        horizon_steps=2,
    )
    assert pair["baseline"]["parameters"]["historical_level_probability"] == pytest.approx(0.5)
    assert pair["baseline"]["probability"] == pytest.approx(19.5 / 39)
    sp = pair["specialist"]
    assert sp["parameters"]["season_steps"] == 4
    assert sp["parameters"]["location"] == pytest.approx(13)
    assert sp["probability"] > 0.95
    assert sp["method"] != numeric()["specialist"]["method"]
    assert sp["parameters"]["n_errors"] == 34


@pytest.mark.parametrize("season", [0, True, 1, 3.2, 34, 100])
def test_inadequate_seasonal_coverage_abstains(season):
    with pytest.raises(engines.Abstain):
        numeric(domain="supply", measurement="value", season_steps=season)


def test_supply_without_known_season_uses_matching_historical_differences():
    result = numeric(
        domain="supply", measurement="value", history=list(range(40)), horizon_steps=3, threshold=42
    )
    assert result["specialist"]["parameters"]["n_errors"] == 36
    assert result["baseline"]["parameters"]["draws"] == 37
    assert result["specialist"]["probability"] > 0.95
    assert result["specialist"]["parameters"]["season_steps"] is None


def test_numeric_thresholds_and_opposites_share_the_same_distribution():
    for method in ("baseline", "specialist"):
        ge, lt, gt, le = [
            numeric(operator=op)[method]["probability"] for op in ("ge", "lt", "gt", "le")
        ]
        assert ge + lt == pytest.approx(1)
        assert gt + le == pytest.approx(1)
        assert ge >= gt >= numeric(operator="ge", threshold=4)[method]["probability"]


@pytest.mark.parametrize(
    "domain,metric",
    [
        ("macro", "CPIAUCSL"),
        ("macro", "PAYEMS"),
        ("supply", "working_gas_lower48"),
    ],
)
def test_drift_baseline_replays_historical_changes_and_keeps_level_diagnostic(domain, metric):
    history = [i * 10 for i in range(60)]
    one = numeric(domain=domain, metric=metric, operator="gt", history=history, threshold=590)
    two = numeric(
        domain=domain, metric=metric, operator="gt", history=history, threshold=600, horizon_steps=2
    )
    assert one["baseline"]["probability"] == pytest.approx(59.5 / 60)
    assert two["baseline"]["probability"] == pytest.approx(58.5 / 59)
    for pair in (one, two):
        p = pair["baseline"]["parameters"]
        assert p["historical_level_probability"] == pytest.approx(0.5 / 61)
        assert p["historical_level_hits"] == 0
        assert p["historical_level_frequency"] == 0
        assert p["draws"] == 60 - p["horizon_steps"]
        assert pair["baseline"]["method"] == "historical_change_replay"


def test_unseasoned_supply_models_do_not_duplicate_the_change_baseline():
    # 历史增量有一阶负自相关，刚刚上升之后下期倾向下降。
    values = [100, 102, 100, 102] * 12
    pair = numeric(domain="supply", history=values, operator="lt", threshold=102)
    assert pair["specialist"]["probability"] > pair["baseline"]["probability"]


def test_policy_rate_keeps_discrete_steps_and_coherent_cut_hold_hike_probabilities():
    # 美联储 Open Market Operations 公布的变动表转换为 2022—2025 各月末上限。
    rates = [
        0.25,
        0.25,
        0.5,
        0.5,
        1,
        1.75,
        2.5,
        2.5,
        3.25,
        3.25,
        4,
        4.5,
        4.5,
        4.75,
        5,
        5,
        5.25,
        5.25,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5.5,
        5,
        5,
        4.75,
        4.5,
        4.5,
        4.5,
        4.5,
        4.5,
        4.5,
        4.5,
        4.5,
        4.5,
        4.25,
        4,
        4,
        3.75,
    ]

    def policy(op, threshold=3.75):
        return numeric(
            metric="DFEDTARU", history=rates, precision=2, operator=op, threshold=threshold
        )

    # 前一步降息后，后续有三次持平、两次降息、零次加息。
    assert policy("eq")["baseline"]["parameters"]["hits"] == 30
    hold = policy("eq")["specialist"]
    assert hold["parameters"]["state"] == "down"
    assert hold["parameters"]["n_transitions"] == 5
    assert hold["parameters"]["hits"] == 3
    p = {op: policy(op)["specialist"]["probability"] for op in ["lt", "eq", "gt", "le", "ge"]}
    assert p["lt"] + p["eq"] + p["gt"] == pytest.approx(1)
    assert p["le"] == pytest.approx(p["lt"] + p["eq"])
    assert p["ge"] == pytest.approx(p["gt"] + p["eq"])
    assert p["lt"] > p["gt"]
    assert p["gt"] == policy("ge", 4)["specialist"]["probability"]


def test_zero_variance_or_sparse_policy_history_explicitly_abstains():
    for series in [[3.5] * 35, [3.5, 3.75] * 2]:
        with pytest.raises(engines.Abstain):
            numeric(metric="DFEDTARU", history=series, precision=2, operator="eq", threshold=3.5)


@pytest.mark.parametrize("bad", ["1__2", "0_1", " 10 ", "", "1,234", "1%", "１２", "-."])
def test_nonstandard_numeric_literals_are_not_silently_reinterpreted(bad):
    with pytest.raises(engines.Abstain):
        numeric(history=[bad, 5, 2] * 15)


@pytest.mark.parametrize("metric", [" measure", "abc\n", "test\tmetric"])
def test_metric_must_be_an_unambiguous_identifier(metric):
    with pytest.raises(engines.Abstain):
        numeric(metric=metric)


def test_high_precision_series_is_invariant_to_decimal_context_and_translation():
    from decimal import localcontext

    data = [0, 1, 3, 5, 2] * 10
    offset = 10**39
    translated = [offset + v for v in data]
    original = numeric(history=data, threshold=2)
    with localcontext() as context:
        context.prec = 5
        moved = numeric(history=translated, threshold=offset + 2)
    for arm in original:
        assert moved[arm]["probability"] == original[arm]["probability"]
