"""Reassess retained official facts through real updates, settlement and owner review."""

from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest
import test_owner_review as owner
from test_owner_review import DAY, MINUTE, START
from test_truth_crosscheck_final import PACKAGE, _asset

from predictor.nextgen import (
    audit,
    contracts,
    forecasting,
    interaction,
    jobs,
    polls,
    review,
    science,
    settlement,
    sources,
    views,
)
from predictor.nextgen.common import instant, iso
from predictor.nextgen.db import InvalidLedger, Ledger

db = owner.db  # Temporary SQLite, no settings, network, model or search.
HOUR = timedelta(hours=1)
BTC = "price:BTC-USD:3600"
END = START + 8 * HOUR


def _reopen(db, at):
    restored = Ledger(db.config, clock=lambda: at)
    assert not restored.pg and not restored.init()
    return restored


def _wire(db, response, *, dated=True):
    def serve(request):
        headers = {"date": format_datetime(db.clock(), usegmt=True)} if dated else {}
        return httpx.Response(200, json=response(request.url), headers=headers)

    return sources.Feeds(db, transport=httpx.MockTransport(serve), settings=object())


def _prices(db, *, peak=None, jump=None):
    """Offsets name opening hours. A peak touches 107, a jump also closes at 106."""

    def response(url):
        assert url.host == "api.exchange.coinbase.com" and url.params["granularity"] == "3600"
        end = instant(url.params["end"]) if "end" in url.params else db.clock()
        bars = []
        for i in range(-48, (end - START) // HOUR):
            close = 106 if i == jump else 100 + (i % 3 - 1) / 2
            high = 107 if i in (peak, jump) else 101
            bars.append([int((START + i * HOUR).timestamp()), 99, high, 100, close, 10])
        return bars[::-1]

    return _wire(db, response)


def _price_question(db, measurement, threshold, *, end=END):
    proposal = contracts.propose(
        _prices(db).fetch(BTC),
        now=db.clock(),
        measurement=measurement,
        operator="ge",
        threshold=threshold,
        until=end,
    )
    return proposal.enroll(db, "benchmark")


def _cases(db):
    with db.tx() as t:
        return {c["question_id"]: c for c in review.list_reviews(t)}


def _answer(db, qid):
    return interaction.ask(db, interaction.Request(action="question", question_id=qid))["outcome"]


@pytest.mark.parametrize("last_peak", [3, None, 6], ids=["unchanged", "erased", "retimed"])
def test_touch_seen_on_refresh_survives_restart_and_final_candle_update(db, last_peak):
    qid = _price_question(db, "touch", 105)
    first = forecasting.issue(db, qid, feeds=_prices(db))
    db.clock = lambda: START + 2 * HOUR + 3 * MINUTE
    second = forecasting.issue(db, qid, feeds=_prices(db), reason="新一根收盘")
    assert first["decision"] == second["decision"] == "forecast"
    db.clock = lambda: START + 4 * HOUR + 3 * MINUTE
    stopped = forecasting.issue(db, qid, feeds=_prices(db, peak=3), reason="核查触及")
    assert stopped["skipped"] and stopped["probability"] is None
    pending = views.detail(db, qid)
    (witness,) = pending["resolution"]["evidence_ids"]
    latest, original = pending["forecasts"]
    assert latest["freeze_id"] == second["freeze_id"]
    assert original["freeze_id"] == first["freeze_id"]
    assert latest["previous"] == first["probability"]
    assert latest["added_ids"] == second["evidence_ids"] != first["evidence_ids"]

    db = _reopen(db, END + 3 * MINUTE)
    result = settlement.settle(db, qid, feeds=_prices(db, peak=last_peak))
    if last_peak == 3:
        assert (result["status"], result["outcome"]) == ("verified", 1)
        assert settlement.settle(db, qid)["observed_at"] == iso(START + 3 * HOUR)
        assert audit.audit(db)["eligible_score_rows"]["official"] == 2
        assert not _cases(db)
        return
    # A later high cannot erase the earlier completed bar or move first knowledge forward.
    counts = db.integrity()
    assert (result["status"], result["outcome"], counts["scores"]) == ("review", None, 0)
    assert not counts["resolutions"]
    assert witness in _cases(db)[qid]["evidence_ids"] and len(result["evidence_ids"]) >= 2


def test_higher_barrier_cannot_be_hit_before_a_lower_one_on_the_same_market(db):
    high = _price_question(db, "touch", 106)
    low = _price_question(db, "touch", 104)
    db.clock = lambda: END + 3 * MINUTE
    assert settlement.settle(db, high, feeds=_prices(db, peak=2))["outcome"] == 1
    assert settlement.settle(db, high)["observed_at"] == iso(START + 2 * HOUR)
    db = _reopen(db, END + 4 * MINUTE)
    # Both archives have the very same maximum and imply YES. Only the clocks disagree.
    current = settlement.settle(db, low, feeds=_prices(db, peak=5))
    assert (current["status"], current["outcome"], _answer(db, high)["status"]) == (
        "review",
        None,
        "review",
    )
    assert set(_cases(db)) == {high, low}


def _conflict(db):
    touch = _price_question(db, "touch", 104)
    close = _price_question(db, "close", 104)
    assert forecasting.issue(db, touch, feeds=_prices(db))["decision"] == "forecast"
    db.clock = lambda: END + 3 * MINUTE
    miss = settlement.settle(db, touch, feeds=_prices(db))
    assert miss["outcome"] == 0 and miss["scored"] > 0
    db.clock = lambda: END + 4 * MINUTE
    clash = settlement.settle(db, close, feeds=_prices(db, jump=7))
    assert (clash["status"], clash["outcome"]) == ("review", None)
    assert {q: c["kind"] for q, c in _cases(db).items()} == {
        touch: "exclusion",
        close: "adjudication",
    }
    return touch, close


@pytest.mark.parametrize("adjacent", [False, True], ids=["same_close", "next_close"])
def test_third_question_cannot_reuse_a_disputed_close_after_restart(db, adjacent):
    third = _price_question(db, "close", 105, end=END + HOUR if adjacent else END)
    assert forecasting.issue(db, third, feeds=_prices(db))["decision"] == "forecast"
    touch, close = _conflict(db)
    before = db.integrity()
    db = _reopen(db, END + HOUR + 3 * MINUTE)
    result = settlement.settle(db, third, feeds=_prices(db, jump=8 if adjacent else 7))
    if adjacent:
        assert result["outcome"] == 1 and result["scored"] > 0
        assert set(_cases(db)) == {touch, close}
        return
    assert (result["status"], result["outcome"], result["scored"]) == ("review", None, 0)
    assert set(_cases(db)) == {touch, close, third}
    assert db.integrity()["scores"] == before["scores"]
    assert not audit.audit(db)["eligible_score_rows"]


def test_owner_hold_and_settle_retry_agree_after_score_exclusion(db):
    touch, close = _conflict(db)
    case = _cases(db)[touch]
    rid = case["review_id"]
    review.add_note(
        db, touch, rid, action="handoff", evidence_ids=case["evidence_ids"], note="核对收盘与高点"
    )
    db = _reopen(db, END + 10 * MINUTE)
    batch = review.recheck_reviews(db)
    assert (batch["held"], batch["verified"]) == (2, 0)
    assert all(item["reused"] for item in review.recheck_reviews(db)["items"])
    assert review.review_detail(db, touch, rid)["status"] == "review"
    assert _cases(db)[touch]["handed_off"]
    assert science.report(db, "benchmark", "first")["disputed"] == 1
    history = audit.audit(db)
    assert history["counts"]["scores"] > 0 and not history["eligible_score_rows"]
    assert history["adjudications"][0]["disputed"]
    for qid in (close, touch):
        answer = _answer(db, qid)
        assert (answer["status"], answer["outcome"]) == ("review", None)
        retry = settlement.settle(db, qid)
        assert retry["reused"]
        assert (retry["status"], retry["outcome"]) == (answer["status"], answer["outcome"])
    assert db.integrity() == history["counts"]


def _index(db, release=None, *, dated=True):
    def response(url):
        assert url.host == "pypi.org" and url.path in (
            "/pypi/audit-dist/json",
            "/pypi/audit_dist/json",
        )
        releases = {}
        for i, age in enumerate((72, 64, 51, 46, 37, 28, 22, 15, 10, 1)):
            version = f"1.0.{i}"
            releases[version] = [_asset(version, START - age * DAY)]
        if release is not None:
            file = _asset("2.0.0", START + 3 * DAY)
            releases["2.0.0"] = [dict(file, yanked=release == "yanked")]
        return {"info": {"name": "audit-dist"}, "releases": releases}

    return _wire(db, response, dated=dated)


def _release_question(db):
    feed = _index(db).fetch(PACKAGE)
    plan = contracts.propose(feed, now=db.clock(), days=7)
    qid = plan.enroll(db, "benchmark")
    assert forecasting.issue(db, qid, feeds=_index(db))["decision"] == "forecast"
    return qid, plan.rule.window_end


def test_repeated_wait_after_lost_source_clock_displays_the_current_check(db):
    qid, end = _release_question(db)
    db.clock = lambda: end + 5 * MINUTE
    waiting = settlement.settle(db, qid, feeds=_index(db))
    db.clock = lambda: end + 15 * MINUTE
    unavailable = settlement.settle(db, qid, feeds=_index(db, dated=False))
    db = _reopen(db, end + 25 * MINUTE)
    recovered = settlement.settle(db, qid, feeds=_index(db))
    assert waiting == recovered and waiting["reason"] != unavailable["reason"]
    assert recovered["status"] == "pending" and not db.integrity()["scores"]
    with db.tx() as t:
        latest = polls.recent(t, iso(end), db.now())[qid]
    assert latest["state"] == "waiting" and latest["valid_at"] == db.now()
    # Deduplicating an identical judgment must not resurrect the intervening outage.
    question = views.detail(db, qid)
    assert (question["judged_at"], _answer(db, qid)["reason"]) == (db.now(), recovered["reason"])


@pytest.mark.parametrize("adapter", [PACKAGE, "tech:audit_dist"], ids=["same_url", "alias"])
def test_yank_after_first_complete_index_keeps_both_receipts_through_owner_review(db, adapter):
    qid, end = _release_question(db)
    db.clock = lambda: end + 2 * HOUR
    original = _index(db, "listed").fetch(adapter)
    assert original.last["version"] == "2.0.0"
    db = _reopen(db, end + 3 * HOUR)
    removed = settlement.settle(db, qid, feeds=_index(db, "yanked"))
    assert (removed["status"], removed["outcome"], removed["scored"]) == ("review", None, 0)
    rid = _cases(db)[qid]["review_id"]
    detail = review.review_detail(db, qid, rid)
    refs = {e["id"]: e["checked_at"] for e in detail["evidence"] if e["intact"]}
    assert len(refs) == 2 and refs[original.ids[0]] == iso(end + 2 * HOUR)
    assert db.now() in refs.values()
    review.add_note(db, qid, rid, action="handoff", note="检查撤回时点", evidence_ids=list(refs))
    db.clock = lambda: end + 4 * HOUR
    _index(db, "listed").fetch(PACKAGE)
    batch = review.recheck_reviews(db)
    assert (batch["held"], batch["verified"]) == (1, 0)
    assert db.integrity()["scores"] == db.integrity()["resolutions"] == 0
    answer = _answer(db, qid)
    assert (answer["status"], answer["outcome"]) == ("review", None)
    assert set(answer["evidence_ids"]) == set(refs)
    assert set(refs) <= {e["id"] for e in views.detail(db, qid)["evidence"]}


def test_earlier_scored_filing_is_quarantined_when_a_second_window_finds_its_withdrawal(db):
    short = owner._enroll(db, days=7, issue=True)
    long = owner._enroll(db, days=10)
    db.clock = lambda: START + 13 * DAY
    first = settlement.settle(db, short, feeds=owner._wire(db, hit=4))
    assert first["outcome"] == 1 and first["scored"] > 0
    db = _reopen(db, START + 14 * DAY)
    later = settlement.settle(db, long, feeds=owner._wire(db))
    assert (later["status"], later["outcome"]) == ("review", None)
    assert set(first["evidence_ids"]) < set(later["evidence_ids"])
    assert review.recheck_reviews(db)["verified"] == 0
    report = audit.audit(db)
    assert report["counts"]["scores"] == first["scored"]
    assert (_answer(db, short)["status"], report["eligible_score_rows"].get("official", 0)) == (
        "review",
        0,
    )
    assert set(_cases(db)) == {short, long}
    assert science.report(db, "benchmark", "first")["disputed"] == 1


def test_dispute_overrides_a_committed_job_without_rewriting_its_scores(db):
    close = _price_question(db, "close", 104)
    touch = _price_question(db, "touch", 105)
    assert forecasting.issue(db, close, feeds=_prices(db))["decision"] == "forecast"
    db.clock = lambda: END + 3 * MINUTE
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="resolve", payload={"qid": close}, token=close, now=db.now())
    task = jobs.claim(db, jid=jid)
    lease = jobs.guard(db, task)
    first = settlement.settle(db, close, feeds=_prices(db, jump=7), lease=lease, job_id=jid)
    assert first["outcome"] == 1 and first["scored"] > 0
    db.clock = lambda: END + 4 * MINUTE
    second = settlement.settle(db, touch, feeds=_prices(db))
    assert second["status"] == "review"
    before = db.integrity()
    retry = settlement.settle(db, close, lease=lease, job_id=jid)
    assert (retry["status"], retry["outcome"], retry["scored"]) == ("review", None, 0)
    detail = views.detail(db, close)
    assert detail["judged_at"] == db.now()
    assert detail["forecasts"][0]["brier"] is None
    for qid in (touch, close):
        case = _cases(db)[qid]
        refs = review.review_detail(db, qid, case["review_id"])["evidence"]
        assert len(refs) == 2 and all(r["intact"] for r in refs)
        assert {r["id"] for r in refs} == set(_answer(db, qid)["evidence_ids"])
    assert before == db.integrity() and before["scores"] == first["scored"]


def test_disputed_high_does_not_disqualify_the_low_of_the_same_window(db):
    low = contracts.propose(
        _prices(db).fetch(BTC),
        now=START,
        measurement="touch",
        operator="le",
        threshold=98,
        until=END,
    ).enroll(db, "benchmark")
    touch, close = _conflict(db)
    db.clock = lambda: END + 5 * MINUTE
    assert settlement.settle(db, low, feeds=_prices(db))["outcome"] == 0
    assert set(_cases(db)) == {touch, close}


@pytest.mark.parametrize("first_is_strict", [True, False])
def test_strict_and_inclusive_barriers_share_the_first_trade_only_when_implied(db, first_is_strict):
    strict = contracts.propose(
        _prices(db).fetch(BTC),
        now=START,
        measurement="touch",
        operator="gt",
        threshold=101,
        until=END,
    ).enroll(db, "benchmark")
    inclusive = _price_question(db, "touch", 101)
    db.clock = lambda: END + 3 * MINUTE
    for qid in (strict, inclusive) if first_is_strict else (inclusive, strict):
        assert settlement.settle(db, qid, feeds=_prices(db, peak=5))["outcome"] == 1
    assert settlement.settle(db, strict)["observed_at"] == iso(START + 5 * HOUR)
    assert settlement.settle(db, inclusive)["observed_at"] == iso(START + HOUR)
    assert not _cases(db)


def test_earlier_close_already_through_barrier_disputes_a_later_first_touch(db):
    close = _price_question(db, "close", 110, end=START + 3 * HOUR)
    touch = _price_question(db, "touch", 105)
    db.clock = lambda: END + 3 * MINUTE
    assert settlement.settle(db, close, feeds=_prices(db, jump=2))["outcome"] == 0
    # The raw close was 106. Both binary answers and the maximum can agree.
    later = settlement.settle(db, touch, feeds=_prices(db, peak=6))
    assert (later["status"], later["outcome"]) == ("review", None)
    assert set(_cases(db)) == {close, touch}


def test_historical_review_still_explains_both_sources_after_a_late_pending_row(db):
    qid = owner._enroll(db)
    _, target, prior = owner._legacy(db, qid)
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
    reply = _answer(db, qid)
    assert reply["status"] == "review" and reply["evidence_ids"] == [target, prior]
    assert reply["reason"] == settlement.settle(db, qid)["reason"]


@pytest.mark.parametrize("before_close", [True, False], ids=["legal_yank", "undated_alias"])
def test_nonfinal_alias_is_not_a_complete_post_window_receipt(db, before_close):
    qid, end = _release_question(db)
    db.clock = lambda: end - HOUR if before_close else end + HOUR
    _index(db, "listed", dated=before_close).fetch("tech:audit_dist")
    db.clock = lambda: end + 2 * HOUR
    result = settlement.settle(db, qid, feeds=_index(db, "yanked"))
    assert result["outcome"] == 0 and result["scored"] > 0
    assert not _cases(db)


def test_unrelated_sec_window_keeps_its_score_when_the_same_index_loses_a_later_filing(db):
    short = owner._enroll(db, days=7, issue=True)
    long = owner._enroll(db, days=10)
    db.clock = lambda: START + 13 * DAY
    first = settlement.settle(db, short, feeds=owner._wire(db, hit=8))
    assert first["outcome"] == 0 and first["scored"] > 0
    db.clock = lambda: START + 14 * DAY
    later = settlement.settle(db, long, feeds=owner._wire(db))
    assert later["status"] == "review" and set(first["evidence_ids"]) < set(later["evidence_ids"])
    assert set(_cases(db)) == {long}
    assert _answer(db, short)["outcome"] == 0
    assert audit.audit(db)["eligible_score_rows"]["official"] == 1


@pytest.mark.parametrize("threshold", [104, 108], ids=["implied_hit", "unreached_barrier"])
def test_settling_a_sibling_first_checks_the_recorded_trade_against_its_own_threshold(
    db, threshold
):
    seen = _price_question(db, "touch", 106)
    sibling = _price_question(db, "touch", threshold)
    db.clock = lambda: START + 4 * HOUR + 3 * MINUTE
    assert forecasting.issue(db, seen, feeds=_prices(db, peak=3))["skipped"]
    (witness,) = _answer(db, seen)["evidence_ids"]
    db = _reopen(db, END + 3 * MINUTE)
    result = settlement.settle(db, sibling, feeds=_prices(db, peak=6))
    if threshold == 108:
        assert result["outcome"] == 0 and not _cases(db)
        return
    assert (result["status"], result["outcome"], result["scored"]) == ("review", None, 0)
    assert witness in result["evidence_ids"]
    assert settlement.settle(db, seen, feeds=_prices(db, peak=3))["status"] == "review"
    assert not db.integrity()["resolutions"]


def test_disputed_close_cannot_be_cleared_by_a_fresh_copy_matching_the_old_low_tape(db):
    third = _price_question(db, "close", 110)
    touch, close = _conflict(db)
    db.clock = lambda: END + 5 * MINUTE
    result = settlement.settle(db, third, feeds=_prices(db))
    assert (result["status"], result["outcome"]) == ("review", None)
    assert set(_cases(db)) == {touch, close, third}
    assert set(_answer(db, close)["evidence_ids"]) <= set(result["evidence_ids"])


def test_similar_pypi_project_is_not_an_alias(db):
    qid, end = _release_question(db)
    db.clock = lambda: end + 2 * HOUR

    def separate(url):
        assert url.path == "/pypi/audit-dist-extra/json"
        releases = {}
        for version, stamp in (("1.0.0", START - DAY), ("2.0.0", START + 3 * DAY)):
            file = _asset(version, stamp)
            for field in ("url", "filename"):
                file[field] = file[field].replace("audit_dist", "audit_dist_extra")
            releases[version] = [file]
        return {"info": {"name": "audit-dist-extra"}, "releases": releases}

    other = _wire(db, separate).fetch("tech:audit-dist-extra")
    db.clock = lambda: end + 3 * HOUR
    result = settlement.settle(db, qid, feeds=_index(db))
    assert result["outcome"] == 0 and not _cases(db)
    assert not set(other.ids).intersection(result["evidence_ids"])


def test_current_views_do_not_expose_an_excluded_verdict_as_a_live_judgment(db):
    touch, _ = _conflict(db)
    with db.tx() as t:
        questions = [q for e in views.world(t, db.now()) for q in e["questions"]]
    summary = next(q for q in questions if q["id"] == touch)
    for item in (summary, views.detail(db, touch)):
        assert item["status"] == item["judge"] == "review"
        assert item["outcome"] is None and item["result"] != "verified"
        assert item["verified_at"] is None and item["judged_at"] == db.now()
        assert item["judge_reason"] == item["excluded"]
    (historical,) = audit.audit(db)["adjudications"]
    assert historical["outcome"] == 0 and historical["disputed"]


def test_pending_receipt_later_than_the_read_clock_cannot_replace_an_earlier_check(db):
    qid, end = _release_question(db)
    db.clock = lambda: end + 5 * MINUTE
    waiting = settlement.settle(db, qid, feeds=_index(db))
    db.clock = lambda: end + 15 * MINUTE
    missing = settlement.settle(db, qid, feeds=_index(db, dated=False))
    assert missing["reason"] != waiting["reason"]
    db = _reopen(db, end + 10 * MINUTE)
    reply = _answer(db, qid)
    assert reply["reason"] == waiting["reason"]
    assert reply["judged_at"] == iso(end + 5 * MINUTE)
    db.clock = lambda: end + 20 * MINUTE
    assert _answer(db, qid)["reason"] == missing["reason"]


def test_withdrawal_from_another_issuer_cannot_exclude_the_scored_filing(db, monkeypatch):
    short = owner._enroll(db, days=7, issue=True)
    long = owner._enroll(db, days=10)
    db.clock = lambda: START + 13 * DAY
    assert settlement.settle(db, short, feeds=owner._wire(db, hit=4))["outcome"] == 1
    other = "0000000002"
    adapter = f"corporate:{other}:2.02"
    owner._wire(db, other, hit=4).fetch(adapter)
    db.clock = lambda: START + 14 * DAY
    wrong = owner._wire(db, other).fetch(adapter)
    feeds = owner._wire(db)
    monkeypatch.setattr(feeds, "fetch", lambda *args, **kwargs: wrong)
    assert settlement.settle(db, long, feeds=feeds)["status"] == "review"
    assert set(_cases(db)) == {long}
    assert _answer(db, short)["outcome"] == 1
    assert audit.audit(db)["eligible_score_rows"]["official"] == 1


def test_attempt_without_a_certified_resolution_cannot_publish_a_label(db):
    qid = _price_question(db, "touch", 105)
    db.clock = lambda: END + 3 * MINUTE
    before = db.integrity()
    with pytest.raises(InvalidLedger), db.tx(write=True) as t:
        q = t.one("SELECT * FROM questions WHERE id=?", [qid])
        claimed = dict(question_id=qid, status="verified", outcome=1, reason="模型推测")
        polls.record(t, q, db.now(), claimed, None, waiting=False)
    assert db.integrity() == before
    assert _answer(db, qid)["outcome"] is None
