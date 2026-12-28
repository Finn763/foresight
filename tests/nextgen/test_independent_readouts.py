"""Offline regressions for pending work and the scope of conversational scores."""

import socket

import httpx
import pytest
import test_science as rows
import test_science_safety as panels

from predictor.config import Settings
from predictor.nextgen import checkpoints, discovery, events, interaction, science
from predictor.nextgen.common import Config, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.presentation import grounded_answer


@pytest.fixture
def db(tmp_path, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("No environment settings or external requests in readout tests")

    monkeypatch.setattr(Settings, "__init__", blocked)
    monkeypatch.setattr(Config, "__init__", blocked)
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    config = Config.model_construct(
        home=tmp_path,
        offline=True,
        provider="none",
        search_enabled=False,
        model_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: rows.at(30))
    assert not ledger.pg and ledger.init()
    yield ledger
    counts = ledger.integrity()
    assert counts["expenses"] == counts["model_calls"] == counts["scores"] == 0


def _performance(db, horizon="7d", domain=None):
    before = db.integrity()
    request = interaction.Request(action="performance", horizon=horizon, domain=domain)
    result = interaction.ask(db, request)
    answer = grounded_answer(["performance"], [{"result": result}], "")
    assert db.integrity() == before
    return result, answer


def test_pending_quote_is_not_a_score_or_a_retrospective_market_enrollment(db):
    qid, rule = panels._panel_question(db, "before-extension", 20, length=35)
    with db.tx(write=True) as t:
        rows.freeze(t, qid, day=25)
        panels._panel_quote(t, qid, rule, 25)
    db.clock = lambda: rows.at(30)
    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    after, other = panels._panel_question(db, "after-extension", 31)
    with db.tx(write=True) as t:
        rows.freeze(t, after, day=33)
        panels._panel_quote(t, after, other, 33)
    db.clock = lambda: rows.at(32)
    first, answer = _performance(db, "first")
    assert not first["n"]
    assert first["pending_market"]["with_receipt"] == 1
    assert not first["pending_market"]["registered"]
    assert "未决" in answer and "报价" in answer and qid in answer
    db.clock = lambda: rows.at(34)
    updated, answer = _performance(db)
    assert not updated["n"] and not updated["can_claim"]
    assert updated["pending_market"]["with_receipt"] == 2
    assert updated["pending_market"]["registered"] == 1
    assert after in answer and "不计分" in answer
    with db.tx(write=True) as t:
        panels._panel_settle(t, after, other)
    db.clock = lambda: rows.at(53)
    scored, _ = _performance(db)
    assert scored["pending_market"]["with_receipt"] == 1
    assert not scored["pending_market"]["registered"]
    assert scored["pending_market"]["latest"]["question_id"] == qid


def test_wrong_ticker_is_not_a_pending_market_match(db):
    qid, rule = panels._panel_question(db, "wrong-ticker", 30)
    with db.tx(write=True) as t:
        rows.freeze(t, qid, day=31)
        panels._panel_quote(t, qid, rule, 31, wrong_ticker=True)
    db.clock = lambda: rows.at(33)
    result, _ = _performance(db)
    assert result["pending_market"]["pending"] == 1
    assert result["pending_market"]["with_receipt"] == 0
    assert result["pending_market"]["latest"] is None


def test_void_leaves_the_queue_only_while_the_decision_is_in_force(db):
    with db.tx(write=True) as t:
        for name in ("cancelled", "review"):
            rows.enroll(t, name, cohort="benchmark")
        rows.freeze(t, "cancelled")
        rows.settle(t, "cancelled", status="void", day=6, exclude=True)
        rows.settle(t, "review", status="review", day=5)

    db.clock = lambda: rows.at(5)
    assert checkpoints.report(db)["windows"][0]["pending"] == 2
    db.clock = lambda: rows.at(6)
    report = checkpoints.report(db)
    (window,) = report["windows"]
    assert window["registered"] == 2 and window["void"] == 1 and not window["verified"]
    assert window["pending"] == window["pending_events"] == window["held"] == 1
    assert not window["next_at"] and not window["provisional_pairs"]
    assert [r["question_id"] for r in report["rows"]] == ["review"]
    stats, text = _performance(db)
    assert not stats["upcoming"] and "cancelled" not in text and "Brier" not in text
    # The scientific missing-label guard still applies to both registrations.
    primary = science.report(db, "benchmark", "7d")["primary"]
    assert primary["pending"] == 2 and not primary["service"]["n"]

    db.clock = lambda: rows.at(7)
    holds = {r["question_id"]: r["holds"] for r in checkpoints.report(db)["rows"]}
    assert holds == {"cancelled": ["disputed", "event_clock"], "review": ["review"]}


def test_void_without_a_matching_adjudication_stays_visible_for_review(db):
    with db.tx(write=True) as t:
        rows.enroll(t, "mismatch", cohort="benchmark")
        rows.settle(t, "mismatch", status="review")
        t.insert(
            "resolutions",
            id="malformed",
            question_id="mismatch",
            adjudication_id="judge-mismatch",
            status="void",
            outcome=None,
            observed_at=iso(rows.at(21)),
            verified_at=iso(rows.at(22)),
        )
    report = checkpoints.report(db)
    (window,) = report["windows"]
    assert window["pending"] == window["held"] == 1 and not window["void"]
    assert report["rows"][0]["holds"] == ["disputed"]


def test_domain_coverage_uses_only_its_own_scored_questions(db):
    with db.tx(write=True) as t:
        for name in ("answered", "declined", "missing", "invalid", "waiting"):
            rows.enroll(t, name, cohort="benchmark")
            if name != "waiting":
                rows.settle(t, name)
        rows.freeze(t, "answered", p=0.8)
        rows.freeze(t, "declined", decision="refuse")
        rows.freeze(t, "invalid", blind=False)
        rows.enroll(t, "other", cohort="benchmark", domain="macro")
        rows.settle(t, "other")

    result, text = _performance(db, domain="tech")
    (row,) = result["rows"]
    assert result["selection"] == events.PLAN["selection"]
    assert (row["n"], row["answered"], row["substituted"]) == (4, 1, 3)
    assert (row["refused"], row["missing"], row["disqualified"]) == (1, 1, 1)
    assert row["coverage"] == 0.25 and row["answered_brier"] == pytest.approx(0.04)
    assert "25.00%" in text and "0.1975" in text and "0.0400" in text and "替代 3 题" in text
    assert all(reason in text for reason in ("拒答 1 题", "缺答 1 题", "资格不符 1 题"))
    assert "宏观经济" not in text
    other, fallback = _performance(db, domain="macro")
    assert other["rows"][0]["answered_brier"] is None
    assert "作答 0 题" in fallback and "替代 1 题" in fallback and "0.2500" in fallback
    assert "0.0000" not in fallback
    _, empty = _performance(db, domain="price")
    assert "尚无可评分样本" in empty and "Brier" not in empty
    _, all_domains = _performance(db)
    assert any("科技与 AI" in line and "25.00%" in line for line in all_domains.splitlines())


def test_partial_zero_shot_pairs_remain_separate_from_the_empty_original_panel(db):
    panels._panel_question(db, "waiting", 20, length=60)
    db.clock = lambda: rows.at(30)
    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    for day, kind in enumerate(("valid", "missing"), 31):
        qid, rule = panels._panel_question(db, kind, day, extended=True)
        with db.tx(write=True) as t:
            panels._freeze_with_local_receipt(t, qid, rule, kind=kind)
    db.clock = lambda: rows.at(60)
    result, text = _performance(db)
    pair = next(r for r in result["comparisons"] if r["arm"] == "zero_shot")
    assert result["n"] == 0 and result["brier"] is None
    assert pair["selection"] == pair["source_selection"] == events.PANEL_PLAN["selection"]
    assert (pair["n"], pair["denominator"], pair["coverage"]) == (1, 2, 0.5)
    assert not pair["can_claim"] and "question_ids" not in pair
    line = next(line for line in text.splitlines() if "单模型零样本" in line)
    assert "扩展" in line and "独立检验" in line and "1/2" in line
    assert "0.0025" in line and "0.8100" in line and "1 道未决题" in text
    assert "实际作答" in line and "不能证明" in line
    _, daily = _performance(db, horizon="1d")
    assert "独立检验" not in daily and "0.8100" not in daily


@pytest.mark.parametrize("matched", [0, 1])
def test_market_denominator_includes_unmatched_contracts_but_no_other_series(db, matched):
    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    for day, metric in enumerate(("UNRATE", "UNRATE", "PAYEMS"), 31):
        qid, rule = panels._panel_question(db, str(day), day, metric=metric)
        with db.tx(write=True) as t:
            rows.freeze(t, qid, day=day + 1)
            if day == 31:
                panels._panel_quote(t, qid, rule, day + 1, wrong_ticker=not matched)
            panels._panel_settle(t, qid, rule)
    db.clock = lambda: rows.at(60)
    result, text = _performance(db)
    pair = next(r for r in result["comparisons"] if r["arm"] == "market")
    assert pair["selection"] == events.PANEL_PLAN["selection"]
    assert pair["source_selection"] == events.PLAN["selection"]
    assert (result["n"], pair["denominator"], pair["n"]) == (3, 2, matched)
    assert pair["coverage"] == matched / 2 and not pair["can_claim_market"]
    line = next(line for line in text.splitlines() if "同期市场" in line)
    assert "扩展" in line and "原面板" in line and "UNRATE" in line
    assert f"{matched}/2" in line and f"{matched / 2:.2%}" in line
    if matched:
        assert "0.8100" in line and "0.2500" in line
    else:
        assert "暂无有效配对" in line and "Brier" not in line
    daily_stats, daily = _performance(db, horizon="1d")
    descriptive = next(r for r in daily_stats["comparisons"] if r["arm"] == "market")
    assert descriptive["test_kind"] == "descriptive" and descriptive["denominator"] == 3
    daily_line = next(line for line in daily.splitlines() if "同期市场" in line)
    assert "本组已评分题" in daily_line and f"{descriptive['n']}/3" in daily_line
    assert "独立检验" not in daily and "UNRATE" not in daily
