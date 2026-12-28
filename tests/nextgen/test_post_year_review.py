"""Annual boundaries from delivery-v2, replayed on isolated synthetic SQLite ledgers."""

import json
import socket
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_science_review import Index, _unrate
from test_unrate_terms import _pair

from predictor.config import Settings
from predictor.nextgen import (
    checkpoints,
    discovery,
    events,
    forecasting,
    market,
    science,
    settlement,
)
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore
from predictor.nextgen.sources import Feeds, Response, _day

DAY = timedelta(days=1)
TICK = timedelta(microseconds=1)
ORIGINAL = instant("2026-12-27T07:18:06Z")
EXTENSION = instant("2026-12-27T08:40:33Z")
ORIGINAL_TEST = ORIGINAL + 365 * DAY
EXTENSION_TEST = EXTENSION + 365 * DAY


def _at(db, when):
    db.clock = lambda: when


def _project(db, package, when):
    _at(db, when)
    index = Index(db, package)
    index.server_at = when
    # A four-week cadence keeps both successive 14-day questions in the risk set.
    index.times = [when - (1 + 28 * i) * DAY for i in range(10)]
    item = discovery.panel_one(db, "tech:" + package, feeds=index)
    return item["question_id"], index


def _issue(db, qid, feeds):
    client = SimpleNamespace(enabled=False, calls=[])
    issued = forecasting.issue(db, qid, feeds=feeds, client=client)
    assert issued["decision"] == "forecast" and issued["strict_blind"], issued
    return issued["freeze_id"]


def _negative(db, qid, index, when):
    _at(db, when)
    index.server_at = when
    assert settlement.settle(db, qid, feeds=index)["outcome"] == 0


@pytest.fixture
def db(tmp_path, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("No live settings or network access")

    monkeypatch.setattr(Settings, "__init__", blocked)
    monkeypatch.setattr(Config, "__init__", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    config = Config.model_construct(
        home=tmp_path,
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: ORIGINAL)
    assert not ledger.pg and ledger.init()
    first, index = _project(ledger, "transformers", ORIGINAL)
    _issue(ledger, first, index)
    _at(ledger, EXTENSION)
    with ledger.tx(write=True) as t:
        discovery.register_extension(t, ledger.now())
    _negative(ledger, first, index, ORIGINAL + 15 * DAY)
    yield ledger
    counts = ledger.integrity()
    assert counts["model_calls"] == counts["local_calls"] == counts["expenses"] == 0


def test_unscored_next_year_cannot_reverse_the_first_panels_paired_gain(db):
    # The 35-day contract closes at 07:00. A fresh negative needs another hour.
    late, index = _project(db, "torch", instant("2027-11-22T06:59:30Z"))
    _issue(db, late, index)
    end = events.question(db, late)[1].window_end
    mature = end + timedelta(hours=1)
    assert end < ORIGINAL_TEST < mature < EXTENSION_TEST
    _at(db, ORIGINAL_TEST)
    index.server_at = db.clock()
    assert settlement.settle(db, late, feeds=index)["status"] == "pending"
    frozen = science.report(db, "benchmark", "7d")["annual"][0]
    assert instant(frozen["as_of"]) == ORIGINAL_TEST
    assert frozen["primary"]["pending"] == 1
    _negative(db, late, index, mature)
    _at(db, ORIGINAL_TEST + DAY)
    before = science.report(db, "benchmark", "7d")["primary"]["service_paired"]
    assert before == frozen["primary"]["service_paired"]
    assert before["n"] == 1 and before["gain"] > 0

    # A release outside the old contract starts a fresh cycle. No new verified label.
    index.times.append(mature + timedelta(hours=1))
    index.server_at = db.clock()
    next_id = discovery.panel_one(db, "tech:torch", feeds=index)["question_id"]
    _at(db, db.clock() + TICK)
    after = science.report(db, "benchmark", "7d")
    prior, _, following = after["annual"]
    assert prior == frozen and following["plan"]["question_ids"] == [next_id]
    assert following["primary"]["pending"] == 1 and not following["primary"]["service"]["n"]
    assert after["exploratory"] and not after["can_claim"]
    pair = after["primary"]["service_paired"]
    assert (pair["n"], pair["gain"]) == (before["n"], before["gain"])
    assert late not in {row["question_id"] for row in after["primary_rows"]}


class _Employment(Feeds):
    """Extend the synthetic UNRATE history with an independently checked November release."""

    def fetch(self, name, *, end=None):
        assert name == "macro:UNRATE"
        base, now = _unrate(), self.db.clock()
        values = [dict(period="2027-10-01", vintage="2027-11-05", value="4.0")]
        if now >= _day("2027-12-03", 8, 30):
            values.append(dict(period="2027-11-01", vintage="2027-12-03", value="4.1"))
        facts = base.rows + [dict(at=iso(_day(value["period"])), **value) for value in values]
        doc = self.facts(
            Response(base.source, dumps(facts).encode(), now, now),
            title=base.title,
            summary="合成月度首报",
            payload=facts,
        )
        return replace(base, rows=facts, evidence=[doc], fetched_at=now)

    def request(self, url, params=None):
        assert url.endswith("/LNS14000000")
        cell = dict(year="2027", period="M11", value="4.1")
        series = dict(seriesID="LNS14000000", data=[cell])
        data = dict(status="REQUEST_SUCCEEDED", Results={"series": [series]})
        return Response(url, dumps(data).encode(), self.db.clock(), self.db.clock())


def _quote(db, qid, fid):
    # Exercise the parser and receipt writer without constructing an HTTP client.
    q, rule, _ = events.question(db, qid)
    _, book = _pair()
    ticker = market.contract(rule)
    book.update(
        ticker=ticker,
        event_ticker=ticker.split("-T")[0],
        open_time=iso(db.clock() - DAY),
        close_time=q["deadline"],
        rules_primary=book["rules_primary"].replace("December 2026", "November 2027"),
    )
    now = db.clock() + timedelta(seconds=10)
    _at(db, now)
    prices = market.parse(rule, book, now)
    source = market._accepted_source(market.KALSHI + ticker, ticker, rule, book, prices, now, now)
    with db.tx(write=True) as t:
        batch = t.one("SELECT * FROM freezes WHERE id=?", [fid])
        own = t.one("SELECT * FROM forecasts WHERE freeze_id=? AND arm='official'", [fid])
        doc = EvidenceStore(market._QuoteWrite(db, t)).collect(source, quote=True)
        result = market._publish(t, q, batch, own, source, doc, db.now(), prices, monitor=False)
    assert result["status"] == "matched"


def test_pending_market_pair_survives_until_its_own_test_even_during_rollover(db):
    _at(db, instant("2027-11-08T12:00:00Z"))
    feeds = _Employment(db, settings=object())
    qid = discovery.panel_one(db, "macro:UNRATE", feeds=feeds)["question_id"]
    _quote(db, qid, _issue(db, qid, feeds))
    _project(db, "langchain", instant("2027-12-15T12:00:00Z"))  # opens extension 2
    _at(db, ORIGINAL_TEST - TICK)
    (locked,) = [r for r in checkpoints.report(db)["rows"] if r["question_id"] == qid]
    assert locked["locked"] and locked["market_pair"]
    _at(db, ORIGINAL_TEST + TICK)
    active = science.report(db, "benchmark", "7d", "market")
    assert instant(active["plan"]["test_at"]) == EXTENSION_TEST
    assert active["plan"]["question_ids"] == [qid] and active["primary"]["pending"] == 1
    in_flight = [r["question_id"] for r in checkpoints.report(db)["rows"] if r["market_pair"]]

    _at(db, instant("2027-12-27T08:00:00Z"))
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 1
    _at(db, EXTENSION_TEST + TICK)
    original, extension, following = science.report(db, "benchmark", "7d")["annual"]
    assert original["primary"]["pending"] == 1
    audit = extension["independent_tests"]["market"]["quote_audit"]
    assert audit["matched"] == audit["receipts"] == 1
    assert not following["independent_tests"]["market"]["registered"]
    assert not science.report(db, "benchmark", "7d", "market")["registered"]
    assert in_flight == [qid]


def test_next_extension_cannot_enroll_an_already_revealed_event(db):
    first, index = _project(db, "langchain", EXTENSION_TEST - 16 * DAY)
    _issue(db, first, index)
    _negative(db, first, index, EXTENSION_TEST - DAY)
    event = events.question(db, first)[0]["event_id"]
    with db.tx() as t:
        manifest = json.loads(t.scalar("SELECT detail FROM artifacts WHERE kind='panel_protocol'"))
    assert "no prior revealed events" in manifest["exclusions"]

    # Another series opens the successor. The old series still has no new release.
    fresh, control = _project(db, "gradio", EXTENSION_TEST - timedelta(hours=1))
    _issue(db, fresh, control)
    _at(db, EXTENSION_TEST + DAY)
    index.server_at = db.clock()
    retry = discovery.panel_one(db, "tech:langchain", feeds=index)
    if not retry.get("skipped"):
        qid = retry["question_id"]
        _issue(db, qid, index)
        _negative(db, qid, index, EXTENSION_TEST + 16 * DAY)
    _negative(db, fresh, control, EXTENSION_TEST + 17 * DAY)
    _at(db, EXTENSION_TEST + 366 * DAY)
    _, prior, later = science.report(db, "benchmark", "7d")["annual"]
    assert prior["primary"]["oos"]["n"] == 1
    assert instant(prior["as_of"]) == EXTENSION_TEST
    assert later["as_of"] == later["plan"]["test_at"]
    assert later["primary"]["oos"]["n"] == 1 and fresh in later["plan"]["question_ids"]
    with db.tx() as t:
        exposed = {r["id"] for r in t.all("SELECT id FROM questions WHERE event_id=?", [event])}
    tests = (later, later["independent_tests"]["zero_shot"])
    affected = {
        test["plan"]["reference"]: {
            key: test["primary"][key] for key in ("eligible", "disqualified", "substituted")
        }
        for test in tests
        if exposed.intersection(test["plan"]["question_ids"])
    }
    assert not affected
    assert all(event not in test["plan"]["training_event_ids"] for test in tests)
