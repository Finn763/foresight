"""A recovery drill must replay a registered diagnostic at the snapshot clock."""

import pytest
from test_delivery_weeks import case as case

from predictor.nextgen import backup, delivery_cohort, delivery_weeks
from predictor.nextgen.common import Config
from predictor.nextgen.db import InvalidLedger, Ledger
from scripts import verify_recovery


def _target(tmp_path):
    return Ledger(
        Config.model_construct(
            home=tmp_path / "independent",
            database_url=None,
            offline=True,
            provider="none",
            model_enabled=False,
            search_enabled=False,
            daily_cny=0,
            monthly_cny=0,
        )
    )


@pytest.mark.parametrize("phase", ["open", "issued", "not_assessed", "assessed"])
def test_restored_study_uses_source_clock_and_keeps_assessment_separate(case, tmp_path, phase):
    case.model()
    if phase != "open":
        case.execute()
    if phase in ("not_assessed", "assessed"):
        case.now = case.slot.verify_after
        case.execute(delivery_cohort.VERIFY)
    if phase == "assessed":
        case.execute(delivery_cohort.ASSESS)
    snapshot = backup.backup(case.db)
    target = _target(tmp_path)
    counts = delivery_weeks.report(case.db)["report"]["counts"]
    report = verify_recovery._drill(target, snapshot)
    assert report["billing_locked"] and not report["frozen_groups"]
    validated = report["delivery"]
    assert validated["as_of"] == snapshot["created_at"]
    assert validated["calendar_sha256"] == case.plan["calendar_sha256"]
    assert validated["counts"] == counts
    assert validated["verified"] == (phase == "assessed")
    assert validated["awaiting_assessment"] == (phase == "not_assessed")
    assert len(validated["digest"]) == 64
    assert target.integrity() == snapshot["counts"]
    assert len(case.llm) == (phase != "open")


def test_drill_rejects_a_diagnostic_that_no_longer_reproduces(case, tmp_path, monkeypatch):
    case.execute()
    snapshot = backup.backup(case.db)
    wrong = dict(case.plan, targets=1)
    monkeypatch.setattr(delivery_cohort, "design", lambda *_: wrong)
    with pytest.raises(InvalidLedger):
        verify_recovery._drill(_target(tmp_path), snapshot)
