"""Adversarial research examples. Only synthetic inputs, temporary SQLite and mock HTTP.

All initial audit failures are mandatory regression tests, including provider and storage errors.
"""

import json
import math
import socket
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest

from predictor.nextgen import contracts, events, models, reading, research
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import FRED, Feed, Feeds, Response, _day

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
DAY = timedelta(days=1)
HIT = "2026-12-14 的正式发行间隔为 7 天"
MISS = "2026-11-30 的正式发行间隔为 9 天"
QUOTE = "YES contracts changing hands at 73 cents"
DIRECT = "Polymarket 73%"


class EvidenceGap(AssertionError):
    """A specific observed discrepancy, never a transport, setup or unrelated assertion error."""


class TemporaryConfig(Config):
    def dsn(self):
        return None


def forbidden(*args, **kwargs):
    pytest.fail("No real settings, credentials, model service, network or paid calls")


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "__init__", forbidden)
    monkeypatch.setattr(models.Settings, "__init__", forbidden)
    monkeypatch.setattr(models.ResearchClient, "_paid", forbidden)
    monkeypatch.setattr(models.local, "ensure", forbidden)
    monkeypatch.setattr(models.local, "headers", lambda _: {})
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    config = TemporaryConfig.model_construct(
        home=tmp_path,
        database_url=None,
        offline=True,
        provider="local",
        model_enabled=True,
        search_enabled=True,
        independent_model=None,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: NOW)
    assert not ledger.pg and ledger.home == tmp_path and ledger.init()
    yield ledger
    with ledger.tx() as tx:
        for table in ("expenses", "forecasts", "scores", "freezes"):
            assert tx.scalar(f"SELECT COUNT(*) FROM {table}") == 0


def verdict(**changes):
    return {
        "support_id": "A",
        "support": HIT,
        "against_id": "A",
        "against": MISS,
        "driver": "preview",
        "unknown": "交付时间",
        "h": 0.8,
        "yes_if_h": 0.9,
        "yes_other": 0.1,
        "reason": "前半段出现预发行会提高正式发行的概率",
        "prior_check": "uncertain",
        "check_id": "A",
        "check_reason": "首次判断",
        "data_quality": "usable",
    } | changes


class Trial:
    """Use the real parser, study, model envelope and save path, stopping before any freeze."""

    def __init__(self, db, *, preview=None, strict=True, proposal=None):
        self.db = db
        self.inputs = []
        self.requests = []
        self.feeds = Feeds(db, settings=object())
        if proposal is None:
            self.feeds.request = self.index(preview)
            proposal = contracts.propose(self.feeds.fetch("tech:toy"), now=NOW, days=7)
        self.feed = proposal.feed
        question, rule, _ = events.question(db, proposal.enroll(db))
        self.study = research.Study(question, rule, NOW, "合成证据复查", strict=strict)

    @staticmethod
    def index(preview):
        releases = {f"1.0.{i}": day for i, day in enumerate([59, 47, 39, 32, 24, 15, 8, 1])}
        if preview:
            releases[preview] = 2

        def index(url, params=None):
            assert url == "https://pypi.org/pypi/toy/json"
            files = {}
            for i, (version, days) in enumerate(releases.items()):
                item = {
                    "yanked": False,
                    "packagetype": "sdist",
                    "size": 100,
                    "digests": {"sha256": f"{i:064x}"},
                    "filename": f"toy-{version}.tar.gz",
                    "url": f"https://files.pythonhosted.org/packages/toy-{version}.tar.gz",
                    "upload_time_iso_8601": iso(NOW - days * DAY),
                }
                files[version] = [item]
            data = {"info": {"name": "toy"}, "releases": files}
            return Response(url, dumps(data).encode(), NOW, NOW)

        return index

    def run(self, *, actions=(), correction=None, **changes):
        steps = iter([*actions, "finish"])

        def model(request):
            body = json.loads(request.content)
            self.requests.append(body)
            context = json.loads(body["messages"][1]["content"])
            self.inputs.append(context)
            if "contract" in context:
                answer = {"probability": 0.45, "reason": "发行节奏"}
            elif "options" in context:
                action = next(steps)
                assert action in context["options"]
                answer = {
                    "next": action,
                    "question": "发布节奏",
                    "unknown": "交付日",
                    "rationale": "核查",
                }
            elif "missed_cases" in context:
                answer = {"against_id": "A", "against": correction or "unavailable"}
            else:
                assert "candidate_drivers" in context
                answer = verdict(**changes)
            return httpx.Response(
                200,
                json={
                    "model": models.local.MODEL,
                    "choices": [{"finish_reason": "stop", "message": {"content": dumps(answer)}}],
                },
            )

        client = models.ResearchClient(
            self.db, settings=object(), transport=httpx.MockTransport(model)
        )
        assert client.local and client.enabled
        research.investigate(self.db, self.study, self.feed, client=client, feeds=self.feeds)
        with self.db.tx(write=True) as tx:
            self.study.save(tx, self.db.now())
            for body, call in zip(self.requests, client.calls, strict=True):
                stored = tx.scalar("SELECT request_json FROM local_calls WHERE id=?", [call["id"]])
                assert json.loads(stored) == body
            return tx.all(
                "SELECT evidence_id, stance, statement FROM claims WHERE research_id=?",
                [self.study.id],
            )

    @property
    def synthesis(self):
        (payload,) = [c for c in self.inputs if "candidate_drivers" in c]
        return payload


def test_one_document_can_supply_two_distinct_cases_and_complementary_hypotheses(db):
    trial = Trial(db)
    claims = trial.run()
    study = trial.study
    eid = trial.feed.ids[0]
    assert study.strict and study.decision == "forecast"
    actual = {c["stance"]: c["statement"] for c in claims}
    assert "2026-12-14" in actual["support"] and "2026-11-30" in actual["against"]
    assert {c["statement"] for c in study.model_notes["citations"]} == {HIT, MISS}
    assert {c["evidence_id"] for c in claims} == {eid}
    assert trial.synthesis["evidence"] == {"A": study.readings[eid, "agent"]}
    assert not any(option.startswith("news:") for option in trial.inputs[1]["options"])
    assert "dependency" not in trial.synthesis["candidate_drivers"]
    yes, no = study.hypotheses
    assert yes["title"] == no["falsifier"] and no["title"] == yes["falsifier"]
    a, b = yes["scenario"], no["scenario"]
    assert (a["unknown"], b["unknown"]) == (yes["title"], no["title"])
    assert a["driver_spec"]["inverse"] is False and b["driver_spec"]["inverse"] is True
    assert b["h"] == pytest.approx(1 - a["h"])
    assert (b["yes_if_h"], b["yes_other"]) == (a["yes_other"], a["yes_if_h"])
    assert research._scenario(a) == pytest.approx(0.74)
    assert research._scenario(b) == pytest.approx(study.arms["agent"]["probability"])


def test_exact_repeat_requests_a_counterexample_and_refuses_when_none_is_available(db):
    trial = Trial(db)
    claims = trial.run(against=HIT)
    assert (
        trial.inputs[-1]["missed_cases"]
        == trial.synthesis["evidence"]["A"]["contrasts"]["miss_examples"]
    )
    assert trial.study.decision == "refuse" and "agent" not in trial.study.arms
    assert {c["stance"] for c in claims} == {"context"}


@pytest.mark.parametrize("quality", ["conflict", "incompatible"])
def test_explicit_bad_data_quality_stops_the_research_arm(db, quality):
    trial = Trial(db)
    trial.run(data_quality=quality)
    assert trial.study.decision == "refuse" and "agent" not in trial.study.arms


def test_unknown_label_cannot_supply_a_claim(db):
    trial = Trial(db)
    with pytest.raises(models.ModelError, match="引用"):
        trial.run(support_id="B")
    assert not trial.study.hypotheses and "agent" not in trial.study.arms


def test_statistics_only_does_not_imply_an_agent_reading(db):
    trial = Trial(db)
    client = SimpleNamespace(enabled=False, calls=[])
    research.investigate(db, trial.study, trial.feed, client=client, feeds=trial.feeds)
    assert set(trial.study.arms) == {"baseline", "specialist"}
    assert set(trial.study.readings) == {(trial.feed.ids[0], "specialist")}
    assert not trial.study.calls and trial.study.warnings


def test_successful_supplement_is_in_both_later_requests_and_the_saved_claim(db):
    trial = Trial(db, preview="2.0.0rc1")
    claims = trial.run(actions=["document:previews"], support_id="B", support="toy 已发布 2.0.0rc1")
    eid = trial.study.arms["agent"]["parameters"]["labels"]["B"]
    assert "B" not in trial.inputs[1]["available"]
    assert trial.inputs[2]["available"]["B"] == trial.synthesis["evidence"]["B"]
    assert trial.synthesis["evidence"]["B"] == trial.study.readings[eid, "agent"]
    assert any(c["evidence_id"] == eid and "2.0.0rc1" in c["statement"] for c in claims)


# R1 · agent reading registered before any request reaches the transport
def test_local_startup_failure_is_not_a_model_read(db, monkeypatch):
    def cannot_start(_):
        raise ConnectionError("synthetic startup failure")

    monkeypatch.setattr(models.local, "headers", cannot_start)
    trial = Trial(db)
    with pytest.raises(models.ModelError) as error:
        trial.run()
    assert error.value.code == "local_startup"
    assert not trial.inputs and not trial.study.calls
    assert (trial.feed.ids[0], "specialist") in trial.study.readings
    if (trial.feed.ids[0], "agent") in trial.study.readings:
        raise EvidenceGap("zero requests reached the transport, yet agent has a reading")


def test_unavailable_document_cannot_be_reported_as_an_observation(db):
    trial = Trial(db)
    fiction = "toy 已发布 9.9.9rc1"
    claims = trial.run(actions=["document:previews"], support=fiction)
    assert {"action": "unavailable", "source": "document:previews"} in trial.study.plan
    assert set(trial.synthesis["evidence"]) == {"A"} and "9.9.9rc1" not in dumps(trial.inputs)
    assert fiction in dumps(trial.study.model_notes)
    assert "version_not_in_reading" in trial.study.source_facts["issues"]
    assert "9.9.9rc1" not in dumps(claims)


def test_only_the_cited_projection_may_support_a_version(db):
    trial = Trial(db, preview="2.0.0rc1")
    statement = "toy 已发布 2.0.0rc1"
    claims = trial.run(actions=["document:previews"], support=statement, support_id="A")
    evidence = trial.synthesis["evidence"]
    assert "2.0.0rc1" in dumps(evidence["B"]) and "2.0.0rc1" not in dumps(evidence["A"])
    assert "version_not_in_reading" in trial.study.source_facts["issues"]
    assert all(
        "2.0.0rc1" not in c["statement"] for c in claims if c["evidence_id"] == trial.feed.ids[0]
    )


# R2 · Study.save accepts support backed only by a specialist reading
def test_specialist_only_source_cannot_back_an_agent_claim_at_the_save_boundary(db):
    trial = Trial(db)
    study = trial.study
    study.read(db, trial.feed, "specialist", research.features(study.rule, trial.feed, cutoff=NOW))
    study.cutoff = NOW
    study.claims.append(
        {"evidence_id": trial.feed.ids[0], "statement": "已发布 9.9.9rc1", "stance": "support"}
    )
    assert not study.calls and {role for _, role in study.readings} == {"specialist"}
    with db.tx(write=True) as tx:
        study.save(tx, db.now())
        if tx.scalar("SELECT COUNT(*) FROM claims WHERE stance='support'"):
            raise EvidenceGap("no agent input, yet a fabricated support claim was saved")


# R3 · distinct prose yields identical support and against after projection
def test_same_preview_observation_cannot_count_on_both_sides(db):
    trial = Trial(db, preview="2.0.0rc1")
    claims = trial.run(
        actions=["document:previews"],
        support_id="B",
        against_id="B",
        support="toy 已发布 2.0.0rc1",
        against="toy 已发布 2.0.0rc1。",
    )
    assert len(trial.synthesis["evidence"]["B"]["rows"]) == 1
    sides = {c["stance"]: (c["evidence_id"], c["statement"]) for c in claims}
    if "support" in sides and sides["support"] == sides.get("against"):
        raise EvidenceGap(f"same source and identical fact on both sides: {sides['support']}")


# R3 · unavailable is compared before whitespace normalization
def test_whitespace_does_not_turn_an_unavailable_counterexample_into_a_forecast(db):
    trial = Trial(db)
    trial.run(against=HIT, correction=" unavailable ")
    assert trial.inputs[-1]["missed_cases"]
    if trial.study.decision == "forecast":
        raise EvidenceGap("the same unavailable response with spaces produced a forecast")


# R4 · same-project previews do not identify a separate dependency
def test_a_second_document_about_the_same_package_does_not_enable_dependency(db):
    trial = Trial(db, preview="2.0.0rc1")
    trial.run(actions=["document:previews"], driver="dependency")
    data = trial.synthesis["evidence"]
    assert set(data) == {"A", "B"} and all("toy" in item["name"] for item in data.values())
    if "dependency" in trial.synthesis["candidate_drivers"] and "agent" in trial.study.arms:
        spec = trial.study.hypotheses[0]["scenario"]["driver_spec"]
        assert not spec["complete"] and "dependency_identity" in spec["missing"]
        raise EvidenceGap(f"another package was never read, yet used as driver: {spec['missing']}")


# R5 · a directionally contradictory reason is accepted without a warning
def test_verbal_increase_cannot_silently_describe_a_negative_conditional_effect(db):
    trial = Trial(db)
    trial.run(yes_if_h=0.1, yes_other=0.9, unknown="前半段未出现预发行")
    study = trial.study
    assert "提高" in study.model_notes["reason"]
    assert "未出现" not in study.hypotheses[0]["scenario"]["unknown"]
    assert "未满足" in study.hypotheses[1]["scenario"]["unknown"]
    if "agent" in study.arms and not study.warnings:
        assert study.arms["agent"]["probability"] == pytest.approx(0.26)
        raise EvidenceGap("reason says increase, while P(Y|H) - P(Y|not H) = -0.80")


def test_negative_effect_with_a_consistent_explanation_is_valid(db):
    trial = Trial(db)
    trial.run(yes_if_h=0.1, yes_other=0.9, reason="前半段出现预发行会降低正式发行的概率")
    assert trial.study.arms["agent"]["probability"] == pytest.approx(0.26)
    assert not trial.study.warnings


def test_explicit_market_output_never_reaches_counterexample_prompt(db):
    trial = Trial(db)
    with pytest.raises(models.ModelError) as error:
        trial.run(support=DIRECT, against=DIRECT)
    assert error.value.code == "market_output"
    assert DIRECT not in dumps(trial.inputs)
    assert "agent" not in trial.study.arms


# R6 · indirect quote from the model is replayed into a strict request
@pytest.mark.parametrize(
    "text", [QUOTE, "该事件的肯定合约每份成交七十三美分，到期兑现一美元"], ids=["en", "zh"]
)
def test_strict_counterexample_request_does_not_replay_an_indirect_quote(db, text):
    trial = Trial(db)
    with pytest.raises(models.ModelError) as error:
        trial.run(support=text, against=text, correction=MISS)
    assert error.value.code == "market_output"
    assert "agent" not in trial.study.arms and not trial.study.hypotheses
    assert not any("missed_cases" in c for c in trial.inputs)
    with db.tx() as tx:
        attempts = tx.all("SELECT purpose,request_json,response_json FROM local_calls")
        assert text not in dumps(attempts)
        assert sum(row["purpose"] == "synthesis" for row in attempts) == 1
        assert not any(row["purpose"] == "counterexample" for row in attempts)
    assert text not in dumps(trial.synthesis)
    if any(text in dumps(c) for c in trial.inputs):
        assert trial.inputs[-1]["support"] == text
        raise EvidenceGap(f"counterexample received {text!r}, strict={trial.study.strict}")


# R6 · an indirect quote survives RSS screening and reaches planning
def test_nonblind_rss_keeps_clean_news_but_filters_indirect_quotes_before_planning(db):
    trial = Trial(db, strict=False)
    clean = "toy release delayed by a day"

    def rss(request):
        assert request.method == "GET" and request.url.host == "news.google.com"
        items = "".join(
            f"<item><title>{title}</title><link>https://example.org/news/{i}</link>"
            f"<pubDate>{format_datetime(NOW - DAY)}</pubDate></item>"
            for i, title in enumerate([DIRECT, QUOTE, clean])
        )
        return httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>")

    trial.feeds.transport = httpx.MockTransport(rss)
    # Only the mock RSS path is available. Real transports and sockets are denied.
    db.config.offline = False
    trial.run(actions=["news:risks"])
    titles = [x["title"] for x in trial.inputs[2]["unverified_news_for_planning_only"]]
    assert clean in titles and DIRECT not in titles
    assert not trial.study.strict
    assert all(title not in dumps(trial.synthesis) for title in (clean, QUOTE, DIRECT))
    if QUOTE in titles:
        raise EvidenceGap(f"nonblind second planning request received {titles!r}")


def test_constant_hazard_is_distinct_from_case_frequency_and_smoothed_probability(db):
    trial = Trial(db)
    trial.run()
    prior = trial.synthesis["prior"]
    x = trial.study.readings[trial.feed.ids[0], "specialist"]
    assert prior["method"] == "constant_hazard"
    assert x["age_steps"] == pytest.approx(1 + 1 / 1440)
    hazard = 1 - math.exp(-7 * 7 / (59 + 1 / 1440))
    assert prior["base_rate"] == round(hazard, 5)
    assert (prior["successes"], prior["at_risk"]) == (5, 7)
    assert trial.study.arms["specialist"]["probability"] == pytest.approx(5.5 / 8)


# R7 · displayed remaining times change hit classification at a half-open boundary
def test_visible_remaining_times_reproduce_the_complete_small_risk_set(db):
    trial = Trial(db)
    trial.run()
    prior = trial.synthesis["prior"]
    remaining = prior["remaining_days_examples"]
    assert len(remaining) == prior["at_risk"] == 7
    visible = sum(0 <= days < prior["horizon"] for days in remaining)
    if visible != prior["successes"]:
        raise EvidenceGap(f"{remaining} imply {visible} hits, prior says {prior['successes']}")


# R7 · completed competitors and censored spells are counted as successes
def test_competing_and_censored_spells_are_not_completed_positive_examples():
    x = {
        "domain": "corporate",
        "metric": "close_after_announcement",
        "measurement": "event",
        "operator": "occurs",
        "threshold": None,
        "history": [1, 1, 2, 3, 4, 5],
        "statuses": ["event", "competing", "censored", "event", "event", "event"],
        "age_steps": 0,
        "horizon_steps": 4,
    }
    rule = SimpleNamespace(measurement="event", unit="次")
    feed = SimpleNamespace(
        adapter="corporate:0000000999:2.01",
        rows=[{"at": iso(NOW - d * DAY)} for d in (16, 15, 14, 12, 9, 5, 0)],
    )
    arms = research.engines.predict(**x)
    assert arms["specialist"]["parameters"]["incidence"] == pytest.approx(1 / 6 + (4 / 6) / 3)
    prior = research.outside_view(rule, x, arms["baseline"])
    contrasts = research.counterexamples(feed, rule, x)
    counts = (prior["successes"], contrasts["hit_count"])
    if counts != (2, 2):
        raise EvidenceGap(f"only two target events in [0, 4), summary and contrast counts={counts}")


def segmented_unemployment(db):
    rows = []
    for i in range(35):
        if i == 21:  # 2025-10 is missing. Never bridge the gap.
            continue
        period = date(2024 + i // 12, 1 + i % 12, 1)
        value = (20 + i if i < 21 else 55 - (i - 22)) / 10
        rows.append(
            {
                "at": iso(_day(str(period))),
                "period": str(period),
                "vintage": str((period.replace(day=28) + 4 * DAY).replace(day=5)),
                "value": str(value),
            }
        )
    url = FRED + "?series_id=UNRATE&output_type=4"
    doc = Feeds(db, settings=object()).facts(
        Response(url, dumps(rows).encode(), NOW, NOW),
        title="失业率",
        summary="季调月度失业率初值",
        payload=rows,
    )
    feed = Feed(
        "macro:UNRATE",
        "macro",
        events.Identity("fred", "UNRATE", "失业率"),
        "失业率",
        "UNRATE",
        "%",
        url,
        rows,
        [doc],
        NOW,
        precision=1,
    )
    return contracts.propose(feed, now=NOW, threshold="4.3")


# R8 · missing month drops twenty comparable increases only from the contrasts
def test_segmented_macro_prior_and_case_counts_cover_the_same_transitions(db):
    trial = Trial(db, proposal=segmented_unemployment(db))
    claims = trial.run(
        driver="labor",
        support="历史有上升",
        against="历史有下降",
        reason="参考相邻月份的变化",
    )
    context = trial.synthesis
    baseline = trial.study.arms["baseline"]["parameters"]
    assert (baseline["hits"], baseline["draws"]) == (20, 32)
    assert context["prior"]["valid_transitions"] == 32
    assert context["prior"]["base_rate"] == round(20.5 / 33, 5)
    contrasts = context["evidence"]["A"]["contrasts"]
    counts = (contrasts["hit_count"], contrasts["miss_count"])
    if counts != (20, 12):
        support = [c["statement"] for c in claims if c["stance"] == "support"]
        raise EvidenceGap(f"expected 20 hits, 12 misses, received {counts}, saved {support}")
    assert contrasts["hit_examples"] and contrasts["miss_examples"]


# R9 · identical SEC facts in a different order change the reported revenue
def test_same_filing_and_end_date_with_two_start_dates_is_order_invariant(db):
    fact = {
        "start": "2026-07-01",
        "end": "2026-09-30",
        "filed": "2026-11-03",
        "form": "10-Q",
        "accn": "0000000999-26-000081",
        "val": 910,
    }
    shorter = dict(fact, start="2026-07-15", val=770)
    company = SimpleNamespace(entity=events.Identity("sec-cik", "0000000999", "Example"))

    def read(facts):
        feeds = Feeds(db, settings=object())

        def statement(url, params=None):
            tag = "RevenueFromContractWithCustomerExcludingAssessedTax"
            assert url.endswith(f"CIK0000000999/us-gaap/{tag}.json")
            data = {"cik": 999, "tag": tag, "taxonomy": "us-gaap", "units": {"USD": facts}}
            return Response(url, dumps(data).encode(), NOW, NOW)

        feeds.request = statement
        _, projection = reading.document(feeds, company, "document:revenue")
        return projection

    forward = read([fact, shorter])
    reverse = read([shorter, fact])
    if forward != reverse:
        raise EvidenceGap(f"{forward['summary']} vs {reverse['summary']}")


# R10 · explicit independent conflict missing from the study decision and warnings
def test_independent_conflict_does_not_disappear_from_research(db):
    trial = Trial(db)
    db.config.independent_model = "synthetic-critic"
    calls = []

    def ask(purpose, system, context, **kwargs):
        calls.append({"purpose": purpose, "micro": 0})
        if purpose == "zero_shot":
            return {"probability": 0.45, "reason": "发行节奏"}
        if purpose == "plan":
            return {
                "next": "finish",
                "question": "发行日期",
                "unknown": "时间",
                "rationale": "核查",
            }
        if purpose == "synthesis":
            return verdict()
        assert purpose == "independent_review" and kwargs["model"] == "synthetic-critic"
        return verdict(data_quality="conflict", reason="两份日期冲突")

    # Two scripted voices exercise the decision branch without enabling a second backend.
    client = SimpleNamespace(model="synthetic-primary", enabled=True, ask=ask, calls=calls)
    study = trial.study
    research.investigate(db, study, trial.feed, client=client, feeds=trial.feeds)
    assert calls[-1]["purpose"] == "independent_review"
    seen = any(step.get("action") == "independent_review" for step in study.plan)
    if study.decision == "forecast" and not seen and not study.warnings:
        raise EvidenceGap("critic reported conflict, forecast continued without a review outcome")


# R7 · replacing a wrong base-rate statement does not validate the probability
def test_invented_frequency_and_prior_cannot_silently_justify_a_forecast(db):
    trial = Trial(db)
    claims = trial.run(
        support="历史 7 例中 7 例命中",
        against="只有 1 例未命中",
        reason="恒定风险基准率为 0.99，沿用基准率",
        yes_if_h=0.99,
        yes_other=0.99,
    )
    prior = trial.synthesis["prior"]
    assert prior["base_rate"] == 0.56417 and prior["successes"] == 5
    assert "7 例中 7 例命中" not in dumps(claims)
    if trial.study.decision == "forecast" and not trial.study.warnings:
        assert trial.study.arms["agent"]["probability"] == pytest.approx(0.99)
        raise EvidenceGap("baseline 0.56417 and 5/7 hits, model claims 0.99 and 7/7 with no alert")


# R4 · a tenfold change in historical ranges leaves volatility inputs identical
def test_high_low_driver_can_distinguish_two_histories_with_identical_closes(db):
    def investigate(radius):
        bars = []
        for i in range(40, -1, -1):
            opened = NOW.replace(hour=0) - (i + 1) * DAY
            close = 100 + i % 2
            bars.append([int(opened.timestamp()), close - radius, close + radius, close, close, 10])

        def candles(url, params=None):
            assert url.endswith("/BTC-USD/candles")
            return Response(url, dumps(bars).encode(), NOW, NOW)

        feeds = Feeds(db, settings=object())
        feeds.request = candles
        feed = feeds.fetch("price:BTC-USD:86400")
        proposal = contracts.propose(feed, now=NOW, steps=2, measurement="close", threshold="100")
        trial = Trial(db, proposal=proposal)
        trial.run(
            driver="volatility", support="最近收盘100", against="历史有波动", reason="历史节奏"
        )
        assert {int(r["high"]) - int(r["low"]) for r in feed.rows} == {2 * radius}
        spec = trial.study.hypotheses[0]["scenario"]["driver_spec"]
        assert spec["complete"] and spec["lookback"] == 20 and spec["aggregation"] == "median"
        return trial

    narrow, wide = investigate(1), investigate(10)
    assert narrow.feed.ids != wide.feed.ids
    assert "volatility" in narrow.synthesis["candidate_drivers"]
    assert len(narrow.requests) == len(wide.requests) >= 3
    if narrow.inputs == wide.inputs and narrow.requests == wide.requests:
        raise EvidenceGap("all model contexts identical despite 41 high-low ranges of 2 vs 20 USD")
