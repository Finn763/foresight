"""Only the independent exchange fixture is used. No model, network or wall clock."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
import test_intraday_observation_review as fixture
from test_intraday_observation_review import DAY, END, HOUR, LAG, START
from test_intraday_observation_review import exchange as exchange

from predictor.nextgen import events, forecasting, intraday, operations, settlement, sources
from predictor.nextgen.common import iso
from predictor.nextgen.db import InvalidLedger


def _marker(db, qid):
    with db.tx() as t:
        rows = t.all("SELECT * FROM artifacts WHERE kind='observed_window'")
        seen = [json.loads(r["detail"]) for r in rows]
        return next((r for r in seen if r["question_id"] == qid), None)


def test_first_positive_needs_no_user_request_and_does_not_poll_a_close(exchange, monkeypatch):
    db, tape = exchange
    touch = fixture._enroll(db)
    close = fixture._enroll(db, measurement="close")
    hits = []

    def fetch(url, params):
        hits.append(params["granularity"])
        return tape.request(url, params)

    monkeypatch.setattr(sources.Feeds, "request", staticmethod(fetch))
    assert forecasting.issue(db, touch)["decision"] == "forecast"
    tape.hours[0] = (99, 106)
    tape.now = START + HOUR - timedelta(microseconds=1)
    operations.watch(db, touch)
    tape.now += LAG
    operations.watch(db, close)
    assert not _marker(db, touch) and 3600 not in hits
    assert operations.watch(db, touch)["skipped"]
    proof = _marker(db, touch)
    assert proof["basis"] == intraday.KIND and proof["hour_end"] == iso(START + HOUR)
    assert proof["checked_at"] == db.now() and hits.count(3600) == 1
    assert not db.integrity()["resolutions"] and not _marker(db, close)
    operations.watch(db, touch)
    assert _marker(db, touch) == proof and hits.count(3600) == 1
    assert db.integrity()["alerts"] == 1


def test_receipt_arrives_after_research_started_but_before_freeze(exchange, monkeypatch):
    db, tape = exchange
    qid = fixture._enroll(db)
    assert forecasting.issue(db, qid)["decision"] == "forecast"
    tape.now = START + HOUR + LAG
    investigate = forecasting.investigate

    def interleaved(*args, **kwargs):
        result = investigate(*args, **kwargs)
        tape.now += HOUR
        tape.hours[1] = (99, 105)
        sources.Feeds(db).fetch("price:BTC-USD:3600")
        return result

    monkeypatch.setattr(forecasting, "investigate", interleaved)
    result = forecasting.issue(db, qid)
    assert result["skipped"] and _marker(db, qid)["hour_end"] == iso(START + 2 * HOUR)
    assert db.integrity()["freezes"] == 1 and not db.integrity()["adjudications"]


def test_an_interrupted_poll_still_binds_the_original_hour_even_if_it_disappears(exchange):
    db, tape = exchange
    qid = fixture._enroll(db)
    tape.now = START + HOUR + LAG
    tape.hours[0] = (99, 110)
    first = sources.Feeds(db).fetch("price:BTC-USD:3600")
    assert not _marker(db, qid)
    tape.hours.clear()
    tape.now += 2 * HOUR
    sources.Feeds(db).fetch("price:BTC-USD:3600")
    operations.watch(db, qid)
    assert _marker(db, qid)["evidence_id"] == first.ids[0]
    tape.now = END + LAG
    outcome = settlement.settle(db, qid)
    assert outcome["status"] == "review" and first.ids[0] in outcome["evidence_ids"]
    assert not db.integrity()["scores"]


@pytest.mark.parametrize("operator", ["le", "gt"])
@pytest.mark.parametrize("ranged", [False, True])
def test_orphaned_exchange_receipt_has_to_be_reconciled_at_settlement(exchange, operator, ranged):
    db, tape = exchange
    qid = fixture._enroll(db, operator, 95 if operator == "le" else 105)
    assert forecasting.issue(db, qid)["decision"] == "forecast"
    tape.hours[1] = (95, 109)
    tape.now = START + 3 * HOUR + LAG
    feed = sources.Feeds(db).fetch("price:BTC-USD:3600", end=START + 3 * HOUR if ranged else None)
    assert not _marker(db, qid)
    tape.now = END + LAG
    result = settlement.settle(db, qid)
    assert result["status"] == "review" and result["outcome"] is None
    assert feed.ids[0] in result["evidence_ids"] and not db.integrity()["scores"]


@pytest.mark.parametrize("price", [(97, 103), (99, 104)])
def test_a_real_trade_outside_the_final_daily_range_is_a_conflict_even_below_threshold(
    exchange, price
):
    db, tape = exchange
    qid = fixture._enroll(db, "gt", 110)
    tape.now = START + 3 * HOUR + LAG
    tape.hours[1] = price
    feed = sources.Feeds(db).fetch("price:BTC-USD:3600")
    assert not _marker(db, qid)
    tape.now = END + LAG
    tape.days[0] = (99, 103)
    result = settlement.settle(db, qid)
    assert result["status"] == "review" and feed.ids[0] in result["evidence_ids"]


@pytest.mark.parametrize("change", ["at", "identity", "receipt", "time", "rows"])
def test_modified_live_projections_never_pause_the_daily_contract(exchange, change):
    db, tape = exchange
    qid = fixture._enroll(db)
    q, rule, _ = events.question(db, qid)
    tape.now = START + HOUR + LAG
    tape.hours[0] = (95, 110)
    feed = sources.Feeds(db).fetch("price:BTC-USD:3600")
    original = _marker(db, qid)
    with db.tx() as t:
        saved = next(intraday.recorded(db, t, rule, db.now()))
        assert saved.hit(rule)
        proof = dict(
            basis=intraday.KIND,
            evidence_id=feed.ids[0],
            checked_at=db.now(),
            hour_end=iso(START + HOUR),
        )
        if change == "at":
            proof["hour_end"] = iso(START + 2 * HOUR)
        elif change == "identity":
            rule = rule.model_copy(update={"subject": "ETH-USD"})
        elif change == "receipt":
            proof["checked_at"] = iso(tape.now + timedelta(seconds=1))
        elif change == "time":
            proof["checked_at"] = iso(START)
        if change != "rows":
            with pytest.raises((ValueError, InvalidLedger)):
                intraday.reopen(db, t, rule, proof, db.now())
    if change == "rows":
        tape.now += HOUR

        class Altered(sources.Feeds):
            def fetch(self, name, *, end=None):
                source = super().fetch(name, end=end)
                return replace(source, rows=[*source.rows[:-1], dict(source.last, high="888")])

        # A fresh ledger is unnecessary: this higher barrier has no prior hit.
        high = rule.model_copy(update={"threshold": rule.threshold + 20})
        with pytest.raises(InvalidLedger):
            intraday.monitor(db, q, high, Altered(db))
    assert original is None and not _marker(db, qid)


def test_later_hour_does_not_replace_an_earlier_valid_daily_hit(exchange):
    db, tape = exchange
    qid = fixture._enroll(db)
    tape.now = START + DAY + 6 * HOUR
    tape.hours[26] = (99, 110)
    tape.days = {0: (99, 106), 1: (99, 111)}
    sources.Feeds(db).fetch("price:BTC-USD:3600")
    tape.now = END + LAG
    result = settlement.settle(db, qid)
    assert result["status"] == "verified" and result["outcome"] == 1
    with db.tx() as t:
        assert t.scalar("SELECT observed_at FROM resolutions") == iso(START)


def test_exchange_can_prepend_complete_older_hours_to_a_range(exchange, monkeypatch):
    db, tape = exchange
    qid = fixture._enroll(db)
    tape.now = START + 3 * HOUR + LAG
    tape.hours[1] = (99, 109)

    def extended(url, params):
        reply = tape.request(url, params)
        rows = reply.json()
        for index in range(-49, -297, -1):
            at = int((START + index * HOUR).timestamp())
            rows.append([at, 99, 101, 100, 100, 1])
        return sources.Response(
            url=reply.url,
            data=json.dumps(rows).encode(),
            fetched_at=reply.fetched_at,
            server_at=reply.server_at,
        )

    with monkeypatch.context() as m:
        m.setattr(sources.Feeds, "request", staticmethod(extended))
        actual = sources.Feeds(db).fetch("price:BTC-USD:3600", end=START + 3 * HOUR)
    assert len(actual.rows) == 299
    operations.watch(db, qid)
    assert _marker(db, qid)["evidence_id"] == actual.ids[0]


def test_missing_official_clock_cannot_prove_a_hit(exchange, monkeypatch):
    db, tape = exchange
    qid = fixture._enroll(db)
    tape.hours[0] = (99, 109)
    tape.now = START + 2 * HOUR + LAG

    def missing_time(url, params):
        response = tape.request(url, params)
        return replace(response, server_at=None) if params["granularity"] == 3600 else response

    monkeypatch.setattr(sources.Feeds, "request", staticmethod(missing_time))
    with pytest.raises((InvalidLedger, sources.DataError)):
        operations.watch(db, qid)
    assert not _marker(db, qid) and not db.integrity()["scores"]
