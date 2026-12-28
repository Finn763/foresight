"""Only authenticated directory receipts can veto a new live event prediction."""

from dataclasses import replace

import pytest
import test_reliability_review as packages
import test_reporting_continuity_review as filings
import test_science_review as history
from test_early_observation import _observed
from test_reporting_continuity_review import HOUR, MINUTE, START

from predictor.nextgen import contracts, events, forecasting, observed_events, sources
from predictor.nextgen.common import dumps, iso
from predictor.nextgen.db import Ledger, Tx
from predictor.nextgen.evidence import EvidenceStore

db, index = filings.db, packages.index
SEC = f"corporate:{filings.CIK}:2.02"


def _unexpected(*args, **kwargs):
    pytest.fail("An archived hit must stop even the first study before another request")


def test_selection_check_matches_only_real_project_aliases_across_open_windows(
    db, index, monkeypatch
):
    db.clock = lambda: packages.START
    feeds = sources.Feeds(db, settings=object())

    def enroll(name):
        seed = feeds.fetch("tech:" + name)
        return contracts.propose(seed, now=db.clock(), days=7).enroll(db, "benchmark")

    first, sibling, other = map(enroll, ("review-lib", "review_lib", "reviewlib"))
    index.releases.append(packages.START + MINUTE)
    db.clock = lambda: packages.START + HOUR
    hit = feeds.fetch("tech:review..lib")
    db = Ledger(db.config, clock=lambda: packages.START + 2 * HOUR)
    with db.tx() as t:
        assert observed_events.pending(db, t, db.now()) == {
            first: hit.ids[0],
            sibling: hit.ids[0],
        }
    assert not _observed(db, first)
    monkeypatch.setattr(sources.Feeds, "fetch", _unexpected)
    monkeypatch.setattr(forecasting, "investigate", _unexpected)
    result = forecasting.issue(db, first, feeds=feeds)
    assert result["skipped"] and result["reason"] == forecasting.OBSERVED
    for qid in (first, sibling):
        assert _observed(db, qid)["evidence_id"] == hit.ids[0]
    assert not _observed(db, other)
    assert db.integrity()["alerts"] == 2
    with db.tx() as t:
        assert not observed_events.pending(db, t, db.now())


@pytest.mark.parametrize("first", ["forecast", "refuse"])
def test_identical_commit_wins_even_when_the_hit_arrives_inside_fetch(db, monkeypatch, first):
    feeds, qid, end = filings._enroll(db)
    db.clock = lambda: START + HOUR if first == "forecast" else end - HOUR
    fetch = feeds.fetch
    committed = []

    def interleave(adapter):
        original = forecasting.issue(db, qid, token="same", feeds=feeds, feed=fetch(adapter))
        assert original["decision"] == first
        committed.append(original)
        feeds.hit = db.clock() + MINUTE
        db.clock = lambda: feeds.hit + MINUTE
        return fetch(adapter)

    monkeypatch.setattr(feeds, "fetch", interleave)
    result = forecasting.issue(db, qid, token="same", feeds=feeds)
    assert result == committed[0] and not _observed(db, qid)
    assert forecasting.issue(db, qid, token="same", feeds=feeds) == result
    monkeypatch.setattr(feeds, "fetch", _unexpected)
    assert forecasting.issue(db, qid, token="new", feeds=feeds)["skipped"]
    assert db.integrity()["research"] == 1


@pytest.mark.parametrize("item", ["1.01", "2.01", "2.02", "10-Q", "10-K"])
def test_sec_form_and_item_have_to_match_even_when_the_directory_url_is_shared(
    db, monkeypatch, item
):
    feeds = filings.Filings(db)
    request = feeds.request
    adapter = f"corporate:{filings.CIK}:{item}"
    form = item if item.startswith("10-") else "8-K"

    def filings_for_item(url):
        response = request(url)
        data = response.json()
        recent = data["filings"]["recent"]
        recent["form"] = [form] * len(recent["form"])
        recent["items"] = [item if form == "8-K" else ""] * len(recent["form"])
        return replace(response, data=dumps(data).encode())

    monkeypatch.setattr(feeds, "request", filings_for_item)
    db.clock = lambda: START
    qid = contracts.propose(feeds.fetch(adapter), now=START, days=7).enroll(db)
    db.clock = lambda: START + HOUR
    original = feeds.fetch(adapter)
    other = filings.Filings(db)
    other.hit = START + MINUTE
    if item == "2.02":
        # A real 8-K with both items still authenticates only the selected projection.
        response = other.request(original.source)
        data = response.json()
        recent = data["filings"]["recent"]
        recent["items"] = ["1.01,2.02"] * len(recent["form"])
        monkeypatch.setattr(
            other, "request", lambda url: replace(response, data=dumps(data).encode())
        )
    wrong = other.fetch(SEC if item != "2.02" else SEC.replace("2.02", "1.01"))
    assert wrong.source == original.source and wrong.metric != original.metric
    assert wrong.last["at"] == iso(other.hit)
    issued = forecasting.issue(db, qid, token="initial", feeds=feeds, feed=original)
    assert issued["probability"] is not None
    db.clock = lambda: START + 2 * HOUR
    feeds.hit = START + MINUTE
    fresh = feeds.fetch(adapter)
    monkeypatch.setattr(feeds, "fetch", _unexpected)
    assert forecasting.issue(db, qid, token="next", feeds=feeds)["skipped"]
    assert _observed(db, qid)["evidence_id"] == fresh.ids[0]


@pytest.mark.parametrize("dated,legacy", [(False, False), (True, True), (False, True)])
def test_checked_positive_is_only_a_veto_even_without_http_date_or_new_metadata(
    db, monkeypatch, dated, legacy
):
    feeds, qid, _ = filings._enroll(db)
    feeds.dated = dated
    if legacy:
        collect = feeds.store.collect

        def earlier_parser(doc, **kwargs):
            return collect(replace(doc, metadata={"parser": "facts-v1"}), **kwargs)

        monkeypatch.setattr(feeds.store, "collect", earlier_parser)
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    fresh = feeds.fetch(SEC)
    monkeypatch.setattr(feeds, "fetch", _unexpected)
    assert forecasting.issue(db, qid, feeds=feeds)["skipped"]
    assert _observed(db, qid)["evidence_id"] == fresh.ids[0]
    counts = db.integrity()
    assert not any(counts[k] for k in ("readings", "research", "resolutions", "scores"))


@pytest.mark.parametrize("bad", ["unchecked", "host", "parser", "project", "file", "empty", "text"])
def test_same_title_is_insufficient_to_prove_an_archived_pypi_hit(db, index, monkeypatch, bad):
    db.clock = lambda: packages.START
    feeds = sources.Feeds(db, settings=object())
    seed = feeds.fetch("tech:reviewlib")
    qid = contracts.propose(seed, now=db.clock(), days=7).enroll(db)
    db.clock = lambda: packages.START + HOUR
    initial = feeds.fetch(seed.adapter)
    index.releases.append(packages.START + MINUTE)
    collect = feeds.store.collect
    insert = Tx.insert

    def incomplete(t, table, **fields):
        if bad == "unchecked" and table == "checks":
            return False
        return insert(t, table, **fields)

    def lookalike(doc, **kwargs):
        binding = doc.metadata["verification"]
        if bad == "host":
            doc = replace(doc, source="example.org")
        elif bad == "parser":
            doc.metadata["parser"] = "other"
        elif bad == "project":
            binding["project"] = "review-lib"
        elif bad == "file":
            latest = max(binding["first_files"].values(), key=lambda f: f["at"])
            latest["url"] = latest["url"].replace("pythonhosted.org", "example.org")
        elif bad == "empty":
            doc = replace(doc, content="[]")
        elif bad == "text":
            doc = replace(doc, content="public announcement")
        return collect(doc, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Tx, "insert", incomplete)
        patch.setattr(feeds.store, "collect", lookalike)
        wrong = feeds.fetch(seed.adapter)
    assert wrong.last["at"] == iso(packages.START + MINUTE)
    assert wrong.evidence[0]["title"] == initial.evidence[0]["title"]
    with db.tx() as t:
        assert not observed_events.pending(db, t, db.now())
    result = forecasting.issue(db, qid, feeds=feeds, feed=initial)
    assert result["probability"] is not None and result["evidence_ids"] == initial.ids
    assert not _observed(db, qid)


@pytest.mark.parametrize("legacy", [False, True])
def test_live_release_does_not_require_distinct_hashes_for_unrelated_old_versions(
    db, monkeypatch, legacy
):
    db.clock = lambda: history.START
    feeds = history.Index(db)
    qid, rule = history._enroll(db, feeds)
    db.clock = lambda: history.START + HOUR
    feeds.server_at = db.clock()
    feeds.times.append(rule.window_start)
    collect = feeds.store.collect

    def receipt(doc, **kwargs):
        if legacy:
            doc = replace(doc, metadata={"parser": "facts-v1"})
        return collect(doc, **kwargs)

    monkeypatch.setattr(feeds.store, "collect", receipt)
    fresh = feeds.fetch("tech:transformers")
    assert fresh.rows[0]["sha256"] == fresh.rows[1]["sha256"]
    monkeypatch.setattr(feeds, "fetch", _unexpected)
    assert forecasting.issue(db, qid, feeds=feeds)["skipped"]
    assert _observed(db, qid)["evidence_id"] == fresh.ids[0]


def test_read_only_batch_reopens_only_relevant_bodies_once_and_honors_rechecks(db, monkeypatch):
    feeds, first, _ = filings._enroll(db)
    seed = feeds.fetch(SEC)
    sibling = contracts.propose(seed, now=START, days=6).enroll(db)
    later = contracts.propose(seed, now=START, days=9)
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    hit = feeds.fetch(SEC)
    db.clock = lambda: START + HOUR + MINUTE
    added = later.enroll(db)
    calls = []
    body = EvidenceStore.body

    def read(store, doc):
        calls.append(doc["id"])
        return body(store, doc)

    monkeypatch.setattr(EvidenceStore, "body", read)
    before = db.integrity()
    with db.tx() as t:
        pending = observed_events.pending(db, t, db.now())
    assert before == db.integrity()
    assert pending == {first: hit.ids[0], sibling: hit.ids[0]} and calls == hit.ids
    db.clock = lambda: START + 2 * HOUR
    assert feeds.fetch(SEC).ids == hit.ids
    with db.tx() as t:
        assert observed_events.pending(db, t, db.now()) == {**pending, added: hit.ids[0]}
    assert calls == hit.ids * 2


def test_source_clock_cannot_be_used_before_it_is_visible(db, index):
    db.clock = lambda: packages.START
    feeds = sources.Feeds(db, settings=object())
    initial = feeds.fetch("tech:reviewlib")
    qid = contracts.propose(initial, now=db.clock(), days=7).enroll(db)
    db.clock = lambda: packages.START + HOUR
    index.releases.append(packages.START + MINUTE)
    index.server_at = db.clock() + MINUTE
    fresh = feeds.fetch(initial.adapter)
    with db.tx() as t:
        assert not observed_events.pending(db, t, db.now())
    db.clock = lambda: index.server_at
    with db.tx() as t:
        assert observed_events.pending(db, t, db.now()) == {qid: fresh.ids[0]}


def test_archived_sibling_notifications_roll_back_together_on_lease_loss(db):
    feeds, first, _ = filings._enroll(db)
    second = contracts.propose(feeds.fetch(SEC), now=START, days=6).enroll(db)
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    hit = feeds.fetch(SEC)
    before = db.integrity()

    def lost(t):
        if t.scalar("SELECT 1 FROM alerts"):
            assert t.scalar("SELECT COUNT(*) FROM alerts") == 2
            raise RuntimeError("lease lost")

    with pytest.raises(RuntimeError, match="lease lost"):
        forecasting.issue(db, first, feeds=feeds, lease=lost)
    assert db.integrity() == before
    with db.tx() as t:
        expected = dict.fromkeys((first, second), hit.ids[0])
        assert observed_events.pending(db, t, db.now()) == expected


def test_sibling_hit_after_cutoff_does_not_contaminate_an_unopened_window(db, monkeypatch):
    feeds, first, _ = filings._enroll(db)
    db.clock = lambda: START + HOUR
    feed = feeds.fetch(SEC)
    proposal = contracts.propose(feed, now=db.clock(), days=5)
    second = proposal.enroll(db, "benchmark")
    investigate = forecasting.investigate
    receipts = []

    def after_read(db, study, feed, **kwargs):
        investigate(db, study, feed, **kwargs)
        feeds.hit = START + MINUTE
        db.clock = lambda: START + HOUR + MINUTE / 2
        assert study.cutoff < db.clock() < proposal.rule.window_start
        receipts.extend(feeds.fetch(SEC).ids)

    monkeypatch.setattr(forecasting, "investigate", after_read)
    result = forecasting.issue(db, second, feeds=feeds, feed=feed)
    assert result["strict_blind"] and result["probability"] is not None
    assert result["evidence_ids"] == feed.ids and result["cutoff"] == iso(START + HOUR)
    assert not _observed(db, second)
    assert _observed(db, first)["evidence_id"] == receipts[0]


@pytest.mark.parametrize("path", ["freeze", "attempt"])
def test_an_uncommitted_refusal_cannot_be_recorded_after_a_hit(db, path):
    feeds, qid, _ = filings._enroll(db)
    question, rule, _ = events.question(db, qid)
    study = forecasting.Study(question, rule, START, "合成研究")
    forecasting.investigate(
        db,
        study,
        feeds.fetch(SEC),
        feeds=feeds,
        client=forecasting.ResearchClient(db),
    )
    feeds.hit = START + MINUTE
    db.clock = lambda: START + HOUR
    fresh = feeds.fetch(SEC)
    if path == "freeze":
        study.decision = "refuse"
        result = forecasting.freeze(db, study, "refused")
    else:
        result = forecasting.attempt(db, study, forecasting.Abstain("样本不足"))
    assert result and result["skipped"]
    assert _observed(db, qid)["evidence_id"] == fresh.ids[0]
    assert not set(fresh.ids).intersection(study.ids)
    counts = db.integrity()
    assert not any(counts[k] for k in ("research", "requests", "forecasts", "readings"))


def test_candidate_search_uses_bounded_sqlite_index_lookups(db, index, monkeypatch):
    db.clock = lambda: packages.START
    feeds = sources.Feeds(db, settings=object())
    seed = feeds.fetch("tech:review-lib")
    proposal = contracts.propose(seed, now=db.clock(), days=7)
    qid = proposal.enroll(db)
    db.clock = lambda: packages.START + HOUR
    index.releases.append(proposal.rule.window_start)
    hit = feeds.fetch("tech:review_lib")
    with db.tx() as t:
        query = t.all
        plans = []

        def explain(sql, params=()):
            if "FROM evidence e" in sql and "FROM checks c" in sql:
                plans.extend(r["detail"] for r in query("EXPLAIN QUERY PLAN " + sql, params))
            return query(sql, params)

        monkeypatch.setattr(t, "all", explain)
        assert observed_events.pending(db, t, db.now()) == {qid: hit.ids[0]}
    for table in ("e", "c"):
        assert any(step.startswith(f"SEARCH {table} USING") for step in plans), plans
