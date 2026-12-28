"""A signed forecast and the first positive directory receipt straddle midnight UTC."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_reporting_continuity_review as filings
from test_reporting_continuity_review import HOUR, MINUTE, START

from predictor.nextgen import briefing, checkpoints, contracts, events, forecasting, science, views
from predictor.nextgen.common import instant
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import replay

db = filings.db  # Per-test SQLite, no settings, network, search or spending.
MIDNIGHT = START + 12 * HOUR
CAPTURE = MIDNIGHT + MINUTE
SERIES = f"corporate:{filings.CIK}:2.02"


def _issue(db, feeds, qid, *, feed=None):
    client = SimpleNamespace(enabled=False, calls=[])
    return forecasting.issue(db, qid, feeds=feeds, feed=feed, client=client)


@pytest.fixture
def signed(db, monkeypatch):
    # Keep the real overview projections, without consulting archives or model budgets.
    monkeypatch.setattr(views, "archives", lambda db: {})
    monkeypatch.setattr(views, "budget", lambda db: {})
    feeds, qid, _ = filings._enroll(db)
    db.clock = lambda: START + MINUTE
    receipt = _issue(db, feeds, qid)
    assert receipt["probability"] is not None
    return receipt, feeds


def _observe(db, receipt, feeds):
    # The filing is already public at 23:59, but only captured at 00:01.
    feeds.hit = MIDNIGHT - 2 * MINUTE
    db.clock = lambda: CAPTURE
    fresh = feeds.fetch(SERIES)
    result = _issue(db, feeds, receipt["question_id"], feed=fresh)
    assert result["skipped"] and result["reason"] == forecasting.OBSERVED
    return fresh


def test_historical_overview_does_not_date_source_freshness_from_tomorrows_receipt(db, signed):
    receipt, feeds = signed
    reader = Ledger(db.config, clock=lambda: MIDNIGHT - MINUTE)
    original = views.overview(reader, horizon="7d")
    frozen = replay(reader, receipt["freeze_id"])
    fresh = _observe(db, receipt, feeds)
    again = views.overview(reader, horizon="7d")
    detail = views.detail(reader, receipt["question_id"])
    assert fresh.ids[0] not in {item["id"] for item in detail["evidence"]}
    assert replay(db, receipt["freeze_id"], as_of=reader.now()) == frozen
    assert again["metrics"] == original["metrics"]
    assert again["health"]["freshness_hours"] == original["health"]["freshness_hours"]


def test_overview_keeps_one_cutoff_when_the_observation_arrives_during_the_read(db, signed):
    receipt, feeds = signed
    _observe(db, receipt, feeds)
    # At the pause the pair is held, without supplying a scored sample.
    current = science.dashboard(db, "benchmark", "7d")["metrics"]
    (window,) = current["checkpoints"]["windows"]
    assert (window["provisional_pairs"], current["n"], current["coverage"]) == (0, 0, None)
    # The first read is just before the pause. All later clock reads see the commit.
    ticks = iter([CAPTURE - timedelta(microseconds=1)])
    page = views.overview(Ledger(db.config, clock=lambda: next(ticks, CAPTURE)), horizon="7d")
    reader = Ledger(db.config, clock=lambda: instant(page["as_of"]))
    detail = views.detail(reader, receipt["question_id"])
    assert page["events"][0]["questions"][0]["status"] == detail["status"]
    (expected,) = checkpoints.report(reader, "7d")["windows"]
    (actual,) = page["metrics"]["checkpoints"]["windows"]
    assert (actual["held"], actual["provisional_pairs"]) == (
        expected["held"],
        expected["provisional_pairs"],
    )


def test_same_filing_hits_both_windows_before_a_second_poll_of_the_directory(db, signed):
    receipt, feeds = signed
    other = contracts.propose(feeds.fetch(SERIES), now=db.clock(), days=14)
    qid = other.enroll(db, "benchmark")
    assert _issue(db, feeds, qid)["probability"] is not None
    fresh = _observe(db, receipt, feeds)
    assert contracts.observed_in_window(other.rule, fresh)

    reader = Ledger(db.config, clock=lambda: MIDNIGHT - MINUTE)
    (prior,) = checkpoints.report(reader)["windows"]
    assert (prior["pending_events"], prior["provisional_pairs"]) == (1, 2)
    detail = views.detail(db, qid)
    assert any(item["id"] == fresh.ids[0] for item in detail["evidence"])
    (observed,) = checkpoints.report(db)["windows"]

    # Reprocess the very same receipt for the sibling, without another fetch.
    db.clock = lambda: CAPTURE + MINUTE
    question, rule, _ = events.question(db, qid)
    forecasting.pause_on_observation(db, question, rule, fresh, feeds=feeds)
    (confirmed,) = checkpoints.report(db)["windows"]
    assert views.detail(db, qid)["resolution"]["evidence_ids"] == [fresh.ids[0]]
    assert (confirmed["held"], confirmed["provisional_pairs"]) == (2, 0)
    assert (detail["status"], observed["held"], observed["provisional_pairs"]) == ("pending", 2, 0)


def test_digest_marks_the_carried_prediction_as_paused_in_its_own_section(db, signed):
    receipt, feeds = signed
    _observe(db, receipt, feeds)
    with db.tx() as t:
        lines, _ = briefing.render(t, CAPTURE)
    predictions = "\n".join(lines).partition("## 本期有效预测")[2].split("\n## ")[0]
    # A separate alert further down cannot qualify an apparently active percentage.
    if f"{receipt['probability']:.2%}" in predictions:
        labels = ("暂停", "历史概率", "待核验", "已停止出报")
        assert any(label in predictions for label in labels), predictions
