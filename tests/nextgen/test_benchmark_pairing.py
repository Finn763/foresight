"""严格历史匹配与同题分母。所有示例均为内存构造的测试夹具。"""

from collections import Counter
from datetime import date, timedelta

import pytest

from predictor.data.benchmarks import (
    Target,
    Truth,
    _parse_item,
    _parse_outcome,
    build_roster,
    day,
    resolution_index,
    utc_time,
)
from predictor.data.forecastbench_official import OFFICIAL_MODELS, VARIANT
from predictor.eval.backtest import (
    arm_scores,
    constant_baseline_brier,
    official_predictions,
    paired_scores,
    require_outcome,
    run_zero_shot_backtest,
)
from predictor.nextgen.benchmark import _event, summarize

DUE = date(2026, 7, 5)
END = date(2026, 8, 5)
DATE = "2026-07-12"
KEY = Target(DUE, "fred", "same", day(DATE))
META = {"question_set": "2026-07-05-llm.json", "forecast_due_date": str(DUE)}
QUESTION = {
    "id": "same",
    "source": "fred",
    "question": "Q?",
    "resolution_dates": [DATE, "2026-08-04", "2027-07-05"],
    "freeze_datetime": "2026-06-25T00:00:00+00:00",
}
RESOLUTION = {
    "id": "same",
    "source": "fred",
    "direction": None,
    "resolution_date": DATE,
    "resolved": True,
    "resolved_to": 0.0,
}
ARM = "gpt_5_mini"
MODEL = OFFICIAL_MODELS[ARM]
FORECAST = {
    **RESOLUTION,
    "forecast_due_date": f"{DUE}T00:00:00.000",
    "resolution_date": f"{DATE}T00:00:00.000",
    "direction": [],
    "forecast": 0.3,
    "imputed": False,
    "market_value_on_due_date_minus_one": 0.8,
}
HEADER = {
    **META,
    "organization": "ForecastBench",
    "model_organization": "OpenAI",
    "model": f"{MODEL}-{VARIANT}",
    "model_run_slug": MODEL,
    "leaderboard_eligible": True,
    "model_run_key": f"{MODEL}-run-variant-01",
    "forecast_variant_key": VARIANT,
}


def roster(*questions):
    return build_roster(
        META | {"questions": list(questions)}, DUE, horizons=(7, 30), audit=Counter()
    )


def index(*rows):
    return resolution_index(META | {"resolutions": list(rows)}, DUE, as_of=END, audit=Counter())


def compare(*rows, truths=None, header=HEADER):
    return official_predictions(
        header | {"forecasts": list(rows)},
        DUE,
        ARM,
        index(RESOLUTION) if truths is None else truths,
        Counter(),
    )


def test_target_expansion_and_namespace_join_do_not_cross_source_date_or_round():
    other = QUESTION | {"source": "manifold", "resolution_dates": "N/A"}
    market = Target(DUE, "manifold", "same", None)
    second = Target(DUE, "fred", "same", day("2026-08-04"))
    assert set(roster(QUESTION, other)) == {KEY, market, second}
    assert KEY.horizon == 7 and second.horizon == 30 and market.horizon is None
    truths = index(
        RESOLUTION,
        RESOLUTION | {"source": "manifold", "resolved_to": 1.0},
        RESOLUTION | {"resolution_date": "2026-08-04", "resolved_to": 1.0},
    )
    assert truths == {
        KEY: Truth(day(DATE), 0),
        market: Truth(day(DATE), 1),
        second: Truth(day("2026-08-04"), 1),
    }
    predictions, quotes = compare(
        FORECAST,
        FORECAST | {"source": "manifold", "resolved_to": 1, "forecast": 0.91},
        truths=truths,
    )
    assert predictions == {KEY: 0.3, market: 0.91}
    assert quotes == {market: 0.8}
    with pytest.raises(ValueError, match="期次"):
        compare(FORECAST, header=HEADER | {"question_set": "2026-07-05-human.json"})
    with pytest.raises(ValueError, match="期次"):
        resolution_index(META | {"resolutions": [RESOLUTION]}, END, as_of=END, audit=Counter())


@pytest.mark.parametrize(
    "bad",
    [
        {"id": ["x", "y"]},
        {"direction": ["yes", "no"]},
        {"id": None},
        {"question": " "},
        {"resolution_dates": [DATE, DATE]},
        {"resolution_dates": []},
        {"resolution_dates": [str(DUE)]},
        {"resolution_dates": "N/A"},
        {"source": "unknown"},
        {"resolved": True},
        {"resolution": 0},
        {"freeze_datetime": "2026-07-05T22:00:00-03:00"},
        {"freeze_datetime": "2026-07-01T02:00:00"},
        {
            "source": "polymarket",
            "resolution_dates": "N/A",
            "market_info_close_datetime": "2026-07-05T22:00:00Z",
        },
    ],
)
def test_unusable_targets_are_not_guessed(bad):
    assert not roster(QUESTION | bad)


def test_duplicate_metadata_and_truths_do_not_win_by_file_order():
    assert not roster(QUESTION, QUESTION)
    assert not index(RESOLUTION, RESOLUTION | {"resolved_to": 1}, RESOLUTION)
    assert not compare(FORECAST, FORECAST | {"forecast": 0.9})[0]
    # 一个市场题不允许靠不同 resolution_date 拿到多次计分。
    market = RESOLUTION | {"source": "polymarket"}
    assert not index(market, market | {"resolution_date": "2026-07-13"})


@pytest.mark.parametrize(
    "bad",
    [
        {"resolved": False, "resolved_to": 1},
        {"resolved": "true"},
        {"resolved": 1},
        {"resolved_to": "YES"},
        {"resolved_to": True},
        {"resolved_to": 0.2},
        {"resolved_to": float("nan")},
        {"resolved_to": None},
        {"resolution_date": str(DUE)},
        {"resolution_date": "2026-08-06"},
        {"resolution_date": "2026-07-12T11:32:00Z"},
        {"resolution_date": None},
        {"forecast_due_date": "2026-07-19"},
        {"direction": ["yes"]},
    ],
)
def test_latest_prices_nonbinary_and_out_of_time_are_not_ground_truth(bad):
    assert not index(RESOLUTION | bad)


@pytest.mark.parametrize(
    "bad",
    [
        {"imputed": True},
        {"imputed": None},
        {"imputed": 0},
        {"forecast": -0.1},
        {"forecast": float("inf")},
        {"forecast": True},
        {"resolved_to": 1},
        {"resolved_to": False},
        {"resolved": False},
        {"resolution_date": "2026-08-04"},
        {"id": "other"},
        {"source": "yfinance"},
        {"forecast_due_date": "2026-07-19"},
    ],
)
def test_never_borrow_other_forecasts_or_infer_missing_answers(bad):
    assert not compare(FORECAST | bad)[0]
    assert not compare(FORECAST, truths={})[0]


@pytest.mark.parametrize(
    "bad",
    [
        {"forecast_variant_key": "other"},
        {"model_run_key": "other"},
        {"model_organization": "Anonymous"},
        {"leaderboard_eligible": False},
        {"model": "other"},
        {"organization": "other"},
    ],
)
def test_model_identity_must_be_frozen(bad):
    with pytest.raises(ValueError):
        compare(FORECAST, header=HEADER | bad)


def test_market_requires_exact_settlement_day_and_ignores_later_quote():
    truth = index(RESOLUTION | {"source": "polymarket"})
    item = FORECAST | {"source": "polymarket", "market_value_on_due_date": 0.999}
    assert not compare(item | {"resolution_date": "2026-07-13"}, truths=truth)[0]
    assert list(compare(item, truths=truth)[1].values()) == [0.8]
    assert not compare(item | {"market_value_on_due_date_minus_one": None}, truths=truth)[1]


def test_metric_differences_use_same_rows_and_missing_has_separate_service_denominator():
    def row(uid, event, a, ref):
        return {"uid": uid, "event_id": event, "probabilities": {"a": a, "ref": ref}, "outcome": 1}

    rows = [
        row("x", "first", 1, 0),
        row("y", "first", 1, 0),
        row("z", "second", 0, 1),
        row("u", "third", None, 0),
        row("v", "fourth", 1, None),
    ]
    report = paired_scores(rows, "a", "ref")
    assert report["n"] == 3 and report["gain"] == pytest.approx(1 / 3)
    assert report["clustered"]["events"] == 2 and report["clustered"]["gain"] == 0
    assert report["brier_skill"] == 0.5
    assert paired_scores(rows[2:3], "a", "ref")["brier_skill"] is None
    service = arm_scores(rows, "a")
    assert service["coverage"] == 0.8 and service["brier"] == 0.25
    assert service["service"]["brier"] == (1 + 0.25) / 5
    with pytest.raises(ValueError, match="重复"):
        paired_scores(rows + rows[:1], "a", "ref")
    empty = summarize([])
    assert empty["status"] == "no_sample"
    assert empty["coverage"] is None and empty["arms"]["constant_05"]["brier"] is None
    assert empty["comparisons"]["base_rate"]["gain"] is None


def test_event_ids_cover_thresholds_horizons_and_distinct_entities():
    def event(source, qid, title, horizon=7):
        return _event(Target(DUE, source, qid, DUE + timedelta(days=horizon)), {"question": title})

    assert event("fred", "DGS1", "a") == event("fred", "DGS7", "b", 30)
    assert event("manifold", "p", "Will X exceed 50?") == event(
        "polymarket", "q", "Will X exceed 60?"
    )
    assert event("wikipedia", "a", "Will a vaccine have been developed for A?") != event(
        "wikipedia", "b", "Will a vaccine have been developed for B?"
    )


def test_legacy_compatibility_hardens_endpoints_without_implicit_forecasts():
    assert _parse_outcome(0.0) is False and _parse_outcome(" yes ") is True
    assert _parse_outcome(0.5) is None
    assert _parse_item(QUESTION | {"resolved": False, "resolution": "YES"}).outcome is None
    assert _parse_item(QUESTION | {"freeze_datetime": "invalid"}) is None
    with pytest.raises(ValueError):
        utc_time("2026-07-01T01:00")
    assert utc_time("2026-07-01T01:00+01:00").isoformat() == "2026-07-01T00:00:00+00:00"
    with pytest.raises(ValueError):
        require_outcome("NO")
    with pytest.raises(ValueError):
        constant_baseline_brier([(float("nan"), True)])

    class Empty:
        def chat_json(self, messages):
            return {}

    with pytest.raises(ValueError):
        run_zero_shot_backtest(Empty(), [_parse_item(QUESTION | {"resolution": "YES"})])
