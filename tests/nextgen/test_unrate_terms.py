"""The applicable market denominator is fixed before the quote is looked up."""

from datetime import timedelta
from decimal import localcontext

import pytest
from test_science_review import START, _unrate

from predictor.nextgen import contracts, market
from predictor.nextgen.common import iso
from predictor.nextgen.sources import DataError


def _pair():
    rule = contracts.propose(_unrate(), now=START, threshold=4).rule
    ticker = market.contract(rule)
    book = dict(
        ticker=ticker,
        event_ticker=ticker.split("-T")[0],
        status="active",
        market_type="binary",
        strike_type="greater",
        floor_strike=4,
        open_time=iso(START - timedelta(days=1)),
        close_time=iso(rule.window_end - timedelta(minutes=1)),
        yes_bid_dollars="0.39",
        yes_ask_dollars="0.43",
        result="",
        is_provisional=None,
        rules_primary="If the seasonally adjusted unemployment rate (U-3) reported by the Bureau of Labor Statistics in the Employment Situation Report is above 4.0% in December 2026, then the market resolves to Yes.",
        rules_secondary="Use the “Unemployment rate” row in Summary Table A (“Household data, seasonally adjusted”) for the reference month. Use the percentage as published to one decimal place in the first official, non-preliminary release.",
    )
    return rule, book


@pytest.mark.parametrize(
    "case",
    [
        "reversed",
        "extra",
        "multiple",
        "revision",
        "substitute",
        "source",
        "early",
        "late",
        "false_result",
        "truthy_number",
        "mixed_type",
        "window",
        "period",
        "zone",
        "subject",
    ],
)
def test_terms_must_not_accept_competing_clauses_or_incomplete_identity(case):
    rule, book = _pair()
    assert market.parse(rule, book, START) == (0.39, 0.43, 0.41)
    old = market.contract(rule)
    if case == "reversed":
        book["rules_primary"] = book["rules_primary"].replace("Yes.", "No.")
    elif case == "extra":
        book["rules_primary"] += " Subject to an additional 4.5% hurdle."
    elif case == "multiple":
        book["rules_primary"] = book["rules_primary"].replace(
            "December 2026", "December 2026 or January 2027"
        )
    elif case == "revision":
        book["rules_secondary"] += " Revisions in the following month override the first release."
    elif case == "substitute":
        book["rules_secondary"] = book["rules_secondary"].replace(
            "Summary Table A", "Summary Table B"
        )
    elif case == "source":
        book["rules_primary"] = book["rules_primary"].replace(
            "Bureau of Labor Statistics", "former Bureau of Labor Statistics staff"
        )
    elif case == "early":
        book["close_time"] = iso(rule.window_end - timedelta(seconds=119))
    elif case == "late":
        book["close_time"] = iso(rule.window_end + timedelta(seconds=1))
    elif case == "false_result":
        book["result"] = False
    elif case == "truthy_number":
        book["is_provisional"] = 0
    elif case == "mixed_type":
        book["rules_primary"] = [book["rules_primary"]]
    elif case == "window":
        rule = rule.model_copy(update=dict(window_start=rule.window_start + timedelta(days=1)))
    elif case == "period":
        rule = rule.model_copy(update=dict(period="2026-12-28"))
    elif case == "zone":
        rule = rule.model_copy(update=dict(timezone="UTC"))
    elif case == "subject":
        rule = rule.model_copy(update=dict(subject="某地失业率"))
    with pytest.raises(DataError):
        market.parse(rule, book, START)
    assert old == market.contract(rule)


def test_decimal_context_does_not_change_the_spread_limit_or_midpoint():
    rule, book = _pair()
    with localcontext(prec=3):
        book.update(yes_bid_dollars="0.3741", yes_ask_dollars="0.4942")
        with pytest.raises(DataError):
            market.parse(rule, book, START)
        book["yes_ask_dollars"] = "0.4941"
        assert market.parse(rule, book, START) == (0.3741, 0.4941, 0.4341)
