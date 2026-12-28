"""Simulation length is not the amount of price history used for smoothing."""

import json
import math
from fractions import Fraction

import pytest
from test_engines_price import HIGH, LOW, quote
from test_settlement_price import reports as reports

from predictor.nextgen import engines, forecasting, grounding, interaction, presentation, views
from predictor.nextgen import settlement_price as prices
from predictor.nextgen.common import dumps


@pytest.mark.parametrize("measure", ["settlement", "touch", "close"])
def test_live_engine_reports_raw_rate_historical_mass_and_simulation_uncertainty(measure):
    args = dict(measurement=measure, horizon_steps=5)
    if measure == "settlement":
        args["history_measurement"] = "settlement"
    if measure == "touch":
        args.update(highs=HIGH, lows=LOW, start_offset_steps=1)
    engine = quote(**args)["specialist"]
    p = engine["parameters"]
    rate = Fraction(p["hits"], p["draws"])
    mass = p["n_errors"]
    assert mass == p["smoothing_n"] < p["draws"]
    expected = (rate * mass + Fraction(1, 2)) / (mass + 1)
    assert engine["probability"] == float(expected)
    text = engine["rationale"]
    assert "4096 条模拟路径" in text and "4096 个样本" not in text
    assert f"{mass} 个历史" in text and f"{p['hits']}/4096" in text
    assert f"{float(rate):.2%}" in text and f"{float(expected):.2%}" in text
    assert "模拟" in text and "标准误" in text
    assert {"settlement": "结算价", "touch": "第 2 至 5 步", "close": "收盘价"}[measure] in text
    if measure != "touch":
        assert "极值" not in text


def _old_text(n, hits):
    return (
        "按逐期方差损失选择波动衰减，分块抽取同一根行情的标准化收益与极值。"
        f"只看目标期末值。共 {n} 个样本，命中 {hits} 个，两端各加半个样本作平滑。"
    )


def test_signed_legacy_notes_are_reconstructed_read_only_from_the_same_batch(reports, monkeypatch):
    db, feed = reports.db, reports.fetch()
    qid = prices.propose(feed, now=reports.now).enroll(db, "user")
    original = engines.predict

    def previous(*args, **kwargs):
        result = original(*args, **kwargs)
        p = result["specialist"]["parameters"]
        result["specialist"]["rationale"] = _old_text(p["draws"], p["hits"])
        return result

    monkeypatch.setattr(engines, "predict", previous)
    issue = forecasting.issue(db, qid, feed=feed, feeds=reports.feeds)
    assert "4096 个样本" in issue["rationale"]
    before = db.integrity()
    with db.tx() as t:
        items = views.world(t, db.now())[0]["questions"]
    item = views.detail(db, qid)["forecasts"][0]
    assert item["original_reason"] == issue["rationale"]
    assert item["display_note"] and item["reason"] == items[0]["rationale"]
    assert "4096 条模拟路径" in item["reason"] and "16 个历史" in item["reason"]
    data = interaction.ask(db, interaction.Request(action="question", question_id=qid))
    answer = presentation.grounded_answer(["question"], [{"result": data}], "")
    assert item["reason"] in answer and "4096 个样本" not in answer
    assert item["probability"] == issue["probability"]
    with db.tx() as t:
        assert (
            t.scalar("SELECT rationale FROM forecasts WHERE arm='official'") == issue["rationale"]
        )
    assert db.integrity() == before


def test_recheck_reconstructs_only_a_consistent_attested_probability():
    hits, n, m = 2298, 4096, 16
    p = (hits / n * m + 0.5) / (m + 1)
    raw = _old_text(n, hits)
    name = "filtered_block_bootstrap@2.4.0"
    params = dict(
        measurement="settlement",
        hits=hits,
        draws=n,
        n_errors=m,
        smoothing_n=m,
        horizon_steps=2,
        boundary_mass_each=0.5,
        mc_standard_error=math.sqrt(hits / n * (1 - hits / n) / n),
    )
    suffix = " 经验证策略 test 从 55.74% 调整为 53.00%。"
    updated = grounding.price_note(raw + suffix, name, p, dumps(params))
    assert updated["text"].endswith(suffix) and "55.74%" in updated["text"]
    assert "56.10%" in updated["text"] and "0.78 个百分点" in updated["text"]
    assert not grounding.price_note(raw, "unrelated@1", p, dumps(params))
    for change in (
        {"smoothing_n": 4096},
        {"boundary_mass_each": 0},
        {"hits": 2218},
        {"mc_standard_error": 0},
        {"n_errors": False},
    ):
        assert not grounding.price_note(raw, name, p, json.dumps({**params, **change}))
    assert not grounding.price_note(raw, name, None, dumps(params))
    assert not grounding.price_note(raw, name, p - 0.1, dumps(params))
