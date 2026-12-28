"""A directory check commits independently of the task that may later announce it."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pytest
import test_evidence_clock_review as clocks
import test_reliability_review as packages
import test_reporting_continuity_review as filings
from test_early_observation import _observed
from test_reporting_continuity_review import DAY, HOUR, MINUTE, START

from predictor.nextgen import (
    contracts,
    delivery_cohort,
    delivery_proof,
    forecasting,
    polls,
    reading,
    settlement,
    sources,
)
from predictor.nextgen.common import dumps, iso
from predictor.nextgen.db import Ledger

db, index = filings.db, packages.index
SEC = f"corporate:{filings.CIK}:2.02"


def _checked(db, qid, feed):
    with db.tx() as t:
        doc, check = polls.source_receipt(t, feed.ids[0], db.now())
    assert doc == feed.evidence[0] and check["checked_at"] == check["source_date"] == db.now()
    assert not _observed(db, qid)
    return doc["id"]


def _stopped(db, qid, result, eid):
    counts = db.integrity()
    issued = ("freezes", "forecasts", "research", "readings", "requests")
    settled = ("adjudications", "resolutions", "scores")
    receipt = ("decision", "probability", "issued_at", "strict_blind")
    assert {k: counts[k] for k in issued + settled if counts[k]} == {}, {
        k: result.get(k) for k in receipt
    }
    assert result.get("skipped") and result["reason"] == forecasting.OBSERVED, result
    marker = _observed(db, qid)
    assert result["probability"] is None and marker and marker["evidence_id"] == eid


def test_future_week_check_after_cutoff_can_only_stop_the_live_issue(db, index, monkeypatch):
    db.clock = lambda: packages.START
    slot = delivery_cohort.slots(iso(packages.START - DAY))[0]
    feeds = sources.Feeds(db, settings=object())
    seed = feeds.fetch("tech:" + slot.project)
    live = contracts.propose(seed, now=db.clock(), days=7)
    qid = live.enroll(db, "benchmark")
    investigate = forecasting.investigate
    eid = None

    def interleave(db, study, feed, **kwargs):
        nonlocal eid
        investigate(db, study, feed, **kwargs)
        assert study.decision == "forecast" and study.ids == seed.ids
        index.releases.append(live.rule.window_start)
        db.clock = lambda: live.rule.window_start + MINUTE
        reader = Ledger(db.config, clock=db.clock)
        other = sources.Feeds(reader, settings=object())
        with ThreadPoolExecutor(max_workers=1) as pool:
            fresh, ref, _ = pool.submit(delivery_proof.collect, reader, slot, other).result()
        assert study.cutoff < fresh.fetched_at < slot.start
        assert contracts.observed_in_window(live.rule, fresh)
        assert not contracts.observed_in_window(slot.rule, fresh)
        eid = _checked(db, qid, fresh)
        assert eid == ref["evidence_id"] and eid not in study.ids

    monkeypatch.setattr(forecasting, "investigate", interleave)
    result = forecasting.issue(db, qid, feeds=feeds, feed=seed)
    _stopped(db, qid, result, eid)


@pytest.mark.parametrize("late", [False, True], ids=["forecast", "engine-abstention"])
def test_edgar_check_during_research_wins_even_if_both_checks_share_a_tick(db, monkeypatch, late):
    feeds, qid, end = filings._enroll(db)
    # Near the deadline the same historical intervals exhaust the engine's risk set.
    db.clock = lambda: end - HOUR if late else START + HOUR
    investigate = forecasting.investigate
    eid = None

    def interleave(db, study, feed, **kwargs):
        nonlocal eid
        assert not contracts.observed_in_window(study.rule, feed)
        _checked(db, qid, feed)
        feeds.hit = db.clock() - MINUTE
        fresh = feeds.fetch(SEC)
        assert feed.fetched_at == fresh.fetched_at and feed.ids != fresh.ids
        assert contracts.observed_in_window(study.rule, fresh)
        eid = _checked(db, qid, fresh)
        investigate(db, study, feed, **kwargs)

    monkeypatch.setattr(forecasting, "investigate", interleave)
    result = forecasting.issue(db, qid, feeds=feeds)
    _stopped(db, qid, result, eid)


@pytest.mark.parametrize("adapter", ["tech:reviewlib", SEC], ids=["pypi", "sec"])
def test_withdrawal_before_any_watch_cannot_reopen_issuance_after_restart(db, index, adapter):
    def reader(ledger):
        if adapter == SEC:
            return filings.Filings(ledger)
        return sources.Feeds(ledger, settings=object())

    start = START if adapter == SEC else packages.START
    db.clock = lambda: start
    feeds = reader(db)
    proposal = contracts.propose(feeds.fetch(adapter), now=start, days=7)
    qid = proposal.enroll(db, "benchmark")
    early = forecasting.issue(db, qid, feeds=feeds, token="early")
    assert early["strict_blind"] and early["probability"] is not None
    db.clock = lambda: start + HOUR
    if adapter == SEC:
        feeds.hit = proposal.rule.window_start
    else:
        index.releases.append(proposal.rule.window_start)
    hit = feeds.fetch(adapter)
    assert contracts.observed_in_window(proposal.rule, hit)
    eid = _checked(db, qid, hit)

    # Even a fresh, independently fetched miss must not erase an older positive check.
    db = Ledger(db.config, clock=lambda: start + 2 * HOUR)
    if adapter != SEC:
        index.releases.pop()
    feeds = reader(db)
    missing = feeds.fetch(adapter)
    assert missing.ids != hit.ids and not contracts.observed_in_window(proposal.rule, missing)
    late = forecasting.issue(db, qid, feeds=feeds, feed=missing, token="new")
    marker = _observed(db, qid)
    db.clock = lambda: proposal.rule.window_end + 3 * DAY
    final = settlement.settle(db, qid, feeds=feeds)
    with db.tx() as t:
        scored = t.all(
            """SELECT f.freeze_id FROM forecasts f JOIN scores s ON s.forecast_id=f.id
               WHERE f.question_id=? AND f.arm='official'""",
            [qid],
        )
    if adapter == SEC:
        assert (final["status"], final["outcome"], scored) == ("review", None, [])
        assert eid in final["evidence_ids"]
    else:
        assert (final["status"], final["outcome"]) == ("verified", 0)
        assert scored == [{"freeze_id": early["freeze_id"]}]
    assert db.integrity()["freezes"] == 1, late
    assert late.get("skipped") and late["probability"] is None
    assert marker and marker["evidence_id"] == eid


@pytest.mark.parametrize("kind", ["screened", "primary", "pre-window", "future-check"])
def test_other_receipts_cannot_stop_or_supply_the_frozen_study(db, monkeypatch, kind):
    feeds, qid, _ = filings._enroll(db)
    db.clock = lambda: START + HOUR
    original = feeds.fetch(SEC)
    if kind in ("screened", "primary"):
        collect = feeds.store.collect

        def untrusted(doc, **kwargs):
            if kind == "primary":
                return collect(replace(doc, trust="primary"), structured=True)
            return collect(doc, structured=False)

        monkeypatch.setattr(feeds.store, "collect", untrusted)
        feeds.hit = START + MINUTE
        extra = feeds.fetch(SEC)
        assert extra.last["at"] == iso(feeds.hit)
        assert (extra.evidence[0]["trust"], extra.evidence[0]["isolation"]) == (
            ("primary", "structured") if kind == "primary" else ("official", "screened")
        )
    elif kind == "future-check":
        later = db.clock() + timedelta(microseconds=1)
        other = filings.Filings(Ledger(db.config, clock=lambda: later))
        other.hit = START + MINUTE
        extra = other.fetch(SEC)
        assert extra.fetched_at > db.clock() > other.hit
    else:
        feeds.hit = START + MINUTE / 2
        extra = feeds.fetch(SEC)
    assert extra.ids != original.ids
    result = forecasting.issue(db, qid, feeds=feeds, feed=original)
    assert result["strict_blind"] and result["probability"] is not None
    assert result["evidence_ids"] == original.ids and not _observed(db, qid)


def test_official_preview_at_the_same_project_url_is_not_a_stable_release(db):
    db.clock = lambda: START
    feeds = clocks._packages(db, anchor=START, preview=START + MINUTE)
    seed = feeds.fetch("tech:reviewlib")
    qid = contracts.propose(seed, now=db.clock(), days=7).enroll(db, "benchmark")
    db.clock = lambda: START + 2 * MINUTE
    stable = feeds.fetch(seed.adapter)
    eid, preview = reading.document(feeds, stable, "document:previews")
    assert preview["rows"] == [{"version": "1.1.0rc1", "at": iso(START + MINUTE)}]
    with db.tx() as t:
        assert polls.source_receipt(t, eid, db.now())[0]["url"] == stable.source
    result = forecasting.issue(db, qid, feeds=feeds, feed=stable)
    assert result["probability"] is not None and result["evidence_ids"] == stable.ids
    assert not _observed(db, qid)


def test_empty_matching_sec_projection_is_neither_a_hit_nor_a_voluntary_refusal(db, monkeypatch):
    feeds, qid, _ = filings._enroll(db)
    db.clock = lambda: START + HOUR
    response = feeds.request(f"https://data.sec.gov/submissions/CIK{filings.CIK}.json")
    data = response.json()
    recent = data["filings"]["recent"]
    recent["items"] = ["1.01"] * len(recent["form"])
    monkeypatch.setattr(feeds, "request", lambda url: replace(response, data=dumps(data).encode()))
    empty = feeds.fetch(SEC)
    assert empty.rows == [] and empty.evidence[0]["published_at"] is None
    _checked(db, qid, empty)
    with pytest.raises(sources.DataError, match="没有可供估计的历史记录"):
        forecasting.issue(db, qid, feeds=feeds, feed=empty)
    assert not _observed(db, qid)
    with db.tx() as t:
        assert not t.scalar("SELECT 1 FROM research WHERE decision='refuse'")
        assert not t.scalar("SELECT 1 FROM freezes")
