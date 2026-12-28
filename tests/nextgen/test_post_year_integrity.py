"""Boundary checks for annual membership and clocks on synthetic SQLite ledgers."""

import socket
from datetime import timedelta

import pytest
import test_science as rows
import test_science_safety as panels
from test_post_year_review import EXTENSION, _at, _negative, _project

from predictor.config import Settings
from predictor.nextgen import checkpoints, discovery, events, science
from predictor.nextgen.common import Config, instant, iso
from predictor.nextgen.db import Ledger

at = rows.at
TICK = timedelta(microseconds=1)


@pytest.fixture
def db(tmp_path, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("No settings or external connections")

    monkeypatch.setattr(Config, "__init__", blocked)
    monkeypatch.setattr(Settings, "__init__", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    config = Config.model_construct(
        home=tmp_path,
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: at(0))
    assert not ledger.pg and ledger.init()
    yield ledger
    counts = ledger.integrity()
    assert counts["local_calls"] == counts["model_calls"] == counts["expenses"] == 0


def test_three_original_years_keep_each_cutoff_for_scores_and_rolling_training(db):
    with db.tx(write=True) as t:
        for name, start, checked in (
            ("exact", 0, 365),
            ("late1", 0, 366),
            ("late2", 366, 732),
            ("current", 731, 1080),
        ):
            rows.enroll(
                t, name, start=start, day=start + 300, close=start + 340, cohort="benchmark"
            )
            rows.freeze(t, name, day=start + 301, p=0.8, baseline=0.2)
            rows.settle(t, name, known=start + 340, day=checked)
    db.clock = lambda: at(1081)
    report = science.report(db, "benchmark", "7d")
    assert [w["primary"]["pending"] for w in report["annual"]] == [1, 1, 0]
    assert report["registered"] == 4 and report["exploratory"] and not report["can_claim"]
    assert {r["question_id"] for r in report["primary_rows"]} == {"exact", "current"}
    for horizon in report["horizons"].values():
        assert horizon["eligible"] == 4 and horizon["pending"] == 2
        assert horizon["service"]["n"] == horizon["paired"]["events"] == 2
    assert report["domains"]["tech"]["oos"]["n"] == 2
    assert report["rolling"][-1]["train"] == ["exact"]
    assert report["timing_sensitivity"]["scheduled_day"]["events"] == 2


def test_closed_year_keeps_calendar_exclusions_and_current_withdrawals_across_rollover(db):
    with db.tx(write=True) as t:
        for name, day, close in (("withdrawn", 310, 350), ("outside", 305, 370)):
            rows.enroll(t, name, day=day, close=close, cohort="benchmark")
            rows.freeze(t, name, day=312)
            rows.settle(t, name, known=349, day=351)
        rows.revoke(t, "withdrawn", 368)
        rows.enroll(t, "open", day=372, start=366, cohort="benchmark")
    db.clock = lambda: at(375)
    report = science.report(db, "benchmark", "7d")
    assert report["annual"][0]["primary"]["service"]["n"] == 1
    assert instant(report["plan"]["registered_at"]) == at(305)
    assert report["plan"]["question_ids"] == ["open", "outside", "withdrawn"]
    assert report["registered"] == 3
    assert report["exclusions"]["7d"]["due_after_test"] == 1
    assert report["primary"]["eligible"] == report["primary"]["pending"] == 2
    assert not report["primary_rows"]


def _extension(db, start):
    with db.tx(write=True) as t:
        discovery.register_extension(t, iso(at(start)))


def test_unquoted_market_pending_has_its_own_end_and_no_extension_baseline(db):
    panels._panel_question(db, "seed", 1, metric="PAYEMS")
    _extension(db, 30)
    qid, _ = panels._panel_question(db, "pending", 340)
    with db.tx(write=True) as t:
        rows.freeze(t, qid, day=341)
    db.clock = lambda: at(366)
    progress = checkpoints.report(db)
    (row,) = progress["rows"]
    (extension,) = progress["windows"]
    assert row["question_id"] == qid and row["locked"]
    assert row["market_pair"] is False
    assert row["baseline_pair"] is None and row["zero_shot_pair"] is None
    assert row["window_id"] == extension["id"] == row["market_window_id"]
    assert not extension["registered"] and not extension["pending"]
    assert extension["market_pending"] == 1 and not extension["market_locked_pairs"]
    assert not checkpoints.report(db, "1d")["rows"]
    db.clock = lambda: at(395) - TICK
    assert checkpoints.report(db)["rows"] == [row]
    db.clock = lambda: at(395)
    assert not checkpoints.report(db)["rows"]


def test_closed_market_owner_does_not_move_to_overlapping_successor(db):
    _extension(db, 1)
    panels._panel_question(db, "trigger", 350, extended=True)
    qid, rule = panels._panel_question(db, "both", 351, length=15)
    with db.tx(write=True) as t:
        rows.freeze(t, qid, day=352)
        panels._panel_quote(t, qid, rule, 352)

    def pending():
        return [r for r in checkpoints.report(db)["rows"] if r["question_id"] == qid]

    db.clock = lambda: at(366) - TICK
    (before,) = pending()
    assert before["market_pair"] and before["baseline_pair"]
    db.clock = lambda: at(366)
    (after,) = pending()
    assert after["baseline_pair"] and after["market_pair"] is None
    assert after["window_id"] == before["window_id"]
    assert not science.report(db, "benchmark", "7d", "market")["registered"]


def test_market_only_pair_tracks_its_own_holds_without_reopening_the_source(db):
    panels._panel_question(db, "seed", 1, metric="PAYEMS")
    _extension(db, 30)
    qid, rule = panels._panel_question(db, "valid", 340)
    with db.tx(write=True) as t:
        rows.freeze(t, qid, day=341)
        panels._panel_quote(t, qid, rule, 341)
        panels._exclude(t, f"f-{qid}-341", at(370), "blind_exclusion")
    for day, matched in ((366, True), (370, False)):
        db.clock = lambda: at(day)
        progress = checkpoints.report(db)
        (window,) = progress["windows"]
        (item,) = progress["rows"]
        assert progress["closed_windows"] == 1
        assert item["source_window_id"] != item["window_id"] == window["id"]
        assert item["market_pair"] is matched and item["baseline_pair"] is None
        assert window["market_pending"] == 1 and window["market_locked_pairs"] == int(matched)
        assert not window["pending"] and not window["locked_pairs"]


@pytest.mark.parametrize("extended", [True, False], ids=["extension", "market"])
@pytest.mark.parametrize("verified", [30, 31, 32, 396])
def test_historical_membership_uses_verification_at_registration_not_later_knowledge(
    db, extended, verified
):
    name = "old-ledger"
    with db.tx(write=True) as t:
        event = events.event(
            t,
            iso(at(1)),
            entity=events.Identity("test", name, name),
            subject_key=name,
            title=name,
            summary=name,
            domain="tech" if extended else "macro",
            topics=[],
        )
        rows.enroll(t, "sibling", cohort="user", event=event, day=1, close=25)
        if verified > 31:
            # A future validation in the synthetic replay cannot block a real registration.
            rows.settle(t, "sibling", known=25, day=verified)
    _extension(db, 20)
    qid, rule = panels._panel_question(db, name, 31, extended=extended)
    assert events.question(db, qid)[0]["event_id"] == event
    with db.tx(write=True) as t:
        if verified <= 31:
            # Reconstruct a historical registration that predates the enrollment guard.
            rows.settle(t, "sibling", known=25, day=verified)
            rows.revoke(t, "sibling", 35)
        rows.freeze(t, qid, day=33)
        if not extended:
            panels._panel_quote(t, qid, rule, 33)
        panels._panel_settle(t, qid, rule)
    db.clock = lambda: at(40)
    pending = [r for r in checkpoints.report(db)["rows"] if r["question_id"] == qid]
    if extended:
        assert len(pending) == int(verified > 31)
    else:
        with db.tx() as t:
            activity = science._pending_market(t, science._load(t, db.clock(), "benchmark"))
        assert activity["with_receipt"] == 1 and activity["registered"] == int(verified > 31)
        if verified <= 31:
            assert all(r["market_pair"] is None for r in pending)
    db.clock = lambda: at(400)
    before = db.integrity()
    annual = science.report(db, "benchmark", "7d")["annual"][0]
    assert instant(annual["as_of"]) == at(385)
    aux = annual["independent_tests"]
    for test in (annual, aux["zero_shot"]) if extended else (aux["market"],):
        assert test["registered"] == int(verified > 31)
        assert test["plan"]["question_ids"] == ([qid] if verified > 31 else [])
        if verified <= 31:
            assert test["excluded_at_registration"] == [qid]
        elif verified == 32:
            assert test["primary"]["disqualified"] == 1 and not test["primary"]["oos"]["n"]
        else:
            assert test["primary"]["oos"]["n"] == 1
    descriptive = science.report(db, "benchmark", "7d", strict=False)
    assert qid in descriptive["plan"]["question_ids"] and not descriptive["can_claim"]
    assert db.integrity() == before


def test_enrollment_blocks_a_withdrawn_exposure_without_blocking_other_queues(db):
    qid, rule = panels._panel_question(db, "repeat", 1, extended=True, cohort="user")
    with db.tx(write=True) as t:
        panels._panel_settle(t, qid, rule)
        rows.revoke(t, qid, 23)
    _extension(db, 25)
    with pytest.raises(ValueError, match="已揭晓"):
        panels._panel_question(db, "repeat", 30, extended=True)
    for day, cohort in enumerate(("autonomous", "user"), 31):
        added, _ = panels._panel_question(db, "repeat", day, extended=True, cohort=cohort)
        assert events.question(db, added)[0]["cohort"] == cohort


@pytest.mark.parametrize("package", ["transformers", "langchain"])
def test_panel_skip_is_atomic_and_a_genuinely_fresh_cycle_can_still_start(db, package):
    with db.tx(write=True) as t:
        discovery.register_extension(t, iso(EXTENSION))
    first, index = _project(db, package, EXTENSION + timedelta(days=1))
    q, rule, params = events.question(db, first)
    _negative(db, first, index, rule.window_end + timedelta(hours=2))
    _at(db, EXTENSION + timedelta(days=366))
    same = events.register(
        db,
        q["event_id"],
        rule,
        deadline=instant(q["deadline"]),
        adapter=q["adapter"],
        params=params,
        cohort="benchmark",
    )
    assert same == first
    before = db.integrity()
    index.server_at = db.clock()
    result = discovery.panel_one(db, q["adapter"], feeds=index)
    assert result["skipped"] and "已揭晓" in result["reason"]
    after = db.integrity()
    for table in ("questions", "registrations", "cohorts", "jobs", "timeline", "requests"):
        assert after[table] == before[table]
    index.times.append(db.clock() - timedelta(days=1))
    _at(db, db.clock() + timedelta(days=1))
    index.server_at = db.clock()
    new = discovery.panel_one(db, q["adapter"], feeds=index)["question_id"]
    assert events.question(db, new)[0]["event_id"] != q["event_id"]
