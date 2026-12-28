"""A completed calendar job does not contain contracts registered later that day."""

from datetime import timedelta

import pytest
import test_calendar_crosscheck as cc

from predictor.nextgen import calendar_crosscheck, jobs, presentation, views
from predictor.nextgen.common import iso
from predictor.nextgen.db import InvalidLedger, Ledger


@pytest.fixture
def active(tmp_path):
    config = cc.Isolated.model_construct(
        home=tmp_path, model_enabled=False, provider="none", daily_cny=0, monthly_cny=0
    )
    db = Ledger(config, clock=lambda: cc.NOW)
    assert not db.pg and db.init()
    cc.register(db)
    source = cc.Fred(db)
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="calendar_check", payload={}, token="daily", now=db.now())
    task = jobs.claim(db, jid=jid)
    report = calendar_crosscheck.reconcile(db, feeds=source.feeds)
    assert report["checked"] == report["unknown"] == 1
    assert jobs.finish(db, task, result=report) == "done"
    return db, source


def test_new_questions_are_counted_against_the_last_evidence_without_a_new_request(active):
    db, source = active
    db.clock = lambda: cc.NOW + cc.MINUTE
    cc.register(db, "CPI_MOM", day=cc.CPI)
    cc.register(db, "PAYEMS_CHANGE")
    before = db.integrity(), len(source.calls)
    status = calendar_crosscheck.status(db)
    assert status["unknown"] == 3
    for current in (jobs.progress(db), views.status(db), views.overview(db)["health"]):
        detail = current["details"]
        assert detail["calendar_unknown"] == detail["calendar_checked"] == 3
        assert detail["calendar_last_job_checked"] == 1
        assert detail["calendar_source_at"] == iso(cc.NOW)
        assert detail["calendar_crosscheck_errors"] == 0
        text = presentation.grounded_answer(["health"], [dict(result=current)], "")
        assert "3 项" in text
    prior = views.overview(Ledger(db.config, clock=lambda: cc.NOW))["health"]
    assert prior["details"]["calendar_unknown"] == 1
    assert (db.integrity(), len(source.calls)) == before


def test_stale_or_corrupt_calendar_evidence_cannot_look_like_last_success(active, monkeypatch):
    db, source = active
    calls = len(source.calls)
    db.clock = lambda: cc.NOW + calendar_crosscheck.MAX_AGE + timedelta(seconds=1)
    assert jobs.progress(db)["details"]["calendar_crosscheck_errors"] == 3

    def damaged(*args, **kwargs):
        raise InvalidLedger("private test value")

    monkeypatch.setattr(calendar_crosscheck, "_read", damaged)
    status = jobs.progress(db)
    assert status["status"] == "degraded"
    assert status["details"]["calendar_crosscheck_errors"] > 0
    assert status["details"]["calendar_unknown"] is None
    assert status["details"]["calendar_last_job_checked"] == 1
    assert "private test value" not in str(status) and len(source.calls) == calls
