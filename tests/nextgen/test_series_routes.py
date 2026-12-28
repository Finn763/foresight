"""Shared routing from archived official payloads to terminal decisions, with a simulated clock."""

import json
from datetime import timedelta

import pytest
from test_commitments import NOW, client, ledger, pages
from test_science_review import ScriptedStudy
from test_settlement_price import TARGET, _Reports

from predictor.nextgen import (
    audit,
    commitments,
    contracts,
    discovery,
    forecasting,
    hypothesis_review,
    settlement,
)
from predictor.nextgen import settlement_price as shfe
from predictor.nextgen.common import instant
from predictor.nextgen.evidence import replay
from predictor.nextgen.interaction import Request, ask
from predictor.nextgen.jobs import progress, verification_due
from predictor.nextgen.operations import schedule
from predictor.nextgen.sources import HOSTS


class Research(ScriptedStudy):
    def ask(self, purpose, prompt, payload, **kwargs):
        result = super().ask(purpose, prompt, payload, **kwargs)
        if purpose == "synthesis":
            result.update(
                driver=next(iter(payload["candidate_drivers"])),
                support="已找到连续历史",
                against="历史有例外",
            )
        return result


def enter(db, feeds, adapter):
    assert adapter not in discovery.PANEL
    assert adapter in discovery.UNIVERSE[adapter.split(":")[0]]
    feed = feeds.fetch(adapter)
    proposal = contracts.live_proposal(db, feed)
    qid = proposal.enroll(db, "autonomous")
    result = forecasting.issue(db, qid, feeds=feeds, client=Research())
    assert result["strict_blind"] and result["decision"] == "forecast"
    assert result["arms"]["official"] == result["arms"]["specialist"]
    assert result["arms"]["agent"] == pytest.approx(0.36)
    assert set(feed.ids) == set(result["evidence_ids"])
    snapshot = replay(db, result["freeze_id"])
    assert len(snapshot["inputs"]) == len(feed.ids) * 2
    with db.tx() as t:
        scenarios = t.all("SELECT scenario FROM hypotheses WHERE question_id=?", [qid])
        specs = [json.loads(h["scenario"])["driver_spec"] for h in scenarios]
        assert len(specs) == 2 and all(s["complete"] for s in specs), specs
        assert {s["inverse"] for s in specs} == {True, False}
        assert all(set(s["primary_evidence_ids"]) == set(feed.ids) for s in specs)
    assert not ask(db, Request(action="scenario", question_id=qid, driver_probability=0.7))["saved"]
    return qid, proposal.rule


def test_income_statement_matching_through_production_routes(tmp_path):
    db = ledger(tmp_path, instant("2026-09-20T12:00:00Z"))
    feeds = client(db, pages(15))
    qid, rule = enter(db, feeds, commitments.MARGIN)
    assert rule.measurement == "value" and rule.operator == "le" and rule.period == "FY2027Q3"
    db.clock = lambda: rule.window_end - timedelta(days=2)
    assert not progress(db)["details"]["missing_settlements"]
    assert not schedule(db, new=False, urgent=True)["slots"]
    with pytest.raises(ValueError, match="指引区间固定"):
        ask(db, Request(action="scenario", question_id=qid, threshold=55))
    db.clock = lambda: rule.window_end + timedelta(days=2)
    assert progress(db)["details"]["missing_settlements"] == 1
    assert schedule(db, new=False, urgent=True)["slots"] == 1
    assert settlement.settle(db, qid, feeds=feeds)["status"] == "pending"
    assert not progress(db)["details"]["missing_settlements"]
    db.clock = lambda: NOW
    result = settlement.settle(db, qid, feeds=client(db, pages()))
    assert result["status"] == "verified" and result["outcome"] == 0
    assert result["scored"] == db.integrity()["forecasts"]
    check = hypothesis_review.review(db, feeds=client(db, pages()))
    assert check["supported"] == check["refuted"] == 1, check
    audit.audit(db)


def test_official_settlement_and_daily_bulletin_through_production_routes(tmp_path):
    setup = _Reports(tmp_path)
    assert shfe.HOST in HOSTS
    qid, rule = enter(setup.db, setup.feeds, shfe.AG2706)
    assert rule.measurement == "settlement" and rule.window_end == TARGET
    assert verification_due(rule.model_dump()) == TARGET + timedelta(minutes=2)
    with pytest.raises(ValueError, match="每日结算"):
        ask(setup.db, Request(action="scenario", question_id=qid, days=1))
    assert not ask(setup.db, Request(action="scenario", question_id=qid, threshold=13000))["saved"]
    setup.now = TARGET - timedelta(hours=19)
    check = hypothesis_review.review(setup.db, feeds=setup.feeds)
    assert check["supported"] == check["refuted"] == 1, check
    assert setup.db.integrity()["scores"] == 0
    setup.now = TARGET + timedelta(hours=4)
    result = settlement.settle(setup.db, qid, feeds=setup.feeds)
    assert result["status"] == "verified" and len(result["evidence_ids"]) == 2
    assert result["scored"] == setup.db.integrity()["forecasts"]
    audit.audit(setup.db)


@pytest.mark.parametrize("pick", ["1", "skip"])
def test_autonomous_intake_is_idempotent_and_cannot_enroll_a_benchmark(tmp_path, pick):
    from predictor.nextgen import series

    db = ledger(tmp_path)
    db.config.model_enabled = True
    db.config.provider = "local"
    db.config.search_enabled = True
    feeds = client(db, pages())

    class Select:
        calls = []
        enabled = True

        def ask(self, purpose, _, payload, **kw):
            assert purpose == "discover" and list(payload["open_targets"]) == ["1"]
            self.calls.append(dict(purpose=purpose))
            return dict(
                choice=pick,
                value="评估指引准确度",
                risk="业务构成变化",
                research="复核原始会计数据",
            )

    agent = Select()
    for _ in range(2):
        schedule(db)
    with db.tx() as t:
        tasks = t.all("SELECT * FROM jobs WHERE kind='discover'")
    initial = {
        json.loads(t["payload"]).get("new_source"): t["id"]
        for t in tasks
        if "new_source" in t["payload"]
    }
    assert set(initial) == set(series.INTAKE)
    assert len(tasks) == len(series.INTAKE) + len(discovery.UNIVERSE)
    for attempt in range(2):
        result = discovery.discover(
            db,
            "corporate",
            feeds=feeds,
            client=agent,
            new_source=commitments.MARGIN,
            token=initial[commitments.MARGIN],
        )
        if attempt:
            assert result["skipped"]
        else:
            assert bool(result["question_id"]) == (pick == "1")
    assert len(agent.calls) == 1
    with db.tx() as t:
        assert not t.scalar("SELECT 1 FROM questions WHERE cohort='benchmark'")
        assert t.scalar("SELECT COUNT(*) FROM questions WHERE cohort='autonomous'") == int(
            pick == "1"
        )
        assert t.scalar("SELECT COUNT(*) FROM jobs WHERE kind='research'") == int(pick == "1")
        assert (
            json.loads(t.scalar("SELECT candidates FROM discoveries"))["new_source"]
            == commitments.MARGIN
        )
    with pytest.raises(ValueError):
        discovery.discover(db, "price", feeds=feeds, client=agent, new_source=commitments.MARGIN)
