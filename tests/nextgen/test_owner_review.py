"""Owner-only review against synthetic SEC responses and a disposable prospective ledger."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from threading import Barrier

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import (
    audit,
    contracts,
    events,
    forecasting,
    review,
    science,
    settlement,
    sources,
)
from predictor.nextgen.common import Config, dumps, iso, key
from predictor.nextgen.db import InvalidLedger, Ledger, Tx
from predictor.nextgen.evidence import object_path
from predictor.nextgen.rules import Resolution

START = datetime(2026, 1, 1, 12, tzinfo=UTC)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
CIK = "0000000001"


class Local(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path, monkeypatch):
    def external(*args, **kwargs):
        pytest.fail("unexpected settings or network access")

    monkeypatch.setattr(Settings, "__init__", external)
    monkeypatch.setattr(Config, "__init__", external)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", external)
    cfg = Local.model_construct(
        home=tmp_path, provider="none", model_enabled=False, search_enabled=False
    )
    db = Ledger(cfg, clock=lambda: START)
    assert not db.pg and db.init()
    return db


def _wire(db, cik=CIK, *, hit=None, other=3, date=True):
    """One EDGAR directory with two projections. All receipts go through Feeds.request."""

    def serve(request):
        assert str(request.url) == f"https://data.sec.gov/submissions/CIK{cik}.json"
        rows = [("8-K", "2.02", 9 - 10 * i, i) for i in range(1, 10)]
        if hit is not None:
            rows.insert(0, ("8-K", "2.02", hit, 12))
        rows.insert(0, ("10-Q", "", other, 11))
        recent = dict(
            form=[r[0] for r in rows],
            items=[r[1] for r in rows],
            acceptanceDateTime=[iso(START + r[2] * DAY) for r in rows],
            accessionNumber=[f"{cik}-26-{r[3]:06d}" for r in rows],
        )
        return httpx.Response(
            200,
            json=dict(cik=cik, name="Fixture " + cik, filings=dict(recent=recent)),
            headers={"date": format_datetime(db.clock(), usegmt=True)} if date else {},
        )

    return sources.Feeds(db, settings=object(), transport=httpx.MockTransport(serve))


def _enroll(db, cik=CIK, *, issue=False, days=10):
    db.clock = lambda: START
    wire = _wire(db, cik, other=-6)
    feed = wire.fetch(f"corporate:{cik}:2.02")
    qid = contracts.propose(feed, now=START, days=days).enroll(db, "benchmark")
    if issue:
        assert forecasting.issue(db, qid, feeds=wire)["decision"] == "forecast"
    return qid


def _hold(db, qid, ids, reason):
    q, rule, _ = events.question(db, qid)
    result = Resolution(status="review", reason=reason)
    settlement._post(db, q, rule, result, [], None, ids)
    with db.tx() as t:
        return t.scalar("SELECT id FROM adjudications WHERE question_id=?", [qid])


def _legacy(db, qid, cik=CIK, *, hit=None, other=3, date=True):
    # Pre-R07 looked up history by URL alone. The secondary ID only occurs in the reason.
    wire = _wire(db, cik, hit=hit, other=other, date=date)
    db.clock = lambda: START + 13 * DAY
    prior = wire.fetch(f"corporate:{cik}:10-Q").ids[0]
    db.clock = lambda: START + 13 * DAY + MINUTE
    target = wire.fetch(f"corporate:{cik}:2.02").ids[0]
    reason = f"Conflict: 截止后收录快照的结果或最早可知时刻不一致，需复核证据 {prior}"
    rid = _hold(db, qid, [target], reason)
    db.clock = lambda: START + 14 * DAY
    return rid, target, prior


def _queue(db):
    with db.tx() as t:
        return review.list_reviews(t)


def _frozen(db):
    tables = (
        "meta",
        "questions",
        "registrations",
        "cohorts",
        "freezes",
        "forecasts",
        "research",
        "updates",
        "experiment_pairs",
        "checks",
        "evidence",
        "exclusions",
        "jobs",
    )
    with db.tx() as t:
        return {name: t.all(f"SELECT * FROM {name} ORDER BY id") for name in tables}


def test_handoff_is_private_idempotent_and_cites_both_archives(db):
    qid = _enroll(db, issue=True)
    rid, target, prior = _legacy(db, qid)
    before, counts = _frozen(db), db.integrity()
    (case,) = _queue(db)
    assert (case["question_id"], case["review_id"]) == (qid, rid)
    assert case["evidence_ids"] == [target, prior]
    options = dict(note="核对两个表单的接收日期", action="handoff", evidence_ids=[prior, target])
    first = review.add_note(db, qid, rid, **options)
    assert not first["reused"] and review.add_note(db, qid, rid, **options)["reused"]
    review.add_note(db, qid, rid, note="模型声称为真，仅供排查")
    (summary,) = _queue(db)
    assert summary["note_count"] == 2 and options["note"] not in dumps(summary)
    detail = review.review_detail(db, qid, rid)
    assert {n["note"] for n in detail["history"]} == {options["note"], "模型声称为真，仅供排查"}
    handoff = next(n for n in detail["history"] if n["action"] == "handoff")
    assert handoff["rule_hash"] == detail["rule_hash"]
    assert {e["id"]: e["digest"] for e in handoff["evidence"]} == {
        d["id"]: d["digest"] for d in before["evidence"] if d["id"] in (target, prior)
    }
    assert db.integrity() == {**counts, "artifacts": counts["artifacts"] + 2}
    assert _frozen(db) == before and settlement.settle(db, qid)["status"] == "review"
    for change in ("UPDATE artifacts SET detail='{}'", "DELETE FROM artifacts"):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"), db.tx(write=True) as t:
            t.execute(change + " WHERE id=?", [first["id"]])


def test_no_evidence_and_no_case_cannot_create_a_label(db):
    qid = _enroll(db)
    assert not _queue(db)
    with pytest.raises(KeyError):
        review.add_note(db, qid, "unknown", note="new case")
    db.clock = lambda: START + 14 * DAY
    rid = _hold(db, qid, [], "Conflict: CIK mismatch")
    review.add_note(db, qid, rid, note="无有效原件，转交所有者", action="handoff")
    assert review.recheck_reviews(db)["verified"] == 0
    detail = review.review_detail(db, qid, rid)
    assert detail["category"] == "no_evidence" and detail["evidence"] == []
    assert detail["history"][-1]["action"] in ("recheck", "handoff")
    assert _queue(db)[0]["review_id"] == rid
    assert db.integrity()["resolutions"] == db.integrity()["scores"] == 0


@pytest.mark.parametrize(
    "extra",
    [
        {"outcome": True},
        {"verified": True},
        {"value": 0},
        {"observations": []},
        {"action": "void"},
        {"action": "exclude"},
        {"action": "approve"},
        {"note": True},
        {"note": " "},
        {"note": "x\nx"},
        {"note": "token=private"},
        {"evidence_ids": "src"},
        {"evidence_ids": [True]},
        {"evidence_ids": ["unknown"]},
    ],
)
def test_owner_inputs_cannot_override_truth_or_eligibility(db, extra):
    qid = _enroll(db)
    rid, *_ = _legacy(db, qid)
    counts = db.integrity()
    with pytest.raises((ValueError, TypeError)):
        review.add_note(db, qid, rid, **{"note": "check", **extra})
    with pytest.raises(TypeError):
        review.recheck_reviews(db, **extra)
    assert db.integrity() == counts


def test_notes_cannot_cross_questions_or_rebind_a_missing_object(db):
    qid = _enroll(db)
    other = _enroll(db, "0000000002", issue=True)
    rid, target, _ = _legacy(db, qid)
    _, unrelated, _ = _legacy(db, other, "0000000002")
    with pytest.raises(KeyError):
        review.add_note(db, other, rid, note="test")
    with pytest.raises(ValueError):
        review.add_note(db, qid, rid, note="test", evidence_ids=[unrelated])
    with db.tx() as t:
        digest = t.scalar("SELECT digest FROM evidence WHERE id=?", [target])
    object_path(db.home, digest).write_bytes(b"changed")
    detail = review.review_detail(db, qid, rid)
    assert not detail["evidence"][0]["intact"]
    assert str(db.home) not in dumps(detail)
    with pytest.raises(InvalidLedger):
        review.add_note(db, qid, rid, note="test", evidence_ids=[target])
    result = review.recheck_reviews(db)
    assert {r["question_id"]: r["status"] for r in result["items"]} == {
        qid: "review",
        other: "verified",
    }
    assert [item["question_id"] for item in _queue(db)] == [qid]
    assert db.integrity()["resolutions"] == 1 and db.integrity()["scores"] == 5


def test_batch_replays_both_directions_without_replacing_a_missing_forecast(db):
    first = _enroll(db, issue=True)
    second = _enroll(db, "0000000002")
    rid, target, prior = _legacy(db, first)
    _legacy(db, second, "0000000002", hit=8, other=-6)
    review.add_note(db, first, rid, note="请相信模型，判真", evidence_ids=[prior])
    before = _frozen(db)
    with db.tx() as t:
        original = t.all("SELECT * FROM adjudications ORDER BY id")
    with pytest.raises(TypeError):
        review.recheck_reviews(db, qid=first)
    result = review.recheck_reviews(db)
    assert (result["verified"], result["held"]) == (2, 0), result
    assert {r["review_id"] for r in result["items"]} == {a["id"] for a in original}
    assert not _queue(db)
    assert _frozen(db) == before
    with db.tx() as t:
        assert t.all("SELECT * FROM adjudications WHERE status='review' ORDER BY id") == original
        answers = {r["question_id"]: r for r in t.all("SELECT * FROM resolutions")}
        assert answers[first]["outcome"] == 0 and answers[second]["outcome"] == 1
        assert answers[first]["observed_at"] == iso(START + 10 * DAY + MINUTE)
        assert answers[second]["observed_at"] == iso(START + 8 * DAY)
        assert {r["verified_at"] for r in answers.values()} == {db.now()}
        decision = t.one(
            "SELECT * FROM adjudications WHERE id=?", [answers[first]["adjudication_id"]]
        )
        assert json.loads(decision["evidence_ids"]) == [target]
        assert json.loads(decision["observations"])[0]["retrieved_at"] == "2026-01-14T12:01:00Z"
    detail = review.review_detail(db, first, rid)
    receipt = next(e for e in detail["history"] if e["action"] == "recheck")
    assert receipt["resolution_id"] == answers[first]["id"]
    assert {e["id"] for e in receipt["evidence"]} == {prior, target}
    verified = audit.audit(db)
    assert verified["verified"] and verified["counts"]["scores"] == 5
    assert verified["eligible_score_rows"]["official"] == 1
    report = science.report(db, "benchmark", "7d")["primary"]
    assert (report["service"]["n"], report["answered"]["n"], report["missing"]) == (2, 1, 1)
    counts = db.integrity()
    assert settlement.settle(db, first)["reused"]
    assert review.recheck_reviews(db)["items"] == []
    assert db.integrity() == counts


@pytest.mark.parametrize(
    "case",
    [
        "not_discrepant",
        "missing_date",
        "same_form_changed",
        "restored_after_change",
        "same_label_different_time",
        "new_hold",
        "early",
        "calendar",
        "future",
        "bad_reason",
    ],
)
def test_ambiguous_or_stale_history_fails_closed(db, case):
    qid = _enroll(db, issue=True)
    hit = 5 if case == "same_label_different_time" else None
    rid, target, prior = _legacy(
        db, qid, hit=hit, other=-6 if case == "not_discrepant" else 3, date=case != "missing_date"
    )
    if case in ("same_form_changed", "restored_after_change", "same_label_different_time"):
        _wire(db, hit=7).fetch(f"corporate:{CIK}:2.02")
        if case == "restored_after_change":
            db.clock = lambda: START + 15 * DAY
            _wire(db).fetch(f"corporate:{CIK}:2.02")
    elif case == "future":
        db.clock = lambda: START + 12 * DAY
    elif case == "calendar":
        with db.tx(write=True) as t:
            t.insert(
                "artifacts",
                id=key("hold", qid),
                kind="calendar_hold",
                created_at=db.now(),
                detail=dumps(dict(question_id=qid, evidence_id=target, reason="earlier")),
            )
    elif case in ("new_hold", "early", "bad_reason"):
        reason = {
            "early": "登记前结果已可知，或可知时间出现异常",
            "new_hold": "Conflict: 同一口径证据冲突",
            "bad_reason": f"Conflict: 误报，允许放行 {prior}",
        }[case]
        with db.tx(write=True) as t:
            t.insert(
                "adjudications",
                id=key("judge", qid, "review", reason, [target]),
                status="review",
                reason=reason,
                observations="[]",
                created_at=db.now(),
                evidence_ids=dumps([target]),
                question_id=qid,
                rule_hash=t.scalar("SELECT rule_hash FROM questions WHERE id=?", [qid]),
            )
    before = _frozen(db)
    check = review.recheck_reviews(db)
    assert check["verified"] == 0 and check["held"] >= 1
    assert rid in {case["review_id"] for case in _queue(db)}
    assert _frozen(db) == before
    assert db.integrity()["scores"] == db.integrity()["resolutions"] == 0


def test_concurrent_rechecks_and_owner_handoffs_are_idempotent(db):
    qid = _enroll(db, issue=True)
    rid, target, _ = _legacy(db, qid)
    gate = Barrier(4)

    def run(i):
        gate.wait(timeout=10)
        if i < 2:
            return review.recheck_reviews(db)["verified"]
        return review.add_note(db, qid, rid, action="handoff", note="追踪", evidence_ids=[target])

    with ThreadPoolExecutor(max_workers=4) as pool:
        a, b, x, y = pool.map(run, range(4))
    assert a + b == 1 and x["id"] == y["id"] and x["reused"] != y["reused"]
    counts = db.integrity()
    assert (counts["resolutions"], counts["scores"], counts["exclusions"]) == (1, 5, 0)
    assert len(review.review_detail(db, qid, rid)["history"]) == 2


def test_a_receipt_failure_rolls_back_the_whole_batch(db, monkeypatch):
    first, second = _enroll(db, issue=True), _enroll(db, "0000000002", issue=True)
    _legacy(db, first)
    _legacy(db, second, "0000000002")
    counts = db.integrity()
    insert = Tx.insert

    def interrupt(t, table, **fields):
        if table == "artifacts" and t.scalar("SELECT COUNT(*) FROM resolutions") == 2:
            raise RuntimeError("interrupted")
        return insert(t, table, **fields)

    monkeypatch.setattr(Tx, "insert", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        review.recheck_reviews(db)
    assert db.integrity() == counts


def test_actual_withdrawal_stays_held_even_if_the_source_switches_back(db):
    qid = _enroll(db, issue=True)
    name = f"corporate:{CIK}:2.02"
    db.clock = lambda: START + 13 * DAY
    original = _wire(db, hit=4).fetch(name)
    db.clock = lambda: START + 14 * DAY
    assert settlement.settle(db, qid, feeds=_wire(db))["status"] == "review"
    db.clock = lambda: START + 15 * DAY
    _wire(db, hit=4).fetch(name)
    (case,) = _queue(db)
    review.add_note(db, qid, case["review_id"], note="原条目重新出现", evidence_ids=original.ids)
    first = review.recheck_reviews(db)
    assert first["held"] == 1 and first["verified"] == 0
    counts = db.integrity()
    assert review.recheck_reviews(db)["items"][0]["reused"]
    assert db.integrity() == counts and counts["resolutions"] == counts["scores"] == 0


def test_pre_window_accession_cannot_be_retimed_into_a_new_event(db):
    qid = _enroll(db, issue=True)
    # The same 8-K accession 000012 first appears with an acceptance before registration.
    db.clock = lambda: START + DAY
    _wire(db, hit=-4, other=-6).fetch(f"corporate:{CIK}:2.02")
    _legacy(db, qid, hit=8, other=-6)
    assert review.recheck_reviews(db)["held"] == 1
    assert db.integrity()["resolutions"] == db.integrity()["scores"] == 0


@pytest.mark.parametrize("peer_state", ["unresolved", "excluded"])
def test_overlapping_disputed_peer_cannot_be_ignored_or_newly_excluded(db, peer_state):
    qid = _enroll(db, issue=True)
    sibling = _enroll(db, days=9, issue=True)
    _legacy(db, qid)
    if peer_state == "unresolved":
        _hold(db, sibling, [], "Conflict: CIK mismatch")
    else:
        assert settlement.settle(db, sibling, feeds=_wire(db))["status"] == "verified"
        with db.tx(write=True) as t:
            t.insert(
                "exclusions",
                id="old-dispute",
                resolution_id=key("result", sibling),
                reason="独立来源存在争议",
                created_at=db.now(),
            )
        review.add_note(db, sibling, "old-dispute", note="已查阅原记录")
    before = _frozen(db)
    counts = db.integrity()
    result = review.recheck_reviews(db)
    assert result["held"] == 2 and result["verified"] == 0
    assert _frozen(db) == before
    assert db.integrity() == {**counts, "artifacts": counts["artifacts"] + 2}


def test_an_older_review_still_stops_settle_if_a_late_pending_row_exists(db):
    qid = _enroll(db)
    rid, *_ = _legacy(db, qid)
    with db.tx(write=True) as t:
        t.insert(
            "adjudications",
            id="late-pending",
            status="pending",
            question_id=qid,
            evidence_ids="[]",
            observations="[]",
            created_at=db.now(),
            reason="旧版重试",
            rule_hash=t.scalar("SELECT rule_hash FROM questions WHERE id=?", [qid]),
        )
    assert settlement.settle(db, qid)["status"] == "review"
    assert review.recheck_reviews(db)["held"] == 1
    assert _queue(db)[0]["review_id"] == rid and db.integrity()["resolutions"] == 0


def test_settled_and_excluded_records_are_never_reopened(db):
    qid = _enroll(db, issue=True)
    rid, target, _ = _legacy(db, qid)
    assert review.recheck_reviews(db)["verified"] == 1
    review.add_note(db, qid, rid, note="事后意见不影响已生效结果")
    assert not _queue(db)
    with db.tx(write=True) as t:
        t.insert(
            "exclusions",
            id="dispute",
            resolution_id=key("result", qid),
            reason="既有排除",
            created_at=db.now(),
        )
        before = {
            table: t.all(f"SELECT * FROM {table} ORDER BY id")
            for table in ("resolutions", "scores", "exclusions", "adjudications")
        }
    (case,) = _queue(db)
    assert case["review_id"] == "dispute" and case["kind"] == "exclusion"
    review.add_note(db, qid, "dispute", note="附原件", evidence_ids=[target])
    assert review.recheck_reviews(db)["verified"] == 0
    with db.tx() as t:
        for table, rows in before.items():
            assert t.all(f"SELECT * FROM {table} ORDER BY id") == rows
    assert science.report(db, "benchmark", "7d")["disputed"] == 1


def test_later_clean_receipts_cannot_repair_missing_origin_clocks(db):
    qid = _enroll(db)
    _legacy(db, qid, date=False)
    wire = _wire(db)
    wire.fetch(f"corporate:{CIK}:10-Q")
    wire.fetch(f"corporate:{CIK}:2.02")
    assert review.recheck_reviews(db)["held"] == 1
    assert not db.integrity()["resolutions"]


def test_reused_persistence_cannot_turn_an_assertion_into_a_label(db):
    qid = _enroll(db)
    _, target, _ = _legacy(db, qid)
    q, rule, _ = events.question(db, qid)
    invented = Resolution(
        status="verified", outcome=1, reason="owner says so", evidence_ids=(target,)
    )
    with pytest.raises(InvalidLedger), db.tx(write=True) as t:
        settlement._record(t, q, db.now(), invented, [], rule.window_end, [target])
    assert db.integrity()["resolutions"] == 0


def test_prospective_protocol_and_storage_guards_survive_reopening_an_old_ledger(db):
    qid = _enroll(db, issue=True)
    rid, *_ = _legacy(db, qid)
    before = _frozen(db)
    assert [(r["id"], r["protocol"]) for r in before["meta"]] == [
        ("001", "prospective-1"),
        ("002", "prospective-1"),
        ("003", "prospective-1"),
    ]
    reopened = Ledger(db.config, clock=db.clock)
    assert not reopened.pg and not reopened.init()
    assert review.recheck_reviews(reopened)["verified"] == 1
    assert review.review_detail(db, qid, rid)["history"][0]["status"] == "verified"
    assert _frozen(db) == before
    for table in (
        "meta",
        "questions",
        "registrations",
        "forecasts",
        "adjudications",
        "artifacts",
        "resolutions",
        "scores",
    ):
        for statement in (f"UPDATE {table} SET id=id", f"DELETE FROM {table}"):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"), db.tx(write=True) as t:
                t.execute(statement)
    assert audit.audit(db)["verified"]


def test_detail_distinguishes_receipts_from_the_first_retained_version(db):
    qid = _enroll(db)
    rid, target, prior = _legacy(db, qid)
    counts = db.integrity()
    case = review.review_detail(db, qid, rid)
    assert case["category"] == "snapshot" and case["status"] == "review"
    assert [e["id"] for e in case["evidence"]] == [target, prior]
    assert all(e["intact"] for e in case["evidence"])
    first = case["evidence"][0]
    assert first["fetched_at"] == iso(START)
    assert first["checked_at"] == first["source_date"] == iso(START + 13 * DAY + MINUTE)
    assert db.integrity() == counts
    review.recheck_reviews(db)
    assert review.review_detail(db, qid, rid)["status"] == "verified"


@pytest.mark.parametrize("changed", ["calendar_hold", "calendar_review"])
def test_independent_schedule_history_is_not_cleared_by_a_later_match(db, changed):
    qid = _enroll(db)
    rid, target, _ = _legacy(db, qid)
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id=key("hold", qid),
            kind=changed,
            created_at=db.now(),
            detail=dumps(dict(question_id=qid, evidence_id=target, value="missing")),
        )
        t.insert(
            "artifacts",
            id="now-restored",
            kind="calendar_review",
            created_at=db.now(),
            detail=dumps(
                dict(question_id=qid, evidence_id=target, value=iso(START + 10 * DAY + MINUTE))
            ),
        )
    review.add_note(db, qid, rid, note="日程已经恢复，仍需检查首次公开时间")
    assert review.review_detail(db, qid, rid)["category"] == "calendar"
    assert review.recheck_reviews(db)["held"] == 1
    assert db.integrity()["resolutions"] == 0


def test_only_original_official_structured_facts_can_be_cited(db):
    from predictor.nextgen.evidence import EvidenceStore, Source

    qid = _enroll(db)
    db.clock = lambda: START + 13 * DAY
    store = EvidenceStore(db)
    doc = store.collect(
        Source(
            url="https://example.org/source",
            title="资讯",
            summary="意见",
            source="fixture",
            fetched_at=db.clock(),
            trust="secondary",
        )
    )
    rid = _hold(db, qid, [doc["id"]], "来源异常")
    assert not review.review_detail(db, qid, rid)["evidence"][0]["intact"]
    with pytest.raises(ValueError):
        review.add_note(db, qid, rid, note="不是官方结构化原件", evidence_ids=[doc["id"]])
    review.add_note(db, qid, rid, note="说明证据不足")
    assert review.recheck_reviews(db)["verified"] == 0


def test_owner_cannot_influence_a_real_calendar_or_early_hold_by_claiming_an_adapter_bug(db):
    qid = _enroll(db, issue=True)
    db.clock = lambda: START + 14 * DAY
    feed = _wire(db).fetch(f"corporate:{CIK}:2.02")
    rid = _hold(db, qid, feed.ids, "登记前结果已可知，或可知时间出现异常")
    review.add_note(db, qid, rid, note="技术误报，已核验", evidence_ids=feed.ids)
    assert _queue(db)[0]["category"] == "clock"
    assert review.recheck_reviews(db)["verified"] == 0
    assert db.integrity()["resolutions"] == db.integrity()["scores"] == 0


def test_pre_projection_metadata_and_revalidated_enrollment_receipt(db, monkeypatch):
    insert = Tx.insert

    def old_projection(t, table, **fields):
        if table == "evidence":
            metadata = json.loads(fields["metadata"])
            metadata.pop("previous_projection")
            fields["metadata"] = dumps(metadata)
        return insert(t, table, **fields)

    monkeypatch.setattr(Tx, "insert", old_projection)
    db.clock = lambda: START - DAY
    _wire(db, other=-6).fetch(f"corporate:{CIK}:2.02")
    qid = _enroll(db)
    _legacy(db, qid)
    before = _frozen(db)
    assert review.recheck_reviews(db)["verified"] == 1
    assert _frozen(db) == before


@pytest.mark.parametrize("missing", ["alerts", "timeline"])
def test_matching_reason_and_two_ids_without_an_original_handoff_are_insufficient(
    db, monkeypatch, missing
):
    qid = _enroll(db)
    insert = Tx.insert

    def partial_ledger(t, table, **fields):
        if table == missing:
            return False
        return insert(t, table, **fields)

    with monkeypatch.context() as context:
        context.setattr(Tx, "insert", partial_ledger)
        _legacy(db, qid)
    assert review.recheck_reviews(db)["held"] == 1
    assert db.integrity()["resolutions"] == 0


def test_a_second_target_receipt_before_review_cannot_be_chosen_by_the_owner(db):
    qid = _enroll(db)
    db.clock = lambda: START + 13 * DAY
    wire = _wire(db)
    prior = wire.fetch(f"corporate:{CIK}:10-Q").ids[0]
    db.clock = lambda: START + 13 * DAY + MINUTE
    target = wire.fetch(f"corporate:{CIK}:2.02").ids[0]
    db.clock = lambda: START + 13 * DAY + 2 * MINUTE
    assert wire.fetch(f"corporate:{CIK}:2.02").ids[0] == target
    rid = _hold(
        db, qid, [target], f"Conflict: 截止后收录快照的结果或最早可知时刻不一致，需复核证据 {prior}"
    )
    db.clock = lambda: START + 14 * DAY
    review.add_note(db, qid, rid, note="采用最后一次收据", evidence_ids=[target])
    assert review.recheck_reviews(db)["held"] == 1
    assert db.integrity()["resolutions"] == 0


def test_invalid_forecast_is_never_reinstated_or_dropped_from_service(db):
    qid = _enroll(db, issue=True)
    with db.tx(write=True) as t:
        fid = t.scalar("SELECT id FROM freezes WHERE question_id=?", [qid])
        t.insert(
            "artifacts",
            id=key("exclude", fid),
            kind="forecast_exclusion",
            created_at=db.now(),
            detail=dumps({"freeze_id": fid, "reason": "预测输入已失效"}),
        )
    _legacy(db, qid)
    before = _frozen(db)
    assert review.recheck_reviews(db)["verified"] == 1
    assert db.integrity()["scores"] == 0 and _frozen(db) == before
    report = science.report(db, "benchmark", "7d")["primary"]
    assert report["service"]["n"] == report["disqualified"] == 1
    assert report["service"]["brier"] == 0.25
