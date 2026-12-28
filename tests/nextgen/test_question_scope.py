"""Exercise read-only disambiguation without choosing a nearby metric or period."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from predictor.nextgen import interaction, presentation


def _row(name, metric, title, level, unit, *, op="gt", period="2026-12-01"):
    return dict(
        id=name,
        adapter="macro:" + metric,
        cohort="autonomous",
        title=title,
        deadline="2027-01-13T05:00:00.000000Z",
        status="open",
        decision="forecast",
        finished_at=None,
        strict_blind=True,
        study_excluded=False,
        outcome=None,
        issued_at=None,
        probability=0.1234,
        previous=None,
        target=dict(
            period=period, measurement="first_release", threshold=str(level), unit=unit, operator=op
        ),
    )


@pytest.fixture
def db(monkeypatch):
    rows = [
        _row("pay-level", "PAYEMS", "美国季调非农就业人数", 159209, "千人"),
        _row("pay-change", "PAYEMS_CHANGE", "美国季调非农就业月增减", 100000, "人"),
        _row("index-high", "CPIAUCSL", "美国季调 CPI-U 指数", 337.196, "指数"),
        _row("index-low", "CPIAUCSL", "美国季调 CPI-U 指数", 337.196, "指数", op="lt"),
        _row("cpi-change", "CPI_MOM", "美国季调 CPI-U 环比", 0.2, "%"),
    ]
    events = [
        dict(domain="macro", title=r["title"], entity=r["title"], questions=[r], topics=[])
        for r in rows
    ]
    monkeypatch.setattr(interaction, "world", lambda t, now: events)
    monkeypatch.setattr(interaction, "detail", lambda ledger, qid: {"id": qid})
    monkeypatch.setattr(interaction, "_compact", lambda data: data)
    return SimpleNamespace(
        tx=lambda: nullcontext(object()), now=lambda: "2026-12-28T01:10:00.000000Z", rows=rows
    )


def _ask(db, text, **fields):
    return interaction.ask(db, interaction.Request(action="question", q=text, **fields))


@pytest.mark.parametrize(
    "query,target",
    [
        (
            "为什么你认为美国非农就业月增量会高于十万人？想看最近一轮依据和同期统计基线。",
            "pay-change",
        ),
        ("2026年12月新增非农就业会超过 10 万人吗？", "pay-change"),
        ("非农月增减", "pay-change"),
        ("美国非农就业总量", "pay-level"),
        ("非农就业人数水平", "pay-level"),
        ("美国 CPI 环比首发值会高于 0.2% 吗？", "cpi-change"),
        ("2026-12 CPI-U 月增幅", "cpi-change"),
        ("CPI 指数低于 337.196", "index-low"),
        ("美国通胀指数高于337.196", "index-high"),
        ("US nonfarm payrolls monthly change", "pay-change"),
        ("CPI month over month", "cpi-change"),
        ("十二月 CPI 月变化", "cpi-change"),
        ("12 月非农就业月增量", "pay-change"),
    ],
)
def test_select_only_one_matching_metric(db, query, target):
    assert _ask(db, query)["id"] == target


@pytest.mark.parametrize(
    "query",
    [
        "2025年12月非农月增量",
        "2026年11月美国 CPI 环比",
        "今年非农新增高于十五万人",
        "CPI 环比低于0.2%",
        "CPI 环比高于0.25%",
        "CPI 同比",
        "美国核心 CPI 环比",
        "美国 11 月 CPI",
        "十一月的非农月增量",
        "2025 年十二月 CPI 环比",
        "十二月 CPI 环比高于0.2个百分点",
        "英国 CPI 环比",
        "美国未季调 CPI 环比",
        "12 月美国非农月增量至少 10 万人",
    ],
)
def test_a_different_rule_or_month_does_not_select_the_nearest_title(db, query):
    out = _ask(db, query)
    assert out["count"] == 0 and out["items"] == []
    answer = presentation.grounded_answer(["question"], [dict(result=out)], "")
    assert "没有匹配" in answer and "12.34%" not in answer


def test_ambiguous_read_lists_choices_without_issuing_or_trying_a_scenario(db):
    out = _ask(db, "美国非农")
    assert {x["question_id"] for x in out["items"]} == {"pay-change", "pay-level"}
    text = presentation.grounded_answer(["question"], [dict(result=out)], "")
    assert "pay-change" in text and "pay-level" in text and "12.34%" not in text
    for action in ("scenario", "research"):
        with pytest.raises(ValueError, match="唯一"):
            interaction.ask(db, interaction.Request(action=action, q="美国非农"))


def test_scope_still_honors_domain_cohort_and_explicit_question_id(db):
    assert _ask(db, "非农月增量", cohort="benchmark")["count"] == 0
    assert _ask(db, "非农月增量", domain="tech")["count"] == 0
    assert _ask(db, "非农月增量", question_id="pay-level")["id"] == "pay-level"
    assert _ask(db, "非农月增量", adapter="macro:PAYEMS")["count"] == 0


def test_month_without_year_may_name_two_vintages(db):
    db.rows[0]["adapter"] = "macro:PAYEMS_CHANGE"
    db.rows[0]["target"]["period"] = "2025-12-01"
    assert _ask(db, "12 月非农月增量")["count"] == 2
    assert _ask(db, "2025 年十二月非农月增量")["id"] == "pay-level"
    assert _ask(db, "2026 年 12 月非农月增量")["id"] == "pay-change"
