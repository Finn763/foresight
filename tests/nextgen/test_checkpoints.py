"""Read-only pending lead times. No artificial labels, calls or scheduled writes."""

from datetime import timedelta

import pytest
import test_science as sample
from test_science import at, enroll, freeze, settle

from predictor.nextgen import checkpoints, cli, science
from predictor.nextgen.common import dumps, iso, key

db = sample.db


def _rows(report):
    return {item["question_id"]: item for item in report["rows"]}


def test_unresolved_cutoff_reuses_the_scored_choice_but_has_no_loss(db):
    with db.tx(write=True) as t:
        enroll(t, "target", cohort="benchmark", close=15)
        freeze(t, "target", day=3)
        freeze(t, "target", day=8, p=0.7)
        freeze(t, "target", day=9, p=0.2)
        settle(t, "target", day=16)
    before = db.integrity()
    db.clock = lambda: at(8) - timedelta(microseconds=1)
    row = _rows(checkpoints.report(db))["target"]
    assert not row["locked"] and row["group_id"] == "f-target-3"
    db.clock = lambda: at(8)
    report = checkpoints.report(db)
    row = _rows(report)["target"]
    assert row["locked"] and row["group_id"] == "f-target-8"
    assert row["cutoff"] == iso(at(8)) and row["baseline_pair"]
    assert row["market_pair"] is None and row["zero_shot_pair"] is None
    assert not report["can_claim"] and report["windows"][0]["locked_pairs"] == 1
    for key_ in ("outcome", "score", "brier", "loss", "fallback"):
        assert key_ not in row
    db.clock = lambda: at(10)
    assert _rows(checkpoints.report(db))["target"] == row
    db.clock = lambda: at(17)
    assert not checkpoints.report(db)["rows"]
    assert science.report(db, "benchmark", "7d")["primary_rows"][0]["group_id"] == row["group_id"]
    assert before == db.integrity()


def test_register_drives_the_denominator_and_clusters_dont_multiply(db):
    db.clock = lambda: at(10)
    with db.tx(write=True) as t:
        for qid in ("never", "declined", "new", "later", "no-pair"):
            enroll(t, qid, cohort="benchmark", close=16, event="one")
        freeze(t, "declined", decision="refuse")
        freeze(t, "new")
        freeze(t, "later", day=10)
        freeze(t, "no-pair", omit=("baseline",))
        enroll(t, "too-short", day=8, close=12, cohort="benchmark")
        enroll(t, "after", day=3, close=400, cohort="benchmark")
        enroll(t, "auto", close=16)
        enroll(t, "user", close=16, cohort="user")
    report = checkpoints.report(db)
    rows = _rows(report)
    assert {k: r["status"] for k, r in rows.items()} == {
        "never": "missing",
        "declined": "refused",
        "new": "answered",
        "later": "missing",
        "no-pair": "answered",
    }
    assert not rows["no-pair"]["baseline_pair"] and not rows["later"]["group_id"]
    assert not rows["declined"]["freeze_id"]
    (window,) = report["windows"]
    assert window["pending"] == 5 and window["pending_events"] == 1
    assert window["registered"] == 7 and window["too_short"] == window["due_after_test"] == 1
    assert window["locked"] == 5 and window["locked_pairs"] == 1
    assert not window["next_at"]
    assert db.integrity()["resolutions"] == 0
    assert science.report(db, "benchmark", "7d")["primary"]["pending"] == window["pending"]


@pytest.mark.parametrize("kind", ["forecast_exclusion", "blind_exclusion"])
def test_no_reselection_after_withdrawal_and_no_data_from_future(db, kind):
    with db.tx(write=True) as t:
        enroll(t, "covered", cohort="benchmark", close=20)
        freeze(t, "covered", day=3)
        freeze(t, "covered", day=4)
        t.insert(
            "artifacts",
            id="withdrawn",
            kind=kind,
            created_at=iso(at(6)),
            detail=dumps({"freeze_id": "f-covered-4", "reason": "withdrawn"}),
        )
    db.clock = lambda: at(5)
    assert _rows(checkpoints.report(db))["covered"]["baseline_pair"]
    db.clock = lambda: at(7)
    row = _rows(checkpoints.report(db))["covered"]
    assert row["status"] == "disqualified" and row["group_id"] == "f-covered-4"
    assert not row["locked"] and not row["baseline_pair"]
    db.clock = lambda: at(366)
    report = checkpoints.report(db)
    assert report["closed_windows"] == 1 and not report["rows"]


def test_early_observation_is_a_warning_not_a_label(db):
    with db.tx(write=True) as t:
        enroll(t, "open", cohort="benchmark", close=20)
        freeze(t, "open")
        t.insert(
            "artifacts",
            id=key("observed", "open"),
            kind="observed_window",
            created_at=iso(at(7)),
            detail=dumps(dict(question_id="open", rule_hash="rule-open", evidence_id="src")),
        )
    db.clock = lambda: at(6)
    assert not _rows(checkpoints.report(db))["open"]["holds"]
    db.clock = lambda: at(8)
    report = checkpoints.report(db)
    assert _rows(report)["open"]["holds"] == ["observed"]
    assert report["windows"][0]["held"] == 1 and not report["windows"][0]["next_at"]
    assert not db.integrity()["scores"] and not db.integrity()["resolutions"]


def test_public_event_time_from_other_cohort_can_only_veto(db):
    with db.tx(write=True) as t:
        enroll(t, "open", cohort="benchmark", close=20, event="same")
        enroll(t, "related", cohort="user", close=9, event="same")
        freeze(t, "open", day=2)
        freeze(t, "open", day=5)
        settle(t, "related", day=10, known=9)
    db.clock = lambda: at(11)
    row = _rows(checkpoints.report(db))["open"]
    assert row["group_id"] == "f-open-5" and row["status"] == "disqualified"
    assert "event_clock" in row["holds"] and not row["baseline_pair"]


def test_cli_uses_requested_lead_and_never_marks_it_as_a_score(db):
    db.clock = lambda: at(2)
    with db.tx(write=True) as t:
        enroll(t, "a", cohort="benchmark", close=20)
    for lead in (1, 7, 30):
        args = cli.parser().parse_args(["checkpoints", "--horizon", f"{lead}d"])
        result = cli.execute(args, db)
        assert result["can_claim"] is False and result["horizon"] == f"{lead}d"
        assert result["windows"][0]["next_at"] == (iso(at(20 - lead)) if lead < 20 else None)
    with pytest.raises(ValueError):
        checkpoints.report(db, "first")


def test_checkpoint_rollup_is_bounded_and_the_same_in_pi_and_dashboard(db):
    from predictor.nextgen.interaction import Request, ask
    from predictor.nextgen.presentation import grounded_answer

    db.clock = lambda: at(14)
    with db.tx(write=True) as t:
        for n in range(1, 14):
            enroll(t, str(n), cohort="benchmark", close=14 + n)
            freeze(t, str(n))
    counts = db.integrity()
    ui = science.dashboard(db, "benchmark", "7d")["metrics"]
    progress = ui["checkpoints"]
    assert not ui["n"] and not progress["can_claim"]
    assert len(progress["recent"]) == len(progress["upcoming"]) == 5
    assert progress["recent"][0]["cutoff"] == iso(at(14))
    assert progress["upcoming"][0]["cutoff"] == iso(at(15))
    assert progress["windows"][0]["pending"] == 13
    pi = ask(db, Request(action="performance", cohort="benchmark", horizon="7d"))
    text = grounded_answer(["performance"], [{"result": pi}], "AI 必胜")
    assert "13 道未决题" in text and "7 道已过签发截面" in text
    assert "2024-01-16 00:00:00 UTC" in text
    assert "不能判断" in text and "必胜" not in text and "Brier" not in text
    assert "checkpoints" not in ask(db, Request(action="performance", cohort="user"))
    assert "checkpoints" not in ask(db, Request(action="performance", horizon="first"))
    assert db.integrity() == counts
