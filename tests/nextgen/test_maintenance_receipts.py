"""Optional owner actions must not adjudicate a question or edit the archive."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
import test_legacy_case as archive_cases

from predictor.nextgen import carry, cli, legacy_case, maintenance, triage
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger

archive, home = archive_cases.archive, archive_cases.home
NOW = datetime(2026, 12, 28, 5, tzinfo=UTC)
QID = "legacy-1"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    cfg = Config.model_construct(home=tmp_path, model_enabled=False, provider="none", offline=True)
    ledger = Ledger(cfg, clock=lambda: NOW)
    assert ledger.init() and not ledger.pg
    return ledger


def _summary(db, at=None):
    with db.tx() as t:
        return triage.summary(t, iso(at or db.clock()))


def _watches(db, monkeypatch):
    with db.tx(write=True) as t:
        for i in range(1, 9):
            t.insert(
                "watchlist",
                id=f"legacy-{i}",
                original_id=str(i),
                origin="legacy",
                eligibility="legacy_only",
                title="private sample",
                deadline=iso(NOW - timedelta(days=2)),
                metadata=dumps(
                    dict(
                        created_at=iso(NOW - timedelta(days=4)),
                        origin="polymarket",
                        eligible_v2=False,
                        status="conflict",
                        monitor=None,
                        reason="private reason",
                        flags=["pm_mismatch"],
                    )
                ),
                created_at=iso(NOW - timedelta(days=1)),
            )
    monkeypatch.setattr(
        legacy_case, "describe", lambda home, row: {"available": True, "eligible_v2": False}
    )


def _check(db, i, reason, status="conflict"):
    db.clock = lambda: NOW + timedelta(hours=i)
    with db.tx(write=True) as t:
        t.insert(
            "watch_checks",
            id=f"check_{i}",
            watch_id=QID,
            checked_at=db.now(),
            status=status,
            reason=reason,
            evidence_id=None,
        )


def test_real_import_and_repeated_owner_cli_never_promote_an_old_label(
    archive, monkeypatch, capsys
):
    path, report, _ = archive
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    db = Ledger(Config.model_construct(home=path, offline=True))
    db.init()
    assert carry.import_watchlist(db)["run_id"] == report["run_id"]
    before = db.integrity()
    monkeypatch.setattr(cli, "Config", lambda **kw: db.config)
    capsys.readouterr()
    args = ["legacy-review", QID]
    assert cli.main(args) == 0
    study = json.loads(capsys.readouterr().out)["result"]
    assert study["case"]["available"] and "pm_mismatch" in study["case"]["flags"]
    assert not study["checked"] and study["ticket"] and db.integrity() == before
    for _ in range(2):
        assert cli.main([*args, "--checked", study["ticket"]]) == 0
        marked = json.loads(capsys.readouterr().out)["result"]
        assert marked["checked"] and not marked["eligible_v2"]
    after = db.integrity()
    assert after == {**before, "artifacts": before["artifacts"] + 1}
    assert cli.main([*args, "--reopen", marked["ticket"]]) == 0
    assert not json.loads(capsys.readouterr().out)["result"]["checked"]
    assert db.integrity() == {**before, "artifacts": before["artifacts"] + 2}
    assert cli.main([*args, "--checked", study["ticket"]]) == 1
    assert not json.loads(capsys.readouterr().out)["ok"]


def test_checked_item_leaves_the_shortlist_not_the_archive(db, monkeypatch):
    _watches(db, monkeypatch)
    original = _summary(db)
    assert original["counts"]["manual_questions"] == 8
    for n in range(1, 9):
        qid = f"legacy-{n}"
        first = _summary(db)["first_batch"][0]
        assert first["question_id"] == qid
        item = maintenance.legacy_review(db, qid)
        maintenance.legacy_review(db, qid, checked=item["ticket"])
    summary = _summary(db)
    assert not summary["first_batch"]
    assert summary["counts"]["manual_questions"] == 0
    assert summary["counts"]["legacy_checked"] == 8
    assert summary["legacy_statuses"] == original["legacy_statuses"]
    assert summary["counts"]["legacy_reviews"] == 8
    with db.tx() as t:
        assert len(carry.list_reviews(t)) == 8
        assert "private" not in dumps(t.all("SELECT * FROM artifacts"))
        assert t.scalar("SELECT count(*) FROM watch_checks") == 0
    assert "private" not in dumps(summary)


def test_recheck_receipts_follow_new_material_not_repeated_polls(db, monkeypatch):
    _watches(db, monkeypatch)
    original = maintenance.legacy_review(db, QID)
    _check(db, 1, "version A")
    with pytest.raises(ValueError):
        maintenance.legacy_review(db, QID, checked=original["ticket"])
    a = maintenance.legacy_review(db, QID)
    db.clock = lambda: NOW + timedelta(minutes=65)
    done = maintenance.legacy_review(db, QID, checked=a["ticket"])
    assert _summary(db, NOW + timedelta(minutes=64))["counts"]["manual_questions"] == 8
    _check(db, 2, "version A")
    assert _summary(db)["counts"]["manual_questions"] == 7
    _check(db, 3, "version B")
    assert _summary(db)["counts"]["manual_questions"] == 8
    _check(db, 4, "version A")
    assert not maintenance.legacy_review(db, QID)["checked"]
    with pytest.raises(ValueError):
        maintenance.legacy_review(db, QID, reopen=done["ticket"])


def test_a_case_cannot_be_accepted_for_a_different_or_missing_archive(db, monkeypatch):
    _watches(db, monkeypatch)
    read = maintenance.legacy_review(db, QID)
    for qid in ("legacy-2", "legacy-01", "q_current", "legacy-90"):
        with pytest.raises((ValueError, KeyError)):
            maintenance.legacy_review(db, qid, checked=read["ticket"])
    monkeypatch.setattr(
        legacy_case, "describe", lambda *args: dict(available=False, reason="archive_missing")
    )
    assert not maintenance.legacy_review(db, QID)["ticket"]
    with pytest.raises(ValueError):
        maintenance.legacy_review(db, QID, checked=read["ticket"])
    assert not db.integrity()["artifacts"]


def test_two_operators_looking_at_one_version_leave_one_marker(db, monkeypatch):
    _watches(db, monkeypatch)
    read = maintenance.legacy_review(db, QID)

    def confirm(_):
        return maintenance.legacy_review(db, QID, checked=read["ticket"])

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert all(r["checked"] for r in pool.map(confirm, range(3)))
    assert db.integrity()["artifacts"] == 1


def test_monthly_owner_totals_are_unknown_until_reported_and_keep_old_versions(db):
    first = maintenance.month(db)
    assert first["month"] == "2026-12" and first["minutes"] is None and first["remaining"] is None
    assert first["target_minutes"] == 120 and first["reported_at"] is None
    for _ in range(2):
        info = maintenance.month(db, "2026-12", minutes=91, ticket=first["ticket"])
        assert info["remaining"] == 29 and info["source"] == "owner"
    assert db.integrity()["artifacts"] == 1
    db.clock = lambda: NOW + timedelta(days=5)
    assert maintenance.month(db)["minutes"] is None
    assert maintenance.month(db, "2026-12")["minutes"] == 91
    with pytest.raises(ValueError):
        maintenance.month(db, minutes=91, ticket=info["ticket"])
    late = maintenance.month(db, "2026-12", minutes=132, ticket=info["ticket"])
    assert late["over_by"] == 12 and not late["remaining"]
    with db.tx() as t:
        assert maintenance.totals(t, iso(NOW), "2026-12")["minutes"] == 91
        assert t.scalar("SELECT count(*) FROM artifacts") == 2
    with pytest.raises(ValueError):
        maintenance.month(db, "2026-12", minutes=91, ticket=first["ticket"])


@pytest.mark.parametrize("value", [-1, True, 23.2, 1000000])
def test_reject_invalid_maintenance_totals_before_writing(db, value):
    ticket = maintenance.month(db)["ticket"]
    with pytest.raises(ValueError):
        maintenance.month(db, minutes=value, ticket=ticket)
    assert not db.integrity()["artifacts"]


def test_monthly_tracking_is_read_only_and_reports_overrun_without_sending_tickets(db):
    from predictor.nextgen import interaction, presentation, views

    request = interaction.Request(action="health")

    def answer():
        current = interaction.ask(db, request)
        page = views.overview(db)["triage"]
        assert "ticket" not in dumps(page)
        assert current["triage"]["maintenance"] == page["maintenance"]
        return presentation.grounded_answer(["health"], [{"result": current}], "")

    assert "实际投入未知" in answer()
    maintenance.month(db, minutes=134, ticket=maintenance.month(db)["ticket"])
    before = db.integrity()
    text = answer()
    assert "134 分钟" in text and "超出目标 14 分钟" in text
    assert db.integrity() == before


def test_owner_command_distinguishes_explicit_zero_and_unknown(db, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Config", lambda **kw: db.config)
    monkeypatch.setattr(cli, "Ledger", lambda cfg: db)
    cmd = ["maintenance", "--month", "2026-12"]
    assert cli.main(cmd) == 0
    packet = json.loads(capsys.readouterr().out)["result"]
    assert packet["minutes"] is None
    assert cli.main([*cmd, "--minutes", "0"]) == 1
    assert not json.loads(capsys.readouterr().out)["ok"]
    assert cli.main([*cmd, "--minutes", "0", "--ticket", packet["ticket"]]) == 0
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["minutes"] == 0 and result["reported_at"]


def test_legacy_inspection_distinguishes_each_known_reason_without_admitting_arbitrary_text():
    assert {
        "class_mismatch",
        "no_logged_citations",
        "multiple_resolution_logs",
        "market_cited_for_resolution",
        "unparsed_seed_time",
        "seed_after_creation",
    } <= legacy_case._FLAGS
    assert "free_form_model_text" not in legacy_case._FLAGS
