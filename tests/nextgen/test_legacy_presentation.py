"""A readable old discrepancy never supplies a live forecast, label or official score."""

from datetime import timedelta

import pytest
import test_legacy_case as cases

from predictor.nextgen import cli, interaction, views
from predictor.nextgen.common import Config, instant
from predictor.nextgen.db import Ledger
from predictor.nextgen.presentation import grounded_answer

archive = cases.archive
home = cases.home


@pytest.mark.parametrize("old", [1, 5])
def test_historical_details_separate_original_labels_and_disagreements(old, archive):
    root, report, _ = archive
    watch = cases._watch(root, report, old)
    db = Ledger(
        Config.model_construct(home=root, offline=True, database_url=None, provider="none"),
        clock=lambda: instant(report["as_of"]) + timedelta(days=1),
    )
    assert not db.pg and db.init()
    with db.tx(write=True) as t:
        t.insert("watchlist", **watch)
    qid = watch["id"]
    before = db.integrity()
    row = views.detail(db, qid)
    assert row["archive_case"]["eligible_v2"] is False
    assert (
        row["resolution"]["outcome"] is None and not row["forecasts"] and row["status"] == "review"
    )
    assert row == cli.execute(cli.parser().parse_args(["detail", qid]), db)
    payload = interaction.ask(db, interaction.Request(action="question", question_id=qid))
    assert payload["outcome"]["outcome"] is None and payload["latest"] is None
    assert payload["quote"] is None and payload["negative_outcome"] is None
    text = grounded_answer(["question"], [dict(result=payload)], "")
    assert "新协议真值" in text and "正式概率" not in text
    if old == 1:
        assert "旧标签为是" in text and "模型兜底" in text and "结算结果为否" in text
        assert "相反" in text
    else:
        assert "旧标签为否" in text and "0.090000" in text and "0.490000" in text
    work = cli.execute(cli.parser().parse_args(["triage"]), db)
    assert work["first_batch"][0]["question_id"] == qid
    assert views.overview(db)["triage"] == work
    assert db.integrity() == before
    assert not any(
        before[t] for t in ("questions", "resolutions", "forecasts", "scores", "research")
    )


def test_restored_copy_without_legacy_projections_keeps_watch_and_hides_comparison(
    tmp_path, archive
):
    _, report, watch = archive
    db = Ledger(
        Config.model_construct(
            home=tmp_path / "other", offline=True, database_url=None, provider="none"
        ),
        clock=lambda: instant(report["as_of"]),
    )
    db.init()
    with db.tx(write=True) as t:
        t.insert("watchlist", **watch)
    payload = interaction.ask(db, interaction.Request(action="question", question_id=watch["id"]))
    assert not payload["archive_case"]["available"]
    text = grounded_answer(["question"], [dict(result=payload)], "")
    assert "无法核对" in text and "旧标签为" not in text and "Brier" not in text
