"""Only a sealed, post-freeze receipt can survive a lost quotation acknowledgement."""

import json
from datetime import timedelta

import httpx
import pytest
import test_market_attempts as fixtures

from predictor.nextgen import audit, backup, interaction, jobs, market, presentation, views
from predictor.nextgen.common import dumps, instant, key
from predictor.nextgen.db import InvalidLedger, Ledger

db, pair = fixtures.db, fixtures.pair


def _reject(db, fid):
    with pytest.raises(market.NoComparison, match="not_listed"):
        fixtures._observe(db, fid, httpx.Response(404, text=fixtures.PRIVATE))


@pytest.mark.parametrize("prior", [0, 2])
def test_original_quote_ack_is_recovered_at_lease_expiry_even_on_final_attempt(db, pair, prior):
    fid, _ = pair
    task = jobs.claim(db, kinds=("quote",))
    for _ in range(prior):
        assert jobs.finish(db, task, error="timeout") == "retry"
        with db.tx() as t:
            when = instant(t.scalar("SELECT due_at FROM jobs WHERE id=?", [task["id"]]))
        db.clock = lambda when=when: when
        task = jobs.claim(db, jid=task["id"])
    _reject(db, fid)
    db.clock = lambda: instant(task["lease_until"])
    assert jobs.claim(db, jid=task["id"]) is None
    with db.tx() as t:
        row = t.one("SELECT * FROM jobs WHERE id=?", [task["id"]])
        assert row["status"] == "skipped" and row["attempts"] == prior + 1
        assert json.loads(row["result"]) == market.committed_attempt(t, fid)
        assert not t.scalar("SELECT 1 FROM alerts WHERE level='error'")
    assert not db.integrity()["quotes"]


def test_unmatched_quotation_is_visible_only_after_its_receipt_and_can_be_restored(db, pair):
    fid, _ = pair
    at = db.clock()
    _reject(db, fid)
    with db.tx() as t:
        qid = t.scalar("SELECT question_id FROM freezes WHERE id=?", [fid])
    earlier = Ledger(db.config, clock=lambda: at - timedelta(microseconds=1))
    assert not views.detail(earlier, qid)["forecasts"][0].get("quote_issue")
    current = views.detail(db, qid)
    issue = current["forecasts"][0]["quote_issue"]
    assert issue["reason_code"] == "not_listed"
    assert issue["at"] == db.now()
    assert issue["evidence_id"] in {
        d["id"] for d in current["evidence"] if d["isolation"] == "quote"
    }
    compact = interaction._compact(current)
    assert all(d["id"] != issue["evidence_id"] for d in compact["evidence"])
    text = presentation.grounded_answer(["question"], [{"result": compact}], "")
    assert "未挂牌" in text and "融合" in text and fixtures.PRIVATE not in text
    assert audit.audit(db)["unmatched_receipts"] == 1
    saved = backup.backup(db)
    target = Ledger(
        db.config.model_copy(update={"home": db.home.parent / "second", "database_url": None}),
        clock=db.clock,
    )
    assert not target.pg
    backup.restore(saved["archive"], target, expected_sha256=saved["sha256"])
    assert views.detail(target, qid)["forecasts"][0]["quote_issue"] == issue
    assert audit.audit(target)["unmatched_receipts"] == 1


def test_damaged_rejection_is_not_a_valid_backup_or_an_excuse_to_block_other_jobs(db, pair):
    fid, _ = pair
    task = jobs.claim(db, kinds=("quote",))
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id=key("quote_attempt", fid),
            kind="quote_attempt",
            detail=dumps({"freeze_id": fid, "reason": fixtures.PRIVATE}),
            created_at=db.now(),
        )
        other = jobs.enqueue(t, kind="digest", payload={}, token="other", now=db.now())
    with pytest.raises(InvalidLedger):
        audit.audit(db)
    with pytest.raises(InvalidLedger):
        backup.backup(db)
    db.clock = lambda: instant(task["lease_until"])
    assert jobs.claim(db, jid=other)
    with db.tx() as t:
        failed = t.one("SELECT * FROM jobs WHERE id=?", [task["id"]])
    assert failed["status"] == "failed" and fixtures.PRIVATE not in failed["error"]
