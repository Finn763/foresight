"""Synthetic contract checks. Direct execution adds a read-only audit of pinned public samples."""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, localcontext
from itertools import accumulate, pairwise
from pathlib import Path
from statistics import fmean, median
from zoneinfo import ZoneInfo

import pytest

from predictor.nextgen import engines
from predictor.nextgen.numeric_challenger import VERSION, _rebase, predict

_T = datetime(2026, 1, 1, tzinfo=UTC)
_MONTHS = list(accumulate([1, -1, 2, 0] * 6, initial=100))
_BARS = [100, 102, 101, 99, 102, 98, 103, 100] * 10 + [100]


def _features(**updates):
    x = dict(
        domain="macro",
        metric="PAYEMS",
        measurement="first_release",
        operator="gt",
        precision=0,
        history=_MONTHS,
        threshold=_MONTHS[-1],
        horizon_steps=1,
        cutoff_at=_T,
    )
    x.update(updates)
    n = len(x["history"]) + sum(map(len, x.get("prior_segments", ())))
    x.setdefault("available_at", [_T] * n)
    return x


def _price(**updates):
    return predict(
        **_features(
            **{
                "domain": "price",
                "metric": "BTC-USD 86400s",
                "measurement": "close",
                "history": _BARS,
                "threshold": 100,
                "precision": 2,
                **updates,
            }
        )
    )


def _weekly(metric, history, **updates):
    return predict(
        **_features(
            **{
                "domain": "supply",
                "metric": metric,
                "measurement": "first_release" if metric == "working_gas_lower48" else "value",
                "season_steps": 52,
                "history": history,
                "threshold": history[-1],
                **updates,
            }
        )
    )


def test_arm_is_deterministic_json_and_never_delegates(monkeypatch):
    x = _features(prior_segments=[[3, 4, 5]])
    before = json.dumps(x, default=str)
    state = random.getstate()
    monkeypatch.setattr(engines, "predict", lambda **_: pytest.fail("official forecast invoked"))
    with localcontext() as ctx:
        ctx.prec = 2
        a = predict(**x)
    assert a == predict(**x) == json.loads(json.dumps(a, allow_nan=False))
    assert json.dumps(x, default=str) == before and state == random.getstate()
    assert set(a) == {"version", "method", "rationale", "parameters", "probability"}
    p = a["parameters"]
    assert a["version"] == p["version"] == VERSION and 0 < a["probability"] < 1
    assert p["production_eligible"] is False and p["diagnostic_only"] is True
    assert p["n_obs"] == len(x["available_at"]) and p["unit"] == "千人"
    assert p["cutoff_at"] == p["last_available_at"] == _T.isoformat()


@pytest.mark.parametrize(
    "bad",
    [
        {"cutoff_at": None},
        {"cutoff_at": _T.replace(tzinfo=None)},
        {"cutoff_at": _T.astimezone(timezone(timedelta(hours=1)))},
        {"available_at": None},
        {"available_at": [_T]},
        {"available_at": [_T] * 24 + [_T + timedelta(microseconds=1)]},
        {"available_at": [_T] * 23 + [_T - timedelta(seconds=1), _T]},
        {"available_at": [_T.replace(tzinfo=None)] * 25},
        {"prior_segments": [[12, 13]], "available_at": [_T] * 25},
        {"prior_segments": [[]]},
        {"history": []},
        {"history": [1] * 40},
        {"history": _MONTHS[:16]},
        {"history": _MONTHS + [True]},
        {"history": _MONTHS + ["1.01"]},
        {"threshold": "NaN"},
        {"threshold": True},
        {"threshold": "1e90"},
        {"threshold": 2000},
        {"precision": None},
        {"precision": False},
        {"threshold": "112.00000000000000000000000000000000000000000000000000000000000001"},
        {"metric": "DFEDTARU"},
        {"metric": "top500_hpl_rmax_sum"},
        {"domain": "tech"},
        {"measurement": "event"},
        {"operator": "occurs"},
        {"horizon_steps": 2},
        {"horizon_steps": True},
        {"season_steps": 52},
        {"start_offset_steps": 1},
        {"outcome": 1},
        {"market_probability": 0.65},
        {"unit": "人"},
    ],
)
def test_refuses_invalid_inputs_or_time_evidence(bad):
    with pytest.raises(engines.Abstain):
        predict(**_features(**bad))


def test_missing_month_never_contributes_a_change_or_a_state_pair():
    # A level shift of arbitrary size across a gap has no effect on the old changes.
    def prediction(shift):
        return predict(
            **_features(
                prior_segments=[[v + shift for v in _MONTHS], [17]],
                history=[70, 72, 71],
                threshold=71,
            )
        )

    a, b = prediction(0), prediction(10**12)
    assert a["probability"] == b["probability"]
    params = a["parameters"]
    assert params["history_sha256"] != b["parameters"]["history_sha256"]
    assert params["excluded_gap_indices"] == [25, 26]
    assert params["broad"]["draws"] == 26
    assert params["local"]["draws"] == 1
    assert params["local_weight"] == pytest.approx(0.75 / 9)
    assert params["support_ticks"] == [70, 73]


def test_one_month_suffix_only_uses_valid_old_changes_and_exact_half_counts():
    x = _features(history=[90], prior_segments=[_MONTHS], threshold=90)
    a = predict(**x)
    assert a["parameters"]["local"] is None
    w = [2 ** (-i / 24) for i in reversed(range(24))]
    q = sum(w[::2]) / sum(w)
    m = sum(w) ** 2 / sum(v**2 for v in w)
    assert a["probability"] == pytest.approx((q * m + 0.5) / (m + 1))
    with pytest.raises(engines.Abstain):
        predict(**_features(history=[90], prior_segments=[[i] for i in range(1, 30)]))


def test_available_times_are_evidence_only_and_include_all_segments():
    x = _features(prior_segments=[[10, 11, 12]])
    older = [_T - timedelta(days=i) for i in reversed(range(len(x["available_at"])))]
    a, b = predict(**x), predict(**{**x, "available_at": older})
    assert a["probability"] == b["probability"]
    assert a["parameters"]["availability_sha256"] != b["parameters"]["availability_sha256"]
    older[0] = _T + timedelta(seconds=1)
    with pytest.raises(engines.Abstain):
        predict(**{**x, "available_at": older})


@pytest.mark.parametrize(
    "metric,precision,unit",
    [("UNRATE", 1, "%"), ("CPIAUCSL", 3, "1982–84=100")],
)
def test_same_ticks_have_same_probability_but_contract_units_are_enforced(metric, precision, unit):
    values = [Decimal(v).scaleb(-precision) for v in _MONTHS]
    x = _features(metric=metric, precision=precision, history=values, threshold=values[-1])
    a = predict(**x)
    assert a["parameters"]["unit"] == unit
    assert a["probability"] == predict(**_features())["probability"]
    with pytest.raises(engines.Abstain):
        predict(**{**x, "precision": precision + 1})


def test_discrete_mass_and_threshold_nesting():
    probs = {
        op: predict(**_features(operator=op))["probability"]
        for op in ("le", "ge", "gt", "lt", "eq")
    }
    assert probs["gt"] + probs["le"] == pytest.approx(1)
    assert probs["ge"] + probs["lt"] == pytest.approx(1)
    assert probs["ge"] - probs["gt"] == pytest.approx(probs["eq"])
    assert predict(**_features(threshold=113))["probability"] < probs["gt"]
    with pytest.raises(engines.Abstain):
        predict(**_features(operator="eq", threshold=111, history=[110, 112] * 13))


def test_monthly_change_is_not_differenced_again_and_keeps_person_units():
    values = [0, 200000, -100000, 100000] * 5
    opts = dict(metric="PAYEMS_CHANGE", threshold=100000)
    a = predict(**_features(history=values, **opts))["parameters"]
    assert a["unit"] == "人" and a["broad"]["draws"] == 20 and a["broad"]["hits"] == 5
    with pytest.raises(engines.Abstain):
        predict(**_features(history=[v // 1000 for v in values], **opts))
    b = predict(
        **_features(
            metric="CPI_MOM", precision=1, history=["-0.2", "0", "0.2", "0.3"] * 5, threshold="0.2"
        )
    )
    assert b["parameters"]["broad"]["hits"] == 5
    assert b["parameters"]["unit"] == "%"
    with pytest.raises(engines.Abstain):
        predict(**_features(metric="CPI_MOM", precision=1, threshold="0.002"))


def test_recent_shift_gets_weight_and_old_outlier_has_bounded_influence():
    def p(deltas):
        history = list(accumulate(deltas, initial=100))
        return predict(**_features(history=history, threshold=history[-1]))["probability"]

    old = [2, 1, 3] * 20
    shifted = old + [-2, -1, -3] * 5
    assert p(shifted) < p(old)
    assert p(shifted) == pytest.approx(p([10**9, *shifted[1:]]), abs=0.01)


def test_stock_season_phase_and_flow_have_different_reference_forecasts():
    # The next change's phase is positive each year.
    stock = list(accumulate(([3] * 6 + [-1] * 40 + [3] * 6) * 4, initial=4000))
    gas = _weekly("working_gas_lower48", stock)["parameters"]
    oil = _weekly("WCESTUS1", stock)["parameters"]
    assert (gas["unit"], oil["unit"]) == ("Bcf", "千桶")
    assert gas["local"]["raw_rate"] > gas["broad"]["raw_rate"]
    flow = [5200, 5400, 6300, 6500, 5100, 5700, 5800] * 16
    imports = _weekly("WCRIMUS2", flow)["parameters"]
    assert imports["unit"] == "千桶/日"
    assert imports["local"]["draws"] == len(flow) - 13
    assert imports["local"]["hits"] == sum(
        median(flow[-13:]) + flow[i] - median(flow[i - 13 : i]) > flow[-1]
        for i in range(13, len(flow))
    )
    for opts in (
        {"season_steps": None},
        {"season_steps": 2},
        {"prior_segments": [[1]]},
        {"measurement": "value"},
    ):
        with pytest.raises(engines.Abstain):
            _weekly("working_gas_lower48", stock, **opts)
    with pytest.raises(engines.Abstain):
        _weekly("WCESTUS1", stock[:103])


@pytest.mark.parametrize("op, target", [("gt", 102), ("le", 98)])
def test_touch_nesting_and_mirror_use_the_right_sides(op, target):
    opts = dict(
        measurement="touch",
        highs=[v + 1 for v in _BARS],
        lows=[v - 1 for v in _BARS],
        operator=op,
        threshold=target,
    )
    full = _price(**opts, horizon_steps=5)
    paths = full["parameters"]
    assert paths["broad"]["draws"] == 65
    assert paths["local"]["draws"] == 130
    assert paths["broad"]["smoothing_n"] == paths["local"]["smoothing_n"] == 9
    assert full["probability"] >= _price(**opts)["probability"]
    delayed = [_price(**opts, horizon_steps=5, start_offset_steps=k) for k in range(5)]
    probs = [a["probability"] for a in delayed]
    assert probs == sorted(probs, reverse=True) and probs[0] > probs[-1]
    assert probs[-1] >= _price(operator=op, threshold=target, horizon_steps=5)["probability"]
    # Rebase on i, even when the first four bars are ineligible.
    side = opts["highs"] if op == "gt" else opts["lows"]
    expected = sum(
        engines._COMPARE[op](
            (Decimal(100 * side[i + 5]) / _BARS[i]).quantize(
                Decimal(".01"), rounding=ROUND_HALF_UP
            ),
            target,
        )
        for i in range(8, 73)
    )
    assert delayed[-1]["parameters"]["broad"]["hits"] == expected


def test_inverse_upper_path_uses_lows_and_no_synthetic_tail_join():
    bars = [100, 102] * 20 + [100]
    opts = dict(
        history=bars,
        measurement="touch",
        highs=[110] * 41,
        lows=[99] * 41,
        threshold=105,
    )
    a = _price(**opts)["parameters"]
    assert a["broad"]["hits"] == a["broad"]["draws"] == 29
    assert a["local"]["hits"] == 29
    opts["lows"] = [90] * 41
    b = _price(**opts)["parameters"]
    assert b["local"]["hits"] == 58 and a["history_sha256"] != b["history_sha256"]


@pytest.mark.parametrize(
    "last, mark, start, power, expected",
    [
        (578, 3, 34, 2.0, 5),  # 4.5
        (7, 25, 196, 0.5, 3),  # 2.5
        (7, 75, 588, 0.5, 3),  # same ratio before reduction
        (32, 3**4, 4**4, 0.75, 14),  # 13.5
        (7, 25, 197, 0.5, 2),  # just below the boundary
    ],
)
def test_fractional_and_squared_volatility_preserve_half_ticks(last, mark, start, power, expected):
    with localcontext() as ctx:
        ctx.prec = 60
        assert _rebase(last, mark, start, power) == expected


def test_settlement_is_explicit_and_rounds_only_the_rebased_path():
    # 5 * 3/2 = 7.5 ticks, hence 8. Final mark only anchors the rebasing.
    history = [2, 3] * 12 + [5]
    kw = dict(
        metric="shfe_ag2706_daily_settlement",
        measurement="settlement",
        history_measurement="settlement",
        precision=0,
        history=history,
        threshold=8,
        operator="eq",
    )
    a = _price(**kw)["parameters"]
    assert a["unit"] == "元/千克" and a["broad"]["hits"] == 8
    assert _price(**{**kw, "horizon_steps": 2, "threshold": 5})["parameters"]["disjoint_paths"] == 8
    for bad in (
        {"history_measurement": None},
        {"history_measurement": "close"},
        {"precision": 2},
        {"threshold": 7.5},
        {"measurement": "close"},
        {"highs": history},
        {"history": history[:-1]},
    ):
        with pytest.raises(engines.Abstain):
            _price(**{**kw, **bad})


@pytest.mark.parametrize(
    "bad",
    [
        {"measurement": "touch"},
        {"measurement": "settlement", "history_measurement": "settlement"},
        {"measurement": "value"},
        {"history": [100] * 100},
        {"history": _BARS + [0]},
        {"history": _BARS + ["1.001"]},
        {"threshold": "99.999"},
        {"precision": 0},
        {"start_offset_steps": False},
        {"start_offset_steps": 1, "horizon_steps": 3},
        {"horizon_steps": 9},
        {"highs": _BARS},
        *[
            {"measurement": "touch", "highs": _BARS, "lows": _BARS, **invalid}
            for invalid in (
                {"lows": [1]},
                {"highs": [1] * len(_BARS)},
                {"lows": [0] * len(_BARS)},
                {"highs": ["1000.001"] * len(_BARS)},
                {"operator": "eq"},
                {"start_offset_steps": 1},
            )
        ],
    ],
)
def test_no_proxy_prices_and_no_partial_extremes(bad):
    with pytest.raises(engines.Abstain):
        _price(**bad)


# Optional evidence audit. No model imports any adapter, configuration, or ledger.
_FILES = {
    "replay": (
        "f760a07ca0e2117fb91eaccd4a40be9ec1b363e0715c7a166be17f30a82b4165",
        "4727cfa7cb438bb89b6cc01877bad2a6ac32382c79ed78b6b4fb85e7898b1f84",
    ),
    "supplemental-replay": (
        "53c8dd96607809b06aee4eed425266a7c4b72f41e0b32c8ca27d7004889b941a",
        "890d9e866646568b0303f2d847180957a34c3bc00b734875ef3f4b2bee1b89c6",
    ),
}
_SERIES = (
    "macro:UNRATE",
    "macro:CPIAUCSL",
    "macro:PAYEMS",
    "supply:gas",
    "supply:eia:crude",
    "supply:eia:crude_imports",
    "price:BTC-USD:86400:close",
    "price:BTC-USD:86400:touch",
)
_DAY = timedelta(days=1)
_SPLIT = datetime(2024, 1, 1, tzinfo=UTC)
_dt = datetime.fromisoformat
_date = date.fromisoformat


def _sha(obj):
    raw = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _eastern(day, hour=0, minute=0):
    return datetime.combine(day, time(hour, minute), ZoneInfo("America/New_York")).astimezone(UTC)


def _clock(row, domain, metric):
    # Logical, conservative availability proxies, not historical retrieval receipts.
    if domain == "macro":
        return datetime.combine(_date(row["vintage"]) + _DAY, time(12), UTC)
    if domain == "price":
        return _dt(row["at"]) + timedelta(minutes=2)
    if metric == "WCRIMUS2":
        return _eastern(_date(row["release_date"]) + _DAY)
    period = _date(row["period"])
    gas = metric == "working_gas_lower48"
    if row["period"] == "2023-11-03":
        return _eastern(date(2023, 11, 17 if gas else 16))
    if row["period"] == "2025-12-19":
        return _eastern(date(2025, 12, 29), 12, 5) if gas else _eastern(date(2025, 12, 30))
    if not gas and row["period"] == "2024-12-20":
        return _eastern(date(2024, 12, 28))
    return _eastern(period + (8 if gas else 7) * _DAY)


def _next_month(month):
    return (month.replace(day=28) + 4 * _DAY).replace(day=1)


def _snapshot(rule, domain, prefix, cutoff):
    """Reconstruct only from a bounded prefix. No resolution or full feed parameter."""
    fields = ("metric", "measurement", "operator", "threshold", "precision")
    x = {key: rule[key] for key in fields}
    values = [r["value"] for r in prefix]
    x.update(domain=domain, history=values, horizon_steps=1)
    metric = x["metric"]
    stamps = [_clock(r, domain, metric) for r in prefix]
    assert stamps == sorted(stamps) and stamps[-1] == cutoff
    assert max(_dt(r["at"]) for r in prefix) <= cutoff < _dt(rule["window_end"])
    threshold = Decimal(str(values[-1]))
    if domain == "macro":
        periods = [_date(r["period"]) for r in prefix]
        assert all(d.day == 1 for d in periods) and periods == sorted(set(periods))
        assert _next_month(periods[-1]) == _date(rule["period"])
        gaps = [i for i, (a, b) in enumerate(pairwise(periods), 1) if _next_month(a) != b]
        if gaps:
            x["prior_segments"] = [values[a:b] for a, b in pairwise([0, *gaps])]
            x["history"] = values[gaps[-1] :]
    elif domain == "supply":
        x["season_steps"] = 52
        periods = [_date(r["period"]) for r in prefix] + [_date(rule["period"])]
        assert all(a.weekday() == 4 and b - a == 7 * _DAY for a, b in pairwise(periods))
        if metric == "working_gas_lower48":
            seasonal = median(values[-k] - values[-k - 1] for k in range(52, 261, 52))
            threshold = round((threshold + seasonal) / 50) * 50
    else:
        dates = [_dt(r["at"]) for r in prefix]
        assert len(dates) == 349 and all(b - a == _DAY for a, b in pairwise(dates))
        assert _dt(rule["window_end"]) == dates[-1] + 8 * _DAY
        x["horizon_steps"] = 8
        touch = x["measurement"] == "touch"
        assert _dt(rule["window_start"]) == dates[-1] + (1 if touch else 7) * _DAY
        if touch:
            x.update(
                start_offset_steps=1,
                highs=[r["high"] for r in prefix],
                lows=[r["low"] for r in prefix],
            )
        tick = 1000 if threshold > 10000 else 100 if threshold > 1000 else 1
        threshold = (threshold / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
    assert x["operator"] == "gt" and Decimal(x["threshold"]) == threshold
    return x, stamps


def test_monthly_snapshot_rebuilds_gaps_and_checks_vintage_not_survey_date():
    prefix = [
        dict(period="2025-09-01", at="2025-09-01T04:00:00Z", value="4.0", vintage="2025-10-08"),
        dict(period="2025-11-01", at="2025-11-01T04:00:00Z", value="4.1", vintage="2025-12-16"),
    ]
    cutoff = datetime(2025, 12, 17, 12, tzinfo=UTC)
    rule = dict(
        metric="UNRATE",
        precision=1,
        measurement="first_release",
        operator="gt",
        threshold="4.1",
        window_end="2026-01-01T05:00:00Z",
        period="2025-12-01",
    )
    x, stamps = _snapshot(rule, "macro", prefix, cutoff)
    assert stamps[-1] == cutoff and x["history"] == ["4.1"] and x["prior_segments"] == [["4.0"]]
    prefix[0]["vintage"] = "2025-12-18"
    with pytest.raises(AssertionError):
        _snapshot(rule, "macro", prefix, cutoff)


def _audit_clock(row, cutoff):
    """Check the label clock separately from input availability, including unscored rows."""
    result = row["resolution"]
    known = _dt(row["rule"]["window_end"])
    if row["domain"] == "price":
        known += timedelta(minutes=2)
    elif result.get("vintage"):
        assert row["domain"] == "macro"
        known = max(known, _eastern(_date(result["vintage"]) + _DAY))
    expected = "holdout" if cutoff >= _SPLIT else "boundary" if known >= _SPLIT else "early"
    if result["status"] == "verified":
        assert row["stage"] == expected and known <= datetime(2026, 12, 27, tzinfo=UTC)
    else:
        assert result["status"] in ("pending", "excluded")
        assert row["stage"] == expected
    return [row["sample_id"], expected, known.isoformat(), result["status"]]


def _outcome(row, feed, stop, cutoff):
    # Called after the prediction, including for abstentions.
    result, rule = row["resolution"], row["rule"]
    first, end = result["target_slice"]
    assert stop <= first < end <= len(feed["rows"])
    target = feed["rows"][first:end]
    known = _dt(rule["window_end"])
    if row["domain"] == "price":
        touch = rule["measurement"] == "touch"
        assert (first, end) == (stop + (1 if touch else 7), stop + 8)
        assert _dt(target[-1]["at"]) == known
        assert all(_dt(r["at"]) == known - i * _DAY for i, r in enumerate(reversed(target)))
        value = max(Decimal(r["high" if touch else "value"]) for r in target)
    else:
        assert (first, end) == (stop, stop + 1) and target[0]["period"] == rule["period"]
        if row["domain"] == "macro":
            assert target[0]["vintage"] == result["vintage"]
            assert cutoff < _eastern(_date(result["vintage"]))
        if row["adapter"] == "supply:eia:crude_imports":
            assert cutoff < _eastern(_date(target[0]["release_date"]))
        value = Decimal(str(target[0]["value"]))
    assert Decimal(str(result["observation"]["value"])) == value
    y = int(value > Decimal(rule["threshold"]))
    assert y == result["outcome"]
    return y


def _diagnose(row, feed):
    rule = row["rule"]
    cutoff = _dt(row["cutoff_at"])
    assert feed["domain"] == row["domain"] and feed["adapter"] == row["adapter"]
    assert all(rule[k] == feed[k] for k in ("metric", "unit", "precision", "source"))
    assert datetime(2017, 1, 1, tzinfo=UTC) <= cutoff and _dt(row["last_input_at"]) <= cutoff
    assert _sha(rule) == row["rule_sha256"]
    start, stop = row["history_slice"]
    begin, limit = row.get("model_history_slice", (start, stop))
    assert 0 <= begin <= start < stop == limit <= len(feed["rows"])
    prefix = feed["rows"][begin:stop]
    assert _sha(prefix) == row.get("model_history_sha256", row["history_sha256"])
    assert _sha(prefix[start - begin :]) == row["history_sha256"]
    x, stamps = _snapshot(rule, row["domain"], prefix, cutoff)
    assert _sha(x) == row["features_sha256"] and row.get("features", x) == x
    if "available_at" in row:
        assert list(map(_dt, row["available_at"])) == stamps
    clocks = _sha([[t.isoformat() for t in stamps]])
    try:
        arm = predict(**x, cutoff_at=cutoff, available_at=stamps)
    except engines.Abstain as exc:
        p, refusal = None, str(exc)
    else:
        assert arm["parameters"]["availability_sha256"] == clocks
        assert arm["parameters"]["unit"] == rule["unit"]
        p, refusal = arm["probability"], None

    y = _outcome(row, feed, stop, cutoff)
    fields = ("value", "high", "low") if x["measurement"] == "touch" else ("value",)
    old_history = _sha([[str(Decimal(str(r[f]))) for r in prefix] for f in fields])
    controls = []
    for name in ("baseline", "specialist"):
        old = row["arms"][name]
        params = old["parameters"]
        assert _dt(params["cutoff_at"]) == cutoff and params["n_obs"] == len(prefix)
        assert params["history_sha256"] == old_history
        assert params["availability_sha256"] == (clocks if "available_at" in row else None)
        assert params.get("start_offset_steps", 0) == x.get("start_offset_steps", 0)
        assert all(
            params[k] == x[k]
            for k in ("domain", "metric", "precision", "operator", "measurement", "horizon_steps")
        )
        assert Decimal(params["threshold"]) == Decimal(x["threshold"])
        controls.append(old["probability"])
    record = [row["sample_id"], row["features_sha256"], row["cutoff_at"], clocks, p, refusal]
    return (row["stage"], cutoff, y, *controls, p), record


def _intervals(pairs):
    blocks = defaultdict(list)
    for _, t, y, a, b, p in pairs:
        blocks[t.year, (t.month - 1) // 3].append(
            ((a - y) ** 2 - (p - y) ** 2, (b - y) ** 2 - (p - y) ** 2)
        )
    n = len(blocks)
    if n < 8:
        return n, None
    sums = [
        (len(block), *(sum(vals) for vals in zip(*block, strict=True))) for block in blocks.values()
    ]
    rng = random.Random(0)
    draws = [[], []]
    for _ in range(5000):
        size, a, b = map(sum, zip(*rng.choices(sums, k=n), strict=True))
        draws[0].append(a / size)
        draws[1].append(b / size)
    return n, [[round(s[i], 6) for i in (124, 4874)] for s in map(sorted, draws)]


def _scores(group, stage):
    labels = [r for r in group if stage == "full" or r[0] == stage]
    pairs = [r for r in labels if r[-1] is not None]
    out = dict(verified=len(labels), paired=len(pairs))
    if not pairs:
        return out
    out["service_brier"] = round(
        fmean(((0.5 if p is None else p) - y) ** 2 for _, _, y, _, _, p in labels), 6
    )
    losses = [fmean((r[i] - r[2]) ** 2 for r in pairs) for i in (3, 4, 5)]
    out["brier"] = [round(x, 6) for x in losses]
    out["gain"] = [round(x - losses[-1], 6) for x in losses[:2]]
    if stage == "holdout":
        out["log_loss"] = [
            round(-fmean(math.log(r[i]) if r[2] else math.log1p(-r[i]) for r in pairs), 6)
            for i in (3, 4, 5)
        ]
        out["mean_y_p"] = [round(fmean(r[i] for r in pairs), 6) for i in (2, 5)]
        out["quarters"], out["intervals"] = _intervals(pairs)
        # Post hoc stability check. Subperiods do not change any forecast.
        out["years"] = {}
        for year in sorted({r[1].year for r in pairs}):
            subset = [r for r in pairs if r[1].year == year]
            out["years"][year] = dict(
                n=len(subset),
                positives=sum(r[2] for r in subset),
                mean_p=round(fmean(r[5] for r in subset), 6),
                brier=[round(fmean((r[i] - r[2]) ** 2 for r in subset), 6) for i in (3, 4, 5)],
                gain=[
                    round(fmean((r[i] - r[2]) ** 2 - (r[5] - r[2]) ** 2 for r in subset), 6)
                    for i in (3, 4)
                ],
            )
    return out


def _audit():
    if not __debug__:
        raise RuntimeError("Audit requires enabled assertions")
    groups, skipped, refusals = defaultdict(list), defaultdict(Counter), defaultdict(Counter)
    events, samples_seen = set(), set()
    label_clocks = []
    for folder, (archive, samples) in _FILES.items():
        root = Path("data/nextgen") / folder
        data = json.loads((root / f"archive-{archive}.json").read_bytes())
        raw = (root / f"samples-{samples}.jsonl").read_bytes()
        assert _sha(data) == archive and hashlib.sha256(raw).hexdigest() == samples
        records = []
        for line in raw.splitlines():
            row = json.loads(line)
            name = row["series"]
            if name not in _SERIES:
                continue
            assert row["cohort"] == "replay" and row["production_eligible"] is False
            key = (name, row["event_id"])
            assert key not in events and row["sample_id"] not in samples_seen
            events.add(key)
            samples_seen.add(row["sample_id"])
            status = row["resolution"]["status"]
            if status != "verified":
                skipped[name][status] += 1
            else:
                item, record = _diagnose(row, data["datasets"][row["adapter"]]["feed"])
                assert not groups[name] or item[1] > groups[name][-1][1]
                groups[name].append(item)
                records.append(record)
                if record[-1]:
                    refusals[name][record[-1]] += 1
            label_clocks.append(_audit_clock(row, _dt(row["cutoff_at"])))
        print(folder, len(records), _sha(records), flush=True)
    assert set(groups) == set(_SERIES)
    assert len(label_clocks) == len(samples_seen)
    # A wrong waiting period can leave every stage and every probability unchanged.
    digest = _sha(sorted(label_clocks))
    assert digest == "8841f81dcb9194d08ffd4d130be41acae7981412b24244588cc99bacbca1a10f"
    print("label_clocks", len(label_clocks), digest)
    stages = defaultdict(Counter)
    for _, stage, _, status in label_clocks:
        stages[stage]["scheduled"] += 1
        stages[stage][status] += 1
    print("stages", json.dumps(stages, sort_keys=True))
    for name in _SERIES:
        report = {s: _scores(groups[name], s) for s in ("early", "boundary", "full", "holdout")}
        report.update(unscored=skipped[name], refusals=refusals[name])
        print(name, json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    _audit()
