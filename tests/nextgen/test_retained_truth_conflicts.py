"""Cross-consumer checks of withdrawn events, using only synthetic official responses."""

import json

import pytest
import test_expansion as github
import test_peer_release as peer
import test_reporting_continuity_review as filings
from test_driver_contracts import prepare, seal
from test_early_observation import _observed
from test_hypothesis_review import DAY, HOUR, START, Official, status

from predictor.nextgen import (
    audit,
    contracts,
    delivery_cohort,
    delivery_proof,
    forecasting,
    hypothesis_review,
    operations,
    polls,
    settlement,
)
from predictor.nextgen.common import iso
from predictor.nextgen.evidence import EvidenceStore

db = filings.db


@pytest.fixture
def feeds(db, monkeypatch):
    db.clock = lambda: START
    wire = Official(db)
    monkeypatch.setattr(operations, "Feeds", lambda ledger: wire)
    return wire


def _issue(db, feeds, seed, days):
    plan = contracts.propose(seed, now=db.clock(), days=days)
    qid = plan.enroll(db, "benchmark")
    issued = forecasting.issue(db, qid, feeds=feeds, feed=seed)
    assert issued["strict_blind"] and issued["probability"] is not None
    return qid, plan.rule


def _watch(db, qid):
    assert operations.watch(db, qid)["reason"] == forecasting.OBSERVED
    eid = _observed(db, qid)["evidence_id"]
    with db.tx() as t:
        assert polls.finalized(t, qid) is None
        assert polls.source_receipt(t, eid, db.now())[1]["checked_at"] == db.now()
    return eid


def _review(db, qid, feeds):
    result = settlement.settle(db, qid, feeds=feeds)
    with db.tx() as t:
        count = t.scalar(
            """SELECT COUNT(*) FROM scores s JOIN resolutions r ON s.resolution_id=r.id
               WHERE r.question_id=?""",
            [qid],
        )
    actual = result["status"], result["outcome"], result["scored"], count
    assert actual == ("review", None, 0, 0), result
    assert len(result["evidence_ids"]) >= 2
    return result["evidence_ids"]


def _package(feeds, name):
    data = peer.listing(name, 10)
    for i, files in enumerate(data["releases"].values()):
        files[0]["upload_time_iso_8601"] = iso(START - (1 + 8 * (9 - i)) * DAY)
    feeds.responses[peer.url(name)] = data
    return data, feeds.fetch("tech:" + name)


def test_post_close_peer_verification_cannot_be_lost_when_the_package_is_yanked(db, feeds):
    # A different question's peer check and the live target cover the very same five days.
    _, main = _package(feeds, "transformers")
    data, seed = _package(feeds, "vllm")
    study = prepare(db, feeds, main, [seed], days=10)
    yes, _ = seal(db, study, "peer_release")
    qid, rule = _issue(db, feeds, seed, 5)
    hit = rule.window_start + DAY
    file = peer.asset("vllm", "2.0.0", hit, "stable", wheel=True)
    data["releases"]["2.0.0"] = [file]
    peer.complete(data)
    db.clock = lambda: hit + HOUR
    early = _watch(db, qid)

    db.clock = lambda: rule.window_end + 2 * HOUR
    assert hypothesis_review.review(db, feeds=feeds)["supported"] == 1
    checked = status(db, yes)
    facts = checked["observations"]
    event = facts["event"]
    assert facts["window_start"] == iso(rule.window_start)
    assert facts["window_end"] == iso(rule.window_end)
    assert facts["coverage_start"] < facts["window_start"]
    assert facts["coverage_end"] == db.now()
    assert event["at"] == iso(hit) and not event["yanked"]
    assert event["sha256"] == file["digests"]["sha256"]
    eid = checked["evidence_ids"][0]
    with db.tx() as t:
        doc, receipt = polls.source_receipt(t, eid, db.now())
    assert eid != early and doc["url"] == rule.source
    assert receipt["source_date"] == receipt["checked_at"] == db.now()
    directory = json.loads(EvidenceStore(db).body(doc))
    assert directory["current_files_checked"] and event in directory["files"]
    assert directory["package"] == rule.subject

    file["yanked"] = data["info"]["yanked"] = data["urls"][0]["yanked"] = True
    data["last_serial"] += 1
    db.clock = lambda: rule.window_end + 3 * HOUR
    assert eid in _review(db, qid, feeds)


def test_weekly_check_reconfirms_a_paused_release_only_after_the_short_deadline(db, feeds):
    plan = delivery_cohort.register(db)["plan"]
    slots = delivery_cohort.slots(plan["registered_at"])
    slot = next(s for s in slots if s.opens > START + 5 * DAY)
    data, seed = _package(feeds, slot.project)
    short, inner = _issue(db, feeds, seed, 5)
    long, outer = _issue(db, feeds, seed, 10)
    hit = inner.window_start + DAY
    file = peer.asset(slot.project, "2.0.0", hit, "weekly")
    data["releases"]["2.0.0"] = [file]
    db.clock = lambda: hit + HOUR
    eid = _watch(db, long)
    assert _observed(db, short)["evidence_id"] == eid

    db.clock = lambda: slot.opens + HOUR
    assert inner.window_end + HOUR < db.clock() < outer.window_end < slot.start
    fresh, ref, _ = delivery_proof.collect(db, slot, feeds)
    assert ref["evidence_id"] == eid and ref["checked_at"] == db.now()
    assert contracts.observed_in_window(inner, fresh)
    assert not contracts.observed_in_window(slot.rule, fresh)
    file["yanked"] = True
    db.clock = lambda: slot.opens + 2 * HOUR
    assert eid in _review(db, short, feeds)
    # Only a pre-close withdrawal for the longer question. Its original blind arms survive.
    db.clock = lambda: outer.window_end + 2 * HOUR
    result = settlement.settle(db, long, feeds=feeds)
    assert (result["status"], result["outcome"]) == ("verified", 0)
    assert result["scored"] > 0


@pytest.mark.parametrize("first_reader", ["watch", "settle"])
def test_github_post_close_disagreement_before_commit_holds_either_reader_order(
    db, feeds, first_reader, monkeypatch
):
    # The same two complete index responses arrive in the same order in both runs.
    # The first lists an in-window release. The next no longer lists it.
    url = "https://api.github.com/repos/duckdb/duckdb/releases"
    records = [github.release(i, START - (1 + 10 * (10 - i)) * DAY) for i in range(10, 0, -1)]
    feeds.responses[url] = records
    seed = feeds.fetch(github.GH)
    short, rule = _issue(db, feeds, seed, 7)
    long, outer = _issue(db, feeds, seed, 14)
    first = rule.window_end + 2 * HOUR
    db.clock = lambda: first
    records.insert(0, github.release(11, rule.window_start + DAY))
    later = first + filings.MINUTE
    assert rule.window_end < first < later < outer.window_end
    if first_reader == "watch":
        _watch(db, long)
        records.pop(0)
        db.clock = lambda: later
    else:
        # Interleave the live sibling's real watch between archive and adjudication.
        # The resolver receives its own original response, without any changed rows.
        resolver = Official(db)
        resolver.responses[url] = records
        fetch = resolver.fetch

        def interleaved(name, *, end=None):
            original = fetch(name, end=end)
            assert contracts.observed_in_window(rule, original)
            records.pop(0)
            db.clock = lambda: later
            operations.watch(db, long)
            with db.tx() as t:
                missing = t.scalar("SELECT evidence_id FROM checks WHERE checked_at=?", [db.now()])
                doc, receipt = polls.source_receipt(t, missing, db.now())
            assert doc["url"] == rule.source and receipt["source_date"] == db.now()
            assert json.loads(EvidenceStore(db).body(doc)) == seed.rows
            return original

        monkeypatch.setattr(resolver, "fetch", interleaved)
        feeds = resolver
    assert not _observed(db, short)
    refs = _review(db, short, feeds)
    with db.tx() as t:
        checks = t.all(
            "SELECT evidence_id FROM checks WHERE checked_at IN (?,?)", [iso(first), iso(later)]
        )
    assert len(checks) == 2 and {r["evidence_id"] for r in checks} <= set(refs)


@pytest.mark.parametrize("lose_second", [False, True], ids=["first-only", "both"])
def test_sec_dispute_follows_each_missing_first_acceptance(db, feeds, lose_second):
    # The first 8-K predates the nested window. Only the second can support its score.
    name = f"corporate:{filings.CIK}:2.02"
    wire = filings.Filings(db)
    db.clock = lambda: filings.START
    seed = wire.fetch(name)
    outer = contracts.propose(seed, now=db.clock(), days=12)
    long = outer.enroll(db)
    wire.hit = filings.START + DAY
    db.clock = lambda: filings.START + 2 * DAY
    data = wire.request(seed.source).json()
    feeds.responses[seed.source] = data
    recent = data["filings"]["recent"]
    one = feeds.fetch(name)
    short, inner = _issue(db, feeds, one, 5)
    assert _observed(db, long)["evidence_id"] == one.ids[0]
    assert not _observed(db, short)
    second = filings.START + 3 * DAY
    assert outer.rule.window_start < wire.hit < inner.window_start < second < inner.window_end
    recent["form"].insert(0, "8-K")
    recent["items"].insert(0, "2.02")
    recent["acceptanceDateTime"].insert(0, iso(second))
    recent["accessionNumber"].insert(0, f"{filings.CIK}-26-000012")
    db.clock = lambda: second + HOUR
    eid = _watch(db, short)
    assert eid != one.ids[0]
    db.clock = lambda: inner.window_end + 3 * DAY
    first = settlement.settle(db, short, feeds=feeds)
    assert first["outcome"] == 1 and first["scored"] > 0 and eid in first["evidence_ids"]
    with db.tx() as t:
        assert polls.finalized(t, short)["observed_at"] == iso(second)

    for column in recent.values():
        column.pop(1)
        if lose_second:
            column.pop(0)
    db.clock = lambda: outer.rule.window_end + 3 * DAY
    dispute = settlement.settle(db, long, feeds=feeds)
    assert (dispute["status"], dispute["outcome"]) == ("review", None)
    with db.tx() as t:
        current = polls.finalized(t, short)
        latest = t.scalar("SELECT evidence_id FROM checks WHERE checked_at=?", [db.now()])
        doc, _ = polls.source_receipt(t, latest, db.now())
    retained = json.loads(EvidenceStore(db).body(doc))
    assert latest in dispute["evidence_ids"]
    assert [r["at"] for r in retained if r["at"] >= iso(outer.rule.window_start)] == (
        [] if lose_second else [iso(second)]
    )
    active = audit.audit(db)["eligible_score_rows"].get("official", 0)
    expected = ("review", None, 0) if lose_second else ("verified", 1, 1)
    assert (current["status"], current["outcome"], active) == expected
