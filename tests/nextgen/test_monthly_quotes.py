"""Market queries use synthetic books only, after a real isolated research freeze."""

import json
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest
from test_bls_changes import NOW, Replies, TempConfig

from predictor.nextgen import audit, calendars, contracts, forecasting, market, science, settlement
from predictor.nextgen import bls_changes as changes
from predictor.nextgen.common import instant, iso
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.sources import DataError


@pytest.fixture
def db(tmp_path):
    config = TempConfig.model_construct(
        home=tmp_path,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    value = Ledger(config, clock=lambda: NOW)
    assert value.init() and not value.pg
    calendars.install_reference(value)
    for url in (calendars.EMPLOYMENT, calendars.CPI):
        calendars._record(
            value,
            url,
            calendars._failure(url, DataError("www.bls.gov HTTP 403"), offline=False),
            value.now(),
        )
    return value


def create(db, adapter):
    mock = Replies(db, adapter)
    data = mock.feeds.fetch(adapter)
    idea = contracts.live_proposal(db, data)
    assert idea.deadline.hour == 5 and idea.deadline.minute == 0
    qid = idea.enroll(db, "autonomous")
    return mock, idea.rule, qid


def book(rule):
    if rule.metric == "CPI_MOM":
        ticker = "KXCPI-26DEC-T0.2"
        primary = "If the Consumer Price Index (CPI) increases by more than 0.2% (single-decimal) in December 2026, then the market resolves to Yes."
        secondary = "The market will always close at 8:29 AM ET on the scheduled day of the data release (January 13, 2027). Please note: the Expiration Value is the single-decimal value published at the Source Agency."
    else:
        ticker = "KXPAYROLLS-26DEC-T100000"
        primary = "If the increase in total non-farm payroll employment is above 100000 as reported by the Bureau of Labor Statistics Monthly Employment Situation Report for the month of December 2026, then the market resolves to Yes."
        secondary = "The market closes at 8:29 AM ET on the expected date of the data release."
    return dict(
        ticker=ticker,
        event_ticker=ticker.split("-T")[0],
        market_type="binary",
        status="active",
        strike_type="greater",
        floor_strike=str(rule.threshold),
        open_time=iso(NOW - timedelta(days=2)),
        close_time=iso(rule.window_end - timedelta(minutes=1)),
        rules_primary=primary,
        rules_secondary=secondary,
        yes_bid_dollars="0.37",
        yes_ask_dollars="0.43",
    )


@pytest.mark.parametrize("adapter", [changes.CPI, changes.PAYROLLS])
def test_equal_boundary_and_real_dispatch_contracts_without_mixing_primary_panel(db, adapter):
    mock, rule, qid = create(db, adapter)
    payload = book(rule)
    seen = []

    def reply(request):
        assert not request.url.query and str(request.url) == market.KALSHI + payload["ticker"]
        assert "authorization" not in request.headers and "cookie" not in request.headers
        seen.append(db.now())
        return httpx.Response(
            200, json={"market": payload}, headers={"Date": format_datetime(db.clock())}
        )

    wire = httpx.MockTransport(reply)
    with pytest.raises(InvalidLedger):
        market.observe(db, "unknown", transport=wire)
    issued = forecasting.issue(db, qid, feeds=mock.feeds)
    assert issued["strict_blind"] and not seen
    fid = issued["freeze_id"]
    with db.tx() as t:
        queued = t.all("SELECT payload,status FROM jobs WHERE kind='quote'")
        assert len(queued) == 1 and json.loads(queued[0]["payload"]) == {"freeze_id": fid}
        assert queued[0]["status"] == "queued"
    db.clock = lambda: NOW + timedelta(seconds=70)
    result = market.observe(db, fid, transport=wire)
    assert result["market"] == 0.4 and seen == [db.now()]
    assert market.observe(db, fid, transport=wire)["reused"] and len(seen) == 1
    with db.tx() as t:
        for arm in ("market", "blend"):
            f = t.one(
                "SELECT parameters,strict_blind,created_at FROM forecasts WHERE freeze_id=? AND arm=?",
                [fid, arm],
            )
            assert json.loads(f["parameters"])["comparison_basis"] == "normal_release_only"
            assert not f["strict_blind"] and f["created_at"] > issued["issued_at"]
    mock.publish()
    resolved = settlement.settle(db, qid, feeds=mock.feeds)
    assert resolved["status"] == "verified" and resolved["outcome"] == 0, resolved
    report = science.report(db, "autonomous", "first", "market")
    assert report["primary"]["paired"]["n"] == 1 and report["quote_audit"]["receipts"] == 1
    assert (
        not report["can_claim_market"]
        and not science.report(db, "benchmark", "first")["primary_rows"]
    )
    audit.audit(db)


@pytest.mark.parametrize("adapter", [changes.CPI, changes.PAYROLLS])
def test_mismatch_price_gap_wrong_time_or_missing_release_never_becomes_a_pair(db, adapter):
    mock, rule, qid = create(db, adapter)
    value = book(rule)
    for bad in [
        dict(result="yes"),
        dict(close_time=iso(rule.window_end)),
        dict(cap_strike=400000),
        dict(yes_bid_dollars="0.30"),
        dict(floor_strike=0),
        dict(strike_type="greater_or_equal"),
        dict(is_provisional=True),
        dict(event_ticker="OTHER"),
        dict(rules_primary=value["rules_primary"].replace("December", "November")),
        dict(rules_primary=value["rules_primary"] + " Or revised annual data."),
        dict(rules_secondary="Last known observation instead."),
        dict(rules_primary="Core inflation"),
    ]:
        with pytest.raises(DataError):
            market.parse(rule, {**value, **bad}, NOW)
    assert market.contract(rule.model_copy(update={"source": "https://example.org"})) is None
    assert market.contract(rule.model_copy(update={"operator": "ge"})) is None
    issued = forecasting.issue(db, qid, feeds=mock.feeds)
    db.clock = lambda: NOW + timedelta(seconds=3)
    wire = httpx.MockTransport(lambda _: httpx.Response(404))
    with pytest.raises(market.NoComparison):
        market.observe(db, issued["freeze_id"], transport=wire)
    db.clock = lambda: NOW + timedelta(minutes=5, microseconds=1)
    with pytest.raises(market.NoComparison):
        market.observe(
            db, issued["freeze_id"], transport=httpx.MockTransport(lambda _: pytest.fail("late"))
        )
    with db.tx() as t:
        assert not t.scalar("SELECT COUNT(*) FROM quotes")
        assert not t.scalar("SELECT COUNT(*) FROM forecasts WHERE arm IN ('blend','market')")
        assert t.scalar("SELECT COUNT(*) FROM forecasts WHERE arm='official'") == 1


@pytest.mark.parametrize("adapter", [changes.CPI, changes.PAYROLLS])
def test_related_initial_data_and_calendar_are_bound_before_a_conditional_prediction(db, adapter):
    from test_hypothesis_review import Official, observations
    from test_science_review import ScriptedStudy

    from predictor.nextgen import hypothesis_review
    from predictor.nextgen.sources import FRED

    mock, rule, qid = create(db, adapter)
    recent = ("2026-11-01", "2026-12-04", "4.2")
    feeds = Official(db)
    feeds.responses[FRED] = observations([recent])

    class Research(ScriptedStudy):
        def ask(self, purpose, prompt, payload, **options):
            data = super().ask(purpose, prompt, payload, **options)
            if purpose == "plan" and payload["round"] == 1:
                assert "macro:UNRATE" in payload["options"]
                data["next"] = "macro:UNRATE"
            if purpose == "synthesis":
                assert payload["evidence"]["B"]["next_report"]["period"] == rule.period
                data.update(driver="jobs", support_id="B")
            return data

    result = forecasting.issue(db, qid, feed=mock.fetch(), feeds=feeds, client=Research())
    assert result["decision"] == "forecast"
    with db.tx() as t:
        spec = json.loads(t.scalar("SELECT scenario FROM hypotheses WHERE question_id=?", [qid]))[
            "driver_spec"
        ]
        assert spec["complete"] and spec["target_period"] == rule.period, spec
        assert t.scalar("SELECT COUNT(*) FROM readings WHERE consumer='calendar'") == 1
        if adapter == changes.CPI:
            assert spec["calendar_basis"] == "reviewed-calendar-2027"
    db.clock = lambda: instant("2027-01-09T20:00Z")
    feeds.responses[FRED] = observations([recent, (rule.period, "2027-01-08", "4.1")])
    checked = hypothesis_review.review(db, feeds=feeds)
    assert checked["supported"] == checked["refuted"] == 1, checked
    assert db.integrity()["scores"] == 0
