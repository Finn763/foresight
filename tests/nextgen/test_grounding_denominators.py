"""Distinguish monthly first releases from the pairs used to replay their changes."""

from copy import deepcopy

import pytest

from predictor.nextgen import grounding
from predictor.nextgen.db import InvalidLedger
from predictor.nextgen.presentation import grounded_answer

RULE = "逐月用同版首发增减与冻结阈值直接比较，缺失月份不计入分母"
NOTE = dict(evidence_id="source", stance="support", statement="核查历史案例")


def _sample():
    return dict(
        name="美国季调非农就业月增减",
        n=13,
        reference_class=dict(
            method="historical_change_replay", sample=226, valid_transitions=223, unit="人"
        ),
        contrasts=dict(
            rule=RULE,
            hit_count=166,
            miss_count=60,
            hit_examples=[dict(period="2026-10-01", vintage="2026-11-06", observed="165000")],
        ),
    )


def test_first_release_frequency_and_transition_counts_have_distinct_denominators():
    result = grounding.project([NOTE], {"source": _sample()})
    assert result["issues"] == []
    text = result["claims"][0]["statement"]
    assert "226" in text and "166" in text and "223" in text
    assert "首发" in text and "基线" in text


@pytest.mark.parametrize(
    "rule,total,expected",
    [
        (RULE, 223, "history_subset"),
        (RULE, 227, "history_count_mismatch"),
        ("历史变动应用于当前水平", 12, "history_subset"),
        ("历史变动应用于当前水平", 223, None),
        ("历史变动应用于当前水平", 226, "history_count_mismatch"),
    ],
)
def test_wrong_or_incomplete_counts_still_warn(rule, total, expected):
    x = _sample()
    x["contrasts"].update(rule=rule, hit_count=4, miss_count=total - 4)
    projection = grounding.project([NOTE], {"source": x})
    assert projection["issues"] == ([] if expected is None else [expected])


def _record():
    return dict(
        id="study",
        record=dict(
            model_notes=dict(citations=[NOTE]),
            grounding=dict(
                version="source-facts-1",
                claims=[
                    dict(
                        evidence_id="source",
                        stance="support",
                        kind="historical_cases",
                        statement="本轮提供的历史对照共 226 例，其中 166 例命中。",
                    )
                ],
                issues=["history_subset"],
            ),
        ),
    )


def test_old_projection_must_reproduce_before_displaying_a_new_interpretation(monkeypatch):
    study = _record()
    original = deepcopy(study)
    monkeypatch.setattr(
        grounding, "_verified_materials", lambda t, ids: {"study": {"source": _sample()}}
    )
    display = grounding.projections(None, [study], verify=True)["study"]
    assert display["issues"] == [] and study == original
    assert display["version"] != study["record"]["grounding"]["version"]
    for field, value in (("version", "unrecognized"), ("issues", []), ("claims", [])):
        damaged = deepcopy(original)
        damaged["record"]["grounding"][field] = value
        with pytest.raises(InvalidLedger):
            grounding.projections(None, [damaged], verify=True)


def test_question_explains_disagreement_using_arms_from_the_displayed_freeze():
    latest = dict(
        probability=0.685,
        arms={"official": 0.685, "baseline": 0.176, "specialist": 0.714, "zero_shot": 0.0},
        baseline_reason="以当前值 -6000 为起点，重放历史每个 1 步净变化。共 223 个样本，命中 39 个。",
    )
    reply = {"result": {"title": "月增量高于阈值？", "latest": latest}}
    result = grounded_answer(["question"], [reply], "")
    for phrase in (
        "统计基线 17.60%",
        "领域模型 71.40%",
        "正式概率 68.50%",
        "零样本 0.00%",
        "223 个样本",
    ):
        assert phrase in result
    assert "同期市场" not in result and "融合" not in result
    del latest["arms"]["zero_shot"]
    assert "零样本" not in grounded_answer(["question"], [reply], "")
