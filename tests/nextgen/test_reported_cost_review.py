"""Compare reported same-question costs with isolated SQLite receipts, never live usage."""

from datetime import timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
import test_monthly_quotes as monthly
import test_spending_boundary as spending
from test_metering import answer, client_for
from test_science_review import DAY, START, Index, ScriptedStudy, _enroll

from predictor.nextgen import (
    contracts,
    discovery,
    forecasting,
    jobs,
    market,
    models,
    science,
    settlement,
)
from predictor.nextgen.common import dumps

db = spending.db  # Blocks real settings, credentials, inference and HTTP transports.


def _reply(purpose, **changes):
    fixed = ScriptedStudy().ask(purpose, "", {"previous_hypotheses": []})
    return answer(dumps({**fixed, **changes}))


ZERO = _reply("zero_shot")
PLAN = _reply("plan")
FORECAST = _reply("synthesis")
REFUSE = _reply("plan", next="refuse", rationale="资料冲突")
INVALID = answer("{")  # Valid usage and identity, unusable answer.


@pytest.fixture
def question(db):
    feeds = Index(db)
    db.clock = lambda: feeds.server_at
    qid, rule = _enroll(db, feeds)
    return feeds, qid, rule


def _finish(db, question):
    feeds, qid, rule = question
    feeds.server_at = rule.window_end + 2 * DAY
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0


def _costs(db, qid):
    """Use the receipts independently of the successful calls copied into a study."""
    rows = [r for r in spending.charges(db) if r["question_id"] == qid]
    assert rows and all(r["status"] in ("metered", "invalid") for r in rows)
    research = sum(r["cost_micro"] for r in rows if r["purpose"] != "zero_shot")
    zero = sum(r["cost_micro"] for r in rows if r["purpose"] == "zero_shot")
    return research / models.SCALE, zero / models.SCALE


def _check_pair(report, cost, reference):
    """Check the Brier gain and the cost difference for the same single pair."""
    (row,) = report["primary_rows"]
    primary = report["primary"]
    paired = primary["paired"]
    assert row["status"] == "answered" and paired["n"] == 1
    gain = (row["ref"] - row["outcome"]) ** 2 - (row["p"] - row["outcome"]) ** 2
    assert paired["gain"] == pytest.approx(gain)
    extra = cost - reference
    assert extra > 0
    assert {
        "cost": row["cost"],
        "ref_cost": row["ref_cost"],
        "cost_per_question": primary["cost_per_question"],
        "extra_cost": paired["extra_cost"],
        "gain_per_extra_cost": paired["gain_per_extra_cost"],
    } == pytest.approx(
        dict(
            cost=cost,
            ref_cost=reference,
            cost_per_question=cost,
            extra_cost=extra,
            gain_per_extra_cost=gain / extra,
        )
    )


def test_two_billed_failures_before_first_freeze_count_in_paired_gain(db, question):
    feeds, qid, _ = question
    for day in (0, 1):
        feeds.server_at = START + day * DAY
        client, _ = client_for(db, ZERO, PLAN, INVALID)
        with pytest.raises(models.ModelError) as failure:
            forecasting.issue(db, qid, feeds=feeds, client=client)
        assert failure.value.code == "invalid_answer"
    feeds.server_at = START + 2 * DAY
    client, _ = client_for(db, ZERO, PLAN, FORECAST)
    issued = forecasting.issue(db, qid, feeds=feeds, client=client)
    assert issued["decision"] == "forecast" and db.integrity()["freezes"] == 1
    _finish(db, question)

    report = science.report(db, "benchmark", reference="zero_shot")
    assert report["research"]["failed"] == 2
    rejected = [r for r in spending.charges(db) if r["status"] == "invalid"]
    assert len(rejected) == 2
    assert all(r["purpose"] == "synthesis" and r["cost_micro"] > 0 for r in rejected)
    assert report["primary_rows"][0]["group_id"] == issued["freeze_id"]
    _check_pair(report, *_costs(db, qid))


def test_refresh_losing_lease_after_metering_preserves_distinct_horizon_costs(db, question):
    feeds, qid, _ = question
    first, _ = client_for(db, ZERO, PLAN, FORECAST)
    issued = forecasting.issue(db, qid, feeds=feeds, client=first)
    original, _ = _costs(db, qid)
    feeds.server_at = START + DAY
    refresh, _ = client_for(db, ZERO, PLAN, FORECAST)

    def expire_at_freeze(t):
        if t.scalar(
            "SELECT 1 FROM expenses WHERE purpose='synthesis' AND created_at=?", [db.now()]
        ):
            raise jobs.LostLease("expired after research")

    with pytest.raises(jobs.LostLease):
        forecasting.issue(db, qid, feeds=feeds, client=refresh, lease=expire_at_freeze)
    total, _ = _costs(db, qid)
    assert total > original > 0
    _finish(db, question)

    report = science.report(db, "benchmark", "7d")
    assert report["test_kind"] == "primary"
    assert report["primary_rows"][0]["group_id"] == issued["freeze_id"]
    assert report["horizons"]["first"]["cost_per_question"] == pytest.approx(original)
    _check_pair(report, total, 0)


def test_first_answer_without_zero_shot_excludes_later_comparator_cost(db, question):
    feeds, qid, _ = question
    stats_only = SimpleNamespace(enabled=False, calls=[])
    first = forecasting.issue(db, qid, feeds=feeds, client=stats_only)
    assert "zero_shot" not in first["arms"] and not spending.charges(db)
    feeds.server_at = START + DAY
    client, _ = client_for(db, ZERO, PLAN, FORECAST)
    later = forecasting.issue(db, qid, feeds=feeds, client=client)
    assert "zero_shot" in later["arms"] and _costs(db, qid)[1] > 0
    _finish(db, question)

    report = science.report(db, "benchmark", reference="zero_shot")
    (row,) = report["primary_rows"]
    assert row["group_id"] == first["freeze_id"] and row["cost"] == 0
    assert row["ref"] is None and row["gain"] is None
    assert report["horizons"]["7d"]["paired"]["n"] == 1
    assert (row["ref_cost"], row["extra_cost"]) == (None, None)


def test_paid_zero_shot_failure_on_refusal_counts_only_against_the_comparator(db, question):
    feeds, qid, _ = question
    first, _ = client_for(db, INVALID, REFUSE)
    refused = forecasting.issue(db, qid, feeds=feeds, client=first)
    assert refused["decision"] == "refuse" and "zero_shot" not in refused["arms"]
    feeds.server_at = START + DAY
    second, _ = client_for(db, ZERO, PLAN, FORECAST)
    issued = forecasting.issue(db, qid, feeds=feeds, client=second)
    _finish(db, question)

    report = science.report(db, "benchmark", reference="zero_shot")
    assert report["primary_rows"][0]["group_id"] == issued["freeze_id"]
    _check_pair(report, *_costs(db, qid))


def test_reusing_client_after_refusal_does_not_bill_the_first_round_twice(db, question):
    feeds, qid, _ = question
    client, _ = client_for(db, ZERO, REFUSE, ZERO, PLAN, FORECAST)
    assert forecasting.issue(db, qid, feeds=feeds, client=client)["decision"] == "refuse"
    feeds.server_at = START + DAY
    issued = forecasting.issue(db, qid, feeds=feeds, client=client)
    _finish(db, question)

    report = science.report(db, "benchmark", reference="zero_shot")
    (row,) = report["primary_rows"]
    assert row["group_id"] == issued["freeze_id"] and report["research"]["refuse"] == 1
    _check_pair(report, *_costs(db, qid))


@pytest.mark.parametrize("confirmed", [None, 37], ids=["unresolved", "reconciled"])
def test_connect_retry_reservation_is_not_a_settled_research_cost(db, question, confirmed):
    feeds, qid, _ = question
    client, _ = client_for(db, ZERO, httpx.ConnectError("offline"), PLAN, FORECAST)
    assert forecasting.issue(db, qid, feeds=feeds, client=client)["decision"] == "forecast"
    rows = spending.charges(db)
    (hold,) = [r for r in rows if r["status"] == "unknown"]
    assert hold["purpose"] == "plan" and hold["question_id"] == qid
    assert models.budget(db)["uncertain_micro"] == hold["reserved_micro"] > 0
    if confirmed is not None:
        feeds.server_at = START + DAY
        models.confirm_charge(db, hold["id"], confirmed, evidence_sha256="a" * 64)
        assert models.budget(db)["uncertain_micro"] == 0
    _finish(db, question)

    report = science.report(db, "benchmark", "7d")
    assert report["test_kind"] == "primary"
    (row,) = report["primary_rows"]
    primary = report["primary"]
    paired = primary["paired"]
    assert paired["n"] == 1 and paired["gain"] is not None and row["ref_cost"] == 0
    if confirmed is None:
        assert (
            row["cost"],
            primary["cost_per_question"],
            paired["extra_cost"],
            paired["gain_per_extra_cost"],
        ) == (None, None, None, None)
    else:
        metered = sum(
            r["cost_micro"]
            for r in rows
            if r["status"] == "metered" and r["purpose"] != "zero_shot"
        )
        _check_pair(report, (metered + confirmed) / models.SCALE, 0)


def test_autonomous_selection_stays_out_of_unrelated_benchmark_costs(db, question, monkeypatch):
    feeds, qid, _ = question
    db.config.search_enabled = False
    other = Index(db, "vllm")
    proposal = contracts.live_proposal(db, other.fetch("tech:vllm"))
    monkeypatch.setattr(discovery, "_candidates", lambda *_: ([proposal], []))
    pick = dict(choice="1", value="版本规划", risk="发布延期", research="核对发行目录")
    client, _ = client_for(db, answer(dumps(pick)), ZERO, PLAN, FORECAST)
    chosen = discovery.discover(db, "tech", feeds=other, client=client)
    assert chosen["question_id"] and chosen["question_id"] != qid
    assert forecasting.issue(db, qid, feeds=feeds, client=client)["decision"] == "forecast"
    _finish(db, question)

    (selection,) = [r for r in spending.charges(db) if r["purpose"] == "discover"]
    assert selection["question_id"] != qid and selection["cost_micro"] > 0
    cost, _ = _costs(db, qid)
    report = science.report(db, "benchmark", "7d")
    _check_pair(report, cost, 0)


def test_market_blend_inherits_the_official_research_cost_once(db):
    db.clock = lambda: monthly.NOW
    mock = monthly.Replies(db, monthly.changes.CPI)
    proposal = mock.propose()
    qid = proposal.enroll(db)
    client, _ = client_for(db, ZERO, PLAN, _reply("synthesis", driver="jobs"))
    issued = forecasting.issue(db, qid, feeds=mock.feeds, client=client)
    assert issued["decision"] == "forecast" and issued["strict_blind"]
    db.clock = lambda: monthly.NOW + timedelta(seconds=3)
    response = httpx.Response(
        200,
        headers={"Date": format_datetime(db.clock(), usegmt=True)},
        json={"market": monthly.book(proposal.rule)},
    )
    quote = market.observe(
        db, issued["freeze_id"], transport=httpx.MockTransport(lambda _: response)
    )
    assert quote["status"] == "matched"
    mock.publish()
    assert settlement.settle(db, qid, feeds=mock.feeds)["status"] == "verified"

    cost, _ = _costs(db, qid)
    direct = science.report(db, reference="market")
    assert direct["primary"]["paired"]["extra_cost"] == pytest.approx(cost)
    report = science.report(db, arm="blend", reference="market")
    (row,) = report["primary_rows"]
    assert report["quote_audit"]["receipts"] == 1 and row["p"] == quote["blend"]
    assert cost > 0 and row["ref_cost"] == 0
    _check_pair(report, cost, 0)
