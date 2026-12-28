"""PyPI spelling is part of a receipt, but must not buy an independent event."""

import json
from collections import Counter
from dataclasses import replace
from datetime import timedelta

import pytest
import test_science as rows
from test_long_evolution_review import _season

from predictor.nextgen import (
    ablations,
    checkpoints,
    contracts,
    discovery,
    event_identity,
    events,
    evolution,
    forecasting,
    science,
    shadow,
)
from predictor.nextgen.common import dumps, iso, key, sha
from predictor.nextgen.db import InvalidLedger
from predictor.nextgen.sources import Feed

at = rows.at
DAY = timedelta(days=1)


@pytest.fixture
def db():
    with _season() as ledger:
        yield ledger


def _enroll(db, name, day=1, *, days=14, cohort="benchmark", cycle=-1, extension=False):
    db.day = day
    feed = Feed(
        "tech:" + name,
        "tech",
        events.Identity("pypi", name, name),
        name + " 正式发行",
        "stable_release",
        "次",
        f"https://pypi.org/pypi/{name}/json",
        [{"at": iso(at(cycle)), "version": "1.0.0"}],
        [],
        at(day),
    )
    proposal = contracts.propose(feed, now=at(day), days=days)
    if extension:
        proposal.params["panel"] = events.PANEL_PLAN["selection"]
    with db.tx(write=True) as t:
        eid = events.event(
            t,
            db.now(),
            entity=feed.entity,
            subject_key=proposal.cluster,
            title=feed.title,
            summary="offline",
            domain="tech",
            topics=[],
        )
        return events.register(
            db,
            eid,
            proposal.rule,
            deadline=proposal.deadline,
            adapter=feed.adapter,
            params=proposal.params,
            cohort=cohort,
            tx=t,
        )


def _settle(db, qid, *, verified=None):
    row, rule, _ = events.question(db, qid)
    checked = iso(at(verified) if verified else rule.window_end + DAY)
    db.insert(
        "adjudications",
        id="judge-" + qid,
        question_id=qid,
        rule_hash=row["rule_hash"],
        status="verified",
        reason="fixture",
        evidence_ids="[]",
        observations="[]",
        created_at=checked,
    )
    db.insert(
        "resolutions",
        id="truth-" + qid,
        question_id=qid,
        adjudication_id="judge-" + qid,
        status="verified",
        outcome=1,
        observed_at=iso(rule.window_end - timedelta(seconds=1)),
        verified_at=checked,
    )


def _physical(db, qid):
    return db.scalar("SELECT event_id FROM questions WHERE id=?", [qid])


@pytest.mark.parametrize("withdrawn", [False, True])
def test_prior_user_verdict_blocks_only_benchmark_in_the_same_cycle(db, withdrawn):
    user = _enroll(db, "Llama.._Index", cohort="user", days=1)
    _settle(db, user)
    if withdrawn:
        rows.revoke(db, user, 4)
    discovery.register_extension(db, iso(at(5)))
    with pytest.raises(events.AlreadyRevealed):
        _enroll(db, "llama-index", 6, extension=True)
    assert db.scalar("SELECT count(*) FROM questions") == 1
    assert db.scalar("SELECT count(*) FROM events") == 1
    assert db.scalar("SELECT count(*) FROM registrations") == 1
    _enroll(db, "llama-index", 6, cohort="user")
    _enroll(db, "llama.index", 7, cohort="autonomous")
    _enroll(db, "llamaindex", 8)
    _enroll(db, "llama-index-extra", 8)
    fresh = _enroll(db, "llama-index", 8, cycle=7, extension=True)
    _settle(db, fresh)
    assert _enroll(db, "llama-index", 8, cycle=7, extension=True) == fresh


def test_contract_guard_retains_distinct_siblings_and_physical_receipt_ids(db):
    user = _enroll(db, "audit_dist", cohort="user")
    sibling = _enroll(db, "audit-dist", cohort="user")
    assert user != sibling and _physical(db, user) != _physical(db, sibling)
    with pytest.raises(ValueError, match="frozen question conflict"):
        _enroll(db, "audit..DIST")
    longer = _enroll(db, "audit-dist", days=21)
    q, rule, _ = events.question(db, sibling)
    hits = {r["id"] for r, _ in forecasting._observation_windows(db, q, rule, db.now(), None)}
    assert hits == {user, sibling, longer}
    assert events.question(db, user)[1].subject == "audit_dist"


def test_project_lookup_and_memory_exclude_aliases_but_keep_neighbours_and_new_cycles(db):
    old = _enroll(db, "review_lib", days=1, cohort="user")
    assert events.identify(db, "reviewlib", namespace="pypi") is None
    near = _enroll(db, "reviewlib", days=1, cohort="user")
    alternate = _enroll(db, "Review.Lib", days=2, cohort="user")
    current = _enroll(db, "review-lib", 3, cohort="user")
    latest = _enroll(db, "review_lib", 5, days=1, cohort="user", cycle=4)
    assert events.identify(db, "reviewlib", namespace="pypi")["external_id"] == "reviewlib"
    assert events.identify(db, "review--lib", namespace="pypi")["external_id"] == "review-lib"
    for qid in (old, near, alternate, latest):
        _settle(db, qid)
    q, rule, _ = events.question(db, current)
    text = rule.claim + " 正式发行"  # Every candidate has at least one shared search term.
    cases = events.similar(db, text, as_of=at(10), exclude=q["event_id"], verified_only=True)
    assert {c["id"] for c in cases} == {_physical(db, near), _physical(db, latest)}
    all_cases = events.similar(db, text, as_of=at(10), verified_only=True)
    assert len(all_cases) == 3


@pytest.mark.parametrize("verified_before", [False, True])
@pytest.mark.parametrize("withdrawn", [False, True])
def test_historical_extension_uses_verification_time_for_roster_and_two_public_clocks(
    db, verified_before, withdrawn
):
    discovery.register_extension(db, iso(at(0)))
    user = _enroll(db, "llama__index", cohort="user", days=1)
    # Append the prior receipt after registration to model a pre-guard ledger.
    qid = _enroll(db, "llama-index", 4 if verified_before else 2, extension=True)
    _settle(db, user)
    if withdrawn:
        rows.revoke(db, user, 5)
    rows.freeze(db, qid, day=6)
    pending = checkpoints.snapshot(db, science._load(db, at(7), "benchmark"), "7d")["rows"]
    if verified_before:
        assert not pending
    else:
        assert "prior_exposure" in pending[0]["holds"]
        assert ("event_clock" in pending[0]["holds"]) is not withdrawn
    _settle(db, qid)
    db.day = 390
    before = db.connection.total_changes
    result = science.report(db, "benchmark", "7d")
    (year,) = result["annual"]
    for part in (year, year["independent_tests"]["zero_shot"]):
        assert part["registered"] == part["primary"]["eligible"] == int(not verified_before)
        if verified_before:
            assert part["excluded_at_registration"] == [qid]
        else:
            assert part["primary"]["service"]["n"] == 1
            assert part["primary"]["answered"]["n"] == int(withdrawn)
            assert part["primary"]["oos"]["n"] == 0
    assert qid in science.report(db, "benchmark", "7d", strict=False)["plan"]["question_ids"]
    assert db.connection.total_changes == before


def test_event_weights_source_sensitivity_and_diagnostics_count_each_cycle_once(db):
    ablations.register(db, db.now())
    shadow.register(db, db.now())
    ids = [_enroll(db, name) for name in ("review_lib", "review-lib", "Review..Lib", "reviewlib")]
    assert len(set(ids)) == 4
    for i, qid in enumerate(ids):
        rows.freeze(db, qid, day=2, p=0.9 if i < 3 else 0.1, baseline=0.5)
    view = science._load(db, at(3), "benchmark")
    checks = checkpoints.snapshot(db, view, "7d")
    assert len(checks["rows"]) == 4 and checks["windows"][0]["pending_events"] == 2
    assert {r["adapter"] for r in checks["rows"]} == {
        "tech:review_lib",
        "tech:review-lib",
        "tech:Review..Lib",
        "tech:reviewlib",
    }
    assert sum(m["assigned"] for m in ablations.snapshot(db, at(3), view)["methods"]) == 2
    assert sum(m["assigned"] for m in shadow.snapshot(db, at(3), view)["methods"]) == 2
    for qid in ids:
        _settle(db, qid)
    db.day = 370
    (year,) = science.report(db, "benchmark", "7d")["annual"]
    pair = year["primary"]["oos_paired"]
    assert pair["n"] == 4 and pair["events"] == 2
    assert pair["gain"] == pytest.approx(-0.16)
    drop = year["timing_sensitivity"]["without_largest_source"]
    assert drop["events"] == 1 and drop["removed"] == "tech:review-lib"


def test_aliases_cannot_supply_three_independent_failures(db):
    for name in ("scope-test", "scope.test", "Scope__TEST"):
        q = _enroll(db, name, cohort="user")
        rows.freeze(db, q, day=2)
        _settle(db, q)
    assert db.run(20)["registered"] == 0
    assert db.scalar("SELECT count(*) FROM attributions") == 3


def _trial(db):
    for pkg in ("base-dist", "basedist", "base-dist-extra"):
        qid = _enroll(db, pkg)
        rows.freeze(db, qid, day=2)
        _settle(db, qid)
    assert db.run(20)["registered"] == 1
    return db.states()[0]


def test_revoked_alias_vetoes_freezing_and_retires_an_actual_trial(db):
    trial = _trial(db)
    alias = _enroll(db, "base._DIST", 21, days=1, cohort="user")
    _settle(db, alias)
    rows.revoke(db, alias, 24)
    target = _enroll(db, "fresh", 25)
    assert rows.freeze(db, target, day=26, pair=True) == 0
    assert db.run(27)["retired"] == 1
    assert db.states()[0]["experiment_id"] == trial["experiment_id"]


def test_frozen_alias_pair_uses_the_same_cluster_as_its_user_sibling(db):
    _trial(db)
    qid = _enroll(db, "fresh__project", 22)
    sibling = _enroll(db, "fresh-project", 23, days=1, cohort="user")
    _settle(db, sibling)
    rows.revoke(db, sibling, 26)
    assert rows.freeze(db, qid, day=27, pair=True) == 0
    _settle(db, qid)
    db.run(40)
    attr = db.scalar("SELECT detail FROM attributions WHERE question_id=?", [qid])
    assert not json.loads(attr)["eligible"]


def test_actual_trials_replay_alias_pairs_without_rewriting_frozen_ids(db):
    _trial(db)
    qs = [_enroll(db, n, 22) for n in ("fresh__project", "fresh-project")]
    for qid in qs:
        assert rows.freeze(db, qid, day=23, pair=True) == 1
        _settle(db, qid)
    original = db.all("SELECT * FROM experiment_pairs ORDER BY id")
    assert db.run(40)["testing"] == 1
    assert db.run(385)["retired"] == 1
    stats = db.states()[0]["stats"]
    assert stats["scored"] == 2 and stats["events"] == 1
    assert db.all("SELECT * FROM experiment_pairs ORDER BY id") == original


def test_archived_authorization_rechecks_alias_exposure_before_the_next_evolution(db):
    # A tiny imported decision fixture. Use real signed groups and labels, no threshold override.
    initial = _trial(db)
    qid = _enroll(db, "next-dist", 22)
    other = _enroll(db, "Next_Dist", 23, days=1, cohort="user")
    assert rows.freeze(db, qid, day=26, pair=True) == 1
    _settle(db, qid)
    view = science._load(db, at(385))
    q = view.questions[qid]
    pair = json.loads(db.scalar("SELECT pair_json FROM experiment_pairs"))
    state = db.states()[0]
    stats = evolution._statistics(
        state, [q], {qid: [pair]}, at(385), {}, verified={}, monitoring=False
    )
    state["validation_labels"] = {qid: evolution._label(q)}
    state["promoted_at"] = state["last_at"] = at(385).isoformat()
    evolution._record(state, "promoted", at(385), "imported decision", stats)
    science._save(db, evolution._seal(state), Counter(), initial)
    assert db.active() == initial["strategy"]
    # Only the verification was delayed. Earlier exposure must reach the live authorizer.
    _settle(db, other, verified=386)
    rows.revoke(db, other, 387)
    assert science.active_strategy(db, "tech", "benchmark", as_of=at(385)) == initial["strategy"]
    assert db.active() == "identity"
    assert db.run(388)["rolled_back"] == 1


def test_unbound_identity_cannot_enter_the_alias_index(db):
    qid = _enroll(db, "bound_dist")
    _, rule, _ = events.question(db, qid)
    with pytest.raises((InvalidLedger, ValueError)):
        events.register(
            db,
            _physical(db, qid),
            rule.model_copy(update={"window_end": rule.window_end + DAY}),
            deadline=rule.window_end + DAY,
            adapter="tech:other-dist",
            params={},
            cohort="user",
        )


def test_historical_physical_support_cannot_authorize_three_aliases(db):
    # Construct the original independent-event claim with the three physical IDs.
    ids = [_enroll(db, n) for n in ("old-pkg", "old_pkg", "old.pkg")]
    for qid in ids:
        rows.freeze(db, qid, day=2)
        _settle(db, qid)
    view = science._load(db, at(20))
    old = []
    for qid in ids:
        physical = replace(view.questions[qid], event_id=_physical(db, qid))
        detail = evolution.attribute_error(physical, 0.1, baseline=0.9)
        detail["freeze_id"] = db.scalar("SELECT id FROM freezes WHERE question_id=?", [qid])
        db.insert(
            "attributions",
            id="attr-" + qid,
            question_id=qid,
            cause=detail["cause"],
            detail=dumps(detail),
            created_at=iso(at(20)),
        )
        old.append(detail)
    (candidate,) = evolution.propose_candidates(old)
    state = evolution.register_experiment(
        candidate,
        experiment_id="archived",
        registered_at=at(21),
        test_at=at(386),
        trial_index=2,
        cohort="benchmark",
    )
    science._save(db, state, Counter())
    target = _enroll(db, "control", 23)
    assert rows.freeze(db, target, day=24, pair=True) == 0
    assert db.run(25)["retired"] == 1
    assert json.loads(db.scalar("SELECT plan FROM experiments")) == state


def test_historical_diagnostic_duplicates_keep_only_the_first_assignment(db):
    plan = ablations.register(db, db.now())
    shadow.register(db, db.now())
    first = _enroll(db, "read_out")
    second = _enroll(db, "read-out", 2)
    physical = _physical(db, second)
    row, rule, _ = events.question(db, second)
    assignment = ablations._assignment(plan, second, physical, at(2), rule.window_end)
    entry = dict(
        protocol=shadow.ID,
        question_id=second,
        event_id=physical,
        rule_hash=row["rule_hash"],
        model="event",
    )
    for kind, aid, detail in (
        ("research_assignment", key("assign", ablations.ID, physical), assignment),
        ("method_entry", key("method", shadow.ID, physical), entry),
    ):
        db.insert(
            "artifacts", id=aid, kind=kind, detail=dumps(detail), created_at=db.now(), ignore=True
        )
    _settle(db, second)
    before = db.connection.total_changes
    contrasts = ablations.snapshot(db, at(30))["methods"]
    original = key("assign", ablations.ID, _physical(db, first))
    assert [m["arm"] for m in contrasts if m["assigned"]] == [ablations.assigned_method(original)]
    assert sum(m["assigned"] for m in contrasts) == 1
    comparison = shadow.snapshot(db, at(30))["methods"][0]
    assert comparison["assigned"] == comparison["pending"] == 1
    assert db.connection.total_changes == before


def test_pending_diagnostics_recheck_prior_observation_under_an_alias(db):
    shadow.register(db, db.now())
    first = _enroll(db, "seen_pkg")
    sibling = _enroll(db, "seen-pkg", days=12, cohort="user")
    rows.freeze(db, first, day=2)
    entry = key("method", shadow.ID, _physical(db, first))
    fid = db.scalar("SELECT id FROM freezes WHERE question_id=?", [first])
    study = db.one("SELECT * FROM research WHERE question_id=?", [first])
    bound = dict(entry=entry, study=study["id"], freeze_id=fid, cutoff=study["cutoff"], strict=True)
    db.insert(
        "artifacts",
        id=key("method_input", entry),
        kind="method_input",
        detail=dumps(bound),
        created_at=iso(at(2)),
    )
    assert shadow._source(db, entry, iso(at(2)))
    db.insert(
        "artifacts",
        id=key("observed", sibling),
        kind="observed_window",
        detail=dumps(dict(question_id=sibling)),
        created_at=iso(at(2)),
    )
    assert shadow._source(db, entry, iso(at(2))) is None


def test_local_contrast_rechecks_another_spellings_withdrawn_result(db):
    ablations.register(db, db.now())
    qid = _enroll(db, "agent-test")
    alias = _enroll(db, "Agent_Test", days=1, cohort="user")
    assignment = db.one("SELECT * FROM artifacts WHERE kind='research_assignment'")
    signed = iso(at(5))
    call = dict(purpose="synthesis", id="full", sha256=ablations.PLAN["model_sha256"])
    db.insert(
        "research",
        id="r",
        question_id=qid,
        started_at=signed,
        cutoff=signed,
        finished_at=signed,
        reason="fixture",
        decision="forecast",
        plan="[]",
        record=dumps({"calls": [call]}),
        strict_blind=1,
    )
    db.insert(
        "freezes",
        id="f",
        question_id=qid,
        research_id="r",
        frozen_at=signed,
        manifest="{}",
        digest="fixture",
        idempotency="f",
    )
    db.insert(
        "forecasts",
        id="agent",
        question_id=qid,
        freeze_id="f",
        arm="agent",
        probability=0.8,
        method=ablations.PLAN["prompt"],
        parameters="{}",
        cutoff=signed,
        created_at=signed,
        cost_micro=0,
        strict_blind=1,
        rationale="fixture",
    )
    info = dict(
        **json.loads(assignment["detail"]),
        assignment=assignment["id"],
        cutoff=signed,
        freeze_id="f",
        call_id="full",
    )
    assert ablations._allowed(db, info, signed, signed)
    _settle(db, alias)
    rows.revoke(db, alias, 4)
    assert not ablations._allowed(db, info, signed, signed)


def test_new_cycle_of_same_project_is_one_source_but_an_independent_event(db):
    first = _enroll(db, "alpha_dist")
    rows.freeze(db, first, day=2)
    _settle(db, first)
    second = _enroll(db, "Alpha-Dist", 35, cycle=30)
    rows.freeze(db, second, day=36)
    _settle(db, second)
    db.day = 60
    result = science.report(db, "benchmark", "7d")
    assert result["primary"]["oos_paired"]["events"] == 2
    assert result["timing_sensitivity"]["without_largest_source"]["events"] == 0
    assert result["rolling"][-1]["train"] == [first]


def test_same_cycle_alias_kept_out_of_later_training_fold(db):
    first = _enroll(db, "train_proj", cohort="user")
    _settle(db, first)
    second = _enroll(db, "Train-Proj", 35, cohort="user")
    db.day = 40
    fold = science.report(db, "user", "7d")["rolling"][-1]
    assert fold["test"] == [second]
    assert fold["train"] == []


def test_future_alias_verification_cannot_change_the_closed_annual_window(db):
    discovery.register_extension(db, db.now())
    user = _enroll(db, "llama.index", cohort="user", days=1)
    _settle(db, user, verified=367)
    qid = _enroll(db, "llama-index", 4, extension=True)
    rows.freeze(db, qid, day=6)
    _settle(db, qid)
    db.day = 380
    result = science.report(db, "benchmark", "7d")
    assert result["annual"][0]["primary"]["oos"]["n"] == 1
    assert result["primary"]["disqualified"] == 1


def test_adapter_text_alone_does_not_give_a_foreign_event_a_pypi_clock(db):
    rows.enroll(db, "opaque", cohort="user", adapter="tech:review_lib", close=3)
    rows.settle(db, "opaque", day=4)
    qid = _enroll(db, "review-lib", day=6)
    view = science._load(db, at(7), "benchmark")
    assert qid not in view.exposed_at_registration
    assert view.questions[qid].event_id not in view.prior_events


def test_inclusive_verification_boundary_with_replay_isolation(db):
    earlier = _enroll(db, "release_test", days=1, cohort="user")
    _settle(db, earlier, verified=5)
    with pytest.raises(events.AlreadyRevealed):
        _enroll(db, "Release.Test", day=5)
    rows.enroll(db, "replay", day=1, cohort="replay", adapter="tech:near_pkg", close=3)
    rows.settle(db, "replay", day=4)
    qid = _enroll(db, "near-pkg", day=5)
    view = science._load(db, at(6), "benchmark")
    assert qid not in view.exposed_at_registration and "event-replay" not in view.prior_events


def test_legacy_validation_digest_is_not_resealed_with_a_different_event(db):
    initial = _trial(db)
    qid = _enroll(db, "earlier_alias", 22)
    assert rows.freeze(db, qid, day=23, pair=True) == 1
    frozen = json.loads(db.scalar("SELECT pair_json FROM experiment_pairs"))
    assert frozen["event_id"] == _physical(db, qid)
    q = science._load(db, at(24)).questions[qid]
    original = replace(q, event_id=_physical(db, qid), source_id="tech:earlier_alias")
    previous = evolution.advance_experiment(initial, [frozen], [original], as_of=at(24))
    science._save(db, previous, Counter(), initial)
    assert db.run(26)["retired"] == 1
    assert db.states()[0]["validation_snapshot"] == previous["validation_snapshot"]


def test_legacy_pair_that_now_overlaps_training_stops_before_validation(db):
    # Start the cohort before the support. Append the day-23 contract before the
    # support's verdicts to reproduce enrollment before the guard existed.
    _enroll(db, "unrelated", 0)
    qid = _enroll(db, "base_dist", 23)
    state = _trial(db)
    rows.freeze(db, qid, day=24)
    fid = db.scalar("SELECT id FROM freezes WHERE question_id=?", [qid])
    q = science._load(db, at(25)).questions[qid]
    assert _physical(db, qid) not in state["candidate"]["training_event_ids"]
    assert q.event_id in state["candidate"]["training_event_ids"]
    original = replace(q, event_id=_physical(db, qid), source_id="tech:base_dist")
    pair = evolution.shadow_pair(
        state,
        original,
        group_id=fid,
        issued_at=at(24),
        cutoff_at=at(24) - timedelta(minutes=1),
        probability=0.1,
        baseline=0.9,
        specialist=0.3,
    )
    db.insert(
        "experiment_pairs",
        id="old",
        experiment_id=state["experiment_id"],
        question_id=qid,
        freeze_id=fid,
        pair_json=dumps(pair),
        created_at=iso(at(24)),
    )
    assert db.run(26)["retired"] == 1


def test_earlier_alias_assignment_cannot_be_executed_twice(db):
    shadow.register(db, db.now())
    _enroll(db, "older_pkg")
    duplicate = _enroll(db, "older-pkg", 2)
    physical = _physical(db, duplicate)
    row, _, _ = events.question(db, duplicate)
    aid = key("method", shadow.ID, physical)
    entry = dict(
        protocol=shadow.ID,
        question_id=duplicate,
        event_id=physical,
        rule_hash=row["rule_hash"],
        model="event",
    )
    db.insert(
        "artifacts",
        id=aid,
        kind="method_entry",
        detail=dumps(entry),
        created_at=db.now(),
        ignore=True,
    )
    rows.freeze(db, duplicate, day=3)
    study = db.one("SELECT * FROM research WHERE question_id=?", [duplicate])
    fid = db.scalar("SELECT id FROM freezes WHERE question_id=?", [duplicate])
    bound = dict(entry=aid, study=study["id"], freeze_id=fid, cutoff=study["cutoff"], strict=True)
    db.insert(
        "artifacts",
        id=key("method_input", aid),
        kind="method_input",
        detail=dumps(bound),
        created_at=iso(at(3)),
    )
    assert shadow._source(db, aid, iso(at(3))) is None


@pytest.mark.parametrize("defect", ["qid", "owner", "hash", "cycle", "adapter", "time"])
def test_corrupt_alias_cannot_supply_a_scientific_clock(db, defect):
    original = _enroll(db, "given_dist")
    neighbour = _enroll(db, "givendist")
    foreign_cycle = _enroll(db, "given_dist", 3, cycle=2)
    q = db.one("SELECT * FROM questions WHERE id=?", [original])
    registration = db.one("SELECT * FROM registrations WHERE question_id=?", [original])
    _, rule, _ = events.question(db, original)
    # Add one inconsistent legacy record. The genuine questions and plans stay immutable.
    raw = rule.model_copy(update={"window_end": rule.window_end + DAY}).model_dump(mode="json")
    q.update(
        id=key("q", event_identity.target(rule, raw)),
        rule_json=dumps(raw),
        rule_hash=sha(dumps(raw).encode()),
        deadline=iso(rule.window_end + DAY),
        created_at=iso(at(3)),
    )
    registration["registered_at"] = iso(at(3))
    if defect == "qid":
        q["id"] = "unbound"
    if defect == "owner":
        q["event_id"] = _physical(db, neighbour)
    elif defect == "hash":
        q["rule_hash"] = "mismatched"
    elif defect == "cycle":
        q["event_id"] = _physical(db, foreign_cycle)
    elif defect == "adapter":
        q["adapter"] = "tech:given-dist"
    elif defect == "time":
        q["created_at"] = iso(at(4))
    db.insert("questions", **q)
    db.insert("registrations", **{**registration, "id": "invalid", "question_id": q["id"]})
    with pytest.raises(InvalidLedger):
        science._load(db, at(6), "benchmark")
