"""Only synthetic records, the real schema and a query-only SQLite transaction."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen import carry, polls, review, triage
from predictor.nextgen.common import Config, dumps, iso, sha
from predictor.nextgen.db import Ledger

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
STAMP = iso(NOW)
START = iso(NOW - 10 * DAY)
OMIT = "合成题面、判定理由、注记和请求内容均不得公开"


class Local(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path):
    config = Local.model_construct(
        home=tmp_path, offline=True, model_enabled=False, search_enabled=False, provider="none"
    )
    ledger = Ledger(config, clock=lambda: NOW)
    assert not ledger.pg and ledger.init()
    with ledger.tx(write=True) as t:
        t.insert("entities", id="e", namespace="test", external_id="1", name=OMIT, created_at=START)
        t.insert(
            "events",
            id="ev",
            entity_id="e",
            domain="price",
            subject_key="one",
            title=OMIT,
            summary=OMIT,
            topics="[]",
            created_at=START,
        )
    return ledger


def question(t, qid, *, end=NOW - 2 * DAY, measurement="event", cohort="user"):
    rule = dumps(dict(metric=qid, window_end=iso(end), measurement=measurement))
    q = dict(
        id=qid,
        event_id="ev",
        cohort=cohort,
        title=OMIT,
        deadline=iso(end - DAY),
        rule_json=rule,
        rule_hash=sha(rule.encode()),
        adapter="test",
        params="{}",
        created_at=START,
    )
    t.insert("questions", **q)
    return q


def judge(t, qid, rid, status="review"):
    t.insert(
        "adjudications",
        id=rid,
        question_id=qid,
        rule_hash=t.scalar("SELECT rule_hash FROM questions WHERE id=?", [qid]),
        status=status,
        reason=OMIT,
        evidence_ids="[]",
        observations="[]",
        created_at=iso(NOW - DAY),
    )
    if status == "verified":
        t.insert(
            "resolutions",
            id="res-" + qid,
            question_id=qid,
            adjudication_id=rid,
            status=status,
            outcome=1,
            observed_at=iso(NOW - DAY),
            verified_at=STAMP,
        )


def legacy(t, number, status="review", *, monitor=None, deadline=NOW, checks=(), flags=()):
    qid = f"legacy-{number}"
    meta = dict(
        status=status,
        flags=flags,
        monitor=monitor,
        origin="polymarket" if monitor == "pm" else "autopick",
        created_at=START,
        reason=OMIT,
        eligible_v2=False,
    )
    t.insert(
        "watchlist",
        id=qid,
        origin="legacy",
        original_id=str(number),
        title=OMIT,
        eligibility="legacy_only",
        deadline=iso(deadline),
        metadata=dumps(meta),
        created_at=START,
    )
    for i, state in enumerate(checks):
        t.insert(
            "watch_checks",
            id=f"{qid}-{i}",
            watch_id=qid,
            status=state,
            reason=OMIT,
            checked_at=iso(NOW - DAY + i * MINUTE),
        )


def read(db, stamp=STAMP):
    with db.tx() as t:
        assert t.scalar("PRAGMA query_only") == 1
        result = triage.summary(t, stamp)
        assert t.connection.total_changes == 0
    payload = json.dumps(result, allow_nan=False, ensure_ascii=False)
    assert OMIT not in payload and json.loads(payload) == result
    counts = result["counts"]
    assert sum(g["count"] for g in result["groups"]) == counts["grouped_questions"]
    assert counts["grouped_questions"] == (
        counts["formal_questions"] + counts["legacy_reviews"] + counts["legacy_watching"]
    )
    assert counts["legacy_total"] == (
        counts["legacy_reviews"] + counts["legacy_watching"] + counts["legacy_archived"]
    )
    assert sum(result["legacy_statuses"].values()) == counts["legacy_total"]
    assert result["legacy_statuses"]["watching"] == counts["legacy_watching"]
    assert result["legacy_statuses"]["archived"] == counts["legacy_archived"]
    assert (
        sum(g["count"] for g in result["groups"] if g["mode"] == "manual")
        == counts["manual_questions"]
    )
    assert all(g["reason"] and g["label"] for g in result["groups"])
    return result


def groups(result):
    return {g["key"]: g for g in result["groups"]}


def test_empty_snapshot_and_clock(db):
    report = read(db, "2026-12-27T20:00:00+08:00")
    assert report["as_of"] == STAMP
    assert report["monthly_target_minutes"] == 120
    assert not report["first_batch"] and not any(report["counts"].values())
    with db.tx() as t, pytest.raises(ValueError, match="timezone"):
        triage.summary(t, "2026-12-27T12:00:00")


def test_large_queue_preserves_original_denominator_and_formal_pairs(db):
    with db.tx(write=True) as t:
        for i in range(1, 442):
            legacy(t, i, "conflict" if i <= 10 else "review")
        legacy(t, 442, "watching", monitor="rss", deadline=NOW + DAY)
        legacy(t, 443, "archived")
        question(t, "held")
        judge(t, "held", "a-noted")
        judge(t, "held", "b-new")
        judge(t, "held", "later-pending", "pending")
        question(t, "excluded")
        judge(t, "excluded", "original", "verified")
        t.insert("exclusions", id="x", resolution_id="res-excluded", reason=OMIT, created_at=STAMP)
        question(t, "closed")
        judge(t, "closed", "old")
        judge(t, "closed", "done", "verified")
        question(t, "replay", cohort="replay")
        judge(t, "replay", "rehearsal")
        question(t, "live", end=NOW + 2 * DAY)
    review.add_note(db, "held", "a-noted", action="handoff", note=OMIT)
    before = db.integrity()
    result = read(db)
    assert read(db) == result and db.integrity() == before
    with db.tx() as t:
        assert len(review.list_reviews(t)) == 3
        assert len(carry.list_reviews(t)) == 100
    counts = result["counts"]
    assert counts["legacy_reviews"] == 441
    assert counts["legacy_watching"] == counts["legacy_archived"] == 1
    assert counts["formal_review_records"] == 3 and counts["formal_review_questions"] == 2
    assert counts["formal_questions"] == 3 and counts["manual_questions"] == 12
    bucket = groups(result)
    assert bucket["formal_open"]["question_ids"] == ["live"]
    assert bucket["legacy_reference"]["count"] == 431
    batch = result["first_batch"]
    assert len(batch) == result["batch_limit"] == 5
    assert [(r["question_id"], r["review_id"]) for r in batch] == [
        ("held", "b-new"),
        ("excluded", "x"),
        ("legacy-1", None),
        ("legacy-2", None),
        ("legacy-3", None),
    ]
    assert batch[0]["review_count"] == 2
    assert all(item["reason"] for item in batch)
    assert "legacy-441" not in dumps(result)
    assert len(dumps(result).encode()) < 8192


def test_verification_clock_and_attempts_match_health_boundaries(db):
    with db.tx(write=True) as t:
        question(t, "no-attempt", end=NOW - DAY)
        bad = question(t, "no-valid", end=NOW - 2 * DAY)
        recent = question(t, "valid", end=NOW - 2 * DAY)
        for q, at, waiting in (
            (bad, NOW - 2 * MINUTE, False),
            (bad, NOW - MINUTE, False),
            (recent, NOW - DAY, True),
            (recent, NOW - DAY + MINUTE, False),
        ):
            polls.record(
                t,
                q,
                iso(at),
                dict(question_id=q["id"], status="pending", reason=OMIT),
                None,
                waiting=waiting,
            )
        question(t, "two-minutes", end=NOW - MINUTE, measurement="close")
        question(t, "just-due", end=NOW - 2 * MINUTE, measurement="touch")
        question(t, "under-day", end=NOW - DAY - MINUTE, measurement="settlement")
        question(t, "still-open", end=NOW + MINUTE)
        question(t, "past-replay", cohort="replay")
        legacy(t, 1, "conflict")
    result = read(db)
    bucket = groups(result)
    assert set(bucket["formal_open"]["question_ids"]) == {"two-minutes", "still-open"}
    assert set(bucket["formal_retry"]["question_ids"]) == {"just-due", "under-day", "valid"}
    assert bucket["formal_overdue"]["question_ids"] == ["no-valid", "no-attempt"]
    assert result["counts"]["formal_questions"] == 7
    batch = result["first_batch"]
    assert [i["question_id"] for i in batch] == ["no-valid", "no-attempt", "legacy-1"]
    assert batch[0]["reason"] != batch[1]["reason"]
    assert all(i["review_id"] is None for i in batch)


def test_legacy_priorities_do_not_erase_conflict_or_lead_history(db):
    with db.tx(write=True) as t:
        legacy(
            t,
            1,
            "conflict",
            monitor="pm",
            checks=["retry", "settled_review"],
            flags=["pm_mismatch"],
        )
        legacy(t, 2, "conflict", monitor="pm", checks=["retry"], flags=["logic_conflict"])
        legacy(t, 3, monitor="pm", checks=["changed"])
        legacy(t, 4, monitor="pm", checks=["settled_review"])
        legacy(t, 5, monitor="rss", checks=["lead", "retry", "review"])
        legacy(t, 6, monitor="rss", checks=["lead", "retry"])
        legacy(t, 7, monitor="pm", checks=["retry", "retry"])
        legacy(t, 8, "watching", monitor="pm", deadline=NOW)
        legacy(t, 9, monitor="rss", deadline=NOW - DAY)
        legacy(t, 10, "watching", monitor="rss", deadline=NOW + MINUTE)
        legacy(t, 11, deadline=NOW - DAY)
        legacy(t, 12, monitor="pm", checks=["changed", "archived"])
        legacy(t, 13, monitor="rss", checks=["lead"])
        legacy(t, 14, monitor="pm", checks=["unexpected"])
    result = read(db)
    bucket = groups(result)
    assert {k: v["count"] for k, v in bucket.items() if v["count"]} == {
        "legacy_conflict": 2,
        "legacy_market": 2,
        "legacy_lead": 3,
        "legacy_retry": 1,
        "legacy_overdue": 2,
        "legacy_watch": 1,
        "legacy_reference": 1,
        "legacy_unknown": 1,
    }
    assert result["counts"]["legacy_reviews"] == 11
    assert result["counts"]["legacy_archived"] == 1
    assert result["counts"]["legacy_watching"] == 2
    assert result["legacy_statuses"]["retry"] == 3
    assert result["legacy_statuses"]["settled_review"] == 2
    assert result["legacy_statuses"]["lead"] == 1
    assert result["legacy_statuses"]["unknown"] == 1
    assert "unexpected" not in dumps(result)
    assert {r["question_id"] for r in result["first_batch"]} == {
        "legacy-1",
        "legacy-2",
        "legacy-3",
        "legacy-4",
        "legacy-14",
    }
    assert bucket["legacy_watch"]["question_ids"] == ["legacy-10"]
    assert bucket["legacy_reference"]["question_ids"] == ["legacy-11"]
    assert bucket["legacy_retry"]["question_ids"] == ["legacy-7"]
    by_id = {r["question_id"]: r for r in result["first_batch"]}
    assert "市场" in by_id["legacy-1"]["reason"] and "逻辑" in by_id["legacy-2"]["reason"]
    assert by_id["legacy-3"]["reason"] != by_id["legacy-4"]["reason"]


def test_notes_and_handoffs_do_not_close_the_queue_or_make_room_for_legacy(db):
    with db.tx(write=True) as t:
        for i in range(5):
            question(t, f"q{i}")
            judge(t, f"q{i}", f"case{i}")
        legacy(t, 1, "conflict")
    review.add_note(db, "q0", "case0", note=OMIT, action="handoff")
    review.add_note(db, "q1", "case1", note=OMIT)
    report = read(db)
    batch = report["first_batch"]
    assert report["counts"]["manual_questions"] == 6
    assert [r["review_id"] for r in batch] == ["case2", "case3", "case4", "case0", "case1"]
    assert batch[3]["handed_off"] and not batch[4]["handed_off"]
    assert groups(report)["legacy_conflict"]["question_ids"] == ["legacy-1"]
    for item in batch:
        detail = review.review_detail(db, item["question_id"], item["review_id"])
        assert detail["status"] == "review" and detail["diagnosis"] == item["reason"]


def test_no_manual_fill_from_tracking_or_reference_only_work(db):
    with db.tx(write=True) as t:
        question(t, "live", end=NOW + 2 * DAY)
        question(t, "ready", end=NOW)
        judge(t, "ready", "pending", "pending")
        legacy(t, 1, monitor="rss", checks=["lead", "review", "retry"])
        legacy(t, 2, monitor="pm", checks=["retry"])
        legacy(t, 3, monitor="rss", deadline=NOW - DAY)
        legacy(t, 4, "watching", monitor="pm", deadline=NOW + DAY)
        legacy(t, 5)
        legacy(t, 6, monitor="pm", checks=["retry", "archived"])
        for origin, eligibility in (("external", "legacy_only"), ("legacy", "unrelated")):
            t.insert(
                "watchlist",
                id=origin,
                origin=origin,
                original_id="99",
                title=OMIT,
                eligibility=eligibility,
                deadline=STAMP,
                metadata="{}",
                created_at=START,
            )
    report = read(db)
    assert report["counts"]["manual_questions"] == 0 and report["first_batch"] == []
    assert report["counts"]["grouped_questions"] == 7
    assert report["counts"]["legacy_total"] == 6
    assert report["counts"]["legacy_reviews"] == 4
    assert report["legacy_statuses"]["retry"] == 2
    assert {g["key"]: g["question_ids"] for g in report["groups"] if g["count"]} == {
        "formal_open": ["live"],
        "formal_retry": ["ready"],
        "legacy_lead": ["legacy-1"],
        "legacy_retry": ["legacy-2"],
        "legacy_overdue": ["legacy-3"],
        "legacy_watch": ["legacy-4"],
        "legacy_reference": ["legacy-5"],
    }
