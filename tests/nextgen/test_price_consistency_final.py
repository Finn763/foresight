"""Synthetic trade tapes and offline evidence for cross-window price checks."""

import operator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import product

import pytest
from test_hypothesis_review import Official, TemporaryConfig

from predictor.nextgen import contracts, rules, settlement
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import DataError

START = datetime(2026, 12, 9, tzinfo=UTC)
HOUR = timedelta(hours=1)
URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
TOUCH = {"ge": operator.ge, "gt": operator.gt, "le": operator.le, "lt": operator.lt}
CLOSE = {**TOUCH, "eq": operator.eq}


def _rule(start=0, end=24, step=86400, measurement="touch", **changes):
    fields = dict(
        subject="BTC-USD",
        metric=f"BTC-USD {step}s",
        source=URL,
        unit="USD",
        measurement=measurement,
        window_start=START + start * HOUR,
        window_end=START + end * HOUR,
        claim="BTC-USD price condition",
        revision_policy="final",
        precision=2,
        operator="ge",
        threshold=100,
        exceptions=("trades only", "complete bars"),
    )
    return rules.Rule(**(fields | changes))


@pytest.mark.parametrize(
    "a,b,left,right",
    [
        (_rule(0, 48), _rule(24, 72), (0, 1), (1, 2)),
        (_rule(), _rule(23, 26, 3600), (0, 1), (1, 2)),
        (_rule(), _rule(12, 13, 3600), (0, 1, 2), (1, 2)),
        (_rule(), _rule(0, 24, 3600), (0, 1), (0, 1)),
        (_rule(), _rule(12, 13, 3600, "close"), (0, 1), (1,)),
        (_rule(0, 24, 86400, "close"), _rule(12, 13, 3600), (2,), (0, 1)),
        (_rule(0, 24, 86400, "close"), _rule(23, 24, 3600), (1,), (0, 1)),
        (_rule(0, 24, 86400, "close"), _rule(23, 24, 3600, "close"), (0,), (0,)),
        (_rule(0, 24, 86400, "close"), _rule(12, 13, 3600, "close"), (1,), (0,)),
    ],
    ids=[
        "shared-day",
        "shared-hour",
        "nested",
        "same-window",
        "intraday-close",
        "midday-does-not-bound-day-close",
        "last-hour",
        "same-last-trade",
        "different-closes",
    ],
)
@pytest.mark.parametrize("cents", [9999, 10000, 10001, 10002])
def test_labels_against_independent_trade_tapes(a, b, left, right, cents):
    # Each tuple lists the trades seen by that question. A close sees only
    # the last one. Other required bars can repeat a price in their segment.
    ops_a = TOUCH if a.measurement == "touch" else CLOSE
    ops_b = TOUCH if b.measurement == "touch" else CLOSE
    for i, j in product(ops_a, ops_b):
        first = rules.Rule(**(a.model_dump() | dict(operator=i)))
        second = rules.Rule(**(b.model_dump() | dict(operator=j, threshold=Decimal(cents) / 100)))
        feasible = {
            (
                any(ops_a[i](tape[k], 10000) for k in left),
                any(ops_b[j](tape[k], cents) for k in right),
            )
            for tape in product(range(9998, 10004), repeat=3)
        }
        for m, n in product((0, 1), repeat=2):
            reason = rules.check_pair(first, m, second, n)
            assert (reason is None) == ((m, n) in feasible), (i, j, m, n)
            assert rules.check_pair(second, n, first, m) == reason


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "https://other.example/products/BTC-USD/candles"},
        {"source": URL + "?market=other"},
        {"subject": "ETH-USD"},
        {"metric": "ETH-USD 3600s"},
        {"metric": "BTC-USD index 3600s"},
        {"metric": "BTC-USD 03600s"},
        {"metric": "BTC-USD 1800s"},
        {"unit": "EUR"},
        {"region": "US"},
        {"period": "2026-12"},
        {"timezone": "America/New_York"},
        {"revision_policy": "first_release"},
        {"precision": 3},
        {"exceptions": ("allow missing bars",)},
        {"measurement": "settlement"},
        {"window_start": START + 12 * HOUR + timedelta(microseconds=1)},
        {"window_end": START + 14 * HOUR},
    ],
)
def test_no_cross_granularity_inference_without_matching_contract_and_whole_bar(changes):
    daily = _rule()
    close = _rule(12, 13, step=3600, **({"measurement": "close"} | changes))
    assert rules.check_pair(daily, 0, close, 1) is None
    assert rules.check_pair(close, 1, daily, 0) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"source": URL.replace("BTC", "ETH")},
        {"source": URL + "?mode=index"},
        {"source": URL.replace("coinbase.com", "coinbase.com.example")},
        {"unit": "EUR"},
        {"subject": "ETH-USD", "source": URL.replace("BTC", "ETH")},
    ],
)
def test_two_matching_but_unrecognized_sources_cannot_prove_shared_trades(fields):
    daily = _rule(**fields)
    hourly = _rule(12, 13, 3600, "close", **fields)
    assert rules.check_pair(daily, 0, hourly, 1) is None
    assert (
        rules.price_observation_conflict(_observation(daily, 96), _observation(hourly, 105)) is None
    )


def test_no_shared_trade_from_time_overlap_alone():
    daily = _rule(0, 48)
    for other in (
        _rule(48, 72, operator="lt"),
        _rule(47, 95, operator="lt"),
        _rule(24, 72, operator="lt", window_end=START + 71 * HOUR),
    ):
        assert rules.check_pair(daily, 0, other, 0) is None
    for fields in (dict(metric="spot"), dict(source="https://other.example/candles")):
        a = _rule(0, 48, **fields)
        b = _rule(24, 72, operator="lt", **fields)
        assert rules.check_pair(a, 0, b, 0) is None
    close = _rule(48, 49, 3600, "close")
    assert rules.check_pair(daily, 0, close, 1) is None
    assert rules.check_pair(daily, None, _rule(12, 13, 3600, "close"), 1) is None


def test_same_metric_cannot_turn_a_partial_day_into_a_daily_close():
    daily = _rule()
    partial = _rule(12, 13, 86400, "close")
    assert rules.check_pair(daily, 0, partial, 1) is None
    assert rules.check_pair(partial, 1, daily, 0) is None
    assert (
        rules.resolve(partial, [_observation(partial, 105)], now=START + 24 * HOUR).status
        == "pending"
    )


@pytest.mark.parametrize("step", [60, 300, 900, 3600, 21600, 86400])
def test_first_and_last_complete_bucket_are_in_the_window(step):
    for end in (START + timedelta(seconds=step), START + 24 * HOUR):
        close = _rule(
            step=step,
            measurement="close",
            window_start=end - timedelta(seconds=step),
            window_end=end,
            exceptions=("complete bars", "trades only"),
        )
        assert rules.check_pair(_rule(), 0, close, 1)


def _observation(rule, price, **changes):
    target = rule.model_dump(include=set(rules.Observation.model_fields) - {"version"})
    statistic = None
    if rule.measurement == "touch":
        statistic = "high" if rule.operator in ("ge", "gt") else "low"
    fields = dict(
        **target,
        evidence_id=f"receipt-{rule.metric}-{rule.window_end}",
        value=price,
        statistic=statistic,
        version=rule.expected_version,
        observed_at=rule.window_end,
        published_at=rule.window_end,
        available_at=rule.window_end + timedelta(minutes=3),
        retrieved_at=rule.window_end + timedelta(minutes=3),
        complete=True,
        exceptions_checked=True,
    )
    return rules.Observation(**(fields | changes))


def test_cross_check_never_substitutes_for_complete_evidence_on_each_question():
    daily = _rule()
    hourly = _rule(12, 13, 3600, "close")
    high = _observation(daily, 96)
    close = _observation(hourly, 105)
    later = START + 48 * HOUR
    assert rules.resolve(daily, [close], now=later).status == "pending"
    assert rules.resolve(hourly, [high], now=later).status == "pending"
    for target, fact in ((daily, high), (hourly, close)):
        assert rules.resolve(target, [fact], now=later).status == "verified"
        partial = fact.model_copy(update={"complete": False})
        result = rules.resolve(target, [partial], now=later)
        assert result.status == "pending" and result.outcome is None
        assert rules.resolve(target, [_observation(target, 0)], now=later).status == "pending"


@pytest.mark.parametrize(
    "left,right,conflict",
    [
        ((_rule(0, 48), 96), (_rule(24, 72, operator="lt"), 104), True),
        ((_rule(0, 48), 96), (_rule(24, 72, operator="lt"), 96), False),
        ((_rule(0, 48), 96), (_rule(24, 72), 104), False),
        ((_rule(), 96), (_rule(12, 13, 3600), 104), True),
        ((_rule(operator="lt"), 96), (_rule(12, 13, 3600, operator="lt"), 95), True),
        ((_rule(), 96), (_rule(12, 13, 3600, "close"), 99), True),
        ((_rule(), 96), (_rule(12, 13, 3600, "close"), 96), False),
        ((_rule(operator="lt"), 96), (_rule(12, 13, 3600, "close"), 95), True),
        ((_rule(), 96), (_rule(24, 25, 3600, "close"), 104), False),
        ((_rule(measurement="close"), 99), (_rule(23, 24, 3600, "close"), 98), True),
        ((_rule(measurement="close"), 99), (_rule(12, 13, 3600, "close"), 98), False),
        ((_rule(measurement="close"), 99), (_rule(12, 13, 3600), 98), False),
        ((_rule(measurement="close"), 99), (_rule(23, 24, 3600), 98), True),
        ((_rule(), 96), (_rule(measurement="settlement"), 104), False),
    ],
)
def test_price_facts_even_when_threshold_labels_can_agree(left, right, conflict):
    a, b = _observation(*left), _observation(*right)
    reason = rules.price_observation_conflict(a, b)
    assert bool(reason) is conflict
    assert rules.price_observation_conflict(b, a) == reason


@pytest.mark.parametrize(
    "changes",
    [
        {"complete": False},
        {"exceptions_checked": False},
        {"observed_at": None},
        {"observed_at": START + 12 * HOUR},
        {"version": "initial"},
        {"region": "US"},
        {"source": "https://other.example/products/BTC-USD/candles"},
        {"metric": "BTC-USD 300s"},
        {"kind": "delayed", "value": None},
        {"value": 0},
    ],
)
def test_incomplete_or_unrelated_receipts_do_not_certify_a_common_trade(changes):
    high = _observation(_rule(), 96)
    close = _observation(_rule(12, 13, 3600, "close"), 105, **changes)
    assert rules.price_observation_conflict(high, close) is None
    assert rules.price_observation_conflict(close, high) is None
    low = _observation(_rule(operator="lt"), 104)
    close = _observation(_rule(12, 13, 3600, "close"), 95, **changes)
    assert rules.price_observation_conflict(low, close) is None
    assert rules.price_observation_conflict(close, low) is None


@pytest.mark.parametrize(
    "case,expected",
    [
        ("overlap", "review"),
        ("intraday", "review"),
        ("same_label_incompatible_price", "review"),
        ("adjacent", "verified"),
        ("missing", "pending"),
        ("zero-volume", "rejected"),
    ],
)
def test_offline_exchange_to_review_and_exclusion(tmp_path, case, expected):
    now = START - 48 * HOUR
    config = TemporaryConfig.model_construct(home=tmp_path, offline=True, provider="none")
    db = Ledger(config, clock=lambda: now)
    assert not db.pg and db.init()
    feeds = Official(db)
    day = 24 * HOUR

    def bar(start, price, volume=2):
        return [int(start.timestamp()), price - 1, price + 1, price, price, volume]

    def issue(start, step, count, op):
        nonlocal now
        now = start - step + timedelta(minutes=5)
        feeds.responses[URL] = [bar(start - 2 * step, 95)]
        feed = feeds.fetch(f"price:BTC-USD:{int(step.total_seconds())}")
        proposal = contracts.propose(
            feed,
            now=now,
            until=start + count * step,
            threshold=100,
            measurement="close" if step == HOUR else "touch",
            operator=op,
        )
        assert proposal.rule.window_start == start
        return proposal.enroll(db)

    first = issue(START, day, 2, "ge")
    if case in {"intraday", "adjacent", "same_label_incompatible_price"}:
        start = START + (48 if case == "adjacent" else 12) * HOUR
        second = issue(start, HOUR, 1, "ge")
        # A close of 99 and daily high of 96 both miss 100. The contradiction
        # exists only in the raw observations, not in the two binary labels.
        bars = [bar(start, 99 if case == "same_label_incompatible_price" else 105)]
    else:
        second = issue(START + day, day, 2, "lt")
        bars = [bar(START + day, 105, 0 if case == "zero-volume" else 2), bar(START + 2 * day, 105)]
        if case == "missing":
            bars = bars[1:]

    now = START + 4 * day
    feeds.responses[URL] = [bar(START, 95), bar(START + day, 95)]
    assert settlement.settle(db, first, feeds=feeds)["outcome"] == 0
    feeds.responses[URL] = bars
    if expected == "rejected":
        with pytest.raises(DataError, match="bad numeric observation"):
            settlement.settle(db, second, feeds=feeds)
    else:
        verdict = settlement.settle(db, second, feeds=feeds)
        assert verdict["status"] == expected
        assert verdict["outcome"] == (1 if expected == "verified" else None)
        assert verdict["scored"] == 0
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM exclusions") == int(expected == "review")
        assert t.scalar("SELECT COUNT(*) FROM resolutions") == 1 + int(expected == "verified")
        assert t.scalar("SELECT COUNT(*) FROM scores") == 0
