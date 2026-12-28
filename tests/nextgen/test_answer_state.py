"""The last study, valid published forecast and outcome are three separate facts."""

from datetime import timedelta

import pytest
from test_science_review import START, Index, ScriptedStudy, _enroll, _review_ledger

from predictor.nextgen import contracts, forecasting, interaction, operations, settlement
from predictor.nextgen.presentation import grounded_answer
from predictor.nextgen.sources import DataError


class Refusal(ScriptedStudy):
    def ask(self, purpose, prompt, payload, **kwargs):
        if purpose != "plan":
            return super().ask(purpose, prompt, payload, **kwargs)
        self.calls.append({"purpose": purpose, "micro": 0})
        return dict(next="refuse", question="发行", unknown="附加说明", rationale="资料相互矛盾")


def _read(db, qid):
    state = db.integrity()
    out = interaction.ask(db, interaction.Request(action="question", question_id=qid))
    text = grounded_answer(["question"], [{"result": out}], "没有根据的回答")
    assert state == db.integrity()
    assert "没有根据的回答" not in text
    return out, text


@pytest.mark.parametrize("mode", ["refuse", "engine", "failed", "excluded"])
def test_earlier_probability_has_its_own_date_and_reason_after_an_unsuccessful_attempt(
    tmp_path, mode
):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    qid, _ = _enroll(db, feed)
    signed = forecasting.issue(db, qid, token="original", client=ScriptedStudy(), feeds=feed)
    db.clock = lambda: START + timedelta(hours=2)
    feed.server_at = db.clock()
    if mode == "failed":

        def unavailable(*args, **kw):
            raise DataError("unavailable")

        feed.request = unavailable
        with pytest.raises(DataError):
            forecasting.issue(db, qid, token="retry", feeds=feed)
    elif mode == "excluded":
        latest = forecasting.issue(db, qid, token="held", client=ScriptedStudy(), feeds=feed)
        operations.quarantine(db, latest["freeze_id"], "数据重查")
    else:
        if mode == "engine":
            feed.times = feed.times[-3:]
        rejected = forecasting.issue(db, qid, token="declined", client=Refusal(), feeds=feed)
        assert rejected["decision"] == "refuse"
    out, text = _read(db, qid)
    assert out["latest"]["freeze_id"] == signed["freeze_id"]
    assert out["latest"]["probability"] == signed["probability"]
    assert out["latest"]["evidence_ids"] == signed["evidence_ids"]
    assert signed["issued_at"] in text and db.now() in text
    assert "上一次有效" in text
    expected = {"excluded": "已隔离", "failed": "失败"}.get(mode, "拒答")
    assert expected in text
    for action in ("events", "overview"):
        payload = interaction.ask(db, interaction.Request(action=action))
        summary = grounded_answer([action], [{"result": payload}], "")
        assert expected in summary and "上一次有效" in summary


def test_only_signed_answer_was_quarantined(tmp_path):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    qid, _ = _enroll(db, feed)
    signed = forecasting.issue(db, qid, token="first", client=ScriptedStudy(), feeds=feed)
    operations.quarantine(db, signed["freeze_id"], "观测日期错位")
    out, text = _read(db, qid)
    assert not out["latest"] and not out["evidence"]
    assert "已隔离" in text and "观测日期错位" in text
    assert "上一次有效" not in text and f"{signed['probability']:.2%}" not in text


def test_negative_verified_outcome_is_explicit_and_separate_from_historical_probability(tmp_path):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    qid, rule = _enroll(db, feed)
    issued = forecasting.issue(db, qid, token="first", feeds=feed)
    db.clock = lambda: rule.window_end + timedelta(days=3)
    feed.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feed)["outcome"] == 0
    out, text = _read(db, qid)
    assert out["outcome"]["outcome"] == 0
    assert "已核验为否" in text and "历史" in text
    assert f"{issued['probability']:.2%}" in text and db.now() in text


def test_manual_research_returns_a_verifiable_terminal_message(tmp_path, monkeypatch):
    db = _review_ledger(tmp_path)
    feed = Index(db)
    proposal = contracts.propose(feed.fetch("tech:transformers"), now=db.clock())
    qid = proposal.enroll(db, "autonomous")

    def offline(ledger, question_id, **kw):
        return forecasting.issue(ledger, question_id, feeds=feed, client=ScriptedStudy(), **kw)

    monkeypatch.setattr(interaction, "issue", offline)
    reply = interaction.ask(db, interaction.Request(action="research", question_id=qid))
    text = grounded_answer(["research"], [{"result": reply}], "覆盖失败")
    assert qid in text and "覆盖失败" not in text
    assert "不纳入严格盲测" in text and reply["issued_at"] in text
    assert proposal.rule.claim in text and f"{reply['probability']:.2%}" in text
