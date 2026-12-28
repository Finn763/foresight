"""Blind counterfactuals on disposable, synthetic SQLite rows only.

Run this file in isolation. Assertions describe the safety properties under
review, including ones the current implementation does not satisfy.
"""

import sqlite3
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from predictor.nextgen import ablations, governance, metrics, science, shadow
from predictor.nextgen import evolution as ev
from predictor.nextgen.science import dumps, iso, key, sha

DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
START = datetime(2040, 1, 1, tzinfo=UTC)
TEST = START + 365 * DAY
LEAD = 7 * DAY


class MemoryLedger:
    """Only the columns read by the audit paths. No real ledger or settings."""

    def __init__(self):
        self.at = TEST
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE artifacts(id PRIMARY KEY, kind, detail, created_at);
            CREATE TABLE cohorts(id PRIMARY KEY, cohort, registered_at, test_at, plan);
            CREATE TABLE events(id PRIMARY KEY, domain);
            CREATE TABLE questions(id PRIMARY KEY, event_id, deadline, cohort, rule_hash,
                                   adapter, rule_json);
            CREATE TABLE registrations(question_id PRIMARY KEY, registered_at, protocol,
                                       plan, fallback);
            CREATE TABLE adjudications(id PRIMARY KEY, status, rule_hash, question_id, created_at);
            CREATE TABLE resolutions(id PRIMARY KEY, question_id, status, outcome, observed_at,
                                     verified_at, adjudication_id);
            CREATE TABLE exclusions(resolution_id, created_at);
            CREATE TABLE research(id PRIMARY KEY, question_id, started_at, cutoff, finished_at,
                                  decision, strict_blind, reason, record);
            CREATE TABLE freezes(id PRIMARY KEY, question_id, research_id, frozen_at);
            CREATE TABLE forecasts(id PRIMARY KEY, freeze_id, question_id, arm, probability,
                                   method, cutoff, created_at, cost_micro, strict_blind);
            CREATE TABLE readings(research_id, evidence_id, consumer, payload);
            CREATE TABLE evidence(id PRIMARY KEY, url, isolation, trust, fetched_at, retention,
                                  metadata, digest, available_at);
            CREATE TABLE quotes(freeze_id, observed_at, fetched_at, bid, ask, evidence_id,
                                provider, contract);
            CREATE TABLE checks(evidence_id, checked_at, source_date, snapshot);
            CREATE TABLE local_calls(id PRIMARY KEY, question_id, purpose, model, created_at,
                                     request_json, response_json, usage_json);
            CREATE TABLE attributions(id PRIMARY KEY, question_id, cause, detail, created_at);
            CREATE TABLE experiments(id PRIMARY KEY, hypothesis, strategy, plan, registered_at);
            CREATE TABLE decisions(id PRIMARY KEY, experiment_id, status, reason, stats, created_at);
            CREATE TABLE experiment_pairs(id PRIMARY KEY, experiment_id, question_id, freeze_id,
                                          pair_json, created_at);
            CREATE TABLE lessons(id PRIMARY KEY, experiment_id, decision_id, title, status, created_at);
            CREATE TABLE alerts(id PRIMARY KEY, level, title, detail, question_id, created_at);
        """)
        governance.register(self, iso(START))
        self.window("benchmark", START)
        self.window("user", START, "user")

    def now(self):
        return iso(self.at)

    def tx(self, *, write=False):
        return nullcontext(self)

    def dependent_freezes(self, at=None):
        return set()  # No dependencies in these fixtures.

    def insert(self, table, *, ignore=False, **row):
        mode = "OR IGNORE" if ignore else ""
        sql = f"INSERT {mode} INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})"
        return self.conn.execute(sql, tuple(row.values())).rowcount

    def all(self, sql, args=()):
        return [dict(row) for row in self.conn.execute(sql, args)]

    def one(self, sql, args=()):
        row = self.conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def scalar(self, sql, args=()):
        row = self.conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def window(self, name, start, cohort="benchmark"):
        self.insert(
            "cohorts",
            id=name,
            cohort=cohort,
            registered_at=iso(start),
            test_at=iso(start + 365 * DAY),
            plan=dumps(science.PLAN),
        )

    def enroll(self, q, window=None):
        plan = science.PLAN
        self.insert("events", id=q.event_id, domain=q.domain, ignore=True)
        self.insert(
            "questions",
            id=q.question_id,
            event_id=q.event_id,
            deadline=iso(q.closes_at),
            cohort=q.cohort,
            rule_hash=q.question_id,
            adapter=q.source_id,
            rule_json="{}",
        )
        self.insert(
            "registrations",
            question_id=q.question_id,
            registered_at=iso(q.registered_at),
            protocol=plan["protocol"],
            plan=dumps({**plan, "cohort_id": window or q.cohort}),
            fallback=plan["fallback"],
        )

    def reveal(self, q, y, *, known=None, verified=None):
        known = known or q.closes_at
        stamp = iso(verified or known + timedelta(hours=1))
        qid = q.question_id
        self.insert(
            "adjudications",
            id=qid,
            question_id=qid,
            status="verified",
            rule_hash=qid,
            created_at=stamp,
        )
        self.insert(
            "resolutions",
            id=qid,
            question_id=qid,
            status="verified",
            outcome=y,
            observed_at=iso(known),
            verified_at=stamp,
            adjudication_id=qid,
        )

    def earlier_publication(self, q, when, *, verified=None, window=None):
        other = replace(
            q,
            question_id="user-" + q.question_id,
            cohort="user",
            registered_at=q.registered_at + SECOND,
            closes_at=when,
        )
        self.enroll(other, window)
        self.reveal(other, True, verified=verified)

    def study(self, q, at, decision="forecast", *, calls=(), **arms):
        fid = f"{q.question_id}-{decision}"
        stamp, cutoff = iso(at), iso(at - SECOND)
        self.insert(
            "research",
            id=fid,
            question_id=q.question_id,
            started_at=iso(at - 2 * SECOND),
            cutoff=cutoff,
            finished_at=stamp,
            decision=decision,
            strict_blind=1,
            record=dumps({"calls": calls}),
            reason=decision,
        )
        if arms:
            self.insert(
                "freezes", id=fid, research_id=fid, question_id=q.question_id, frozen_at=stamp
            )
            self.insert("readings", research_id=fid, evidence_id=fid, consumer="specialist")
            self.insert(
                "evidence",
                id=fid,
                fetched_at=cutoff,
                available_at=cutoff,
                isolation="structured",
                trust="official",
                retention="facts",
            )
        methods = {"official": science.PLAN["policy"], "agent": ablations.PLAN["prompt"]}
        for arm, p in arms.items():
            method = methods.get(arm, "audit-" + arm)
            self.insert(
                "forecasts",
                id=fid + arm,
                freeze_id=fid,
                question_id=q.question_id,
                arm=arm,
                probability=p,
                method=method,
                cutoff=cutoff,
                created_at=stamp,
                cost_micro=0,
                strict_blind=1,
            )
        return fid


@pytest.fixture
def db():
    ledger = MemoryLedger()
    with closing(ledger.conn):
        yield ledger


def question(i, start=START + DAY, *, days=10):
    return metrics.Question(
        f"q-{i}",
        f"event-{i}",
        "tech",
        "benchmark",
        start,
        start + days * DAY,
        source_id=f"source-{i % 4}",
    )


def report(db):
    return science.report(db, cohort="benchmark", horizon="7d")


def test_one_second_changes_annual_eligibility_even_when_all_vetoes_pass(db):
    for i in range(300):
        q = question(i, START + (i + 1) * DAY)
        db.enroll(q)
        db.study(q, q.registered_at + DAY, official=0.8, baseline=0.2)
        db.reveal(q, True)
    before = report(db)
    assert before["can_claim"] and not before["deployment_review"]["vetoes"]
    assert before["primary"]["service"]["brier"] == pytest.approx(0.04)

    # Only one event has an earlier public clock, visible through the user cohort.
    db.earlier_publication(q, q.registered_at + DAY + LEAD - SECOND)
    after = report(db)
    p = after["primary"]
    assert after["registered"] == p["service"]["n"] == 300
    assert (after["can_claim"], p["answered"]["n"], p["oos"]["n"]) == (False, 299, 299)
    assert p["service"]["brier"] == pytest.approx((299 * 0.04 + 0.25) / 300)


def test_quote_arrives_one_second_outside_shared_lead_without_invalidating_own_arm():
    q = question(3)
    issued = q.registered_at + DAY
    resolved = replace(q, verified=True, outcome=True, resolved_at=q.closes_at)
    plan = metrics.EvaluationPlan(
        "audit",
        START,
        TEST,
        "benchmark",
        reference="market",
        strict_blind=True,
        question_ids=(q.question_id,),
        training_event_ids=(),
    )
    independent = metrics.Forecast(
        q.question_id,
        "joint",
        "official",
        issued,
        0.8,
        blind=True,
        cutoff_at=issued - SECOND,
        method_version="policy-v1",
    )
    quote = metrics.Forecast(
        q.question_id,
        "joint",
        "market",
        issued + SECOND,
        0.2,
        cutoff_at=independent.cutoff,
        method_version="kalshi-mid@1",
    )

    def compare(known):
        return metrics.evaluate(
            plan, [resolved], [independent, quote], as_of=TEST, prior_events={q.event_id: known}
        )["primary"]

    assert compare(quote.issued_at + LEAD)["paired"]["n"] == 1
    edge = compare(issued + LEAD)
    assert edge["answered"]["n"] == 1
    assert edge["paired"]["n"] == 0


def test_public_day_veto_under_the_first_public_event_clock(db):
    # Six question-specific publication dates for every shared public day.
    # Even the earliest clock gives each freeze a full seven days.
    for i in range(300):
        group, delay = divmod(i, 6)
        first_public = START + (9 + 6 * group) * DAY
        q = question(i, first_public - 8 * DAY, days=8 + delay)
        db.enroll(q)
        db.study(q, first_public - LEAD, official=0.6, baseline=0.4)
        db.reveal(q, True)
        db.earlier_publication(q, first_public)
    result = report(db)
    view = science._load(db, TEST, "benchmark")
    paired = result["primary"]["service_paired"]
    by_day = metrics.clustered_test(
        (
            (view.prior_events[row["event_id"]].date().isoformat(), row["gain"])
            for row in result["primary_rows"]
        ),
        alpha=paired["alpha"],
        min_gain=paired["min_gain"],
    )
    assert paired["events"] == 300 and paired["gain"] == pytest.approx(0.2)
    assert by_day["events"] == 50 and by_day["ci"][0] < 0
    timing = {**result["timing_sensitivity"], "public_day": by_day}
    assert governance.veto(timing, paired["min_gain"]) == ["按实际公开日聚类后改善下界不足"]
    assert not result["can_claim"]


def test_deferral_after_refusal_cannot_reverse_the_same_question_leader(db):
    a, b = question(1), question(2)
    for q in (a, b):
        db.enroll(q)
        db.reveal(q, True)
    db.study(a, START + 2 * DAY, official=0.6, baseline=0.5)
    db.study(b, START + 2 * DAY, "refuse", baseline=0.95)
    before = report(db)["primary"]
    assert before["refused"] == 1 and before["service_paired"]["n"] == 2
    assert before["service_paired"]["gain"] == pytest.approx(-0.07875)
    db.study(b, START + 3 * DAY, "defer")
    after = report(db)["primary"]
    assert after["refused"] == 1 and after["service"] == before["service"]
    assert after["service_paired"]["gain"] == before["service_paired"]["gain"]
    assert after["service_paired"]["n"] == 2


def freeze_pair(db, state, q, *, wrong_incumbent=False, window=None):
    db.enroll(q, window)
    issued = q.registered_at + DAY
    raw, baseline = 0.2, 0.8
    fid = db.study(
        q,
        issued,
        raw=raw,
        baseline=baseline,
        specialist=raw,
        official=baseline if wrong_incumbent else raw,
    )
    pair = ev.shadow_pair(
        state,
        q,
        group_id=fid,
        issued_at=issued,
        cutoff_at=issued - SECOND,
        probability=raw,
        baseline=baseline,
        specialist=raw,
    )
    assert pair is not None
    if wrong_incumbent:
        # Exercise replay independently, even if the writer starts rejecting these rows.
        db.insert(
            "experiment_pairs",
            id=fid,
            experiment_id=state["experiment_id"],
            question_id=q.question_id,
            freeze_id=fid,
            pair_json=dumps(pair),
            created_at=iso(issued),
        )
    else:
        written = science.freeze_pairs(
            db, q.question_id, fid, issued, issued - SECOND, raw, baseline, raw
        )
        assert written == 1
        stored = db.scalar("SELECT pair_json FROM experiment_pairs WHERE freeze_id=?", [fid])
        assert stored == dumps(pair)
    db.reveal(q, True)


def training_question(i):
    return question(i, START - 20 * DAY + i * DAY)


def training_data(db):
    db.window("train", START - 365 * DAY)
    db.window("train-user", START - 365 * DAY, "user")
    for i in (-3, -2, -1):
        q = training_question(i)
        db.enroll(q, "train")
        db.study(q, q.registered_at + DAY, official=0.2, raw=0.2, specialist=0.2, baseline=0.8)
        db.reveal(q, True)
    db.at = START


def register_candidate(db):
    training_data(db)
    assert science.evolve(db)["registered"] == 1
    (state,) = science._states(db)
    assert state["incumbent"] == "identity" and state["strategy"] == "base-v1:tech"
    assert len(state["candidate"]["support_event_ids"]) == 3
    return state


def trial(db, *, wrong_incumbent=False):
    state = register_candidate(db)
    db.at = TEST
    for i in range(300):
        q = question(i, START + (i + 1) * DAY)
        freeze_pair(db, state, q, wrong_incumbent=wrong_incumbent)
    return q


def active(db):
    return science.active_strategy(db, "tech", "benchmark", as_of=db.at)


def test_registration_lead_cannot_stand_in_for_the_hypothesis_forecast_lead(db):
    training_data(db)
    q = training_question(-2)
    issued = q.registered_at + DAY
    public = issued + LEAD - SECOND
    assert q.registered_at + LEAD < public < issued + LEAD
    db.earlier_publication(q, public, window="train-user")
    counts = science.evolve(db)
    if counts["registered"]:
        (state,) = science._states(db)
        for i in range(300):
            freeze_pair(db, state, question(i, START + (i + 1) * DAY))
        db.at = TEST
        science.evolve(db)
    assert (counts["registered"], active(db)) == (0, "identity")


def test_exact_lead_survives_and_known_at_issue_is_blocked(db):
    q = trial(db)
    db.earlier_publication(q, q.registered_at + DAY + LEAD)
    assert science.evolve(db)["promoted"] == 1
    assert active(db) == "base-v1:tech"
    (state,) = science._states(db)
    assert state["stats"]["events"] == 300
    assert not governance.veto(state["stats"]["timing_sensitivity"], state["min_gain"])
    old = question(21, START + 22 * DAY)
    db.earlier_publication(old, old.registered_at + DAY, verified=TEST + DAY)
    db.at = TEST + DAY
    assert active(db) == "identity"
    assert science.evolve(db)["rolled_back"] == 1
    assert active(db) == "identity"


def test_short_cross_cohort_lead_blocks_promotion(db):
    q = trial(db)
    db.earlier_publication(q, q.registered_at + DAY + LEAD - SECOND)
    counts = science.evolve(db)
    assert (counts["promoted"], active(db)) == (0, "identity")


def test_short_lead_verified_after_promotion_suspends_before_next_decision(db):
    q = trial(db)
    db.earlier_publication(q, q.registered_at + DAY + LEAD - SECOND, verified=TEST + DAY)
    assert science.evolve(db)["promoted"] == 1
    assert active(db) == "base-v1:tech"
    db.at = TEST + DAY
    before = active(db)
    counts = science.evolve(db)
    assert (before, counts["rolled_back"], active(db)) == ("identity", 1, "identity")


def test_candidate_losing_to_actual_official_arm_cannot_replace_it(db):
    trial(db, wrong_incumbent=True)
    actual = report(db)["annual"][-1]["primary"]["service"]["brier"]
    candidate = ev.predict_strategy("base-v1:tech", 0.2, domain="tech", baseline=0.8)
    assert actual - (candidate - 1) ** 2 == pytest.approx(-0.2736)
    counts = science.evolve(db)
    assert (counts["promoted"], active(db)) == (0, "identity")


def test_freeze_must_reject_a_different_official_probability_for_this_incumbent(db):
    register_candidate(db)
    q = question(1)
    db.enroll(q)
    issued = q.registered_at + DAY
    fid = db.study(q, issued, raw=0.2, baseline=0.8, specialist=0.2, official=0.8)
    try:
        written = science.freeze_pairs(
            db, q.question_id, fid, issued, issued - SECOND, 0.2, 0.8, 0.2
        )
    except (science.InvalidLedger, ValueError):
        written = 0
    assert db.scalar("SELECT COUNT(*) FROM experiment_pairs") == 0
    assert written == 0


def test_late_disclosure_invalidating_hypothesis_support_revokes_the_switch(db):
    trial(db)
    assert science.evolve(db)["promoted"] == 1
    assert active(db) == "base-v1:tech"
    q = training_question(-2)
    db.earlier_publication(
        q, q.registered_at + DAY - SECOND, verified=TEST + DAY, window="train-user"
    )
    db.at = TEST + DAY
    before = active(db)
    # All benchmark attributions are already stored. Check their re-read eligibility.
    view = science._load(db, db.at, "benchmark")
    support = {training_question(i).event_id for i in (-3, -2, -1)}
    remaining = {
        a["event_id"]
        for a in science._attributes(db, view, Counter(), {})
        if a["eligible"] and a["event_id"] in support
    }
    assert remaining == support - {q.event_id}
    counts = science.evolve(db)
    assert (before, counts["rolled_back"], active(db)) == ("identity", 1, "identity")


def test_recovering_two_monitor_windows_must_not_skip_a_safety_rollback(db):
    trial(db)
    assert science.evolve(db)["promoted"] == 1
    (state,) = science._states(db)
    db.window("monitor", TEST)
    db.window("monitor-user", TEST, "user")
    q = question(500, TEST + DAY)
    freeze_pair(db, state, q, window="monitor")
    # Published before the monitored pair. Verification misses the first look by one day.
    db.earlier_publication(
        q, q.registered_at + DAY - SECOND, verified=TEST + 91 * DAY, window="monitor-user"
    )
    with closing(sqlite3.connect(":memory:")) as copy:
        db.conn.backup(copy)
        db.at = TEST + 90 * DAY
        assert science.evolve(db)["rolled_back"] == 0
        db.at = TEST + 180 * DAY
        assert science.evolve(db)["rolled_back"] == 1
        assert active(db) == "identity"
        copy.backup(db.conn)
    counts = science.evolve(db)
    assert (counts["rolled_back"], active(db)) == (1, "identity")


def test_annual_oos_cannot_import_a_later_windows_verification(db):
    db.window("next", TEST)
    a, b = question(1), question(2)
    for q, p in ((a, 0.9), (b, 0.1)):
        db.enroll(q)
        db.study(q, START + 2 * DAY, official=p, baseline=0.5)
        db.reveal(q, True)
    db.earlier_publication(b, START + 2 * DAY, verified=TEST + DAY)
    initial = report(db)["annual"][0]
    assert initial["primary"]["oos"]["brier"] == pytest.approx(0.41)
    db.at = TEST + 2 * DAY
    closed, current = report(db)["annual"]
    assert closed["as_of"] == initial["as_of"]
    assert current["registered"] == 0
    assert closed["primary"]["oos"] == initial["primary"]["oos"]


def test_calendar_and_registration_keep_silent_questions_in_their_own_window(db):
    db.window("next", TEST - 5 * DAY)
    db.enroll(question(0, TEST - 10 * DAY))
    db.enroll(question(1, TEST - 8 * DAY, days=6))
    db.enroll(question(2, TEST - 3 * DAY), "next")
    silent = question(3, TEST - 11 * DAY)
    db.enroll(silent)
    db.reveal(silent, True)
    old, new = report(db)["annual"]
    assert old["registered"] == 3 and new["registered"] == 1
    assert old["exclusions"]["7d"]["too_short"] == 1
    assert old["primary"]["eligible"] == 2 and old["primary"]["pending"] == 1
    assert old["primary"]["missing"] == old["primary"]["substituted"] == 1
    assert old["primary"]["service"]["brier"] == 0.25
    assert new["primary"]["pending"] == 1
    assert not old["can_claim"] and not new["can_claim"]


def artifact(db, kind, identifier, at, detail):
    db.insert("artifacts", id=identifier, kind=kind, created_at=iso(at), detail=dumps(detail))


def shadow_entry(db, q, at, specialist):
    db.enroll(q)
    db.reveal(q, True)
    fid = db.study(q, at, "refuse", specialist=specialist)
    aid = key("method", shadow.ID, q.event_id)
    entry = dict(
        protocol=shadow.ID,
        question_id=q.question_id,
        event_id=q.event_id,
        rule_hash=q.question_id,
        model="event",
    )
    anchor = dict(entry=aid, study=fid, freeze_id=fid, cutoff=iso(at - SECOND), strict=True)
    artifact(db, "method_entry", aid, q.registered_at, entry)
    artifact(db, "method_input", key("method_input", aid), at, anchor)
    return anchor


def shadow_result(db):
    # The real protocol reader opens candidate source files outside the audit scope.
    with patch.object(shadow, "_protocol", return_value={"created_at": iso(START)}):
        result = shadow.snapshot(db, db.at)
    assert result["official"] is result["can_promote"] is False
    return next(item for item in result["methods"] if item["model"] == "event")


def test_early_publication_cannot_erase_a_registered_shadow_service_row(db):
    a, b = question(1), question(2)
    for q in (a, b):
        shadow_entry(db, q, START + 2 * DAY, 0.9)
    db.earlier_publication(b, b.registered_at + LEAD - SECOND)
    item = shadow_result(db)
    assert item["assigned"] == 2 and item["paired"] == 0
    assert item["reference_answered"] == 1
    assert item["delta"] == pytest.approx(-0.12)
    assert item["reference_brier"] == pytest.approx(0.13)
    assert item["events"] == 2


def test_signed_shadow_refusal_is_observed_before_the_other_event_finishes(db):
    shadow_entry(db, question(1, days=11), START + 2 * DAY, 0.9)
    at = START + 6 * DAY
    anchor = shadow_entry(db, question(2, days=19), at, 0.1)
    refusal = dict(**anchor, model="event", probability=None)
    artifact(db, "method_readout", key("method_readout", anchor["entry"]), at + SECOND, refusal)
    # Supply a terminal model result, leaving all selection and timing logic intact.
    with patch.object(shadow, "_reconstruct", return_value=refusal) as reconstruct:
        item = shadow_result(db)
    reconstruct.assert_called_once()
    assert item["refused"] == 1 and item["missing"] == 1
    assert item["delta"] == pytest.approx(0.16)
    sequential = item["timing"]["sequential"]
    assert sequential["gain"] == pytest.approx(-0.24)
    assert sequential["events"] == 1


def ablation_receipts(db, *, late_registration=False):
    """Two synthetic local receipts. Use the actual request reducer and response checks."""
    q = question(3)
    db.enroll(q)
    db.reveal(q, True)
    ablations.register(db, iso(START))
    at = START + 2 * DAY
    call = {"purpose": "synthesis", "id": "full", "sha256": ablations.PLAN["model_sha256"]}
    fid = db.study(q, at, calls=[call], agent=0.8)
    aid = key("assign", ablations.ID, q.event_id)
    arm = ablations.assigned_method(aid)
    assert arm == "prior"
    assignment = dict(question_id=q.question_id, event_id=q.event_id, arm=arm, test_at=iso(TEST))
    assigned_at = q.closes_at + DAY if late_registration else q.registered_at
    artifact(db, "research_assignment", aid, assigned_at, assignment)
    prior = {"n": 12}
    context = dict(
        as_of=iso(at - SECOND),
        prior=prior,
        previous_hypotheses=[],
        evidence={"A": {"reference_class": prior}},
        candidate_drivers={"x": 1},
    )
    fields = {k: {"enum": ["A"]} for k in ("support_id", "against_id", "check_id")}
    fields.update(driver={"enum": ["x"]}, prior_check={"enum": ["uncertain"]})
    request = dumps(
        dict(
            messages=[
                {"role": "system", "content": "audit"},
                {"role": "user", "content": dumps(context)},
            ],
            response_format={"json_schema": {"schema": {"properties": fields}}},
        )
    )
    offer = dict(
        **assignment,
        assignment=aid,
        freeze_id=fid,
        call_id="full",
        cutoff=context["as_of"],
        request_sha256=sha(request.encode()),
        reduced_sha256=sha(dumps(ablations._reduce(context, arm)).encode()),
    )
    artifact(db, "research_offer", key("offer", aid), at, offer)
    reduced = dumps(ablations._request(request, offer))
    model = ablations.PLAN["model"]
    usage = dumps(
        dict(
            sha256=ablations.PLAN["model_sha256"],
            reported_model=model,
            requested_model=model,
            elapsed_ms=100,
        )
    )
    for name, purpose, prompt, p, stamp in (
        ("full", "synthesis", request, 0.8, at),
        ("reduced", "ablation", reduced, 0.2, at + SECOND),
    ):
        response = dict(
            data_quality="usable",
            driver="x",
            support_id="A",
            against_id="A",
            check_id="A",
            support="audited signal",
            against="conflicting signal",
            unknown="timing uncertain",
            reason="synthetic comparison",
            h=0.5,
            yes_if_h=p,
            yes_other=p,
        )
        db.insert(
            "local_calls",
            id=name,
            purpose=purpose,
            model=model,
            question_id=q.question_id,
            request_json=prompt,
            response_json=dumps(response),
            usage_json=usage,
            created_at=iso(stamp),
        )
    result = dict(
        **offer,
        decision="forecast",
        probability=0.2,
        shadow_call="reduced",
        shadow_sha256=sha(reduced.encode()),
        elapsed=0.1,
        cost_micro=0,
    )
    artifact(db, "research_contrast", key("ablate", aid), at + SECOND, result)
    return q, at


def prior_ablation(db):
    result = ablations.snapshot(db, db.at)
    assert result["official"] is result["can_promote"] is False
    return next(item for item in result["methods"] if item["arm"] == "prior")


def test_reduced_synthesis_must_independently_meet_the_shared_lead(db):
    q, at = ablation_receipts(db)
    before = prior_ablation(db)
    assert before["paired"] == 1 and before["delta"] == pytest.approx(0.6)
    db.earlier_publication(q, at + LEAD)
    after = prior_ablation(db)
    assert after["scored"] == 1 and after["service_full_brier"] == pytest.approx(0.04)
    assert after["service_ablation_brier"] == pytest.approx(0.25)
    assert after["paired"] == 0 and after["delta"] is None


def test_assignment_first_recorded_after_outcome_cannot_enter_ablation_scores(db):
    ablation_receipts(db, late_registration=True)
    try:
        item = prior_ablation(db)
    except ablations.InvalidLedger:
        return  # Rejecting the inconsistent input is also safe.
    assert (item["scored"], item["paired"], item["delta"]) == (0, 0, None)
