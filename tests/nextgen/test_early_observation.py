"""Observing a terminal fact closes issuance, without creating a truth or a refusal."""

import json
from datetime import timedelta

import pytest
import test_reliability_review as fixtures
from test_reliability_review import START, _claim, _scalar

from predictor.nextgen import (
    contracts,
    events,
    forecasting,
    jobs,
    operations,
    settlement,
    sources,
    views,
)
from predictor.nextgen.common import dumps, iso, key

db, index, qid = fixtures.db, fixtures.index, fixtures.qid


def _observed(db, qid):
    with db.tx() as t:
        data = t.scalar(
            "SELECT detail FROM artifacts WHERE id=? AND kind='observed_window'",
            [key("observed", qid)],
        )
    return json.loads(data) if data else None


@pytest.mark.parametrize("initial", [False, True])
def test_a_refresh_may_itself_find_the_first_publication(db, qid, index, initial):
    if not initial:
        forecasting.issue(db, qid, token="early")
    before = db.integrity()
    index.releases.append(START + timedelta(minutes=10))
    db.clock = lambda: START + timedelta(hours=1)
    task = _claim(db, "research" if initial else "refresh", {"qid": qid, "reason": "定时检查"})
    assert jobs.worker(db, task["id"], task["lease"]) == 0
    assert _scalar(db, "SELECT status FROM jobs WHERE id=?", task["id"]) == "skipped"
    seen = _observed(db, qid)
    assert seen["rule_hash"] == events.question(db, qid)[0]["rule_hash"]
    assert seen["evidence_id"] and seen["question_id"] == qid
    current = views.detail(db, qid)
    assert current["status"] == "pending" and current["outcome"] is None
    assert current["resolution"]["evidence_ids"] == [seen["evidence_id"]]
    assert "独立" in current["resolution"]["reason"]
    for table in ("freezes", "forecasts", "research", "adjudications", "resolutions", "scores"):
        assert db.integrity()[table] == before[table]
    assert _scalar(db, "SELECT COUNT(*) FROM alerts WHERE question_id=?", qid) == 1
    # Neither a cache that loses the positive entry nor a manual user action can reopen the question.
    index.releases.pop()
    with pytest.raises(ValueError, match="独立"):
        forecasting.issue(db, qid, manual=True, token="forbidden")
    assert _scalar(db, "SELECT COUNT(*) FROM alerts WHERE question_id=?", qid) == 1
    db.clock = lambda: START + timedelta(hours=8)
    operations.schedule(db, new=False)
    assert not _scalar(
        db,
        "SELECT COUNT(*) FROM jobs WHERE kind IN ('research','refresh','watch') AND status='queued'",
    )
    assert jobs.progress(db)["details"]["missing_studies"] == 0
    # A reappearing version with a different first-publication clock requires review.
    index.releases.append(START + timedelta(minutes=11))
    rule = events.question(db, qid)[1]
    db.clock = lambda: rule.window_end + timedelta(days=3)
    checked = settlement.settle(db, qid)
    assert checked["status"] == "review" and checked["outcome"] is None
    assert not db.integrity()["scores"]


def test_pypi_withdrawal_before_close_uses_first_complete_post_window_snapshot(db, qid, index):
    forecasting.issue(db, qid)
    index.releases.append(START + timedelta(minutes=10))
    db.clock = lambda: START + timedelta(hours=1)
    operations.watch(db, qid)
    assert _observed(db, qid)
    index.releases.pop()
    rule = events.question(db, qid)[1]
    db.clock = lambda: rule.window_end + timedelta(days=3)
    result = settlement.settle(db, qid)
    assert result["status"] == "verified" and result["outcome"] == 0


def test_watch_during_model_work_fences_inflight_freeze(db, qid, index, monkeypatch):
    forecasting.issue(db, qid, token="early")
    db.clock = lambda: START + timedelta(hours=1)
    original = forecasting.investigate

    def race(*args, **kw):
        original(*args, **kw)
        index.releases.append(START + timedelta(minutes=61))
        db.clock = lambda: START + timedelta(minutes=62)
        operations.watch(db, qid)

    monkeypatch.setattr(forecasting, "investigate", race)
    with pytest.raises(ValueError, match="独立"):
        forecasting.issue(db, qid, token="competing")
    assert db.integrity()["freezes"] == 1
    assert _observed(db, qid) and not db.integrity()["resolutions"]


def _candles(monkeypatch, hit):
    first = int(START.timestamp())

    def request(feeds, url, params=None):
        rows = []
        end = int(feeds.db.clock().timestamp())
        for i in range(-150, 25):
            at = first + i * 3600
            if at + 3600 > end:
                continue
            low, high = (95, 105) if i == hit else (99, 101)
            rows.append([at, low, high, 100, 100 + (i % 3 - 1) / 2, 100])
        return sources.Response(url, dumps(rows).encode(), feeds.db.clock(), feeds.db.clock())

    monkeypatch.setattr(sources.Feeds, "request", request)


@pytest.mark.parametrize(
    "operator,threshold,hit,stop",
    [
        ("ge", "105", 1, True),
        ("gt", "105", 1, False),
        ("le", "95", 1, True),
        ("lt", "95", 1, False),
        ("gt", "104.99", 1, True),
        ("lt", "95.01", 1, True),
        ("ge", "105", 0, False),
        ("le", "95", 0, False),
    ],
)
def test_touch_extremes_are_monitored_even_when_the_close_does_not_move(
    db, monkeypatch, operator, threshold, hit, stop
):
    _candles(monkeypatch, hit)
    feed = sources.Feeds(db).fetch("price:BTC-USD:3600")
    barrier = contracts.propose(
        feed, now=db.clock(), steps=8, measurement="touch", operator=operator, threshold=threshold
    )
    adjacent = contracts.propose(
        feed, now=db.clock(), steps=8, measurement="close", threshold=threshold
    )
    a = barrier.enroll(db, "user")
    b = adjacent.enroll(db, "user")
    for q in (a, b):
        assert forecasting.issue(db, q)["decision"] == "forecast"
    db.clock = lambda: START + timedelta(hours=3, minutes=3)
    check = operations.watch(db, a)
    assert bool(_observed(db, a)) is stop
    if stop:
        assert b in check["affected"] and a not in check["affected"]
        assert views.detail(db, a)["status"] == "pending"
        assert _scalar(db, "SELECT COUNT(*) FROM alerts WHERE question_id=?", a) == 1
        operations.watch(db, a)
        assert _scalar(db, "SELECT COUNT(*) FROM alerts WHERE question_id=?", a) == 1
    assert views.detail(db, b)["status"] == "open" and not _observed(db, b)
    assert not db.integrity()["scores"] and not db.integrity()["resolutions"]
    db.clock = lambda: START + timedelta(hours=8, minutes=3)
    outcome = settlement.settle(db, a)
    assert outcome["status"] == "verified" and outcome["outcome"] == int(stop)


def test_unbound_or_future_rows_cannot_pause_issuance(db, qid, index, monkeypatch):
    from dataclasses import replace

    forecasting.issue(db, qid)
    db.clock = lambda: START + timedelta(hours=1)
    matching = sources.Feeds(db).fetch("tech:reviewlib")
    wrong = replace(matching, rows=[*matching.rows, dict(at=iso(db.clock()))])
    for bad in (
        wrong,
        replace(wrong, metric="another"),
        replace(wrong, fetched_at=db.clock() + timedelta(seconds=1)),
    ):
        with monkeypatch.context() as m:
            m.setattr(sources.Feeds, "fetch", lambda *a: bad)
            with pytest.raises((ValueError, RuntimeError)):
                operations.watch(db, qid)
            assert not _observed(db, qid)
