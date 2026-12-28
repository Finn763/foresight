"""A synthetic CPI freeze, a private temporary ledger and in-memory HTTP responses only."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.utils import format_datetime
from threading import Barrier

import httpx
import pytest
import test_monthly_quotes as monthly

from predictor.config import Settings
from predictor.nextgen import audit, forecasting, jobs, market, operations
from predictor.nextgen.common import Config, dumps, iso, key, sha
from predictor.nextgen.db import InvalidLedger
from predictor.nextgen.evidence import EvidenceStore
from predictor.nextgen.sources import DataError, RateLimited

db = monthly.db
NOW = monthly.NOW
PRIVATE = "synthetic-private@example.invalid"


def _forbid(*args, **kwargs):
    pytest.fail("unexpected settings, network or resampling")


@pytest.fixture
def pair(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Config, "__init__", _forbid)
    monkeypatch.setattr(Settings, "__init__", _forbid)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid)
    mock, rule, qid = monthly.create(db, monthly.changes.CPI)
    issued = forecasting.issue(db, qid, feeds=mock.feeds)
    assert issued["strict_blind"] and not db.pg
    db.clock = lambda: NOW + timedelta(seconds=3)
    return issued["freeze_id"], monthly.book(rule)


def _reply(db, book):
    return httpx.Response(
        200, headers={"Date": format_datetime(db.clock(), usegmt=True)}, json={"market": book}
    )


def _observe(db, fid, response, **kwargs):
    return market.observe(db, fid, transport=httpx.MockTransport(lambda _: response), **kwargs)


def _attempts(db):
    with db.tx() as t:
        return t.all("SELECT * FROM artifacts WHERE kind='quote_attempt'")


@pytest.mark.parametrize(
    "code,change",
    [
        ("rules_primary", {"rules_primary": "Authorization: Bearer " + PRIVATE}),
        ("rules_secondary", {"rules_secondary": PRIVATE}),
        ("spread", {"yes_bid_dollars": "0.309999999999"}),
        ("price_format", {"yes_bid_dollars": None}),
        ("crossed_book", {"yes_bid_dollars": "0.47"}),
        ("not_listed", None),
    ],
)
def test_rejection_is_bound_to_one_receipt_and_never_resampled(db, pair, code, change):
    fid, book = pair
    before = db.integrity()
    start = db.now()
    response = (
        httpx.Response(404, text=PRIVATE)
        if change is None
        else _reply(db, {**book, **change, "private": PRIVATE})
    )

    def respond(request):
        assert str(request.url) == market.KALSHI + book["ticker"]
        db.clock = lambda: NOW + timedelta(seconds=7)
        return response

    with pytest.raises(market.NoComparison, match=code) as first:
        market.observe(db, fid, transport=httpx.MockTransport(respond))
    fetched = db.now()
    (row,) = _attempts(db)
    detail = json.loads(row["detail"])
    assert row["id"] == key("quote_attempt", fid) and row["created_at"] == fetched
    assert detail["freeze_id"] == fid and detail["monitor"] is False
    assert detail["reason_code"] == code and detail["reason"] == str(first.value)
    assert detail["http_status"] == response.status_code
    assert detail["frozen_at"] == iso(NOW) < start == detail["started_at"]
    assert detail["fetched_at"] == fetched
    assert detail["observed_at"] == (start if change else None)
    with db.tx() as t:
        doc = t.one("SELECT * FROM evidence WHERE id=?", [detail["evidence_id"]])
        check = t.one("SELECT * FROM checks WHERE id=?", [detail["check_id"]])
        skipped = market.committed_attempt(t, fid)
    assert skipped == dict(
        skipped=True, status="unmatched", reason=str(first.value), freeze_id=fid, reused=True
    )
    assert doc["isolation"] == "quote" and doc["trust"] == "market"
    assert doc["url"] == market.KALSHI + book["ticker"]
    meta = json.loads(doc["metadata"])
    assert meta["response_sha256"] == sha(response.content)
    assert check["snapshot"] == meta["signature"] and check["evidence_id"] == doc["id"]
    assert check["checked_at"] == doc["fetched_at"] == fetched
    assert check["source_date"] == detail["observed_at"]
    store = EvidenceStore(db)
    saved = dumps([row, doc, skipped, store.body(doc)])
    for raw in (PRIVATE, "Bearer", "0.37", "0.43", "0.309999999999", book["rules_primary"]):
        assert raw not in saved
    for strict in (True, False):
        with pytest.raises(ValueError, match="isolation"):
            store.read(doc["id"], as_of=db.clock(), strict=strict)
    db.clock = lambda: NOW + timedelta(seconds=10)
    with pytest.raises(market.NoComparison) as second:
        market.observe(db, fid, transport=httpx.MockTransport(_forbid))
    assert second.value.code == first.value.code == code
    assert str(second.value) == str(first.value) and _attempts(db) == [row]
    after = db.integrity()
    assert after == {
        **before,
        "checks": before["checks"] + 1,
        "evidence": before["evidence"] + 1,
        "artifacts": before["artifacts"] + 1,
    }
    audit.audit(db)


def test_diagnostics_identify_individual_rules_without_echoing_values(pair, db):
    fid, book = pair
    with db.tx() as t:
        rule = market.Rule.model_validate_json(t.scalar("SELECT rule_json FROM questions"))
    for field, value in {
        "ticker": PRIVATE,
        "event_ticker": PRIVATE,
        "market_type": PRIVATE,
        "status": PRIVATE,
        "result": False,
        "strike_type": "greater_or_equal",
        "floor_strike": PRIVATE,
        "cap_strike": 0,
        "is_provisional": 0,
        "open_time": iso(db.clock()),
        "close_time": iso(rule.window_end),
        "rules_primary": None,
        "rules_secondary": PRIVATE,
    }.items():
        with pytest.raises(market.NoComparison) as caught:
            market.parse(rule, {**book, field: value}, db.clock())
        assert caught.value.code == field and PRIVATE not in str(caught.value)
    with db.tx() as t:
        assert market.committed_attempt(t, fid) is None


@pytest.mark.parametrize("first", ["success", "failure"])
@pytest.mark.parametrize("late", ["success", "failure"])
def test_inflight_response_must_honor_the_already_committed_winner(db, pair, first, late):
    fid, book = pair

    def respond(_):
        if first == "success":
            assert _observe(db, fid, _reply(db, book))["market"] == 0.4
        else:
            with pytest.raises(market.NoComparison, match="not_listed"):
                _observe(db, fid, httpx.Response(404))
        db.clock = lambda: NOW + timedelta(seconds=8)
        update = {"yes_bid_dollars": "0.42"} if late == "success" else {"status": "closed"}
        return _reply(db, {**book, **update})

    wire = httpx.MockTransport(respond)
    if first == "success":
        assert market.observe(db, fid, transport=wire)["reused"]
    else:
        with pytest.raises(market.NoComparison, match="not_listed"):
            market.observe(db, fid, transport=wire)
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence WHERE isolation='quote'") == 1
        assert t.scalar("SELECT COUNT(*) FROM market_checks") == int(first == "success")
        assert t.scalar("SELECT COUNT(*) FROM quotes") == int(first == "success")
        assert t.scalar("SELECT COUNT(*) FROM forecasts WHERE arm IN ('market','blend')") == (
            2 if first == "success" else 0
        )
        assert not t.scalar("SELECT COUNT(*) FROM signals")
    assert len(_attempts(db)) == int(first == "failure")
    audit.audit(db)


def test_simultaneous_writers_return_the_same_terminal_outcome(db, pair):
    fid, book = pair
    ready = Barrier(2, timeout=10)

    def attempt(response):
        def respond(_):
            ready.wait()
            return response

        try:
            return market.observe(db, fid, transport=httpx.MockTransport(respond))["status"]
        except market.NoComparison as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(attempt, [_reply(db, book), httpx.Response(404)])
    assert a == b and a in ("matched", "not_listed")
    counts = db.integrity()
    assert counts["quotes"] == counts["market_checks"] == int(a == "matched")
    assert counts["quotes"] + len(_attempts(db)) == 1
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence WHERE isolation='quote'") == 1
    audit.audit(db)


@pytest.mark.parametrize("inflight", [False, True])
def test_historical_skip_is_final_even_without_an_artifact(db, pair, inflight):
    fid, book = pair
    job = jobs.claim(db, kinds=("quote",))

    def skip():
        result = dict(skipped=True, status="unmatched", reason=PRIVATE, freeze_id=fid)
        assert jobs.finish(db, job, result=result) == "skipped"

    def respond(_):
        skip()
        return _reply(db, book)

    if not inflight:
        skip()
    with pytest.raises(market.NoComparison) as caught:
        market.observe(db, fid, transport=httpx.MockTransport(respond if inflight else _forbid))
    assert PRIVATE not in str(caught.value) and not _attempts(db)
    assert db.integrity()["quotes"] == db.integrity()["market_checks"] == 0


def test_worker_can_acknowledge_a_committed_rejection_without_new_io(db, pair, monkeypatch):
    fid, book = pair
    job = jobs.claim(db, kinds=("quote",))
    response = _reply(db, {**book, "rules_secondary": PRIVATE})
    with pytest.raises(market.NoComparison) as caught:
        _observe(db, fid, response, lease=jobs.guard(db, job))
    (saved,) = _attempts(db)
    monkeypatch.setattr(market.httpx, "Client", _forbid)
    assert jobs.worker(db, job["id"], job["lease"]) == 0
    with db.tx() as t:
        row = t.one("SELECT status,result FROM jobs WHERE id=?", [job["id"]])
        log = t.scalar(
            "SELECT detail FROM job_log WHERE job_id=? AND status='skipped'", [job["id"]]
        )
    result = json.loads(row["result"])
    assert row["status"] == "skipped" and result["status"] == "unmatched"
    assert result["reason"] == str(caught.value) and result["freeze_id"] == fid
    assert all(raw not in dumps([row, log]) for raw in (PRIVATE, "0.37", "0.43"))
    assert _attempts(db) == [saved]


def test_existing_quote_wins_over_legacy_skip_but_stays_subject_to_quarantine(db, pair):
    fid, book = pair
    job = jobs.claim(db, kinds=("quote",))
    accepted = _observe(db, fid, _reply(db, book))
    assert jobs.finish(db, job, result={"skipped": True, "reason": PRIVATE}) == "skipped"
    wire = httpx.MockTransport(_forbid)
    assert market.observe(db, fid, transport=wire)["id"] == accepted["id"]
    operations.quarantine(db, fid, "synthetic quarantine")
    assert market.observe(db, fid, transport=wire)["status"] == "ineligible"
    assert not _attempts(db) and db.integrity()["quotes"] == 1


@pytest.mark.parametrize("accepted", [False, True])
def test_monitor_neither_consumes_nor_resets_first_pair(db, pair, accepted):
    fid, book = pair
    with pytest.raises(market.NoComparison):
        _observe(db, fid, httpx.Response(404), monitor=True)
    assert not _attempts(db) and not db.integrity()["market_checks"]
    if accepted:
        assert _observe(db, fid, _reply(db, book))["status"] == "matched"
    else:
        with pytest.raises(market.NoComparison, match="not_listed"):
            _observe(db, fid, httpx.Response(404))
    attempts = _attempts(db)
    db.clock = lambda: NOW + timedelta(minutes=10)
    assert _observe(db, fid, _reply(db, book), monitor=True)["status"] == "observed"
    with pytest.raises(market.NoComparison):
        _observe(db, fid, _reply(db, {**book, "result": "yes"}), monitor=True)
    if accepted:
        assert market.observe(db, fid, transport=httpx.MockTransport(_forbid))["reused"]
    else:
        with pytest.raises(market.NoComparison, match="not_listed"):
            market.observe(db, fid, transport=httpx.MockTransport(_forbid))
    assert _attempts(db) == attempts and db.integrity()["quotes"] == int(accepted)


def test_transient_and_invalid_responses_do_not_choose_a_pair(db, pair):
    fid, book = pair
    before = db.integrity()
    for response in (
        httpx.Response(503),
        httpx.Response(200, json={"market": book}),
        httpx.Response(200, headers={"date": PRIVATE}),
        httpx.Response(200, headers={"date": format_datetime(db.clock())}, text=PRIVATE),
        httpx.Response(200, headers={"date": format_datetime(NOW - market.MAX_AGE)}),
        httpx.Response(200, headers={"date": format_datetime(NOW + timedelta(seconds=4))}),
    ):
        with pytest.raises(DataError) as caught:
            _observe(db, fid, response)
        assert not isinstance(caught.value, market.NoComparison)
        assert PRIVATE not in str(caught.value)

    def unavailable(_):
        raise httpx.ConnectError(PRIVATE)

    with pytest.raises(ConnectionError) as failure:
        market.observe(db, fid, transport=httpx.MockTransport(unavailable))
    assert PRIVATE not in str(failure.value)
    with pytest.raises(RateLimited):
        _observe(db, fid, httpx.Response(429))
    assert db.integrity() == before
    assert _observe(db, fid, _reply(db, book))["status"] == "matched"


@pytest.mark.parametrize(
    "date", [PRIVATE, format_datetime(NOW - market.MAX_AGE), format_datetime(NOW)]
)
def test_missing_listing_is_final_but_never_invents_a_source_clock(db, pair, date):
    fid, _ = pair
    with pytest.raises(market.NoComparison, match="not_listed"):
        _observe(db, fid, httpx.Response(404, headers={"Date": date}))
    (attempt,) = _attempts(db)
    assert json.loads(attempt["detail"])["observed_at"] == (
        iso(NOW) if date == format_datetime(NOW) else None
    )
    with pytest.raises(market.NoComparison, match="not_listed"):
        market.observe(db, fid, transport=httpx.MockTransport(_forbid))


def test_only_in_window_failures_are_receipted(db, pair):
    fid, book = pair
    before = db.integrity()
    for when in (NOW, NOW + market.MAX_SKEW + timedelta(microseconds=1)):
        db.clock = lambda: when
        with pytest.raises(market.NoComparison):
            market.observe(db, fid, transport=httpx.MockTransport(_forbid))

    def late(_):
        db.clock = lambda: NOW + market.MAX_SKEW + timedelta(microseconds=1)
        return httpx.Response(404)

    db.clock = lambda: NOW + market.MAX_SKEW
    with pytest.raises(DataError):
        market.observe(db, fid, transport=httpx.MockTransport(late))
    assert db.integrity() == before
    db.clock = lambda: NOW + market.MAX_SKEW
    response = httpx.Response(
        200,
        headers={"Date": format_datetime(db.clock() - market.MAX_AGE)},
        json={"market": {**book, "yes_bid_dollars": "0.30"}},
    )
    with pytest.raises(market.NoComparison, match="spread"):
        _observe(db, fid, response)
    with db.tx() as t:
        assert market.committed_attempt(t, fid)["skipped"]


@pytest.mark.parametrize("accepted", [False, True])
def test_quarantine_during_io_wins_before_publication(db, pair, accepted):
    fid, book = pair

    def respond(_):
        operations.quarantine(db, fid, "synthetic quarantine")
        return _reply(db, book) if accepted else httpx.Response(404)

    for handler in (respond, _forbid):
        result = market.observe(db, fid, transport=httpx.MockTransport(handler))
        assert result["status"] == "ineligible"
    assert not _attempts(db)
    with db.tx() as t:
        assert not t.scalar("SELECT COUNT(*) FROM evidence WHERE isolation='quote'")
        assert not t.scalar("SELECT COUNT(*) FROM quotes")


def test_lease_loss_rolls_back_rejection_and_check_together(db, pair):
    fid, book = pair
    before = db.integrity()

    def lease(t):
        if t.scalar("SELECT 1 FROM artifacts WHERE kind='quote_attempt'"):
            raise jobs.LostLease("interrupted before commit")

    with pytest.raises(jobs.LostLease):
        _observe(db, fid, httpx.Response(404), lease=lease)
    assert db.integrity() == before
    assert _observe(db, fid, _reply(db, book))["status"] == "matched"


def test_unbound_receipt_fails_closed_without_forwarding_detail(db, pair):
    fid, _ = pair
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id=key("quote_attempt", fid),
            kind="quote_attempt",
            detail=dumps({"freeze_id": fid, "reason": PRIVATE}),
            created_at=db.now(),
        )
    with pytest.raises(InvalidLedger) as caught:
        market.observe(db, fid, transport=httpx.MockTransport(_forbid))
    assert PRIVATE not in str(caught.value)
