"""A prior official check can require a pause even when no new study is due."""

import json

import pytest
import test_reliability_review as packages
import test_reporting_continuity_review as filings
from test_early_observation import _observed
from test_reporting_continuity_review import HOUR, MINUTE, START

from predictor.nextgen import contracts, forecasting, operations, sources
from predictor.nextgen.common import dumps, key
from predictor.nextgen.evidence import EvidenceStore

db, index = filings.db, packages.index
SEC = f"corporate:{filings.CIK}:2.02"


def _new_check(db, feeds):
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    return feeds.fetch(SEC).ids[0]


def _stop(*args, **kwargs):
    pytest.fail("reconciliation must not fetch sources, call a model, or score a label")


def test_primary_adopts_receipts_once_without_requiring_a_due_study(db, monkeypatch):
    feeds, qid, _ = filings._enroll(db)
    forecasting.issue(db, qid, feeds=feeds)
    before = db.integrity()
    hit = _new_check(db, feeds)
    assert not _observed(db, qid)
    monkeypatch.setattr(sources.Feeds, "fetch", _stop)
    monkeypatch.setattr(forecasting, "investigate", _stop)
    with monkeypatch.context() as urgent:
        urgent.setattr(EvidenceStore, "body", _stop)
        operations.schedule(db, new=False, urgent=True)
        assert not _observed(db, qid)
    for _ in range(2):
        operations.schedule(db, new=False)
        assert _observed(db, qid)["evidence_id"] == hit
    after = db.integrity()
    for table in ("forecasts", "research", "readings", "resolutions", "adjudications", "scores"):
        assert after[table] == before[table]
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM alerts WHERE question_id=?", [qid]) == 1
        assert not any(
            json.loads(row["payload"]).get("qid") == qid
            for row in t.all(
                "SELECT payload FROM jobs WHERE kind IN ('research','refresh','watch')"
            )
        )


def test_observed_aliases_have_independent_markers_and_consume_no_research_slot(
    db, index, monkeypatch
):
    db.clock = lambda: packages.START
    feeds = sources.Feeds(db, settings=object())
    ids = []
    for name in ("scope-test", "scope_test", "scopetest"):
        proposal = contracts.propose(feeds.fetch("tech:" + name), now=db.clock(), days=7)
        ids.append(proposal.enroll(db, "benchmark"))
    index.releases.append(packages.START + MINUTE)
    db.clock = lambda: packages.START + HOUR
    hit = feeds.fetch("tech:scope..test").ids[0]
    monkeypatch.setattr(sources.Feeds, "fetch", _stop)
    operations.schedule(db, new=False)
    for qid in ids[:2]:
        assert _observed(db, qid)["evidence_id"] == hit
    assert not _observed(db, ids[2])
    with db.tx() as t:
        assert t.all("SELECT payload FROM jobs WHERE kind='research'") == [
            {"payload": dumps({"qid": ids[2], "reason": "首次研究"})}
        ]


def test_lost_object_raises_one_actionable_alert_without_disabling_scheduler(db, monkeypatch):
    feeds, qid, _ = filings._enroll(db)
    hit = _new_check(db, feeds)
    with monkeypatch.context() as injury:

        def unreadable(store, doc):
            assert doc["id"] == hit
            raise FileNotFoundError("private-file-path")

        injury.setattr(EvidenceStore, "body", unreadable)
        for _ in range(2):
            operations.schedule(db, new=False)
        assert not _observed(db, qid)
        with db.tx() as t:
            rows = t.all("SELECT level,detail FROM alerts WHERE question_id=?", [qid])
            assert len(rows) == 1 and rows[0]["level"] == "important"
            assert hit in rows[0]["detail"] and "private-file-path" not in dumps(rows)
            assert t.scalar("SELECT count(*) FROM jobs WHERE kind='backup'") == 1
    operations.schedule(db, new=False)
    assert _observed(db, qid)["evidence_id"] == hit
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM alerts WHERE question_id=?", [qid]) == 2


def test_queued_watch_uses_a_committed_hold_even_if_source_is_offline(db, monkeypatch):
    feeds, qid, _ = filings._enroll(db)
    hit = _new_check(db, feeds)
    fresh = feeds.fetch(SEC)
    assert tuple(fresh.ids) == (hit,)
    result = forecasting.issue(db, qid, feeds=feeds, feed=fresh)
    assert result["skipped"] and _observed(db, qid)
    monkeypatch.setattr(sources.Feeds, "fetch", _stop)
    monkeypatch.setattr(operations, "Feeds", _stop)
    with db.tx() as t:
        assert t.scalar("SELECT 1 FROM artifacts WHERE id=?", [key("observed", qid)])
    assert operations.watch(db, qid)["skipped"]


def test_a_missed_preclosure_receipt_does_not_fake_an_earlier_pause(db):
    feeds, qid, end = filings._enroll(db)
    _new_check(db, feeds)
    db.clock = lambda: end + 2 * HOUR
    operations.schedule(db, new=False)
    assert not _observed(db, qid)
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM jobs WHERE kind='resolve'") == 1
