"""Identity equivalence is for lookup, not for rewriting a signed source."""

from copy import deepcopy

import pytest
import test_peer_release as peer
import test_reliability_review as catalog
import test_reporting_continuity_review as filings
from test_hypothesis_review import DAY, HOUR, status

from predictor.nextgen import (
    contracts,
    hypothesis_review,
    interaction,
    radar,
    rules,
    settlement,
    sources,
)
from predictor.nextgen.common import iso

db, index = filings.db, catalog.index


def _register(db, name):
    feed = sources.Feeds(db, settings=object()).fetch("tech:" + name)
    offer = contracts.propose(feed, now=db.clock(), days=7)
    return offer.enroll(db, "user"), offer.rule, feed.last["at"]


@pytest.mark.parametrize(
    "query,found",
    [
        ("scope.test", True),
        ("scope_test", True),
        ("SCOPE...__test", True),
        ("Scope Test 的依据", True),
        ("scopetest", False),
        ("scope", False),
        ("test", False),
        ("xscope-test", False),
        ("scope-test-more", False),
        ("scopetest 正式发行", False),
    ],
)
def test_bare_or_embedded_name_cannot_resolve_to_a_nearby_project(db, index, query, found):
    db.clock = lambda: catalog.START
    qid, _, _ = _register(db, "scope-test")
    result = interaction.ask(db, interaction.Request(action="question", q=query))
    assert (result.get("id") == qid) is found
    if not found:
        assert result["count"] == 0


def test_read_adapter_normalizes_for_lookup_preserving_all_original_ids(db, index):
    db.clock = lambda: catalog.START
    left = _register(db, "scope-test")[0]
    right = _register(db, "scope_test")[0]
    other = _register(db, "scopetest")[0]
    query = interaction.Request(action="question", adapter="tech:scope.test")
    result = interaction.ask(db, query)
    assert {row["question_id"] for row in result["items"]} == {left, right}
    assert interaction.ask(db, interaction.Request(action="question", q="ScopeTest"))["id"] == other
    assert interaction.ask(db, interaction.Request(action="question", q="scope-test"))["count"] == 2


def test_close_spelling_does_not_start_research_on_another_project(db, index, monkeypatch):
    db.clock = lambda: catalog.START
    _register(db, "scope-test")
    monkeypatch.setattr(interaction, "issue", lambda *a, **kw: pytest.fail("wrong target"))
    with pytest.raises(ValueError):
        interaction.ask(db, interaction.Request(action="research", q="scopetest"))


def test_frozen_rules_share_scope_but_the_official_observation_still_needs_the_bound_url(db, index):
    db.clock = lambda: catalog.START
    _, left, _ = _register(db, "scope-test")
    _, right, _ = _register(db, "scope_test")
    _, other, _ = _register(db, "scopetest")
    assert left.source != right.source and left.subject != right.subject
    assert settlement._same_target(left, right) and rules.check_pair(left, 1, right, 0)
    assert rules.check_pair(left, 1, other, 0) is None
    assert (
        rules.check_pair(
            left, 1, right.model_copy(update={"source": "https://example.invalid/json"}), 0
        )
        is None
    )
    assert (
        rules.check_pair(left, 1, right.model_copy(update={"exceptions": ("替代口径",)}), 0) is None
    )
    assert rules.check_pair(left, 1, right.model_copy(update={"event_id": "unrelated"}), 0) is None


def test_radar_never_recycles_a_cycle_just_because_the_spelling_changed(db, index):
    db.clock = lambda: catalog.START
    _, _, at = _register(db, "scope_test")
    db.clock = lambda: catalog.START + 18 * DAY
    leads = [
        {"adapter": "tech:" + name, "metrics": {"last_at": at}}
        for name in ("scope-test", "scopetest")
    ]
    assert radar._duplicates(db, "tech", db.clock(), leads) == {"scope-test"}
    leads[0]["metrics"]["last_at"] = iso(db.clock() - HOUR)
    assert not radar._duplicates(db, "tech", db.clock(), leads)


@pytest.mark.parametrize("alias,same", [("my_lib", True), ("my...lib", True), ("mylib", False)])
def test_peer_cannot_forget_a_withdrawal_at_an_alias_url(db, alias, same):
    db.clock = lambda: peer.START
    study, feeds, yes, _ = peer.issue(db, peers=("my-lib",), count=10)
    now = study.rule.window_start + DAY
    db.clock = lambda: now
    data = feeds.responses[peer.url("my-lib")]
    peer.complete(data)
    prior = deepcopy(data) if same else peer.listing(alias, 10)
    prior["releases"]["2.0.0"] = [peer.asset(alias, "2.0.0", now - HOUR, "previously_seen")]
    peer.complete(prior)
    feeds.responses[peer.url(alias)] = prior
    feeds.fetch("tech:" + alias)
    db.clock = lambda: study.rule.window_start + 6 * DAY
    hypothesis_review.review(db, feeds=feeds)
    result = status(db, yes)
    assert result["status"] == ("uncertain" if same else "refuted")
