"""A ledger with no wrong rows can still be missing required rows."""

from datetime import timedelta

import pytest
from test_answer_state import Refusal
from test_science_review import START, Index, _enroll, _review_ledger

from predictor.nextgen import audit, forecasting, operations, settlement
from predictor.nextgen.common import iso, key
from predictor.nextgen.db import InvalidLedger, Tx


def test_distinguish_refusal_attempts_unanswered_and_later_coverage(tmp_path):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    original = list(feed.times)
    qid, _ = _enroll(db, feed)
    first = audit.audit(db)["domains"]["tech"]
    assert first["registered"] == first["unanswered"] == 1
    assert first["refusals"] == first["unanswered_refused"] == 0
    feed.times = original[:3]
    for i in range(2):
        db.clock = lambda i=i: START + timedelta(seconds=i)
        feed.server_at = db.clock()
        rejected = forecasting.issue(db, qid, token=f"short-{i}", feeds=feed)
        assert rejected["decision"] == "refuse" and not rejected.get("freeze_id")
    feed.times = original
    db.clock = lambda: START + timedelta(minutes=1)
    feed.server_at = db.clock()
    sealed = forecasting.issue(db, qid, token="decision", feeds=feed, client=Refusal())
    assert sealed["decision"] == "refuse" and sealed["freeze_id"]
    result = audit.audit(db)["domains"]["tech"]
    assert result["refusals"] == 3 and result["refusals_without_freeze"] == 2
    assert result["refused_questions"] == result["unanswered_refused"] == 1
    assert result["answered"] == 0
    db.clock = lambda: START + timedelta(minutes=2)
    feed.server_at = db.clock()
    acquired = forecasting.issue(db, qid, token="answer", feeds=feed)
    assert acquired["decision"] == "forecast"
    result = audit.audit(db)["domains"]["tech"]
    assert result["answered"] == 1 and result["refused_questions"] == 1
    assert not result["unanswered"] and not result["unanswered_refused"]
    operations.quarantine(db, acquired["freeze_id"], "重新核查")
    assert audit.audit(db)["domains"]["tech"]["unanswered_refused"] == 1


def test_audit_requires_every_eligible_score_not_just_correct_losses(tmp_path, monkeypatch):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    qid, rule = _enroll(db, feed)
    forecast = forecasting.issue(db, qid, feeds=feed)
    db.clock = lambda: rule.window_end + timedelta(days=3)
    feed.server_at = db.clock()
    insert = Tx.insert

    def omit(tx, table, **fields):
        if table == "scores" and fields["forecast_id"] == key(
            "p", forecast["freeze_id"], "official"
        ):
            return False
        return insert(tx, table, **fields)

    with monkeypatch.context() as m:
        m.setattr(Tx, "insert", omit)
        assert settlement.settle(db, qid, feeds=feed)["status"] == "verified"
    counts = db.integrity()
    assert 0 < counts["scores"] == counts["forecasts"] - 1
    with pytest.raises(InvalidLedger, match="缺少.*评分"):
        audit.audit(db)
    assert db.integrity() == counts


def test_audit_does_not_demand_scores_for_withdrawn_issues(tmp_path):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    qid, rule = _enroll(db, feed)
    signed = forecasting.issue(db, qid, feeds=feed)
    operations.quarantine(db, signed["freeze_id"], "历史投影不完整")
    db.clock = lambda: rule.window_end + timedelta(days=3)
    feed.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feed)["scored"] == 0
    assert audit.audit(db)["verified"]


@pytest.mark.parametrize("arm", ["market", "blend"])
def test_unmatched_comparison_arm_is_not_a_quote(tmp_path, arm):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    qid, _ = _enroll(db, feed)
    signed = forecasting.issue(db, qid, feeds=feed)
    with db.tx(write=True) as t:
        original = t.one("SELECT * FROM forecasts WHERE arm='official'")
        original.update(
            id=key("p", signed["freeze_id"], arm),
            arm=arm,
            strict_blind=0,
            created_at=iso(START + timedelta(seconds=1)),
        )
        t.insert("forecasts", **original)
    with pytest.raises(InvalidLedger, match="报价"):
        audit.audit(db)
