"""Changes in retained facts versus rechecks of the same underlying observation."""

import json
from dataclasses import replace
from datetime import date, timedelta

import pytest
import test_reliability_review as fixtures
from test_reliability_review import START

from predictor.nextgen import contracts, events, forecasting, operations, sources
from predictor.nextgen.common import dumps, iso

db, index, qid = fixtures.db, fixtures.index, fixtures.qid


def _watch(db, qid, feed, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(sources.Feeds, "fetch", lambda *_: feed)
        return operations.watch(db, qid)


def test_more_verification_of_unchanged_release_is_archived_without_rerunning_model(
    db, qid, index, monkeypatch
):
    fetch = sources.Feeds(db)
    feed = fetch.fetch("tech:reviewlib")
    original = feed.evidence[0]
    # The earlier parser persisted exactly the same dated facts without file receipts.
    doc = fetch.facts(
        sources.Response(feed.source, b"", db.clock(), db.clock()),
        title=original["title"],
        summary=original["summary"],
        published_at=sources.instant(original["published_at"]),
        payload=feed.rows,
    )
    assert doc["id"] != original["id"] and doc["digest"] == original["digest"]
    first = forecasting.issue(db, qid, feed=replace(feed, evidence=[doc]))
    assert first["decision"] == "forecast"
    db.clock = lambda: START + timedelta(hours=1)
    fresh = fetch.fetch("tech:reviewlib")
    assert fresh.ids != [doc["id"]]
    result = _watch(db, qid, fresh, monkeypatch)
    assert not result["affected"] and not db.integrity()["signals"]
    assert result["new"] and result["receipt_only"] == fresh.ids
    assert not operations.watch(db, qid)["new"]
    with db.tx() as tx:
        assert tx.scalar("SELECT count(*) FROM timeline WHERE evidence_id=?", fresh.ids)
    index.releases[0] -= timedelta(minutes=1)
    revised = operations.watch(db, qid)
    assert revised["affected"] == [qid]
    assert not operations.watch(db, qid)["affected"]


def _gas(db, *, fix=False, reference=False):
    fetch = sources.Feeds(db)
    week = date(2026, 11, 20)
    rows = []
    for i in reversed(range(279)):
        period = (week - timedelta(weeks=i)).isoformat()
        rows.append(dict(at=iso(sources._day(period)), period=period, value=3000 + i % 11))
    if fix:
        rows[-53]["value"] += 2
    at = sources.gas_release(week)
    values = [
        (
            "wngsr.json",
            dict(period=week.isoformat(), value=3000, revised=False, released_at=iso(at)),
        ),
        (
            "wngsr.csv",
            dict(period=week.isoformat(), value=3000, next_release_date="December 3, 2026"),
        ),
        ("ngshistory.xls", rows),
    ]
    docs = [
        fetch.facts(
            sources.Response(sources.GAS + file, b"", db.clock(), db.clock()),
            title=file,
            summary="工作气量 " + file,
            published_at=at if i < 2 else None,
            payload=payload,
            cites=(sources.GAS + "wngsr.csv",) if i == 0 and reference else (),
        )
        for i, (file, payload) in enumerate(values)
    ]
    return sources.Feed(
        "supply:gas",
        "supply",
        events.Identity("eia", "gas", "天然气"),
        "地下工作气量",
        "working_gas_lower48",
        "Bcf",
        sources.GAS + "wngsr.json",
        rows,
        docs,
        db.clock(),
        next_release=sources.gas_release(week + timedelta(weeks=1)),
    )


def test_history_change_alone_triggers_but_added_citation_does_not(db, monkeypatch):
    feed = _gas(db)
    qid = contracts.propose(feed, now=db.clock()).enroll(db, "benchmark")
    assert forecasting.issue(db, qid, feed=feed)["decision"] == "forecast"
    db.clock = lambda: START + timedelta(hours=1)
    reference = _gas(db, reference=True)
    assert reference.ids[0] != feed.ids[0]
    assert not _watch(db, qid, reference, monkeypatch)["affected"]
    db.clock = lambda: START + timedelta(hours=2)
    new = _gas(db, fix=True, reference=True)
    assert new.ids[:2] == reference.ids[:2] and new.ids[2] != reference.ids[2]
    result = _watch(db, qid, new, monkeypatch)
    assert result["affected"] == [qid]
    assert result["changed_evidence"] == new.ids[2:]
    assert not _watch(db, qid, new, monkeypatch)["affected"]
    with db.tx() as tx:
        assert tx.scalar("SELECT evidence_id FROM signals WHERE question_id=?", [qid]) == new.ids[2]
        assert tx.scalar("SELECT count(*) FROM timeline WHERE evidence_id=?", [new.ids[2]]) == 1
    operations.schedule(db, new=False)
    with db.tx() as tx:
        task = tx.one("SELECT * FROM jobs WHERE kind='refresh'")
        assert len(json.loads(task["payload"])["signals"]) == 1


def _bars(db, monkeypatch, start_value, latest, *, revision=False):
    def request(feeds, url, params=None):
        bars = []
        for i in range(-151, 1):
            when = int(START.timestamp()) + i * 3600
            if when + 3600 > db.clock().timestamp():
                break
            value = latest if i == 0 else start_value if i == -1 else 100 + (i % 3 - 1) / 2
            if revision and i == -30:
                value += 0.25
            bars.append([when, 95, 105, 100, value, 100])
        return sources.Response(url, dumps(bars).encode(), db.clock(), db.clock())

    monkeypatch.setattr(sources.Feeds, "request", request)
    return sources.Feeds(db).fetch("price:BTC-USD:3600")


@pytest.mark.parametrize(
    "operator,previous,current,changed",
    [
        ("ge", 99.9, 100, True),
        ("lt", 99.9, 100, True),
        ("eq", 99.9, 100, True),
        ("gt", 100, 100.1, True),
        ("le", 100, 100.1, True),
        ("ge", 100, 100.1, False),
        ("lt", 100, 100.1, False),
        ("eq", 99.9, 100.1, False),
        ("le", 100, 98.5, True),
        ("ge", 100, 101.5, True),
        ("ge", 100, 101.49, False),
    ],
)
def test_change_trigger_respects_frozen_operator_and_decimal_boundary(
    db, monkeypatch, operator, previous, current, changed
):
    feed = _bars(db, monkeypatch, previous, current)
    qid = contracts.propose(
        feed, now=db.clock(), operator=operator, threshold=100, steps=10
    ).enroll(db, "benchmark")
    assert forecasting.issue(db, qid, feed=feed)["decision"] == "forecast"
    db.clock = lambda: START + timedelta(hours=1, minutes=1)
    result = operations.watch(db, qid)
    assert bool(result["affected"]) == changed
    assert not db.integrity()["resolutions"]


def test_same_close_revised_history_is_not_a_small_market_move(db, monkeypatch):
    feed = _bars(db, monkeypatch, 100, 100)
    qid = contracts.propose(feed, now=db.clock(), steps=10).enroll(db, "benchmark")
    assert forecasting.issue(db, qid, feed=feed)["decision"] == "forecast"
    db.clock = lambda: START + timedelta(minutes=1)
    revised = _bars(db, monkeypatch, 100, 100, revision=True)
    assert feed.last == revised.last and feed.ids != revised.ids
    assert operations.watch(db, qid)["affected"] == [qid]
