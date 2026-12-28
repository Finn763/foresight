"""Replay the two signed research arms on disposable, synthetic ledgers."""

import json
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_ablations as integration
import test_science_final_audit as audit

from predictor.nextgen import ablations, forecasting, science
from predictor.nextgen.common import dumps, instant, iso, sha
from predictor.nextgen.db import InvalidLedger

TICK = timedelta(microseconds=1)
local_ledger = integration.db


@pytest.fixture
def pair():
    db = audit.MemoryLedger()
    with closing(db.conn):
        q, full = audit.ablation_receipts(db)
        yield db, q, full


@pytest.mark.parametrize(
    "offset,scored,paired,loss",
    [
        (-TICK, 0, 0, None),
        (timedelta(0), 1, 0, 0.25),
        (audit.SECOND - TICK, 1, 0, 0.25),
        (audit.SECOND, 1, 1, 0.64),
    ],
)
def test_publication_lead_uses_each_signature(pair, offset, scored, paired, loss):
    db, q, full = pair
    db.earlier_publication(q, full + audit.LEAD + offset)
    item = audit.prior_ablation(db)
    assert (item["scored"], item["paired"], item["events"]) == (scored, paired, paired)
    assert item["excluded"] == 1 - scored
    assert item["service_full_brier"] == (pytest.approx(0.04) if scored else None)
    assert item["service_ablation_brier"] == (pytest.approx(loss) if scored else None)
    assert item["delta"] == (pytest.approx(0.6) if paired else None)


def test_reduced_signature_cannot_borrow_its_earlier_receipt_time(pair):
    db, q, full = pair
    received = full + audit.SECOND
    db.earlier_publication(q, received + audit.LEAD)
    db.conn.execute(
        "UPDATE artifacts SET created_at=? WHERE kind='research_contrast'", [iso(received + TICK)]
    )
    item = audit.prior_ablation(db)
    assert item["scored"] == 1 and item["paired"] == 0
    assert item["service_ablation_brier"] == 0.25 and item["delta"] is None


@pytest.mark.parametrize("offset", [timedelta(0), TICK])
def test_write_path_accepts_exactly_seven_days_but_never_backfills(
    local_ledger, monkeypatch, offset
):
    db = local_ledger
    feeds, qid, aid = integration.enroll(db, days=8)
    with db.tx() as t:
        deadline = instant(t.scalar("SELECT deadline FROM questions WHERE id=?", [qid]))
    db.clock = lambda: deadline - audit.LEAD
    feeds.server_at = db.clock()
    forecasting.issue(db, qid, feeds=feeds, token="edge", client=integration.client(db))
    assert integration.row(db)["exposed"] == 1
    monkeypatch.setattr(ablations, "ResearchClient", lambda d: integration.client(d, shadow=True))
    db.clock = lambda: deadline - audit.LEAD + offset
    result = ablations.execute(db, aid)
    assert result.get("skipped", False) == bool(offset)
    assert integration.row(db)["completed"] == int(not offset)
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM local_calls WHERE purpose='ablation'") == int(
            not offset
        )


def test_no_future_protocol_offer_result_or_verification_in_snapshot(pair):
    db, q, full = pair
    db.earlier_publication(q, full, verified=audit.TEST + TICK)
    future = science._load(db, audit.TEST + audit.DAY, "benchmark")
    assert not ablations.snapshot(db, audit.START - TICK, future)["registered"]
    for when, counts in (
        (q.registered_at - TICK, (0, 0, 0)),
        (q.registered_at, (1, 0, 0)),
        (full, (1, 1, 0)),
        (full + audit.SECOND, (1, 1, 1)),
    ):
        report = ablations.snapshot(db, when, future)
        item = next(m for m in report["methods"] if m["arm"] == "prior")
        assert (item["assigned"], item["exposed"], item["completed"]) == counts
        assert item["scored"] == 0
    closed = ablations.snapshot(db, audit.TEST + audit.DAY, future)
    assert closed["as_of"] == iso(audit.TEST)
    assert closed == ablations.snapshot(db, audit.TEST)
    assert audit.prior_ablation(db)["paired"] == 1


def test_nomination_cannot_backfill_a_question_after_registration():
    db = audit.MemoryLedger()
    with closing(db.conn):
        q = audit.question(3)
        db.enroll(q)
        later = iso(q.registered_at + TICK)
        ablations.register(db, later)
        ablations.nominate(
            db,
            later,
            qid=q.question_id,
            event_id=q.event_id,
            deadline=iso(q.closes_at),
            rule=SimpleNamespace(metric="synthetic"),
            params={},
        )
        assert not db.scalar("SELECT 1 FROM artifacts WHERE kind='research_assignment'")


def test_rollback_after_lost_lease_does_not_resample_or_backdate_an_invalid_answer(
    local_ledger, monkeypatch
):
    db = local_ledger
    _, _, aid, _ = integration.issue(db)
    frozen = db.clock()
    db.clock = lambda: frozen + audit.SECOND

    def invalid(_, answer):
        answer["against"] = answer["support"]

    def lose(_):
        raise TimeoutError

    monkeypatch.setattr(
        ablations, "ResearchClient", lambda d: integration.client(d, shadow=True, change=invalid)
    )
    with pytest.raises(TimeoutError):
        ablations.execute(db, aid, lease=lose)
    db.clock = lambda: frozen
    assert ablations.execute(db, aid)["skipped"]
    assert integration.row(db)["invalid"] == 0
    db.clock = lambda: frozen + 2 * audit.SECOND
    assert ablations.execute(db, aid)["decision"] == "invalid"
    assert integration.row(db)["invalid"] == 1
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM local_calls WHERE purpose='ablation'") == 1


def test_expiry_during_preparation_stops_inference_before_it_begins(local_ledger, monkeypatch):
    db = local_ledger
    _, _, aid, _ = integration.issue(db)
    expiry = db.clock() + timedelta(minutes=20)

    def late_client(d):
        db.clock = lambda: expiry + TICK
        return integration.client(d, shadow=True)

    monkeypatch.setattr(ablations, "ResearchClient", late_client)
    assert ablations.execute(db, aid)["skipped"]
    with db.tx() as t:
        assert not t.scalar("SELECT 1 FROM local_calls WHERE purpose='ablation'")


@pytest.mark.parametrize("field", ["driver", "check_id"])
def test_malformed_identifier_is_a_terminal_invalid_answer(local_ledger, monkeypatch, field):
    db = local_ledger
    _, _, aid, _ = integration.issue(db)

    def malformed(_, answer):
        answer[field] = []

    monkeypatch.setattr(
        ablations, "ResearchClient", lambda d: integration.client(d, shadow=True, change=malformed)
    )
    assert ablations.execute(db, aid)["decision"] == "invalid"
    assert ablations.execute(db, aid)["reused"]
    assert integration.row(db)["invalid"] == 1
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM local_calls WHERE purpose='ablation'") == 1


def test_disputed_truth_does_not_score_and_cannot_cross_the_test_clock(pair):
    db, q, _ = pair
    db.insert("exclusions", resolution_id=q.question_id, created_at=iso(audit.TEST))
    db.at = audit.TEST - TICK
    assert audit.prior_ablation(db)["paired"] == 1
    db.at = audit.TEST
    item = audit.prior_ablation(db)
    assert (item["excluded"], item["scored"], item["paired"]) == (1, 0, 0)
    assert item["delta"] is None


_ASSIGNED = "UPDATE artifacts SET created_at=? WHERE kind='research_assignment'"
_STARTED = "UPDATE research SET started_at=?"
_BOUND = "UPDATE artifacts SET created_at=? WHERE kind='research_offer'"
_SIGNED = "UPDATE artifacts SET created_at=? WHERE kind='research_contrast'"


@pytest.mark.parametrize(
    "sql,clock,offset",
    [
        pytest.param(_ASSIGNED, "registration", -TICK, id="before-enrollment"),
        pytest.param(_ASSIGNED, "registration", TICK, id="after-enrollment"),
        pytest.param(_STARTED, "registration", -TICK, id="start-before-assignment"),
        pytest.param(_STARTED, "cutoff", TICK, id="start-after-cutoff"),
        pytest.param(_BOUND, "freeze", -TICK, id="offer-before-freeze"),
        pytest.param(_BOUND, "freeze", TICK, id="offer-after-freeze"),
        pytest.param(
            "UPDATE local_calls SET created_at=? WHERE id='full'",
            "freeze",
            TICK,
            id="full-after-freeze",
        ),
        pytest.param(
            "UPDATE local_calls SET created_at=? WHERE id='reduced'",
            "freeze",
            -TICK,
            id="reduced-before-freeze",
        ),
        pytest.param(_SIGNED, "freeze", timedelta(0), id="result-before-receipt"),
        pytest.param(_SIGNED, "cutoff", timedelta(minutes=20) + TICK, id="expired-signature"),
    ],
)
def test_replay_rejects_broken_registration_freeze_and_receipt_order(pair, sql, clock, offset):
    db, q, full = pair
    clocks = {"registration": q.registered_at, "cutoff": full - audit.SECOND, "freeze": full}
    db.conn.execute(sql, [iso(clocks[clock] + offset)])
    with pytest.raises(InvalidLedger):
        audit.prior_ablation(db)


@pytest.mark.parametrize("earlier", ["failed", "defer", "refuse"])
def test_only_terminal_research_blocks_a_later_binding(pair, earlier):
    db, q, full = pair
    db.study(q, full - 10 * audit.SECOND, earlier)
    if earlier == "refuse":
        with pytest.raises(InvalidLedger):
            audit.prior_ablation(db)
    else:
        assert audit.prior_ablation(db)["paired"] == 1


@pytest.mark.parametrize("used_material", [False, True])
def test_first_eligible_group_depends_on_materials_available_at_that_freeze(pair, used_material):
    db, q, full = pair
    earlier = full - timedelta(minutes=5)
    original = db.one("SELECT * FROM local_calls WHERE id='full'")
    request = json.loads(original["request_json"])
    context = json.loads(request["messages"][1]["content"])
    context["as_of"] = iso(earlier - audit.SECOND)
    if not used_material:
        del context["evidence"]["A"]["reference_class"]
        del context["prior"]
    request["messages"][1]["content"] = dumps(context)
    original.update(id="early", created_at=iso(earlier), request_json=dumps(request))
    db.insert("local_calls", **original)
    call = dict(purpose="synthesis", id="early", sha256=ablations.PLAN["model_sha256"])
    fid = db.study(q, earlier, "earlier", calls=[call], agent=0.8)
    db.conn.execute("UPDATE research SET decision='forecast' WHERE id=?", [fid])
    if used_material:
        with pytest.raises(InvalidLedger):
            audit.prior_ablation(db)
    else:
        assert audit.prior_ablation(db)["paired"] == 1


def test_failed_enqueue_does_not_allow_rebinding_to_a_second_full_forecast(
    local_ledger, monkeypatch
):
    db = local_ledger
    feeds, qid, _ = integration.enroll(db)

    def unavailable(*args, **kwargs):
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(ablations, "enqueue", unavailable)
        first = forecasting.issue(
            db, qid, feeds=feeds, token="first", client=integration.client(db)
        )
    later = db.clock() + timedelta(minutes=2)
    db.clock = lambda: later
    feeds.server_at = later
    second = forecasting.issue(db, qid, feeds=feeds, token="next", client=integration.client(db))
    assert first["freeze_id"] != second["freeze_id"]
    assert "agent" in first["arms"] and "agent" in second["arms"]
    report = ablations.report(db)
    assert report["errors"] == 1
    assert integration.row(db)["exposed"] == 0


@pytest.mark.parametrize("change", ["other_call", "correction", "wrong_method"])
def test_full_receipt_has_to_belong_to_that_first_single_synthesis(pair, change):
    db, _, _ = pair
    study = json.loads(db.scalar("SELECT record FROM research"))
    if change == "other_call":
        study["calls"][0]["id"] = "unrelated"
    elif change == "correction":
        study["calls"].append({"id": "extra", "purpose": "counterexample"})
    else:
        db.conn.execute("UPDATE forecasts SET method='other'")
    db.conn.execute("UPDATE research SET record=?", [dumps(study)])
    with pytest.raises(InvalidLedger):
        audit.prior_ablation(db)


@pytest.mark.parametrize("quality", ["conflict", "unknown"])
def test_replay_cannot_skip_a_first_completed_refusal_or_invalid_answer(pair, quality):
    db, _, full = pair
    row = db.one("SELECT * FROM local_calls WHERE id='reduced'")
    row.update(
        id="earlier",
        created_at=iso(full + TICK),
        response_json=dumps(dict(data_quality=quality, reason="unusable")),
    )
    db.insert("local_calls", **row)
    with pytest.raises(InvalidLedger):
        audit.prior_ablation(db)


def test_sources_omits_peer_release_from_both_materials_and_decoder(pair):
    db, _, _ = pair
    request = json.loads(db.scalar("SELECT request_json FROM local_calls WHERE id='full'"))
    context = json.loads(request["messages"][1]["content"])
    context["evidence"]["B"] = {"name": "peer"}
    context["candidate_drivers"]["peer_release"] = "external project"
    request["messages"][1]["content"] = dumps(context)
    fields = request["response_format"]["json_schema"]["schema"]["properties"]
    fields["driver"]["enum"].append("peer_release")
    for field in ("support_id", "against_id", "check_id"):
        fields[field]["enum"].append("B")
    del context["evidence"]["B"]
    del context["candidate_drivers"]["peer_release"]
    info = dict(arm="sources", reduced_sha256=sha(dumps(context).encode()))
    reduced = ablations._request(dumps(request), info)
    assert json.loads(reduced["messages"][1]["content"]) == context
    options = reduced["response_format"]["json_schema"]["schema"]["properties"]
    assert options["driver"]["enum"] == ["x"]
    assert all(options[k]["enum"] == ["A"] for k in ("support_id", "against_id", "check_id"))
