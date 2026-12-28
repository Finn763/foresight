"""A rail condition concerns the week before the forecast, never the target week."""

import copy
import json
from datetime import timedelta

import pytest
from test_rail import END, HEAD, TARGET, WEEK
from test_rail import reports as reports
from test_series_routes import enter

from predictor.nextgen import (
    audit,
    discovery,
    hypothesis_review,
    rail,
    rail_condition,
    settlement,
    views,
)
from predictor.nextgen.common import iso
from predictor.nextgen.evidence import replay
from predictor.nextgen.interaction import Request, ask


def _issued(reports):
    qid, rule = enter(reports.db, reports.feeds, rail.BNSF)
    assert rail.BNSF not in discovery.ORIGINAL_PANEL and rail.BNSF not in discovery.EXTENSION
    assert rule.window_start == END - WEEK
    q = views.detail(reports.db, qid)
    assert ask(reports.db, Request(action="question", q="铁路交期"))["id"] == qid
    with pytest.raises(ValueError, match="交付率"):
        ask(reports.db, Request(action="scenario", question_id=qid, threshold=101.0))
    assert (
        ask(reports.db, Request(action="scenario", question_id=qid, threshold=79.0))["saved"]
        is False
    )
    signed = q["forecasts"][0]
    trace = replay(reports.db, signed["freeze_id"])
    assert len(trace["inputs"]) == 4
    assert all(
        r["payload"]["rows"][-1]["amended"] == 0
        for r in trace["inputs"]
        if r["consumer"] == "agent"
    )
    for h in q["hypotheses"]:
        condition = h["scenario"]["driver_spec"]
        assert condition["complete"] and condition["driver_id"] == rail_condition.DRIVER
        assert condition["reference_period"] == HEAD.isoformat()
        assert condition["target_period"] == (TARGET - WEEK).isoformat()
        assert condition["earliest_verification_at"] == iso(rule.window_start)
        assert condition["baseline"]["value"] == "80.577"
    return qid, rule


@pytest.mark.parametrize(
    "prior,expected", [("0.80577", False), ("0.80578", True), ("0.78577", False)]
)
def test_condition_has_independent_clock_and_an_opposite_final_verdict(reports, prior, expected):
    qid, rule = _issued(reports)
    calls = len(reports.requests)
    check = hypothesis_review.review(reports.db, feeds=reports.feeds)
    assert check["uncertain"] == 2 and len(reports.requests) == calls
    reports.now = rule.window_start + timedelta(days=6)
    reports.head = TARGET - WEEK
    reports.values[reports.head] = prior
    check = hypothesis_review.review(reports.db, feeds=reports.feeds)
    assert check["supported"] == check["refuted"] == 1, check
    assert reports.db.integrity()["scores"] == reports.db.integrity()["resolutions"] == 0
    q = views.detail(reports.db, qid)
    for h in q["hypotheses"]:
        spec = h["scenario"]["driver_spec"]
        assert h["status"] == ("supported" if expected != spec["inverse"] else "refuted")
        receipt = h["verification"]
        assert len(receipt["evidence_ids"]) == 4
        facts = copy.deepcopy(receipt["observations"])
        facts["current"]["value"] = "99.999"
        with pytest.raises(ValueError):
            rail_condition.observed(spec, facts, expected, receipt["evidence"], reports.db.now())
    reports.now = rule.window_end + timedelta(days=5)
    reports.head = TARGET
    reports.values[TARGET] = "0.76001" if expected else "0.90001"
    result = settlement.settle(reports.db, qid, feeds=reports.feeds)
    assert result["status"] == "verified" and result["outcome"] == int(not expected)
    assert set(reports.requests[-2:]) == set(rail.fact_urls(end=rule.window_end))
    assert result["scored"] > 0
    assert audit.audit(reports.db)["eligible_score_rows"]["official"] == 1


@pytest.mark.parametrize(
    "issue", ["revised_baseline", "revised_target", "too_early", "conflict", "missing_week"]
)
def test_incomplete_rail_evidence_never_confirms_either_direction(reports, issue):
    qid, rule = _issued(reports)
    reports.now = rule.window_start + timedelta(days=6)
    reports.head = TARGET - WEEK
    if issue == "revised_baseline":
        reports.amended.add(HEAD)
    elif issue == "revised_target":
        reports.amended.add(reports.head)
    elif issue == "too_early":
        reports.now = rule.window_start - timedelta(seconds=1)
    elif issue == "conflict":
        reports.values[HEAD] = "0.75677"
    else:
        reports.head -= WEEK
    result = hypothesis_review.review(reports.db, feeds=reports.feeds)
    assert result["supported"] == result["refuted"] == 0
    assert result["uncertain"] == 2
    assert not reports.db.integrity()["scores"]
    with reports.db.tx() as t:
        for h in t.all("SELECT * FROM hypotheses WHERE question_id=?", [qid]):
            assert json.loads(h["scenario"])["driver_spec"]["complete"]
            v = hypothesis_review.verified_status(t, h["id"], reports.db.now())
            assert v is None or v["status"] == "uncertain"
