"""Natural-language reads should find a registered entity and date its later evidence."""

from datetime import timedelta

import pytest
import test_observation_asof_review as cases

from predictor.nextgen import interaction, question_scope
from predictor.nextgen.common import iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.presentation import grounded_answer

db, signed = cases.db, cases.signed


@pytest.mark.parametrize(
    "entity,adapter,query,ok",
    [
        ("fastapi", "tech:fastapi", "哪些新信息改变了你对 FastAPI 的判断？现在还在出报吗？", True),
        ("fastapi", "tech:fastapi", "FastAPI-utils 有新版本吗？", False),
        ("uv", "tech:uv", "uv 交付的依据是什么？", True),
        ("uv", "tech:uv", "你对 uvicorn 的判断？", False),
        ("ray", "tech:ray", "改动了哪个 array？", False),
        ("ray", "tech:ray", "你对 Ray 的判断变了吗？", True),
        ("llama-index", "tech:llama-index", "最近 Llama_Index 发布有什么进展", True),
        ("langchain", "tech:langchain", "看看 langchain-core 的发布", False),
        ("openai", "tech:openai", "openai-agents 何时更新？", False),
        ("openai-agents", "tech:openai-agents", "OpenAI Agents 的交付记录", True),
        ("AMAZON COM INC", "corporate:0001018724:2.02", "Amazon 的财报披露", True),
        ("Tesla, Inc.", "corporate:0001318605:2.02", "Tesla 已停止出报吗？", True),
        (
            "TEXAS INSTRUMENTS INC",
            "corporate:0000097476:2.02",
            "Texas Instruments 预计何时披露？",
            True,
        ),
        ("QUALCOMM INC/DE", "corporate:0000804328:2.02", "上次 Qualcomm 申报是什么时候？", True),
        ("foo", "tech:github:alice/network", "alice/network 的版本进展", True),
        ("foo", "tech:github:alice/network", "bob/network 的正式发行呢？", False),
        ("Microsoft", "corporate:0000789019:2.02", "请排除 Microsoft", False),
    ],
)
def test_token_boundaries_for_ambiguous_english_names(entity, adapter, query, ok):
    assert question_scope.named_entity(query, entity, adapter) == ok


def test_a_post_issue_stop_is_separate_from_the_input_that_produced_the_earlier_forecast(
    db, signed
):
    receipt, feeds = signed
    qid = receipt["question_id"]
    ask = interaction.Request(action="question", question_id=qid)
    observed = cases._observe(db, receipt, feeds)
    old = Ledger(db.config, clock=lambda: cases.CAPTURE - timedelta(microseconds=1))
    before = interaction.ask(old, ask)
    latest = interaction.ask(db, ask)
    assert "observation" not in before
    assert before["latest"] == latest["latest"]
    assert latest["observation"]["evidence_id"] == observed.ids[0]
    assert latest["observation"]["recorded_at"] == iso(cases.CAPTURE)
    assert observed.ids[0] not in latest["latest"]["evidence_ids"]
    assert observed.ids[0] not in [d["id"] for d in latest["evidence"]]
    text = grounded_answer(["question"], [{"result": latest}], "")
    assert "停报证据" in text and "待核验" in text
    assert iso(cases.CAPTURE) in text and observed.evidence[0]["summary"] in text
    assert "核验为是" not in text


def test_change_and_source_are_not_conflated_with_a_new_forecast():
    payload = {
        "title": "示例软件正式发行？",
        "latest": dict(probability=0.75, previous=0.8),
        "status": "pending",
        "outcome": {"reason": "已暂停"},
    }
    text = grounded_answer(["question"], [{"result": payload}], "")
    assert "80.00%" in text and "75.00%" in text and "-5.00 个百分点" in text


def test_only_scored_domain_is_not_a_ranking():
    data = dict(
        cohort="benchmark",
        horizon="first",
        n=2,
        answered=1,
        refused=1,
        brier=0.233,
        by_domain=[dict(domain="price", n=2, brier=0.233)],
    )
    out = grounded_answer(["performance"], [{"result": data}], "")
    assert "不能" in out and "排名" in out and "宏观" in out and "科技" in out
