"""A completed trading hour can stop a daily touch forecast, never certify it."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic_settings import BaseSettings

from predictor.nextgen import contracts, forecasting, operations, polls, settlement, sources, views
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore

START = datetime(2026, 12, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = 24 * HOUR
END = START + 2 * DAY
LAG = timedelta(minutes=3)
BTC = "https://api.exchange.coinbase.com/products/BTC-USD/candles"


class Exchange:
    """Coinbase wire rows use opening times. Include the still-forming bar on purpose."""

    def __init__(self):
        self.now = START - 12 * HOUR
        self.hours = {}
        self.days = {}
        self.hour_lag = timedelta(seconds=5)

    def request(self, url, params):
        assert url in (BTC, BTC.replace("BTC", "ETH"))
        step = timedelta(seconds=int(params["granularity"]))
        assert step in (HOUR, DAY)
        ranges = self.hours if step == HOUR else self.days
        if url != BTC:
            ranges = {0: (90, 110)}
        bars = []
        for i in range(-48, (self.now - START) // step + 1):
            opened = START + i * step
            if "end" in params and iso(opened) >= params["end"]:
                continue
            bounds = ranges.get(i, (99, 101))
            if bounds is None:
                continue
            low, high = bounds
            close = 100 + (i % 3 - 1) / 2 if i < -1 else 100
            volume = 10 * (step // HOUR)
            bars.append([int(opened.timestamp()), low, high, 100, close, volume])
        server = self.now - self.hour_lag if step == HOUR else self.now
        public = str(httpx.URL(url, params=params))
        return sources.Response(public, dumps(bars[::-1]).encode(), self.now, server)


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected settings load or external request")

    tape = Exchange()
    monkeypatch.setattr(BaseSettings, "__init__", forbidden)
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    monkeypatch.setattr(sources, "Settings", object)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(sources.Feeds, "request", tape.request)
    config = Config.model_construct(
        home=tmp_path, offline=True, provider="none", model_enabled=False, search_enabled=False
    )
    db = Ledger(config, clock=lambda: tape.now)
    assert not db.pg and db.init()
    return db, tape


def _enroll(db, operator="ge", threshold=105, measurement="touch"):
    proposal = contracts.propose(
        sources.Feeds(db).fetch("price:BTC-USD:86400"),
        now=db.clock(),
        until=END if measurement == "touch" else START + DAY,
        measurement=measurement,
        operator=operator,
        threshold=threshold,
    )
    assert proposal.rule.window_start == START
    return proposal.enroll(db, "user")


def _hourly_trade(db, eid, opening_hour):
    with db.tx() as t:
        doc, check = polls.source_receipt(t, eid, db.now())
    assert doc["url"].partition("?")[0] == BTC
    assert httpx.URL(doc["url"]).params["granularity"] == "3600"
    closed = iso(START + (opening_hour + 1) * HOUR)
    assert closed <= check["source_date"] <= check["checked_at"] <= db.now()
    rows = json.loads(EvidenceStore(db).body(doc))
    hit = next(row for row in rows if row["at"] == closed)
    return hit["low"], hit["high"], hit["value"]


@pytest.mark.parametrize("entry,operator,threshold", [("watch", "ge", 105), ("issue", "le", 95)])
def test_archived_hour_stops_issuance_without_replacing_the_daily_rule(
    exchange, entry, operator, threshold
):
    db, tape = exchange
    qid = _enroll(db, operator, threshold)
    original = forecasting.issue(db, qid)
    assert original["decision"] == "forecast"
    before = views.detail(db, qid)
    tape.now = START + 3 * HOUR + LAG
    tape.hours = {0: (95, 105)}  # First in-window hour, unchanged close, two quiet hours since.
    tape.days = {0: (95, 105)}
    archived = sources.Feeds(db).fetch("price:BTC-USD:3600")
    assert _hourly_trade(db, archived.ids[0], 0) == ("95", "105", "100")
    if entry == "watch":
        operations.watch(db, qid)
    else:
        forecasting.issue(db, qid, reason="复查")

    current = views.detail(db, qid)
    assert [f["freeze_id"] for f in current["forecasts"]] == [original["freeze_id"]]
    assert (current["status"], current["outcome"]) == ("pending", None)
    assert current["rule"] == before["rule"] and current["registration"] == before["registration"]
    assert current["research"] == before["research"]
    (eid,) = current["resolution"]["evidence_ids"]
    assert _hourly_trade(db, eid, 0) == ("95", "105", "100")
    with db.tx() as t:
        assert not t.scalar("SELECT COUNT(*) FROM adjudications")
        assert not t.scalar("SELECT COUNT(*) FROM scores")
    with pytest.raises(ValueError, match=forecasting.OBSERVED):
        forecasting.issue(db, qid, manual=True, token="after-observation")


def test_only_in_window_completed_trades_of_the_right_product_and_measurement_count(exchange):
    db, tape = exchange
    strict = _enroll(db, "gt", 105)
    close = _enroll(db, "ge", 105, "close")
    for qid in (strict, close):
        assert forecasting.issue(db, qid)["decision"] == "forecast"
    tape.now = START + 2 * HOUR + timedelta(seconds=20)
    tape.hour_lag = timedelta(seconds=21)  # Local time crossed 02:00, official time did not.
    tape.hours = {-1: (99, 110), 0: (99, 105), 1: (99, 110), 2: (99, 110)}
    tape.days = {-1: (99, 110), 0: (99, 110)}
    feeds = sources.Feeds(db)
    feeds.fetch("price:ETH-USD:3600")
    archived = feeds.fetch("price:BTC-USD:3600")
    assert archived.last["at"] == iso(START + HOUR)
    assert _hourly_trade(db, archived.ids[0], 0) == ("99", "105", "100")
    for qid in (strict, close):
        operations.watch(db, qid)
        assert views.detail(db, qid)["status"] == "open"
        assert forecasting.issue(db, qid)["decision"] == "forecast"
        assert settlement.settle(db, qid)["outcome"] is None
    # The one completed in-window hour cannot disprove a later trade or determine a close.
    tape.now = END + LAG
    for qid, outcome in ((strict, 1), (close, 0)):
        result = settlement.settle(db, qid)
        assert (result["status"], result["outcome"]) == ("verified", outcome)


def test_trade_in_the_hour_opening_at_the_deadline_cannot_reopen_a_closed_window(exchange):
    db, tape = exchange
    qid = _enroll(db)
    tape.now = END + HOUR + LAG
    tape.hours = {48: (99, 110)}
    tape.days = {2: (99, 110)}
    late = sources.Feeds(db).fetch("price:BTC-USD:3600")
    assert _hourly_trade(db, late.ids[0], 48) == ("99", "110", "100")
    operations.watch(db, qid)
    assert not views.detail(db, qid)["resolution"]["evidence_ids"]
    result = settlement.settle(db, qid)
    assert (result["status"], result["outcome"]) == ("verified", 0)


@pytest.mark.parametrize(
    "daily_highs,expected",
    [
        pytest.param((108, 101), "verified", id="consistent"),
        pytest.param((101, 101), "review", id="erased"),
        pytest.param((101, 108), "review", id="later-first-day"),
        pytest.param((105, 108), "review", id="same-first-day-impossible-high"),
    ],
)
def test_settlement_requires_consistent_daily_ranges_and_uses_daily_lead_time(
    exchange, daily_highs, expected
):
    db, tape = exchange
    qid = _enroll(db)
    early = forecasting.issue(db, qid)
    tape.now = START + HOUR + LAG
    intraday = forecasting.issue(db, qid)
    assert early["decision"] == intraday["decision"] == "forecast"
    tape.now = START + 5 * HOUR + LAG
    # A gap limits the retained hourly suffix. It cannot date the first hit of the day.
    tape.hours = {2: None, 3: (99, 107)}
    tape.days = {0: (99, 107)}
    archived = sources.Feeds(db).fetch("price:BTC-USD:3600")
    assert archived.coverage_start == START + 3 * HOUR
    assert _hourly_trade(db, archived.ids[0], 3) == ("99", "107", "100")
    operations.watch(db, qid)

    db = Ledger(db.config, clock=lambda: tape.now)
    tape.now = END + LAG
    tape.days = {0: None, 1: (99, daily_highs[1])}
    incomplete = settlement.settle(db, qid)
    assert (incomplete["status"], incomplete["outcome"]) == ("pending", None)
    assert not incomplete["scored"]
    tape.now += LAG
    tape.days[0] = (99, daily_highs[0])
    result = settlement.settle(db, qid)
    with db.tx() as t:
        scored = t.all("SELECT f.freeze_id FROM scores s JOIN forecasts f ON f.id=s.forecast_id")
        known = t.scalar("SELECT observed_at FROM resolutions WHERE question_id=?", [qid])
    decision = result["status"], result["outcome"], known
    if expected == "review":
        assert (*decision, len(scored)) == ("review", None, None, 0)
        with db.tx() as t:
            urls = [
                polls.source_receipt(t, eid, db.now())[0]["url"] for eid in result["evidence_ids"]
            ]
        assert {httpx.URL(url).params["granularity"] for url in urls} == {"3600", "86400"}
    else:
        assert decision == ("verified", 1, iso(START))
        assert {row["freeze_id"] for row in scored} == {early["freeze_id"]}
