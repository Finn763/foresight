"""Source-derived statements and counterfactuals must survive a fluent but wrong model."""

import json

import pytest
from test_science_review import Index, ScriptedStudy, _enroll, _review_ledger

from predictor.nextgen import forecasting, grounding, interaction
from predictor.nextgen.evidence import replay
from predictor.nextgen.presentation import grounded_answer
from predictor.nextgen.views import detail


def test_inverted_numeric_comparison_never_becomes_a_source_fact():
    data = {
        "name": "美国季调非农就业人数",
        "rows": [
            {"period": "2026-10-01", "value": "159293"},
            {"period": "2026-11-01", "value": "159209"},
        ],
    }
    quote = "2026-11 非农初值 159209 高于 2026-10 的 159293，显示近期就业数据呈下降趋势。"
    facts = grounding.project(
        [dict(stance="support", statement=quote, evidence_id="e")], {"e": data}
    )
    assert facts["issues"] == ["numeric_order"]
    assert quote not in str(facts)
    assert "159209" in facts["claims"][0]["statement"]
    assert "159293" in facts["claims"][0]["statement"]
    assert "低于" in facts["claims"][0]["statement"]
    assert facts["claims"][0]["evidence_id"] == "e"
    assert facts["claims"][0]["kind"] == "observations"


def test_market_or_missing_material_does_not_acquire_a_claim():
    claim = dict(stance="against", statement="尚未出现反例", evidence_id="q")
    result = grounding.project([claim], {})
    assert result["issues"] == ["no_projection"] and not result["claims"]


class Hallucination(ScriptedStudy):
    def ask(self, purpose, prompt, payload, **kwargs):
        out = super().ask(purpose, prompt, payload, **kwargs)
        if purpose == "synthesis":
            out.update(
                support="已经发布 9.9.9。",
                against="历史显示每 15 次有 2 次失败。",
                reason="依赖发布会使成功率翻倍。",
                unknown="未知值是否高于假的阈值 32.9",
            )
        return out


def test_issued_claims_are_bound_to_projection_while_untrusted_output_is_retained(tmp_path):
    db = _review_ledger(tmp_path)
    feeds = Index(db)
    qid, _ = _enroll(db, feeds)
    issue = forecasting.issue(db, qid, client=Hallucination(), feeds=feeds)
    assert issue["decision"] == "forecast" and issue["arms"]["agent"] == pytest.approx(0.36)
    before = db.integrity()
    with db.tx() as t:
        claims = t.all("SELECT * FROM claims")
        assert all("9.9.9" not in c["statement"] and "15 次" not in c["statement"] for c in claims)
    raw = json.loads(replay(db, issue["freeze_id"])["study"]["record"])
    assert "已经发布 9.9.9" in str(raw["model_notes"])
    assert "version_not_in_reading" in raw["grounding"]["issues"]
    row = detail(db, qid)
    assert "9.9.9" not in str(row) and "翻倍" not in str(row)
    assert "假的阈值" not in str(row["hypotheses"])
    assert "model_notes" not in row["research"][0]["record"]
    query = interaction.ask(db, interaction.Request(action="question", question_id=qid))
    answer = grounded_answer(["question"], [{"result": query}], "")
    assert "9.9.9" not in answer and "翻倍" not in answer
    assert "版本" in answer and "未在" in answer
    assert "9" in answer and "命中" in answer
    assert "36.00%" in answer and "60.00%" in answer and "20.00%" in answer
    assert query["claims"][1]["evidence_id"] in query["latest"]["evidence_ids"]
    report = grounding.audit(db)
    assert report["studies"] == report["flagged"] == 1
    assert report["issue_counts"]["version_not_in_reading"] == 1
    assert before == db.integrity()


def test_scenario_holds_independent_review_fixed(tmp_path):
    db = _review_ledger(tmp_path)
    feeds = Index(db)
    qid, _ = _enroll(db, feeds)
    issued = forecasting.issue(db, qid, client=ScriptedStudy(), feeds=feeds)
    data = replay(db, issued["freeze_id"])
    agent = next(f for f in data["forecasts"] if f["arm"] == "agent")
    params = json.loads(agent["parameters"])
    params["opinions"].append(0.8)
    params["models"].append("second")
    agent["parameters"] = json.dumps(params)
    agent["probability"] = sum(params["opinions"]) / 2
    with pytest.MonkeyPatch.context() as monkeypatch:

        def replay_as_of(ledger, fid, *, as_of):
            assert ledger is db and as_of == db.now() and fid == issued["freeze_id"]
            return data

        monkeypatch.setattr(interaction, "replay", replay_as_of)

        def ask(p):
            return interaction.ask(
                db, interaction.Request(action="scenario", question_id=qid, driver_probability=p)
            )

        assert ask(0.4)["conditional"] == agent["probability"]
        assert ask(0.8)["conditional"] == pytest.approx((0.8 * 0.6 + 0.2 * 0.2 + 0.8) / 2)
        assert ask(0.8)["reviewers_held_fixed"] == 1
        assert "预发布" in ask(0.8)["driver"]
        agent["probability"] = 0.9
        with pytest.raises(ValueError, match="复算"):
            ask(0.8)


@pytest.mark.parametrize("fault", ["none", "question", "time", "opinion", "projection", "missing"])
def test_receipt_audit_uses_actual_request_before_treating_a_study_as_reproducible(
    tmp_path, monkeypatch, fault
):
    import httpx

    from predictor.nextgen import models
    from predictor.nextgen.common import dumps

    db = _review_ledger(tmp_path)
    db.config.provider = "local"
    db.config.model_enabled = True
    feeds = Index(db)
    qid, _ = _enroll(db, feeds)
    script = ScriptedStudy()
    monkeypatch.setattr(models.local, "headers", lambda cfg: {})

    def local_response(req):
        data = json.loads(json.loads(req.content)["messages"][1]["content"])
        kind = "zero_shot" if "contract" in data else "plan" if "options" in data else "synthesis"
        reply = script.ask(kind, "", data)
        return httpx.Response(
            200,
            json=dict(
                model=models.local.MODEL,
                choices=[dict(finish_reason="stop", message=dict(content=dumps(reply)))],
            ),
        )

    client = models.ResearchClient(
        db, settings=object(), transport=httpx.MockTransport(local_response)
    )
    signed = forecasting.issue(db, qid, feeds=feeds, client=client)
    before = db.integrity()
    original = grounding._calls

    def altered(t, ids):
        calls = original(t, ids)
        row = next(r for r in calls.values() if r["purpose"] == "synthesis")
        if fault == "question":
            row["question_id"] = "different"
        elif fault == "time":
            row["created_at"] = "2026-01-01T00:00:00.000000Z"
        elif fault == "opinion":
            row["response_json"] = dumps({**json.loads(row["response_json"]), "h": 0.99})
        elif fault == "missing":
            calls.pop(row["id"])
        elif fault == "projection":
            req = json.loads(row["request_json"])
            body = json.loads(req["messages"][1]["content"])
            body["evidence"]["A"]["rows"] = []
            req["messages"][1]["content"] = dumps(body)
            row["request_json"] = dumps(req)
        return calls

    monkeypatch.setattr(grounding, "_calls", altered)
    report = grounding.audit(db)
    assert report["delivery"]["unconfirmed"] == ([] if fault == "none" else [signed["freeze_id"]])
    assert report["delivery"]["with_per_call_manifest"] == 1
    assert report["delivery"]["calls_checked"] == (2 if fault == "none" else 0)
    assert report["zero_shot"] == dict(signed=1, receipts=1, panel_receipts=0, unconfirmed=[])
    assert before == db.integrity()
