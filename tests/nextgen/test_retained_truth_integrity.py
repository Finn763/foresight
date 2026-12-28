"""Integrity and time boundaries of the pre-commit event checks. No external I/O."""

from dataclasses import replace
from datetime import timedelta

import pytest
import test_expansion as github
import test_peer_release as packages
import test_reporting_continuity_review as filings
import test_retained_truth_conflicts as cases
from test_hypothesis_review import DAY, HOUR, START, Official

from predictor.nextgen import (
    audit,
    contracts,
    peer_release,
    polls,
    review,
    settlement,
)
from predictor.nextgen.evidence import EvidenceStore

db, feeds = cases.db, cases.feeds
SECOND = timedelta(seconds=1)


def _retain_peer(feeds, name, *, defect=None):
    # Archive the file projection itself. No driver verdict or forecast is a label.
    response = feeds.request(packages.url(name))
    directory = peer_release._directory(response, name)
    if defect == "different-project":
        directory["package"] = name + "-other"
    elif defect == "damaged-history":
        directory["files"][0]["url"] = "https://example.org/unbound.tar.gz"
    elif defect == "summary-only":
        directory = {"event": directory["files"][-1], "package": name}
    return feeds.facts(
        response,
        title=peer_release._archive_title(name),
        summary=peer_release._summary({"package": name}),
        payload=directory,
        published_at=response.server_at,
    )["id"]


@pytest.mark.parametrize(
    "kind", ["different-project", "damaged-history", "summary-only", "pre-close", "not-yet-visible"]
)
def test_unusable_peer_index_cannot_veto_a_complete_negative(db, feeds, kind):
    _, seed = cases._package(feeds, "audit-dist")
    qid, rule = cases._issue(db, feeds, seed, 5)
    alias = "audit_dist"
    data = packages.listing(alias)
    data["releases"]["2.0.0"] = [packages.asset(alias, "2.0.0", START + DAY, "real")]
    feeds.responses[packages.url(alias)] = data
    when = rule.window_end + 2 * HOUR
    if kind == "pre-close":
        when = rule.window_end - SECOND
    elif kind == "not-yet-visible":
        when = rule.window_end + 4 * HOUR
    db.clock = lambda: when
    eid = _retain_peer(feeds, alias, defect=kind)
    db.clock = lambda: rule.window_end + 3 * HOUR
    result = settlement.settle(db, qid, feeds=feeds)
    assert (result["status"], result["outcome"]) == ("verified", 0)
    assert result["scored"] > 0 and eid not in result["evidence_ids"]


@pytest.mark.parametrize("projection", ["peer", "ordinary"])
def test_original_spelling_binds_the_receipt_and_aliases_bind_the_project(db, feeds, projection):
    _, seed = cases._package(feeds, "audit-dist")
    qid, rule = cases._issue(db, feeds, seed, 5)
    alias = "audit._-dist" if projection == "peer" else "AuDit._-Dist"
    data = packages.listing(alias)
    data["info"]["name"] = "AUDIT-Dist"
    data["releases"]["2.0.0"] = [packages.asset("Audit_Dist", "2.0.0", rule.window_start, "new")]
    feeds.responses[packages.url(alias)] = data
    db.clock = lambda: rule.window_end + HOUR
    eid = _retain_peer(feeds, alias) if projection == "peer" else feeds.pypi(alias).ids[0]
    db.clock = lambda: rule.window_end + 2 * HOUR
    assert eid in cases._review(db, qid, feeds)


def test_paginated_github_directory_reopens_with_its_real_page_references(db, feeds):
    records = [github.release(i, START - (101 - i) * DAY) for i in range(100, 0, -1)]
    url = "https://api.github.com/repos/duckdb/duckdb/releases"
    feeds.responses[url] = lambda params: records[:100] if params["page"] == 1 else records[100:]
    seed = feeds.fetch(github.GH)
    plan = contracts.propose(seed, now=START, days=7)
    qid = plan.enroll(db)
    db.clock = lambda: plan.rule.window_end + 2 * HOUR
    records.insert(0, github.release(101, plan.rule.window_start))
    positive = feeds.fetch(github.GH)
    records.pop(0)
    db.clock = lambda: plan.rule.window_end + 3 * HOUR
    assert positive.ids[0] in cases._review(db, qid, feeds)


def test_source_ahead_of_writer_waits_for_a_visible_retry(db, feeds, monkeypatch):
    _, seed = cases._package(feeds, "vllm")
    qid, rule = cases._issue(db, feeds, seed, 5)
    db.clock = lambda: rule.window_end + 2 * HOUR
    request = feeds.request
    ahead = db.clock() + SECOND
    with monkeypatch.context() as patch:
        patch.setattr(feeds, "request", lambda url: replace(request(url), server_at=ahead))
        result = settlement.settle(db, qid, feeds=feeds)
    assert (result["status"], result["outcome"], result["scored"]) == ("pending", None, 0)
    with db.tx() as t:
        assert polls.finalized(t, qid) is None
    db.clock = lambda: ahead
    retry = settlement.settle(db, qid, feeds=feeds)
    assert retry["evidence_ids"] == result["evidence_ids"]
    assert (retry["status"], retry["outcome"]) == ("verified", 0)


def test_release_after_proof_before_lock_uses_the_resolving_window(db, feeds, monkeypatch):
    data, seed = cases._package(feeds, "vllm")
    qid, rule = cases._issue(db, feeds, seed, 5)
    db.clock = lambda: rule.window_end + 2 * HOUR
    post = settlement._post
    retained = []

    def before_lock(*args, **kwargs):
        data["releases"]["2.0.0"] = [
            packages.asset("vllm", "2.0.0", rule.window_end - SECOND, "late")
        ]
        db.clock = lambda: rule.window_end + 2 * HOUR + SECOND
        retained.append(_retain_peer(feeds, "vllm"))
        return post(*args, **kwargs)

    monkeypatch.setattr(settlement, "_post", before_lock)
    refs = cases._review(db, qid, feeds)
    assert retained[0] in refs
    assert settlement.settle(db, qid, feeds=feeds)["reused"] and len(retained) == 1


def test_lost_checked_original_blocks_scoring_without_inventing_a_label(db, feeds, monkeypatch):
    data, seed = cases._package(feeds, "vllm")
    qid, rule = cases._issue(db, feeds, seed, 5)
    data["releases"]["2.0.0"] = [packages.asset("vllm", "2.0.0", START + DAY, "gone")]
    db.clock = lambda: rule.window_end + 2 * HOUR
    missing = _retain_peer(feeds, "vllm")
    read = EvidenceStore.body

    def without_original(store, doc):
        if doc["id"] == missing:
            raise FileNotFoundError("synthetic object unavailable")
        return read(store, doc)

    monkeypatch.setattr(EvidenceStore, "body", without_original)
    data["releases"].pop("2.0.0")
    db.clock = lambda: rule.window_end + 3 * HOUR
    assert missing in cases._review(db, qid, feeds)
    assert not db.integrity()["resolutions"]


def test_empty_edgar_projection_needs_its_own_coverage_and_grace_period(db):
    wire, qid, end = filings._enroll(db)
    other = Official(db)
    url = f"https://data.sec.gov/submissions/CIK{filings.CIK}.json"
    db.clock = lambda: end + HOUR
    data = wire.request(url).json()
    recent = data["filings"]["recent"]
    recent["items"] = ["1.01"] * len(recent["form"])
    other.responses[url] = data
    waiting = settlement.settle(db, qid, feeds=other)
    assert waiting["status"] == "pending" and waiting["outcome"] is None
    db.clock = lambda: end + 2 * DAY
    final = settlement.settle(db, qid, feeds=other)
    assert (final["status"], final["outcome"]) == ("verified", 0)
    assert final["evidence_ids"] == waiting["evidence_ids"]


@pytest.mark.parametrize("concurrent", [False, True], ids=["before-fetch", "before-commit"])
def test_sec_quarantine_is_append_only_and_item_specific(db, monkeypatch, concurrent):
    db.clock = lambda: filings.START
    name = f"corporate:{filings.CIK}:2.02"
    other = name.replace("2.02", "1.01")
    original, wire = filings.Filings(db), Official(db)
    url = f"https://data.sec.gov/submissions/CIK{filings.CIK}.json"

    def publish(items):
        data = original.request(url).json()
        recent = data["filings"]["recent"]
        recent["items"] = ["1.01,2.02"] * len(recent["items"])
        recent["items"][0] = items
        wire.responses[url] = data

    publish("1.01,2.02")
    seed = wire.fetch(name)
    outer = contracts.propose(seed, now=db.clock(), days=12)
    long = outer.enroll(db)
    short, _ = cases._issue(db, wire, seed, 5)
    separate, _ = cases._issue(db, wire, wire.fetch(other), 5)
    original.hit = filings.START + DAY
    db.clock = lambda: filings.START + 8 * DAY
    publish("1.01,2.02")
    for qid in (short, separate):
        assert settlement.settle(db, qid, feeds=wire)["outcome"] == 1
    before = db.integrity()
    assert audit.audit(db)["eligible_score_rows"]["official"] == 2
    db.clock = lambda: outer.rule.window_end + 3 * DAY
    if concurrent:
        post = settlement._post

        def before_lock(*args, **kwargs):
            db.clock = lambda: outer.rule.window_end + 3 * DAY + SECOND
            publish("1.01")
            wire.fetch(name)
            return post(*args, **kwargs)

        monkeypatch.setattr(settlement, "_post", before_lock)
    else:
        publish("1.01")
    assert settlement.settle(db, long, feeds=wire)["status"] == "review"
    with db.tx() as t:
        assert polls.finalized(t, short)["status"] == "review"
        assert polls.finalized(t, separate)["outcome"] == 1
    assert audit.audit(db)["eligible_score_rows"]["official"] == 1
    assert review.recheck_reviews(db)["verified"] == 0
    assert settlement.settle(db, short, feeds=wire)["status"] == "review"
    assert settlement.settle(db, long, feeds=wire)["reused"]
    after = db.integrity()
    assert after["exclusions"] == 1
    for table in ("resolutions", "forecasts", "scores"):
        assert before[table] == after[table]
