"""报价必须与判定规则同口径，路径比较共享随机数。"""

import json
import math
import random

import pytest

from predictor.nextgen.engines import Abstain, predict

CLOSE = [100, 101, 99, 100, 102, 99, 98, 99] * 6 + [100]
HIGH = [x + 4 for x in CLOSE]
LOW = [x - 4 for x in CLOSE]


def quote(**updates):
    return predict(
        **{
            "domain": "price",
            "metric": "BTC_USD",
            "measurement": "close",
            "operator": "ge",
            "threshold": 103,
            "precision": 2,
            "history": CLOSE,
            "horizon_steps": 1,
            **updates,
        }
    )


@pytest.mark.parametrize("operator,threshold", [("ge", 103), ("lt", 97)])
def test_intrabar_extreme_can_cross_a_barrier_missed_by_closes(operator, threshold):
    close = quote(operator=operator, threshold=threshold)
    touch = quote(operator=operator, threshold=threshold, measurement="touch", highs=HIGH, lows=LOW)
    for arm in ("baseline", "specialist"):
        assert touch[arm]["probability"] > close[arm]["probability"]
        assert (
            touch[arm]["parameters"]["history_sha256"] != close[arm]["parameters"]["history_sha256"]
        )
    assert touch["baseline"]["parameters"]["draws"] == 48
    # 8 对相邻值中，两个方向都只错过 2 对。下行时 96/99 < 0.97。
    assert touch["baseline"]["parameters"]["hits"] == 36


def test_precision_grid_and_frozen_price_semantics():
    pair = quote(operator="eq", threshold="101.00", history_measurement="close")
    assert pair["baseline"]["parameters"]["hits"] == 6
    settled = quote(measurement="settlement", history_measurement="settlement")
    for part in settled.values():
        assert part["parameters"]["measurement"] == "settlement"
        assert part["parameters"]["precision"] == 2
    assert quote(measurement="value")["specialist"]["parameters"]["measurement"] == "value"
    assert json.loads(json.dumps(settled, allow_nan=False)) == settled


def test_replay_does_not_use_global_generator_and_reports_simulation_error():
    state = random.getstate()
    a = quote(seed=21, horizon_steps=5)
    b = quote(seed=21, horizon_steps=5)
    assert a == b
    assert random.getstate() == state
    p = a["specialist"]["parameters"]
    naive = p["hits"] / p["draws"]
    assert p["mc_standard_error"] == pytest.approx(math.sqrt(naive * (1 - naive) / p["draws"]))
    assert p["seed"] == 21 and p["volatility"] > 0
    assert p["draws"] >= 4096 and p["n_errors"] <= len(CLOSE) - 1
    assert 0 < p["decay"] <= 1
    assert math.isfinite(p["qlike"])
    assert a["baseline"] == quote(seed=123, horizon_steps=5)["baseline"]


@pytest.mark.parametrize("op,base,farther", [("gt", 102, 106), ("le", 98, 94)])
def test_touch_time_threshold_and_close_nesting(op, base, farther):
    kw = dict(measurement="touch", highs=HIGH, lows=LOW, operator=op)
    short = quote(**kw, threshold=base)
    long = quote(**kw, threshold=base, horizon_steps=5)
    far = quote(**kw, threshold=farther, horizon_steps=5)
    close = quote(operator=op, threshold=base, horizon_steps=5)
    for arm in ("baseline", "specialist"):
        assert long[arm]["probability"] >= max(r[arm]["probability"] for r in (short, far, close))


@pytest.mark.parametrize(
    "bad",
    [
        {"history": [100] * 50},
        {"history": CLOSE[:10]},
        {"history": CLOSE + [0]},
        {"measurement": "settlement", "history_measurement": "close"},
        {"measurement": "settlement"},
        {"measurement": "touch"},
        {"measurement": "event"},
        {"measurement": "touch", "highs": HIGH, "lows": LOW, "operator": "eq"},
        {"measurement": "touch", "highs": HIGH[:-1], "lows": LOW},
        {"measurement": "touch", "highs": HIGH, "lows": HIGH},
        {"measurement": "touch", "highs": HIGH, "lows": [0] + LOW[1:]},
        {"measurement": "touch", "highs": HIGH, "lows": [99.123] + LOW[1:]},
        {"precision": None},
        {"threshold": 0},
        {"history": [1e40, 1] * 40},
        {"highs": HIGH},
        {"lows": LOW},
        {"seed": False},
        {"horizon_steps": 45},
    ],
)
def test_price_refuses_sparse_invalid_or_mismatched_inputs(bad):
    with pytest.raises(Abstain):
        quote(**bad)


@pytest.mark.parametrize("op,level,expected", [("ge", 105, 12), ("lt", 96, 30)])
def test_delayed_touch_reuses_prices_before_the_window_but_excludes_their_extrema(
    op, level, expected
):
    args = dict(
        measurement="touch", highs=HIGH, lows=LOW, operator=op, threshold=level, horizon_steps=5
    )
    full = quote(**args)
    assert full == quote(**args, start_offset_steps=0)
    eligible = [quote(**args, start_offset_steps=i) for i in range(5)]
    for arm in ("baseline", "specialist"):
        probabilities = [row[arm]["probability"] for row in eligible]
        assert probabilities == sorted(probabilities, reverse=True)
        assert probabilities[0] > probabilities[-1]
        for i, pair in enumerate(eligible):
            assert pair[arm]["parameters"]["start_offset_steps"] == i
            assert pair[arm]["version"]
        # 只看第五步时，前四步对价格的影响必须保留，不能重置为单步路径。
        one = quote(**{**args, "horizon_steps": 1})
        assert eligible[-1][arm]["parameters"]["hits"] != one[arm]["parameters"]["hits"]
    # 8 个起始位置里仅索引 6、7 的第五步高价触达 105，低价跌破 96 的有 5 个。
    assert eligible[-1]["baseline"]["parameters"]["hits"] == expected


@pytest.mark.parametrize("offset", [-1, 5, 6, True, False, 0.5, "1", None])
def test_invalid_touch_offset_never_silently_shifts_window(offset):
    with pytest.raises(Abstain):
        quote(measurement="touch", highs=HIGH, lows=LOW, horizon_steps=5, start_offset_steps=offset)


@pytest.mark.parametrize("mode", ["close", "settlement", "value"])
def test_offset_is_only_for_touch(mode):
    with pytest.raises(Abstain):
        quote(measurement=mode, history_measurement=mode, horizon_steps=3, start_offset_steps=1)
