"""One checked official snapshot can stop several independently registered forecasts."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
import test_intraday_observation_review as market
import test_reporting_continuity_review as filings
from test_intraday_observation_review import exchange as exchange
from test_observation_asof_review import SERIES, _issue
from test_reporting_continuity_review import DAY, HOUR, MINUTE, START

from predictor.nextgen import (
    contracts,
    events,
    forecasting,
    intraday,
    operations,
    settlement,
    sources,
)
from predictor.nextgen.common import dumps, iso, key
from predictor.nextgen.db import InvalidLedger, Tx

db = filings.db


def _markers(db):
    with db.tx() as t:
        rows = t.all("SELECT * FROM artifacts WHERE kind='observed_window'")
    details = [json.loads(row["detail"]) for row in rows]
    return {d["question_id"]: d for d in details}


def _pause(db, qid, feed, **kwargs):
    q, rule, _ = events.question(db, qid)
    return forecasting.pause_on_observation(db, q, rule, feed, **kwargs)


def test_one_check_across_cohorts_honors_registration_and_each_deadline(db, monkeypatch):
    feeds, first, _ = filings._enroll(db)
    seed = feeds.fetch(SERIES)
    proposal = contracts.propose(seed, now=START, days=6)
    user = proposal.enroll(db, "user")
    other = contracts.propose(seed, now=START, days=7).enroll(db, "autonomous")
    replace(contracts.propose(seed, now=START, days=8), deadline=START + HOUR).enroll(db)
    distant = contracts.propose(seed, now=START, days=14)
    future = distant.rule.model_copy(update={"window_start": START + 11 * DAY})
    replace(distant, rule=future).enroll(db)
    later = contracts.propose(seed, now=START, days=9)
    feeds.hit = proposal.rule.window_start
    db.clock = lambda: START + HOUR
    fresh = feeds.fetch(SERIES)
    db.clock = lambda: START + HOUR + MINUTE
    later.enroll(db)
    monkeypatch.setattr(feeds, "fetch", lambda *a: pytest.fail("duplicate directory poll"))
    before = db.integrity()
    result = _issue(db, feeds, first, feed=fresh)
    assert result["question_id"] == first and result["skipped"]
    assert _markers(db) == {
        qid: dict(
            question_id=qid,
            rule_hash=events.question(db, qid)[0]["rule_hash"],
            evidence_id=fresh.ids[0],
        )
        for qid in (first, user, other)
    }
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM timeline WHERE kind='observed'") == 3
        assert t.scalar("SELECT count(*) FROM alerts WHERE created_at=?", [db.now()]) == 3
    after = db.integrity()
    for table in ("research", "forecasts", "freezes", "adjudications", "resolutions", "scores"):
        assert after[table] == before[table]
    assert _pause(db, user, fresh, feeds=feeds)["new"] is False
    assert db.integrity() == after


def test_missed_window_can_still_report_a_hit_for_another_question(db):
    feeds, early, _ = filings._enroll(db)
    db.clock = lambda: START + 2 * HOUR
    future = contracts.propose(feeds.fetch(SERIES), now=db.clock(), days=4).enroll(db)
    feeds.hit = START + HOUR
    fresh = feeds.fetch(SERIES)
    assert _pause(db, future, fresh, feeds=feeds) is None
    assert set(_markers(db)) == {early}


def test_deadline_crossed_while_waiting_for_the_writer_still_stops_other_windows(db):
    feeds, long, _ = filings._enroll(db)
    short = contracts.propose(feeds.fetch(SERIES), now=START, days=1)
    first = replace(short, deadline=START + HOUR).enroll(db)
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR - MINUTE
    fresh = feeds.fetch(SERIES)

    def delayed_lease(t):
        db.clock = lambda: START + HOUR

    result = _pause(db, first, fresh, lease=delayed_lease)
    assert result["skipped"] and result["question_id"] == first and "已到" in result["reason"]
    assert set(_markers(db)) == {long}


def test_parallel_receipt_processing_only_notifies_once_per_question(db):
    feeds, first, _ = filings._enroll(db)
    second = contracts.propose(feeds.fetch(SERIES), now=START, days=12).enroll(db)
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    fresh = feeds.fetch(SERIES)
    ready = Barrier(2)

    def run(qid):
        ready.wait(timeout=10)
        return _pause(db, qid, fresh, feeds=feeds)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, [first, second]))
    assert [r["question_id"] for r in results if r["skipped"]] == [first, second]
    assert sum(r["new"] for r in results) == 1
    assert set(_markers(db)) == {first, second}
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM alerts") == 2
        assert t.scalar("SELECT COUNT(*) FROM timeline WHERE kind='observed'") == 2
        assert t.scalar("SELECT COUNT(*) FROM signals") <= 1


def test_interrupted_second_pause_rolls_back_the_whole_receipt(db, monkeypatch):
    feeds, first, _ = filings._enroll(db)
    second = contracts.propose(feeds.fetch(SERIES), now=START, days=12).enroll(db)
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    fresh = feeds.fetch(SERIES)
    before = db.integrity()
    insert = Tx.insert

    def interrupt(t, table, **fields):
        if table == "alerts" and fields["question_id"] == second:
            assert t.scalar("SELECT COUNT(*) FROM alerts") == 1
            raise RuntimeError("interrupted")
        return insert(t, table, **fields)

    monkeypatch.setattr(Tx, "insert", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        _pause(db, first, fresh)
    assert not _markers(db) and db.integrity() == before


def test_terminal_question_cannot_be_paused_by_a_reader_with_an_earlier_clock(db):
    feeds, first, _ = filings._enroll(db)
    short = contracts.propose(feeds.fetch(SERIES), now=START, days=1)
    done = short.enroll(db)
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    fresh = feeds.fetch(SERIES)
    db.clock = lambda: START + 4 * DAY
    assert settlement.settle(db, done, feeds=feeds)["status"] == "verified"
    db.clock = lambda: fresh.fetched_at
    assert _pause(db, first, fresh, feeds=feeds)["skipped"]
    assert set(_markers(db)) == {first}


def test_concurrent_sibling_watch_prevents_a_second_freeze(db, monkeypatch):
    feeds, first, _ = filings._enroll(db)
    sibling = contracts.propose(feeds.fetch(SERIES), now=START, days=8).enroll(db)
    original = forecasting.investigate

    def interleaved(*args, **kwargs):
        original(*args, **kwargs)
        db.clock = lambda: START + 3 * MINUTE
        feeds.hit = START + 2 * MINUTE
        _pause(db, first, feeds.fetch(SERIES), feeds=feeds)

    monkeypatch.setattr(forecasting, "investigate", interleaved)
    with pytest.raises(ValueError, match=forecasting.OBSERVED):
        _issue(db, feeds, sibling)
    assert set(_markers(db)) == {first, sibling}
    assert not db.integrity()["freezes"]


@pytest.mark.parametrize(
    "change", ["rows", "unchecked", "rule", "question", "channel", "entity", "expired", "future"]
)
def test_unbound_observations_cannot_pause_any_question(db, change):
    feeds, first, _ = filings._enroll(db)
    sibling = contracts.propose(feeds.fetch(SERIES), now=START, days=5).enroll(db)
    q, rule, _ = events.question(db, first)
    db.clock = lambda: START + HOUR
    feeds.hit = START + MINUTE
    fresh = feeds.fetch(SERIES)
    if change == "rows":
        fresh = replace(fresh, rows=[dict(at=iso(db.clock()))])
    elif change == "unchecked":
        fresh = replace(fresh, fetched_at=db.clock() - MINUTE)
    elif change == "rule":
        rule = rule.model_copy(update={"window_start": START})
    elif change == "question":
        q = dict(q, id=sibling)
    elif change == "entity":
        fresh = replace(fresh, entity=replace(fresh.entity, external_id="0000000002"))
    elif change == "expired":
        db.clock = lambda: fresh.fetched_at + 21 * MINUTE
    elif change == "future":
        db.clock = lambda: fresh.fetched_at - MINUTE
    else:
        # Both item projections use the same CIK directory URL and check time.
        other = feeds.fetch(SERIES.replace("2.02", "1.01"))
        fresh = replace(fresh, evidence=[*other.evidence, *fresh.evidence])
    with pytest.raises((InvalidLedger, ValueError)):
        forecasting.pause_on_observation(db, q, rule, fresh, feeds=feeds)
    assert not _markers(db) and not db.integrity()["alerts"]


def test_rows_cannot_be_substituted_between_check_and_commit(db):
    feeds, first, _ = filings._enroll(db)
    contracts.propose(feeds.fetch(SERIES), now=START, days=5).enroll(db)
    db.clock = lambda: START + HOUR
    fresh = feeds.fetch(SERIES)

    def substitute(t):
        fresh.rows.append(dict(at=db.now()))

    with pytest.raises((InvalidLedger, ValueError)):
        _pause(db, first, fresh, lease=substitute)
    assert not _markers(db)


def test_two_item_channels_at_the_same_official_url_are_not_interchangeable(db):
    class BothItems(filings.Filings):
        def request(self, url, params=None):
            response = super().request(url, params)
            payload = response.json()
            recent = payload["filings"]["recent"]
            recent["items"] = ["1.01,2.02"] * len(recent["items"])
            return replace(response, data=dumps(payload).encode())

    feeds, first, _ = filings._enroll(db, feeds=BothItems(db))
    sibling = contracts.propose(feeds.fetch(SERIES), now=START, days=11).enroll(db)
    other = SERIES.replace("2.02", "1.01")
    contracts.propose(feeds.fetch(other), now=START, days=11).enroll(db)
    db.clock = lambda: START + HOUR
    feeds.hit = START + MINUTE
    correct, wrong = feeds.fetch(SERIES), feeds.fetch(other)
    assert correct.source == wrong.source
    forged = replace(correct, rows=wrong.rows, evidence=wrong.evidence)
    with pytest.raises((InvalidLedger, ValueError)):
        _pause(db, first, forged)
    assert not _markers(db)
    _pause(db, first, correct)
    assert set(_markers(db)) == {first, sibling}


def _price(db, *, step=86400, pair="BTC-USD", days=2, measurement="touch", **kwargs):
    return contracts.propose(
        sources.Feeds(db).fetch(f"price:{pair}:{step}"),
        now=db.clock(),
        measurement=measurement,
        until=market.START + days * DAY,
        **kwargs,
    )


@pytest.mark.parametrize("primary_hit", [True, False])
def test_each_threshold_period_and_measurement_uses_its_own_rule(exchange, primary_hit):
    db, tape = exchange
    high = _price(db, step=3600, operator="ge", threshold=105)
    first = high.enroll(db)
    strict = _price(db, step=3600, operator="gt", threshold=105).enroll(db)
    low = _price(db, step=3600, operator="le", threshold=95, days=3).enroll(db, "user")
    _price(db, step=3600, threshold=99, measurement="close").enroll(db)
    _price(db, step=3600, threshold=104, pair="ETH-USD").enroll(db)
    _price(db, threshold=104).enroll(db)
    for i, fields in enumerate(
        (
            dict(period="other"),
            dict(region="US"),
            dict(exceptions=("other",)),
            dict(metric="BTC-USD 86400s"),
            dict(source="https://example.org/candles"),
            dict(window_start=market.START + HOUR),
            dict(window_start=market.START + MINUTE),
        )
    ):
        rule = high.rule.model_copy(update=dict(fields, window_end=market.END + (i + 1) * HOUR))
        replace(high, rule=rule).enroll(db)
    tape.hours[0] = (95, 105)
    tape.now = market.START + 2 * HOUR + market.LAG
    feed = sources.Feeds(db).fetch("price:BTC-USD:3600")
    result = _pause(db, first if primary_hit else strict, feed)
    assert bool(result) == primary_hit
    assert set(_markers(db)) == {first, low}
    assert all(d["evidence_id"] == feed.ids[0] for d in _markers(db).values())


@pytest.mark.parametrize("entry", ["watch", "freeze", "miss"])
def test_one_hourly_receipt_records_each_daily_questions_first_hit(exchange, monkeypatch, entry):
    db, tape = exchange
    first = market._enroll(db)
    higher = _price(db, operator="ge", threshold=108, days=3).enroll(db)
    missed = market._enroll(db, "gt", 108)
    market._enroll(db, "ge", 105, "close")
    tape.now = market.START + 2 * HOUR + market.LAG
    tape.hours = {0: (99, 105), 1: (99, 108)}
    requests = []

    def request(url, params):
        requests.append(params["granularity"])
        return tape.request(url, params)

    monkeypatch.setattr(sources.Feeds, "request", staticmethod(request))
    if entry == "freeze":
        tape.now = market.START + HOUR - MINUTE
        original = forecasting.investigate

        def interleaved(*args, **kwargs):
            original(*args, **kwargs)
            tape.now = market.START + 2 * HOUR + market.LAG
            sources.Feeds(db).fetch("price:BTC-USD:3600")

        monkeypatch.setattr(forecasting, "investigate", interleaved)
        assert forecasting.issue(db, first)["skipped"]
    else:
        operations.watch(db, missed if entry == "miss" else first)
    assert requests.count(3600) == 1
    markers = _markers(db)
    assert set(markers) == {first, higher}
    assert markers[first]["evidence_id"] == markers[higher]["evidence_id"]
    for qid, hours in ((first, 1), (higher, 2)):
        marker = markers[qid]
        assert marker["hour_end"] == iso(market.START + hours * HOUR)
        rule = events.question(db, qid)[1]
        with db.tx() as t:
            assert intraday.reopen(db, t, rule, marker, db.now()).hit(rule)
            assert t.scalar("SELECT 1 FROM artifacts WHERE id=?", [key("observed", qid)])
    assert not db.integrity()["freezes"] and not db.integrity()["scores"]
