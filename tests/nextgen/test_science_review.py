"""Independent protocol checks. Synthetic observations only, no external clients or live settings."""

import json
from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest

from predictor.data.benchmarks import Target
from predictor.nextgen import (
    benchmark,
    calendars,
    compute,
    contracts,
    discovery,
    engines,
    events,
    evolution,
    expansion,
    forecasting,
    interaction,
    jobs,
    market,
    metrics,
    operations,
    replay,
    research,
    rules,
    science,
    settlement,
    transport,
)
from predictor.nextgen.common import Config, dumps, iso, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.discovery import EXTENSION, ORIGINAL_PANEL, PANEL
from predictor.nextgen.evidence import EvidenceStore, Source
from predictor.nextgen.sources import FR, FRED, DataError, Feed, Feeds, Response, _day

DAY = timedelta(days=1)
START = datetime(2026, 12, 15, 12, tzinfo=UTC)


def _review_ledger(tmp_path):
    ledger = Ledger(
        Config.model_construct(home=tmp_path, database_url=None, provider="none"),
        clock=lambda: START,
    )
    assert not ledger.pg and ledger.init()
    return ledger


@pytest.fixture
def db(tmp_path):
    return _review_ledger(tmp_path)


class Index(Feeds):
    """The same old listing can be served from cache or legitimately revalidated."""

    def __init__(self, db, package="transformers"):
        super().__init__(db, settings=object())
        self.package = package
        self.server_at = START
        self.times = [START - (1 + 7 * i) * DAY for i in range(10)]

    def request(self, url, params=None):
        assert url == f"https://pypi.org/pypi/{self.package}/json"
        files = {
            f"1.0.{i}": [
                dict(
                    yanked=False,
                    packagetype="sdist",
                    filename=f"{self.package}-1.0.{i}.tar.gz",
                    url=f"https://files.pythonhosted.org/packages/{self.package}-1.0.{i}.tar.gz",
                    size=100,
                    digests={"sha256": "a" * 64},
                    upload_time_iso_8601=iso(t),
                )
            ]
            for i, t in enumerate(self.times)
        }
        payload = {"info": {"name": self.package}, "releases": files}
        return Response(url, dumps(payload).encode(), self.db.clock(), self.server_at)


def _enroll(db, feeds):
    proposal = contracts.propose(feeds.fetch("tech:transformers"), now=db.clock())
    return proposal.enroll(db, "benchmark"), proposal.rule


@pytest.mark.parametrize("fresh", [False, True], ids=["cached-before-window", "fresh-negative"])
def test_negative_event_needs_post_window_source_coverage(db, fresh):
    feeds = Index(db)
    qid, rule = _enroll(db, feeds)
    forecasting.issue(db, qid, feeds=feeds, client=SimpleNamespace(enabled=False, calls=[]))
    db.clock = lambda: rule.window_end + 3 * DAY
    if fresh:
        feeds.server_at = db.clock()
    result = settlement.settle(db, qid, feeds=feeds)
    if fresh:
        assert (result["status"], result["outcome"]) == ("verified", 0)
        assert science.report(db, "benchmark", "7d")["primary"]["answered"]["n"] == 1
    else:
        assert result["status"] in {"pending", "review"}, result
        assert result["outcome"] is None and db.integrity()["scores"] == 0


class ScriptedStudy:
    """Exercise the actual research -> freeze path with fixed, inspectable responses."""

    enabled = True
    model = "offline-fixture"

    def __init__(self):
        self.calls = []
        self.history = []

    def ask(self, purpose, prompt, payload, **kwargs):
        self.calls.append({"purpose": purpose, "micro": 0})
        if purpose == "zero_shot":
            return dict(probability=0.4, reason="历史频度")
        if purpose == "plan":
            return dict(
                next="finish", question="发布节奏", unknown="版本延迟", rationale="资料充分"
            )
        assert purpose == "synthesis"
        self.history.extend(payload["previous_hypotheses"])
        return dict(
            support_id="A",
            support="此前已有多次发布",
            against_id="A",
            against="最新版本刚发布",
            driver="preview",
            unknown="测试进展",
            h=0.4,
            yes_if_h=0.6,
            yes_other=0.2,
            reason="按发行节奏估计",
            prior_check="uncertain",
            check_id="A",
            check_reason="尚缺新事实",
            data_quality="usable",
        )


def test_market_triggered_hypothesis_cannot_reenter_a_strict_round(db):
    feeds = Index(db)
    qid, _ = _enroll(db, feeds)
    q, _, _ = events.question(db, qid)
    first = forecasting.issue(db, qid, feeds=feeds, client=ScriptedStudy())
    assert first["strict_blind"]
    db.clock = lambda: START + DAY
    quote = EvidenceStore(db).collect(
        Source(
            "https://example.org/price",
            "quote",
            "updated",
            "fixture",
            db.clock(),
            trust="market",
            retention="facts",
            content='{"bid":0.7}',
        ),
        quote=True,
    )
    with db.tx(write=True) as t:
        events.signal(t, db.now(), q["event_id"], "外部信号变化", quote["id"], unique="move")
        signals = [r["id"] for r in t.all("SELECT id FROM signals WHERE question_id=?", [qid])]
    feeds.server_at = db.clock()
    triggered = forecasting.issue(
        db, qid, feeds=feeds, client=ScriptedStudy(), signals=tuple(signals)
    )
    assert not triggered["strict_blind"]
    with db.tx() as t:
        tainted = {
            r["id"]
            for r in t.all(
                "SELECT h.id FROM hypotheses h JOIN research s ON s.id=h.research_id WHERE s.strict_blind=0"
            )
        }
    assert tainted
    db.clock = lambda: START + 3 * DAY
    feeds.server_at = db.clock()
    client = ScriptedStudy()
    later = forecasting.issue(db, qid, feeds=feeds, client=client)
    if later["strict_blind"]:
        assert tainted.isdisjoint(h["id"] for h in client.history), client.history


def _unrate():
    rows = []
    for i in range(35):
        month = date(2024 + i // 12, 1 + i % 12, 1)
        if month == date(2025, 10, 1):
            continue
        release = (month.replace(day=28) + 4 * DAY).replace(day=5)
        rows.append(
            dict(
                at=iso(_day(month.isoformat())),
                period=month.isoformat(),
                vintage=release.isoformat(),
                value=f"4.{i % 6}",
            )
        )
    return Feed(
        "macro:UNRATE",
        "macro",
        events.Identity("fred", "UNRATE", "失业率"),
        "失业率",
        "UNRATE",
        "%",
        FRED + "?series_id=UNRATE&output_type=4",
        rows,
        [{"id": "facts"}],
        START,
        precision=1,
    )


def test_live_monthly_lags_cannot_bridge_a_gap_that_replay_resets():
    feed = _unrate()
    rule = contracts.propose(feed, now=START).rule
    origins = list(replay._origins(feed, replay._validate(feed)))
    _, begin, stop, _ = origins[-1]
    assert feed.rows[begin]["period"] == "2025-11-01"
    expected = [r["value"] for r in feed.rows[begin:stop]]
    try:
        live = contracts.features(rule, feed, cutoff=START)
    except DataError:
        return  # An explicit abstention for incompatible history is safe.
    assert live["history"] == expected, (len(live["history"]), len(expected))


def test_monthly_model_must_not_treat_an_older_release_as_the_immediate_lag():
    feed = _unrate()
    rule = contracts.propose(feed, now=START).rule
    assert rule.period == "2026-12-01"
    stale = replace(feed, rows=feed.rows[:-1])
    with pytest.raises(DataError):
        contracts.features(rule, stale, cutoff=START)


def test_fixed_panel_has_enough_slots_even_before_attrition():
    """Upper bound from one live window per series, capped by the available calendars."""
    assert set(ORIGINAL_PANEL).isdisjoint(EXTENSION)
    assert set(PANEL) == set(ORIGINAL_PANEL) | set(EXTENSION)
    # Optimistic full-year frequency, independent of whether calendars come from live sources.
    annual = {
        "macro:UNRATE": 12,
        "macro:PAYEMS": 12,
        "macro:CPIAUCSL": 12,
        "macro:DFEDTARU": len(contracts.FED_2027),
        "tech:top500:hpl": 2,
    }

    def upper_bound(panel, plan):
        days = plan["test_days"]
        lead = int(plan["horizon"][:-1])
        slots = {}
        for adapter, params in panel.items():
            capacity = days // max(lead, params.get("days", lead))
            if adapter in annual:
                capacity = min(capacity, annual[adapter] * ((days + 364) // 365))
            slots[adapter] = capacity
        return sum(slots.values())

    # One independently registered cohort must be able to pass. Never add two cohorts.
    bounds = [
        (upper_bound(p, plan), max(300, plan["min_events"]))
        for p, plan in ((ORIGINAL_PANEL, events.PLAN), (EXTENSION, events.PANEL_PLAN))
    ]
    assert any(n >= target for n, target in bounds), bounds


def _question(name, event, day, *, cohort="benchmark"):
    t = START + day * DAY
    return metrics.Question(name, event, "tech", cohort, t, t + 14 * DAY)


def _reveal(q, outcome=1):
    return replace(
        q, outcome=outcome, resolved_at=q.closes_at + DAY, known_at=q.closes_at, verified=True
    )


def _trial():
    training = [
        evolution.attribute_error(
            _reveal(_question(f"old{i}", f"train{i}", -30)), 0.1, baseline=0.9
        )
        for i in range(3)
    ]
    return evolution.register_experiment(
        evolution.propose_candidates(training)[0],
        experiment_id="review",
        registered_at=START,
        test_at=START + 50 * DAY,
        trial_index=2,
        horizon="7d",
    )


def _frozen(state, q):
    return evolution.shadow_pair(
        state,
        q,
        group_id="pair-" + q.question_id,
        issued_at=q.registered_at + DAY,
        probability=0.1,
        baseline=0.9,
        specialist=0.1,
    )


@pytest.mark.parametrize("overlap", [False, True], ids=["new-events", "known-siblings"])
def test_experiment_rechecks_event_overlap_after_registration(overlap):
    # Each other-cohort sibling resolves after training but before its benchmark sibling opens.
    trial = _trial()
    qs = [_question(f"new{i}", f"event{i}", 20) for i in range(300)]
    prior = [
        _reveal(_question(f"sibling{i}", q.event_id if overlap else f"other{i}", -5, cohort="user"))
        for i, q in enumerate(qs)
    ]
    pairs = [_frozen(trial, q) for q in qs]
    result = evolution.advance_experiment(
        trial, pairs, [*prior, *map(_reveal, qs)], as_of=START + 50 * DAY
    )
    assert (result["status"] == "promoted") is (not overlap), result["stats"]


def test_revoked_monitoring_labels_cannot_keep_contributing_to_cumulative_gain():
    trial = _trial()
    qs = [_question(f"new{i}", f"event{i}", 20) for i in range(300)]
    pairs = [_frozen(trial, q) for q in qs]
    valid = list(map(_reveal, qs))
    active = evolution.advance_experiment(trial, pairs, valid, as_of=START + 50 * DAY)
    assert active["status"] == "promoted"
    follow = _question("monitor", "independent", 55)
    pairs.append(_frozen(active, follow))
    first = evolution.advance_experiment(
        active, pairs, [*valid, _reveal(follow, 0)], as_of=START + 140 * DAY
    )
    assert first["stats"]["cumulative"]["events"] == 1
    next_look = evolution.advance_experiment(
        first, pairs, [*valid, follow], as_of=START + 230 * DAY
    )
    assert next_look["status"] == "rolled_back" or next_look["stats"]["cumulative"]["events"] == 0


@pytest.mark.parametrize("seconds", [-1, 30, 301])
def test_market_pair_excludes_reverse_order_and_late_quotes_even_with_same_group(seconds):
    q = _reveal(_question("q", "event", 1))
    issued = START + 2 * DAY
    cutoff = issued - timedelta(minutes=1)
    official = metrics.Forecast(
        "q", "g", "official", issued, 0.8, blind=True, cutoff_at=cutoff, method_version="policy-v1"
    )
    quote = metrics.Forecast(
        "q",
        "g",
        "market",
        issued + timedelta(seconds=seconds),
        0.5,
        cutoff_at=cutoff,
        method_version="kalshi-mid@1",
    )
    plan = metrics.EvaluationPlan(
        "paired",
        START,
        START + 50 * DAY,
        "benchmark",
        reference="market",
        strict_blind=True,
        question_ids=("q",),
    )
    result = metrics.evaluate(plan, [q], [official, quote], as_of=plan.test_at)
    assert result["primary"]["answered"]["n"] == 1
    assert result["primary"]["paired"]["n"] == int(
        0 < seconds <= events.PLAN["quote_max_skew_seconds"]
    )


def _price():
    last = START.replace(hour=0)
    rows = [
        dict(at=iso(last - i * DAY), value="100", high="102", low="98") for i in range(40, -1, -1)
    ]
    return Feed(
        "price:BTC-USD:86400",
        "price",
        events.Identity("coinbase", "BTC-USD", "BTC-USD"),
        "BTC-USD",
        "BTC-USD 86400s",
        "USD",
        "https://api.exchange.coinbase.com/products/BTC-USD/candles",
        rows,
        [{"id": "facts"}],
        START,
        precision=2,
        granularity=86400,
        coverage_start=last - 41 * DAY,
    )


def test_close_over_barrier_implies_touch_inside_the_same_venue_window():
    feed = _price()
    close = contracts.propose(feed, now=START, measurement="close", steps=8, threshold="105").rule
    touch = contracts.propose(feed, now=START, measurement="touch", steps=8, threshold="104").rule
    assert touch.window_start <= close.window_start and touch.window_end == close.window_end
    assert rules.check_pair(close, 0, touch, 1) is None
    assert rules.check_pair(close, 1, touch, 0)
    assert rules.check_pair(touch, 0, close, 1)


def test_kalshi_ticker_alone_cannot_override_a_conflicting_reference_month():
    rule = contracts.propose(_unrate(), now=START).rule
    assert rule.period == "2026-12-01"
    ticker = market.contract(rule)
    assert ticker
    payload = dict(
        ticker=ticker,
        event_ticker=ticker.split("-T")[0],
        market_type="binary",
        status="active",
        strike_type="greater",
        floor_strike=str(rule.threshold),
        result="",
        is_provisional=False,
        open_time=iso(START - DAY),
        close_time=iso(rule.window_end),
        yes_bid_dollars="0.47",
        yes_ask_dollars="0.53",
        rules_primary=(
            f"If the seasonally adjusted unemployment rate (U-3) for November 2026 "
            f"is above {rule.threshold:.1f}% according to the Bureau of Labor Statistics."
        ),
        rules_secondary="First official release, rounded to one decimal.",
    )
    with pytest.raises(DataError):
        market.parse(rule, payload, START)


def test_realized_event_time_cannot_select_the_winning_update_for_a_formal_claim():
    # The method has no early signal. Everyone gets 0.9. Only survivors get a later 0.1.
    qs, fs = [], []
    for i in range(300):
        qid = f"q{i}"
        y = i % 2
        known = START + (10 if y else 22) * DAY
        qs.append(
            metrics.Question(
                qid,
                f"e{i}",
                "tech",
                "benchmark",
                START + DAY,
                START + 22 * DAY,
                y,
                START + 23 * DAY,
                True,
                known,
            )
        )
        for day, probability in [(2, 0.9), (12, 0.1)]:
            if START + day * DAY >= known:
                continue
            for arm, p in [("official", probability), ("baseline", 0.5)]:
                fs.append(
                    metrics.Forecast(
                        qid,
                        f"{qid}-{day}",
                        arm,
                        START + day * DAY,
                        p,
                        blind=True,
                        method_version="v1",
                    )
                )
    plan = metrics.EvaluationPlan(
        "lead",
        START,
        START + 30 * DAY,
        "benchmark",
        question_ids=tuple(q.question_id for q in qs),
        training_event_ids=(),
        strict_blind=True,
        trial_index=1,
    )
    result = metrics.evaluate(plan, qs, fs, as_of=plan.test_at)
    assert result["horizons"]["first"]["answered"]["brier"] == pytest.approx(0.41)
    assert not result["can_claim"], result["primary"]["paired"]


class PriceSource(Feeds):
    def __init__(self, db):
        super().__init__(db, settings=object())
        self.close = 110

    def request(self, url, params=None):
        assert url == _price().source
        end = datetime.fromisoformat(params["end"])
        bar = [int((end - DAY).timestamp()), 85, 115, 99, self.close, 10]
        return Response(url, dumps([bar]).encode(), self.db.clock(), self.db.clock())


def test_one_conflicting_price_must_quarantine_all_incompatible_sibling_labels(db):
    feed = _price()
    source = PriceSource(db)
    evidence = source.facts(
        Response(feed.source, dumps(feed.rows).encode(), START, START),
        title=feed.title,
        summary="前期完整行情",
        payload=feed.rows,
    )
    feed = replace(feed, evidence=[evidence])
    proposals = [contracts.propose(feed, now=START, steps=8, threshold=x) for x in (100, 102, 99)]
    qids = [p.enroll(db, "benchmark") for p in proposals]
    db.clock = lambda: proposals[0].deadline + DAY
    for qid in qids[:2]:
        assert settlement.settle(db, qid, feeds=source)["outcome"] == 1
    source.close = 90
    verdict = settlement.settle(db, qids[2], feeds=source)
    assert verdict["status"] == "review"
    report = science.report(db, "benchmark", "7d")
    assert report["disputed"] == 2 and report["primary"]["service"]["n"] == 0


def test_fed_vintage_known_before_decision_cannot_be_redated_to_the_meeting():
    src = FRED + "?series_id=DFEDTARU&output_type=4"
    prior = dict(
        at=iso(_day("2026-12-14")), period="2026-12-14", vintage="2026-12-14", value="4.00"
    )
    feed = Feed(
        "macro:DFEDTARU",
        "macro",
        events.Identity("fred", "DFEDTARU", "政策利率"),
        "政策利率",
        "DFEDTARU",
        "%",
        src,
        [prior],
        [{"id": "facts"}],
        START,
        precision=2,
    )
    rule = contracts.propose(feed, now=START).rule
    assert rule.period == "2027-01-28"
    row = dict(at=iso(_day(rule.period)), period=rule.period, vintage="2027-01-26", value="4.25")
    later = replace(feed, rows=[prior, row], fetched_at=rule.window_end + DAY)
    try:
        _, _, known, _ = settlement._reported(rule, later, {})
    except DataError:
        return
    assert known < _day("2027-01-27"), known


def test_declared_initial_release_cannot_be_satisfied_by_a_marked_revision():
    feed = _unrate()
    rule = contracts.propose(feed, now=START).rule
    row = dict(at=iso(_day(rule.period)), period=rule.period, vintage="2027-02-05", value="4.7")
    revised = replace(feed, rows=[*feed.rows, row], revised=True, fetched_at=_day("2027-02-06"))
    with pytest.raises(DataError):
        settlement._reported(rule, revised, {})


def test_bis_public_inspection_precedes_publication_and_must_bound_eligible_time(db):
    # FR Doc. 2025-19858 was filed on Nov 10 at 08:45 ET, published on Nov 12.
    filed = _day("2025-11-10", 8, 45)
    published = _day("2025-11-12")
    db.clock = lambda: _day("2025-11-01", 12)
    feeds = Feeds(db, settings=object())
    rows = [
        dict(
            type="Rule",
            agencies=[{"slug": "industry-and-security-bureau"}],
            document_number="2025-10000",
            publication_date="2025-10-01",
        )
    ]

    def snapshot(url, params=None):
        assert url == FR
        return Response(url, dumps({"results": rows}).encode(), db.clock(), db.clock())

    feeds.request = snapshot
    contract = contracts.propose(feeds.bis(), now=db.clock(), days=15)
    rows.append(
        dict(
            rows[0],
            document_number="2025-19858",
            publication_date="2025-11-12",
            public_inspection_document={"filed_at": iso(filed)},
        )
    )
    db.clock = lambda: _day("2025-11-20")
    feed = feeds.bis()
    try:
        value, observed, known, _ = settlement._reported(contract.rule, feed, feed.evidence[0])
    except DataError:
        return
    assert value is True and observed == published
    assert known <= filed, (known, filed)


def test_cutoff_cannot_silently_adopt_a_strategy_promoted_after_research(db):
    state = _trial()
    with db.tx(write=True) as t:
        science._save(t, state, Counter())
    qs = [_question(f"valid{i}", f"event{i}", 20) for i in range(300)]
    promoted = evolution.advance_experiment(
        state, [_frozen(state, q) for q in qs], list(map(_reveal, qs)), as_of=START + 50 * DAY
    )
    assert promoted["status"] == "promoted"
    cutoff = START + 50 * DAY - timedelta(minutes=1)
    db.clock = lambda: cutoff
    feeds = Index(db)
    feeds.times = [cutoff - (1 + 7 * i) * DAY for i in range(10)]
    feeds.server_at = cutoff
    qid, rule = _enroll(db, feeds)
    q, _, _ = events.question(db, qid)
    study = research.Study(q, rule, cutoff, "定期更新")
    research.investigate(
        db,
        study,
        feeds.pypi("transformers"),
        client=SimpleNamespace(enabled=False, calls=[]),
        feeds=feeds,
    )
    assert study.cutoff == cutoff
    db.clock = lambda: START + 50 * DAY
    with db.tx(write=True) as t:
        science._save(t, promoted, Counter(), state)
        assert science.active_strategy(t, "tech", "benchmark") == promoted["strategy"]
    try:
        result = forecasting.freeze(db, study, "post-cutoff-decision")
    except ValueError:
        return
    assert (
        result["cutoff"] >= iso(START + 50 * DAY) or result["probability"] == result["arms"]["raw"]
    )


def test_forecastbench_same_contract_is_purged_despite_changed_question_wording():
    first = Target(date(2026, 1, 4), "polymarket", "777", None)
    later = replace(first, due=date(2026, 5, 24))
    a = benchmark._event(first, {"question": "Will X ship in 2026?"})
    b = benchmark._event(later, {"question": "Will X be released before 2027?"})
    assert a == b, "One market contract must not become two independent clusters after a title edit"


def _quote_refresh(db):
    # A synthetic, continuous post-gap history. No settings, FRED lookup, or network calls.
    begin = _day("2027-11-10", 12)
    db.clock = lambda: begin
    rows = []
    for i in range(24):
        month = date(2025 + (10 + i) // 12, 1 + (10 + i) % 12, 1)
        vintage = (month.replace(day=28) + 4 * DAY).replace(day=5)
        rows.append(
            dict(
                period=month.isoformat(),
                at=iso(_day(month.isoformat())),
                vintage=vintage.isoformat(),
                value=f"4.{i % 5}",
            )
        )
    feeds = Feeds(db, settings=object())
    base = replace(_unrate(), rows=rows, fetched_at=begin)

    def current():
        now = db.clock()
        response = Response(base.source, dumps(rows).encode(), now, now)
        doc = feeds.facts(response, title=base.title, summary="上月初值", payload=rows)
        return replace(base, evidence=[doc], fetched_at=now)

    proposal = contracts.propose(current(), now=begin)
    qid = proposal.enroll(db, "benchmark")
    rule = proposal.rule
    client = SimpleNamespace(enabled=False, calls=[])
    first = forecasting.issue(db, qid, feeds=feeds, feed=current(), client=client)
    assert first["strict_blind"] and first["decision"] == "forecast"
    ticker = market.contract(rule)
    assert ticker
    mid = 0.5

    def respond(request):
        assert str(request.url) == market.KALSHI + ticker
        payload = dict(
            ticker=ticker,
            event_ticker=ticker.split("-T")[0],
            market_type="binary",
            status="active",
            strike_type="greater",
            floor_strike=str(rule.threshold),
            result="",
            is_provisional=False,
            open_time=iso(begin - DAY),
            close_time=iso(rule.window_end),
            yes_bid_dollars=f"{mid - 0.02:.2f}",
            yes_ask_dollars=f"{mid + 0.02:.2f}",
            rules_primary=(
                f"If the seasonally adjusted unemployment rate (U-3) for November 2027 "
                f"is above {rule.threshold:.1f}% according to the Bureau of Labor Statistics."
            ),
            rules_secondary="First official release, rounded to one decimal.",
        )
        return httpx.Response(
            200,
            headers={"date": format_datetime(db.clock(), usegmt=True)},
            json={"market": payload},
        )

    wire = httpx.MockTransport(respond)
    db.clock = lambda: begin + timedelta(seconds=20)
    assert market.observe(db, first["freeze_id"], transport=wire)["status"] == "matched"
    horizon = proposal.deadline - 7 * DAY
    db.clock = lambda: horizon - timedelta(minutes=90)
    mid = 0.7
    assert market.observe(db, first["freeze_id"], transport=wire, monitor=True)["triggered"]
    with db.tx() as t:
        signals = tuple(r["id"] for r in t.all("SELECT id FROM signals WHERE question_id=?", [qid]))
    assert signals
    new = forecasting.issue(db, qid, feeds=feeds, feed=current(), client=client, signals=signals)
    assert new["strict_blind"] is False
    return qid, horizon


def test_quote_triggered_refresh_cannot_suppress_the_scheduled_blind_seven_day_update(db):
    qid, horizon = _quote_refresh(db)
    db.clock = lambda: horizon - timedelta(minutes=60)
    operations.schedule(db, new=False)
    with db.tx() as t:
        assert (
            t.scalar(
                "SELECT COUNT(*) FROM jobs WHERE kind IN ('refresh','research') AND status='queued' "
                "AND payload LIKE ? AND due_at<=?",
                [f'%"{qid}"%', iso(horizon)],
            )
            == 1
        ), t.all("SELECT kind,payload FROM jobs WHERE kind IN ('refresh','watch','research')")


def test_forecastbench_numeric_contracts_do_not_split_a_threshold_family():
    due = date(2026, 7, 5)

    class Rounds:
        def revision(self, d):
            return "a" * 40, datetime(d.year, d.month, d.day, 12, tzinfo=UTC)

        def dataset(self, d, ref, *, questions=False):
            meta = dict(forecast_due_date=str(d), question_set=f"{d}-llm.json")
            targets = [("777", 50), ("778", 60)] if d == due else [("776", 40)]
            if questions:
                return dict(
                    meta,
                    questions=[
                        dict(
                            id=qid,
                            source="polymarket",
                            question=f"Will X exceed {limit} units by December 2026?",
                            freeze_datetime=f"{d}T00:00:00Z",
                            resolution_dates="N/A",
                        )
                        for qid, limit in targets
                    ],
                )
            return dict(
                meta,
                resolutions=[
                    dict(
                        id=qid,
                        source="polymarket",
                        resolution_date=str(due - DAY),
                        resolved=True,
                        resolved_to=1,
                    )
                    for qid, _ in targets
                ],
            )

    rows, _ = benchmark.prepare(Rounds(), due)
    assert len(rows) == 2
    clusters = {r["event_id"] for r in rows.values()}
    trained = {r["base_rate_events"] for r in rows.values()}
    assert (len(clusters), trained) == (1, {0}), (clusters, trained)


def test_bis_first_public_information_is_minimum_across_all_in_window_documents():
    # Special filings can be made earlier even if their publication is scheduled later.
    begin = _day("2025-11-01", 12)
    initial = dict(at=iso(_day("2025-10-01")), numbers=["2025-10000"])
    feed = Feed(
        "supply:bis",
        "supply",
        events.Identity("agency", "BIS", "BIS"),
        "BIS",
        "Federal Register BIS Rule",
        "次",
        FR,
        [initial],
        [{"id": "facts"}],
        begin,
        coverage_start=_day("2025-10-01"),
    )
    rule = contracts.propose(feed, now=begin, days=15).rule
    earliest = _day("2025-11-06", 11, 15)
    target = replace(
        feed,
        fetched_at=rule.window_end + DAY,
        rows=[
            initial,
            dict(
                at=iso(_day("2025-11-12")),
                numbers=["2025-19858"],
                first_public=iso(_day("2025-11-10", 8, 45)),
            ),
            dict(at=iso(_day("2025-11-13")), numbers=["2025-20000"], first_public=iso(earliest)),
        ],
    )
    try:
        _, observed, known, _ = settlement._reported(rule, target, {})
    except DataError:
        return
    assert observed == _day("2025-11-12") and known <= earliest


def _first_after_gap():
    # All identifiable pre-gap transitions are +1. The single post-gap level jumps to 70.
    f = _unrate()
    return replace(
        f, rows=[dict(r, value=str(1 + i if i < 21 else 70)) for i, r in enumerate(f.rows[:22])]
    )


def test_segmented_ar_forecast_uses_the_current_level_after_a_missing_month():
    feed = _first_after_gap()
    rule = replay._macro_rule(feed)
    x = contracts.features(rule, feed, cutoff=START)
    try:
        arms = engines.predict(**x)
    except engines.Abstain:
        return  # A short suffix may be refused. A stale origin cannot be scored as current.
    assert arms["baseline"]["parameters"]["draws"] == 20
    assert arms["specialist"]["parameters"]["location"] == pytest.approx(71)


def test_segmented_replay_provenance_covers_every_observation_used():
    feed = _unrate()
    row = next(r for r in replay.replay(feed) if r["rule"]["period"] == "2026-10-01")
    begin, stop = row.get("model_history_slice", row["history_slice"])
    prefix = replace(
        feed, rows=feed.rows[begin:stop], fetched_at=datetime.fromisoformat(row["cutoff_at"])
    )
    rule = rules.Rule.model_validate(row["rule"])
    restored = contracts.features(rule, prefix, cutoff=prefix.fetched_at)
    assert replay._digest(restored) == row["features_sha256"], (begin, stop, restored.keys())
    assert replay._digest(prefix.rows) == row.get("model_history_sha256", row["history_sha256"])


def test_segmented_research_can_compute_a_reference_class_with_one_new_observation():
    feed = _first_after_gap()
    rule = replay._macro_rule(feed)
    x = contracts.features(rule, feed, cutoff=START)
    try:
        arms = engines.predict(**x)
    except engines.Abstain:
        return
    reference = research.outside_view(rule, x, arms["baseline"])
    assert reference["median_change"] == 1
    assert reference["last"] == 70


def test_user_selected_research_time_on_autonomous_question_is_not_strict(db, monkeypatch):
    feeds = Index(db)
    proposal = contracts.propose(feeds.fetch("tech:transformers"), now=db.clock())
    qid = proposal.enroll(db, "autonomous")

    def offline_issue(ledger, question_id, **kwargs):
        return forecasting.issue(ledger, question_id, feeds=feeds, client=ScriptedStudy(), **kwargs)

    monkeypatch.setattr(interaction, "issue", offline_issue)
    result = interaction.ask(db, interaction.Request(action="research", question_id=qid))
    assert result["decision"] == "forecast"
    assert not result["strict_blind"], "An unsolicited manual trigger has no market isolation proof"


def test_explicit_agent_refusal_and_cost_are_not_silently_treated_as_no_attempt(db):
    class Refusal(ScriptedStudy):
        def ask(self, purpose, prompt, payload, **kwargs):
            if purpose != "plan":
                return super().ask(purpose, prompt, payload, **kwargs)
            self.calls.append(dict(purpose=purpose, micro=50000))
            return dict(next="refuse", question="版本", unknown="发布日期", rationale="证据有冲突")

    feeds = Index(db)
    qid, rule = _enroll(db, feeds)
    first = forecasting.issue(db, qid, feeds=feeds, client=Refusal())
    assert first["decision"] == "refuse" and "agent" not in first["arms"]
    db.clock = lambda: rule.window_end + 2 * DAY
    feeds.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    report = science.report(db, "benchmark", "7d", arm="agent")["primary"]
    assert report["service"]["n"] == 1 and report["answered"]["n"] == 0
    assert (report["refused"], report["missing"], report["cost_per_question"]) == (1, 0, 0.05)


def test_first_release_revision_flag_also_excludes_policy_rate_features():
    src = FRED + "?series_id=DFEDTARU&output_type=4"
    row = dict(at=iso(_day("2026-12-14")), period="2026-12-14", vintage="2026-12-14", value="4.00")
    feed = Feed(
        "macro:DFEDTARU",
        "macro",
        events.Identity("fred", "DFEDTARU", "政策利率"),
        "政策利率",
        "DFEDTARU",
        "%",
        src,
        [row],
        [{"id": "facts"}],
        START,
        precision=2,
    )
    rule = contracts.propose(feed, now=START).rule
    with pytest.raises(DataError):
        contracts.features(rule, replace(feed, revised=True), cutoff=START)


def test_conflicting_final_values_need_review_even_when_both_binary_labels_are_true(db):
    feed = _price()
    source = PriceSource(db)
    evidence = source.facts(
        Response(feed.source, dumps(feed.rows).encode(), START, START),
        title=feed.title,
        summary="前期完整行情",
        payload=feed.rows,
    )
    feed = replace(feed, evidence=[evidence])
    lower, upper = [contracts.propose(feed, now=START, steps=8, threshold=x) for x in (100, 102)]
    q1, q2 = [p.enroll(db, "benchmark") for p in (lower, upper)]
    db.clock = lambda: lower.deadline + DAY
    assert settlement.settle(db, q1, feeds=source)["outcome"] == 1
    db.clock = lambda: lower.deadline + 2 * DAY
    source.close = 111
    second = settlement.settle(db, q2, feeds=source)
    assert second["status"] == "review", second
    assert science.report(db, "benchmark", "7d")["disputed"] == 1


def test_forecastbench_report_does_not_recount_renamed_market_across_rounds(tmp_path, monkeypatch):
    dates = [date(2026, 7, 5), date(2026, 7, 19)]

    class Rounds:
        sources = {benchmark.PROCESSED_URL: {"sha256": "a" * 64}}

        def processed(self, dates, **kwargs):
            return dict.fromkeys(dates)

        def commit(self):
            pass

        def revision(self, due):
            return "a" * 40, datetime(due.year, due.month, due.day, 12, tzinfo=UTC)

        def dataset(self, due, ref, *, questions=False):
            meta = dict(forecast_due_date=str(due), question_set=f"{due}-llm.json")
            if not questions:
                return dict(meta, resolutions=[])
            title = "Will X ship in 2026?" if due == dates[0] else "Will X be released before 2027?"
            q = dict(
                id="777",
                source="polymarket",
                question=title,
                freeze_datetime=f"{due}T00:00:00Z",
                resolution_dates="N/A",
            )
            return dict(meta, questions=[q] if due in dates else [])

    def results(roster, due, as_of, labels, forecasts):
        (row,) = roster.values()
        row.update(status="paired", outcome=1, resolved_on="2026-09-01", excluded={})
        row["probabilities"].update(dict.fromkeys(benchmark.ARMS, 0.5))
        return {"verified": 1}

    # Only the fixture supplies data. Exercise the real multi-round linkage before summarization.
    monkeypatch.setattr(benchmark, "OfficialCache", lambda *a, **k: Rounds())
    monkeypatch.setattr(benchmark, "match", results)
    summary = benchmark.run_benchmark(
        root=tmp_path, dates=tuple(dates), as_of=date(2026, 9, 4), offline=True
    )
    assert summary["n"] == 2
    assert (
        summary["n_events"] == 1 and summary["comparisons"]["base_rate"]["clustered"]["events"] == 1
    )


def test_bis_replay_excludes_publicly_filed_target_before_forecast(monkeypatch):
    start = datetime(2025, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(replay, "START", start)
    rows = [
        dict(at=iso(_day((start - i * DAY).date().isoformat())), numbers=[f"2025-{10000 + i}"])
        for i in range(90, 0, -9)
    ]
    rows.append(
        dict(
            at=iso(_day("2025-11-12")),
            numbers=["2025-19858"],
            first_public=iso(_day("2025-11-10", 8, 45)),
        )
    )
    feed = Feed(
        "supply:bis",
        "supply",
        events.Identity("agency", "BIS", "BIS"),
        "BIS",
        "Federal Register BIS Rule",
        "次",
        FR,
        rows,
        [{"id": "facts"}],
        _day("2025-11-25"),
        coverage_start=datetime.fromisoformat(rows[0]["at"]),
    )
    target = [r for r in replay.replay(feed) if r["rule"]["window_start"].startswith("2025-11-11")]
    assert target and all(r["resolution"]["status"] != "verified" for r in target), [
        (r["cutoff_at"], r["resolution"]["outcome"]) for r in target
    ]


def test_registry_delay_cannot_be_counted_as_confirmed_event_free_survival(db):
    feeds = Feeds(db, settings=object())
    index_day = date(2026, 11, 15)

    def snapshot(url, params=None):
        data = [
            dict(
                pma_number=f"P{i:06d}",
                decision_code="APPR",
                supplement_number="",
                supplement_type="",
                date_received="2024-11-01",
                decision_date=str(index_day - (1 + i * 40) * DAY),
            )
            for i in range(8)
        ]
        meta = dict(
            last_updated=str(index_day),
            results=dict(skip=0, limit=params["limit"], total=len(data)),
        )
        return Response(
            url + "?" + urlencode(params),
            dumps(dict(results=data, meta=meta)).encode(),
            START,
            START,
        )

    feeds.request = snapshot
    feed = expansion.fetch(feeds, expansion.FDA)
    rule = expansion.propose(feed, now=START).rule
    last = datetime.fromisoformat(feed.last["at"])
    assert last == _day("2026-11-14")
    try:
        x = contracts.features(rule, feed, cutoff=START)
    except DataError:
        return
    # Even treating the entire index day as complete, the observed spell is at most two days.
    assert x["age_steps"] <= (_day("2026-11-16") - last) / DAY, x


def test_segmented_history_requires_availability_for_all_training_rows():
    feed = _first_after_gap()
    x = contracts.features(replay._macro_rule(feed), feed, cutoff=START)
    if not x.get("prior_segments"):
        assert len(x["history"]) == 1
        return
    with pytest.raises(engines.Abstain):
        engines.predict(**x, cutoff_at=START, available_at=[START] * len(x["history"]))


@pytest.mark.parametrize("seconds,hits", [(-1, 1), (0, 0), (1, 0)])
def test_event_history_exact_right_boundary_matches_half_open_resolution_rule(seconds, hits):
    now = START + timedelta(seconds=59)
    interval = 14 * DAY + timedelta(seconds=1 + seconds)
    times = [now - i * interval for i in range(5, -1, -1)]
    feed = Feed(
        "tech:transformers",
        "tech",
        events.Identity("pypi", "transformers", "transformers"),
        "transformers",
        "stable_release",
        "次",
        "https://pypi.org/pypi/transformers/json",
        [{"at": iso(t)} for t in times],
        [{"id": "record"}],
        now,
        coverage_start=times[0],
    )
    rule = contracts.propose(feed, now=now, days=14).rule
    assert (rule.window_start <= now + interval < rule.window_end) == bool(hits)
    x = contracts.features(rule, feed, cutoff=now)
    specialist = engines.predict(**x)["specialist"]
    assert specialist["parameters"]["incidence"] == pytest.approx(hits)
    assert research.counterexamples(feed, rule, x)["hit_count"] == 5 * hits


def _gas_archive(week):
    rows = []
    for i in range(-260, 2):
        period = str(week + i * 7 * DAY)
        rows.append(dict(at=iso(_day(period)), period=period, value=3000 + i))
    return Feed(
        "supply:gas",
        "supply",
        events.Identity("eia", "lower48", "Lower 48"),
        "天然气",
        "working_gas_lower48",
        "Bcf",
        "https://ir.eia.gov/ngs/revisions.xls",
        rows,
        [{"id": "originals"}],
        _day("2026-01-15"),
    )


def test_gas_replay_never_uses_delayed_christmas_report_before_release():
    # EIA holiday calendar moved the Dec 25, 2025 release to Monday Dec 29 at noon ET.
    feed = _gas_archive(date(2025, 12, 19))
    targets = [r for r in replay.replay(feed) if r["rule"]["period"] == "2025-12-26"]
    assert targets, "A rejected window should remain visible in replay accounting"
    for row in targets:
        if row["resolution"]["status"] == "verified":
            origin = datetime.fromisoformat(row["cutoff_at"])
            assert _day("2025-12-29", 12) <= origin < _day("2025-12-31", 12), origin


def test_gas_replay_cannot_predict_the_second_of_two_simultaneously_published_weeks():
    feed = _gas_archive(date(2023, 11, 3))
    # Two weeks' data were jointly issued on Nov 16. There is no point at which
    # the Nov 3 stock is observable and the Nov 10 stock is still unknown.
    rows = list(replay.replay(feed))
    targets = [r for r in rows if r["rule"]["period"] == "2023-11-10"]
    assert targets, "The unforecastable window should be explicit in the replay"
    summary = replay.summarize(targets)
    assert summary["labels"] == summary["paired"] == 0, (targets[0]["cutoff_at"], summary)
    assert all(summary[arm]["service_brier"] is None for arm in replay.ARMS)


def test_owner_quarantine_does_not_create_a_manual_strict_benchmark_update(db, monkeypatch):
    feeds = Index(db)
    qid, _ = _enroll(db, feeds)
    first = forecasting.issue(db, qid, feeds=feeds, client=ScriptedStudy())
    db.clock = lambda: START + timedelta(hours=1)
    correction = operations.quarantine(db, first["freeze_id"], "人工检查后要求复查")
    with db.tx() as t:
        assert not t.scalar(
            f"SELECT 1 FROM freezes WHERE id=? AND {t.eligible('freezes.id')}", [first["freeze_id"]]
        )
    if not correction.get("refresh"):
        return  # Waiting for the next scheduled blind batch is also safe.
    feeds.server_at = db.clock()

    def offline_issue(ledger, question_id, **kwargs):
        return forecasting.issue(ledger, question_id, feeds=feeds, client=ScriptedStudy(), **kwargs)

    monkeypatch.setattr(operations, "issue", offline_issue)
    task = jobs.claim(db, jid=correction["refresh"])
    assert task
    result = operations.dispatch(db, task)
    assert not result.get("strict_blind"), result


def test_unavailable_publication_clocks_cannot_produce_an_all_negative_bis_series(monkeypatch):
    # Same archive quality for every period. Missing the inspection field must not
    # remove every positive and then present the selected negatives as usable pairs.
    start = datetime(2025, 11, 1, tzinfo=UTC)
    monkeypatch.setattr(replay, "START", start)
    stamps = [start - i * DAY for i in (126, 105, 84, 63, 42, 21, 1)] + [start + 3 * DAY]
    rows = [dict(at=iso(t), numbers=[f"2025-{10001 + i}"]) for i, t in enumerate(stamps)]
    feed = Feed(
        "supply:bis",
        "supply",
        events.Identity("agency", "BIS", "BIS"),
        "BIS",
        "Federal Register BIS Rule",
        "次",
        FR,
        rows,
        [{"id": "facts"}],
        start + 25 * DAY,
        coverage_start=stamps[0],
    )
    samples = list(replay.replay(feed))
    result = replay.summarize(samples)
    assert result["scheduled"] == 2
    assert result["paired"] == 0 or result["positive_rate"] != 0, (
        result["status"],
        result["paired"],
        result["positive_rate"],
    )


@pytest.mark.parametrize("kind", ["forecast_exclusion", "blind_exclusion"])
def test_retroactive_withdrawal_cannot_replace_the_last_blind_answer_with_an_older_one(db, kind):
    feeds = Index(db)
    qid, rule = _enroll(db, feeds)
    client = SimpleNamespace(enabled=False, calls=[])
    old = forecasting.issue(db, qid, feeds=feeds, client=client)
    db.clock = lambda: START + 2 * DAY
    feeds.server_at = db.clock()
    chosen = forecasting.issue(db, qid, feeds=feeds, client=client)
    db.clock = lambda: rule.window_end + 3 * DAY
    feeds.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feeds)["status"] == "verified"
    assert (
        science.report(db, "benchmark", "7d")["primary_rows"][0]["group_id"] == chosen["freeze_id"]
    )
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id="withdraw",
            kind=kind,
            created_at=db.now(),
            detail=dumps({"freeze_id": chosen["freeze_id"], "reason": "独立复核撤销"}),
        )
    report = science.report(db, "benchmark", "7d")
    selected = report["primary_rows"][0]
    assert selected["group_id"] != old["freeze_id"] and selected["status"] == "disqualified", (
        selected
    )
    assert report["primary"]["paired"]["n"] == 0
    if kind == "blind_exclusion":
        service = science.report(db, "benchmark", "7d", strict=False)
        assert service["primary_rows"][0]["group_id"] == chosen["freeze_id"]


@pytest.mark.parametrize("contaminated", [False, True])
def test_zero_shot_receipt_checks_system_message_and_the_contract(db, contaminated):
    class ReceiptClient(ScriptedStudy):
        def ask(self, purpose, prompt, payload, **kwargs):
            response = super().ask(purpose, prompt, payload, **kwargs)
            if purpose == "zero_shot":
                # An accidental template change leaves the contract intact but reveals the market.
                if contaminated:
                    prompt += " Kalshi YES 85 cents."
                self.calls[-1].update(id="zero-call", model=self.model)
                messages = [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": dumps(payload)},
                ]
                with db.tx(write=True) as t:
                    t.insert(
                        "local_calls",
                        id="zero-call",
                        question_id=kwargs["qid"],
                        purpose=purpose,
                        model=self.model,
                        request_json=dumps({"model": self.model, "messages": messages}),
                        response_json=dumps(response),
                        usage_json="{}",
                        created_at=db.now(),
                    )
            return response

    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    db.clock = lambda: START + DAY
    feeds = Index(db, "langchain")
    feeds.server_at = db.clock()
    question = discovery.panel_one(db, "tech:langchain", feeds=feeds)
    qid = question["question_id"]
    _, rule, _ = events.question(db, qid)
    forecasting.issue(db, qid, feeds=feeds, client=ReceiptClient())
    db.clock = lambda: rule.window_end + 3 * DAY
    feeds.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    report = science.report(db, "benchmark", "7d", "zero_shot")
    assert report["registered"] == 1 and report["primary"]["answered"]["n"] == 1
    assert report["primary"]["paired"]["n"] == int(not contaminated)


def test_market_comparison_uses_only_new_matched_scope_even_when_quote_is_missing(db):
    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    db.clock = lambda: START + DAY
    feed = replace(_unrate(), fetched_at=db.clock())
    feeds = Feeds(db, settings=object())
    doc = feeds.facts(
        Response(feed.source, dumps(feed.rows).encode(), db.clock(), db.clock()),
        title=feed.title,
        summary="月度初值",
        payload=feed.rows,
    )
    feed = replace(feed, evidence=[doc])
    qid = contracts.propose(feed, now=db.clock()).enroll(db, "benchmark")
    excluded = contracts.propose(feed, now=db.clock(), operator="lt").enroll(db, "benchmark")
    db.clock = lambda: START + 2 * DAY
    report = science.report(db, "benchmark", "7d", "market")
    assert (
        report["plan"]["question_ids"] == [qid] and excluded not in report["plan"]["question_ids"]
    )
    assert report["primary"]["pending"] == 1 and not report["can_claim_market"]
    assert not report["quote_audit"]["matched"]
    with db.tx() as t:
        manifest = json.loads(t.scalar("SELECT detail FROM artifacts WHERE kind='panel_protocol'"))
    assert "macro:UNRATE" in manifest["original_series"]


@pytest.mark.parametrize(
    "early,cohort,notice",
    [
        (False, "benchmark", "after-enrollment"),
        (True, "benchmark", "after-enrollment"),
        (True, "user", "after-enrollment"),
        (True, "benchmark", "after-issue"),
        (True, "benchmark", "before-enrollment"),
        (True, "user", "before-enrollment"),
        (True, "benchmark", "already-public"),
    ],
    ids=[
        "same-clock",
        "advanced-by-30-minutes",
        "user-service",
        "late-calendar-receipt",
        "known-at-registration",
        "user-known-at-registration",
        "already-public-before-registration",
    ],
)
def test_intraday_calendar_change_can_veto_a_late_forecast_even_when_vintage_day_matches(
    db, early, cohort, notice
):
    class Macro(Feeds):
        def fetch(self, name, *, end=None):
            assert name == "macro:UNRATE"
            base = _unrate()
            rows = base.rows
            if db.clock() >= _day("2027-01-08", 9):
                rows = [
                    *rows,
                    dict(
                        period="2026-12-01",
                        at=iso(_day("2026-12-01")),
                        vintage="2027-01-08",
                        value="4.7",
                    ),
                ]
            doc = self.facts(
                Response(base.source, dumps(rows).encode(), db.clock(), db.clock()),
                title=base.title,
                summary="按月首报",
                payload=rows,
            )
            return replace(base, rows=rows, evidence=[doc], fetched_at=db.clock())

        def request(self, url, params=None):
            if url == calendars.EMPLOYMENT:
                time = "08:00" if early else "08:30"
                page = (
                    "<h2>Schedule of Releases for the Employment Situation</h2>"
                    '<table class="release-list"><tr><th>Reference Month</th>'
                    "<th>Release Date</th><th>Release Time</th></tr>"
                    f"<tr><td>December 2026</td><td>Jan. 08, 2027</td><td>{time} AM</td></tr></table>"
                )
                return Response(url, page.encode(), db.clock(), db.clock())
            if url in (calendars.FOMC, calendars.CPI):
                raise DataError("unrelated calendar unavailable")
            assert url.endswith("/LNS14000000")
            data = dict(seriesID="LNS14000000", data=[dict(year="2026", period="M12", value="4.7")])
            return Response(
                url,
                dumps(dict(status="REQUEST_SUCCEEDED", Results={"series": [data]})).encode(),
                db.clock(),
                db.clock(),
            )

    feeds = Macro(db, settings=object())
    if notice in {"before-enrollment", "already-public"}:
        db.clock = lambda: _day("2027-01-07", 12)
        checked = calendars.refresh(db, feeds=feeds)
        assert not checked["sources"][calendars.EMPLOYMENT]["error"]
        with db.tx() as t:
            assert calendars.lookup(t, "UNRATE", "2026-12-01", db.clock())[1] == _day(
                "2027-01-08", 8
            )
        if notice == "already-public":
            db.clock = lambda: _day("2027-01-08", 8, 5)
    try:
        proposal = contracts.propose(feeds.fetch("macro:UNRATE"), now=db.clock())
        qid = proposal.enroll(db, cohort)
    except DataError:
        assert (
            notice in {"before-enrollment", "already-public"} and db.integrity()["questions"] == 0
        )
        return
    if notice == "after-enrollment":
        db.clock = lambda: _day("2027-01-07", 12)
        checked = calendars.refresh(db, feeds=feeds)
        assert checked["mismatches"] == int(early)
    db.clock = lambda: _day("2027-01-08", 8, 15)
    try:
        issued = forecasting.issue(
            db, qid, feeds=feeds, client=SimpleNamespace(enabled=False, calls=[])
        )
    except ValueError as exc:
        assert early and notice != "after-issue" and db.integrity()["forecasts"] == 0, exc
        return
    if notice == "after-issue":
        db.clock = lambda: _day("2027-01-08", 8, 20)
        assert calendars.refresh(db, feeds=feeds)["mismatches"] == 1
    db.clock = lambda: _day("2027-01-08", 10)
    result = settlement.settle(db, qid, feeds=feeds)
    if early:
        assert db.integrity()["scores"] == 0, (issued["issued_at"], result)
        assert science.report(db, cohort, "final", strict=False)["primary"]["answered"]["n"] == 0
    else:
        assert result["status"] == "verified" and result["scored"] > 0


def _top500_pair(db, monkeypatch):
    # Only the two upstream documents are simulated. The join and receipts use compute.fetch.
    dates, rows = [], []
    for i in range(12):
        edition = compute._edition(i)
        published = datetime(1995, 12, 4, tzinfo=UTC) if i == 5 else edition + 10 * DAY
        date_row = dict(
            period=edition.date().isoformat(),
            published=published.date().isoformat(),
            at=iso(published + 2 * DAY),
        )
        dates.append(date_row)
        rows.append(dict(date_row, value=f"0.{100000 + i:011d}"))
    now = datetime(1998, 12, 15, 12, tzinfo=UTC)
    db.clock = lambda: now
    feeds = Feeds(db, settings=object())

    def snapshot(url, params=None):
        assert url in (compute.CHART, compute.LISTS)
        if url == compute.CHART:
            db.clock = lambda: now + timedelta(seconds=30)
        return Response(url, b"offline", db.clock(), db.clock())

    feeds.request = snapshot
    monkeypatch.setattr(compute, "_index", lambda text: dates)
    monkeypatch.setattr(compute, "_chart", lambda text, index: rows)
    return compute.fetch(feeds, compute.TOP500), now


@pytest.mark.parametrize("threshold", ["0.00000000120", "0.00000120000"])
def test_top500_research_binds_chart_values_separately_from_publication_directory(
    db, monkeypatch, threshold
):
    feed, _ = _top500_pair(db, monkeypatch)
    proposal = compute.propose(feed, now=db.clock(), threshold=threshold)
    x = compute.features(proposal.rule, feed, cutoff=db.clock())
    assert len(x["history"]) == 12 and x["history"][-1] == feed.last["value"]
    study = research.Study({"domain": "tech"}, proposal.rule, db.clock(), "算力口径")
    study.read(db, feed, "specialist", x)
    assert set(study.ids) == set(feed.ids)


def test_top500_joined_fact_is_not_visible_at_the_earlier_catalog_request(db, monkeypatch):
    feed, index_time = _top500_pair(db, monkeypatch)
    store = EvidenceStore(db)
    links = [compute.LISTS, compute.CHART]
    before = store.as_of(links, index_time + timedelta(seconds=1), strict=True)
    after = store.as_of(links, feed.fetched_at, strict=True)
    assert any(feed.last["value"] in doc["content"] for doc in after)
    assert all(feed.last["value"] not in doc["content"] for doc in before), [
        d["url"] for d in before
    ]


def test_pypi_no_download_location_cannot_certify_fresh_availability(db):
    class BrokenIndex(Index):
        def request(self, url, params=None):
            response = super().request(url, params)
            data = response.json()
            if self.db.clock() > START + DAY:
                file = data["releases"]["1.0.0"][0].copy()
                file["upload_time_iso_8601"] = iso(START + DAY)
                del file["url"]
                data["releases"]["1.1.0"] = [file]
            return replace(response, data=dumps(data).encode())

    feeds = BrokenIndex(db)
    qid, rule = _enroll(db, feeds)
    db.clock = lambda: rule.window_end + 3 * DAY
    feeds.server_at = db.clock()
    try:
        verdict = settlement.settle(db, qid, feeds=feeds)
    except DataError:
        assert db.integrity()["resolutions"] == 0
        return
    assert verdict["status"] in {"pending", "review"} and verdict["outcome"] is None, verdict


def _weekly_imports(db, monkeypatch, *, extra=0, captured=None):
    # The workbook rows and pinned reference are synthetic. Exercise real CSV parsing,
    # release metadata, paired evidence, clocks, contract construction and replay.
    rows = [
        transport._row(transport._FIRST + i * 7 * DAY, 6500 + i % 17)
        for i in range(transport._AUDITED + extra)
    ]
    reference = [[r["period"], r["release_date"], r["value"]] for r in rows[: transport._AUDITED]]
    monkeypatch.setattr(transport, "_ARCHIVE_SHA", {len(reference): transport._digest(reference)})
    latest = rows[-1]
    week = date.fromisoformat(latest["period"])
    published = transport._schedule(week)
    db.clock = lambda: published + timedelta(hours=1)
    feeds = Feeds(db, settings=object())

    def workbook(data, expected_week):
        assert expected_week == week and data == b"workbook"
        return rows

    def receipt(url, params=None):
        if url == transport.TABLE:
            body = (
                "Release_Date,Date,Description,Sourcekey,Frequency,Value,Units,Suppression_Flag\n"
                f"{latest['release_date']},{week},Weekly U.S. Imports of Crude Oil  "
                f"(thousand barrels per day),WCRIMUS2,Weekly,{latest['value']},thousand barrels per day,\n"
            ).encode()
        elif url == transport.CLOCK:
            body = dumps(
                {
                    "metadata": {
                        "source": "U.S. Energy Information Administration",
                        "release_name": "Weekly Petroleum Status Report",
                        "periodicity": "Weekly",
                        "time_period": {"end_date": latest["period"]},
                        "release_date": latest["release_date"],
                        "release_time": published.astimezone(transport.NY).strftime("%I:%M %p"),
                    }
                }
            ).encode()
        else:
            assert url == transport.WORKBOOK
            body = b"workbook"
        if captured is not None:
            captured.append(
                dict(
                    url=url,
                    sha256=sha(body),
                    bytes=len(body),
                    fetched_at=db.now(),
                    server_at=db.now(),
                )
            )
        return Response(url, body, db.clock(), db.clock())

    monkeypatch.setattr(transport, "_workbook", workbook)
    feeds.request = receipt
    return feeds, feeds.fetch(transport.IMPORTS)


def test_imports_research_checks_different_payloads_for_history_and_current_week(db, monkeypatch):
    _, feed = _weekly_imports(db, monkeypatch)
    rule = contracts.propose(feed, now=db.clock()).rule
    x = contracts.features(rule, feed, cutoff=db.clock())
    assert x["history"][-1] == feed.last["value"] and len(x["history"]) == len(feed.rows)
    facts = EvidenceStore(db).as_of([transport.TABLE, transport.WORKBOOK], db.clock(), strict=True)
    payloads = {d["url"]: json.loads(d["content"]) for d in facts}
    assert payloads == {transport.TABLE: feed.last, transport.WORKBOOK: feed.rows}
    study = research.Study({"domain": "supply"}, rule, db.clock(), "核对原油进口双表")
    study.read(db, feed, "specialist", x)
    assert set(study.ids) == set(feed.ids)


def test_imports_replay_cannot_use_delayed_christmas_history_on_the_ordinary_wednesday(
    db, monkeypatch
):
    _, feed = _weekly_imports(db, monkeypatch)
    sample = next(r for r in transport.replay(feed) if r["rule"]["period"] == "2025-12-26")
    assert sample["cutoff_at"] == sample["last_input_at"] == iso(_day("2025-12-30"))
    assert sample["history_slice"] == [0, 104]
    assert sample["resolution"]["target_slice"] == [104, 105]
    assert sample["resolution"]["status"] == "verified"
    assert not sample["production_eligible"]


@pytest.mark.parametrize("old_version", [False, True], ids=["new-version", "replacement-wheel"])
def test_pypi_wheel_for_an_already_seen_version_is_not_a_new_release(db, old_version):
    class RotatedIndex(Index):
        def request(self, url, params=None):
            response = super().request(url, params)
            data = response.json()
            if self.db.clock() > START + DAY:
                # Earlier sdist is no longer listed. A new wheel has a new digest and a new URL.
                file = data["releases"]["1.0.0"][0].copy()
                version = "1.0.0" if old_version else "1.1.0"
                file.update(
                    packagetype="bdist_wheel",
                    filename=f"transformers-{version}-py3-none-any.whl",
                    url=f"https://files.pythonhosted.org/packages/transformers-{version}-py3-none-any.whl",
                    upload_time_iso_8601=iso(START + DAY),
                    digests={"sha256": "b" * 64},
                )
                data["releases"][version] = [file]
            return replace(response, data=dumps(data).encode())

    feeds = RotatedIndex(db)
    qid, rule = _enroll(db, feeds)
    assert "新版本" in rule.claim
    db.clock = lambda: rule.window_end + 3 * DAY
    feeds.server_at = db.clock()
    try:
        verdict = settlement.settle(db, qid, feeds=feeds)
    except DataError:
        assert old_version and db.integrity()["resolutions"] == 0
        return
    if old_version:
        assert (verdict["status"], verdict["outcome"]) in {
            ("verified", 0),
            ("review", None),
            ("pending", None),
        }, verdict
    else:
        assert (verdict["status"], verdict["outcome"]) == ("verified", 1), verdict


def test_market_target_is_not_counted_as_two_annual_replicates_during_rollover(db):
    # A 14-day contract rolls to a new window. A subsequent 10-day target fits both clocks.
    db.clock = lambda: datetime(2026, 1, 9, 12, tzinfo=UTC)
    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    db.clock = lambda: datetime(2026, 12, 28, 12, tzinfo=UTC)
    feeds = Index(db, "langchain")
    feeds.server_at = db.clock()
    discovery.panel_one(db, "tech:langchain", feeds=feeds)
    db.clock = lambda: datetime(2026, 12, 29, 12, tzinfo=UTC)
    feed = replace(_unrate(), fetched_at=db.clock())
    doc = feeds.facts(
        Response(feed.source, dumps(feed.rows).encode(), db.clock(), db.clock()),
        title=feed.title,
        summary="失业率首报历史",
        payload=feed.rows,
    )
    proposal = contracts.propose(replace(feed, evidence=[doc]), now=db.clock())
    assert db.clock() + 7 * DAY < proposal.deadline < datetime(2027, 1, 9, 12, tzinfo=UTC)
    qid = proposal.enroll(db, "benchmark")
    db.clock = lambda: datetime(2026, 12, 30, 12, tzinfo=UTC)
    report = science.report(db, "benchmark", "7d", "market")
    years = [annual for annual in report["annual"] if annual["test_kind"] == "independent"]
    assigned = [
        y["cohort_id"]
        for y in years
        if qid in y["plan"]["question_ids"] and y["primary"]["eligible"]
    ]
    assert len(assigned) == 1, assigned


def test_shared_shock_diagnostic_counts_one_revelation_day_for_300_synchronous_contracts():
    # At issue time a fair binary shock gives the two fixed arms identical expected Brier.
    # Conditional on the positive branch, splitting the same realization into IDs
    # must not make the day-level robustness diagnostic look like 300 replications.
    questions = [
        replace(_reveal(_question(f"q{i}", f"e{i}", 1)), source_id="one-source") for i in range(300)
    ]
    rows = [
        metrics.Forecast(
            q.question_id,
            q.question_id,
            arm,
            START + 2 * DAY,
            probability,
            blind=True,
            method_version="v1",
        )
        for q in questions
        for arm, probability in (("official", 0.9), ("baseline", 0.1))
    ]
    plan = metrics.EvaluationPlan(
        "shared-shock",
        START,
        START + 30 * DAY,
        "benchmark",
        question_ids=tuple(q.question_id for q in questions),
        training_event_ids=(),
        strict_blind=True,
        trial_index=1,
    )
    report = metrics.evaluate(plan, questions, rows, as_of=plan.test_at)
    assert report["primary"]["paired"]["gain"] == pytest.approx(0.8)
    diagnostic = report["timing_sensitivity"]
    assert diagnostic["issued_days"] == diagnostic["public_days"] == 1
    assert diagnostic["max_overlapping_events"] == 300
    assert diagnostic["scheduled_day"]["events"] == 1
    assert diagnostic["scheduled_day"]["ci"][0] <= 0 <= diagnostic["scheduled_day"]["ci"][1]
    assert diagnostic["without_largest_source"]["events"] == 0


@pytest.mark.parametrize("rolled", [False, True], ids=["current-edition", "next-edition"])
def test_imports_no_backfill_scoring_after_the_release_rolls_forward(db, monkeypatch, rolled):
    feeds, source = _weekly_imports(db, monkeypatch)
    proposal = contracts.live_proposal(db, source)
    qid = proposal.enroll(db, "autonomous")
    frozen = forecasting.issue(
        db, qid, feeds=feeds, client=SimpleNamespace(enabled=False, calls=[])
    )
    assert frozen["decision"] == "forecast" and set(source.ids) <= set(frozen["evidence_ids"])
    feeds, current = _weekly_imports(db, monkeypatch, extra=1)
    assert current.last["period"] == proposal.rule.period
    if rolled:
        # Even a locally cached target does not authorize retrospective substitution
        # of the rolling workbook when the contract requires a current-edition check.
        feeds, _ = _weekly_imports(db, monkeypatch, extra=2)
    result = settlement.settle(db, qid, feeds=feeds)
    if rolled:
        assert result["status"] in {"pending", "review"} and result["outcome"] is None, result
        assert db.integrity()["scores"] == 0
    else:
        assert result["status"] == "verified" and result["scored"] > 0, result
        assert result["outcome"] == int(current.last["value"] > source.last["value"])
        assert set(current.ids) <= set(result["evidence_ids"])


@pytest.mark.parametrize(
    "removed", [False, True], ids=["first-file-retained", "first-file-removed"]
)
def test_first_seen_release_cannot_move_past_seven_days_when_a_file_disappears(db, removed):
    class MultiAssetIndex(Index):
        def request(self, url, params=None):
            response = super().request(url, params)
            data = response.json()
            if db.clock() >= START + DAY:
                first = dict(
                    data["releases"]["1.0.0"][0],
                    filename="transformers-1.1.0.tar.gz",
                    url="https://files.pythonhosted.org/packages/transformers-1.1.0.tar.gz",
                    upload_time_iso_8601=iso(START + DAY),
                    digests={"sha256": "b" * 64},
                )
                assets = [first]
                if db.clock() >= START + 9 * DAY:
                    wheel = dict(
                        first,
                        packagetype="bdist_wheel",
                        filename="transformers-1.1.0-py3-none-any.whl",
                        url="https://files.pythonhosted.org/packages/transformers-1.1.0-py3-none-any.whl",
                        upload_time_iso_8601=iso(START + 9 * DAY),
                        digests={"sha256": "c" * 64},
                    )
                    assets = [wheel] if removed else [first, wheel]
                data["releases"]["1.1.0"] = assets
            return replace(response, data=dumps(data).encode())

    feeds = MultiAssetIndex(db)
    qid, rule = _enroll(db, feeds)
    issued = forecasting.issue(
        db, qid, feeds=feeds, client=SimpleNamespace(enabled=False, calls=[])
    )
    assert issued["decision"] == "forecast"
    # Another scheduled check sees the original sdist long before the window ends.
    db.clock = lambda: START + 2 * DAY
    feeds.server_at = db.clock()
    seen = feeds.fetch("tech:transformers")
    assert seen.last["version"] == "1.1.0" and seen.last["at"] == iso(START + DAY)
    db.clock = lambda: rule.window_end + 3 * DAY
    feeds.server_at = db.clock()
    verdict = settlement.settle(db, qid, feeds=feeds)
    if verdict["status"] != "verified":
        assert removed and verdict["status"] in {"pending", "review"} and verdict["outcome"] is None
        return
    assert verdict["outcome"] == 1
    with db.tx() as t:
        known = t.scalar("SELECT observed_at FROM resolutions WHERE question_id=?", [qid])
    result = science.report(db, "benchmark", "7d")
    pairs = result["primary"]["paired"]["n"]
    assert known <= seen.last["at"] and pairs == 0, (known, seen.last["at"], pairs)


@pytest.mark.parametrize(
    "release_minute,vintage",
    [(30, "2027-01-08"), (0, "2027-01-08"), (30, "2027-01-11")],
    ids=["same-clock", "advanced-intraday", "archive-arrives-monday"],
)
def test_macro_first_known_is_not_postponed_by_an_archive_clock(release_minute, vintage):
    # The live calendar was already known when the rule was frozen, no later change.
    base = _unrate()
    schedule = _day("2027-01-08", 8, release_minute)
    rule = contracts.propose(
        base, now=START, _calendar=("2026-12-01", schedule, calendars.EMPLOYMENT)
    ).rule
    target = dict(period=rule.period, at=iso(_day(rule.period)), value="4.7", vintage=vintage)
    settled = replace(base, rows=[*base.rows, target], fetched_at=_day("2027-01-11", 12))
    try:
        _, _, known, _ = settlement._reported(rule, settled, {})
    except DataError:
        assert release_minute != 30 or vintage != "2027-01-08"
        return
    assert known <= rule.window_end == schedule, (known, rule.window_end)
    if release_minute == 30 and vintage == "2027-01-08":
        assert known == schedule


def test_fed_fallback_calendar_cannot_turn_october_strategy_meeting_into_rate_decision(db):
    # The Board identifies October 26–27, 2027 as a strategy meeting. The live
    # parser already distinguishes it. Missing a local calendar must not change the target.
    db.clock = lambda: _day("2027-09-20", 12)
    prior = dict(
        at=iso(_day("2027-09-17")), period="2027-09-17", vintage="2027-09-17", value="4.00"
    )
    feed = Feed(
        "macro:DFEDTARU",
        "macro",
        events.Identity("fred", "DFEDTARU", "政策利率"),
        "政策利率",
        "DFEDTARU",
        "%",
        FRED + "?series_id=DFEDTARU&output_type=4",
        [prior],
        [{"id": "facts"}],
        db.clock(),
        precision=2,
    )
    with db.tx() as t:
        assert calendars._head(t, calendars.FOMC, db.now()) is None
    try:
        proposal = contracts.live_proposal(db, feed)
    except DataError:
        assert db.integrity()["questions"] == 0
        return
    assert proposal.rule.period == "2027-11-18", proposal.rule.claim


def test_calendar_reference_accepted_for_enrollment_stays_consistent_at_freeze(db):
    db.clock = lambda: _day("2026-12-28", 10)
    feeds = Feeds(db, settings=object())

    def forbidden(url, params=None):
        if url == calendars.EMPLOYMENT:
            raise DataError("www.bls.gov HTTP 403")
        raise DataError("other sources not used")

    feeds.request = forbidden
    reference = calendars.install_reference(db)
    refreshed = calendars.refresh(db, feeds=feeds)
    assert refreshed["sources"][calendars.EMPLOYMENT]["http_status"] == 403
    base = _unrate()
    receipt = feeds.facts(
        Response(base.source, dumps(base.rows).encode(), db.clock(), db.clock()),
        title=base.title,
        summary="月度初值",
        payload=base.rows,
    )
    feed = replace(base, evidence=[receipt], fetched_at=db.clock())
    proposal = contracts.live_proposal(db, feed)
    assert proposal.deadline == _day("2027-01-08")
    assert proposal.rule.window_end == _day("2027-01-08", 8, 30)
    qid = proposal.enroll(db, "benchmark")
    with db.tx() as t:
        assert t.scalar("SELECT evidence_id FROM timeline WHERE kind='calendar'") == reference
    issued = forecasting.issue(
        db, qid, feeds=feeds, feed=feed, client=SimpleNamespace(enabled=False, calls=[])
    )
    assert issued["decision"] == "forecast" and issued["question_id"] == qid
    assert db.integrity()["forecasts"] > 0


def test_price_counterexample_and_numeric_arm_share_tick_rounding_on_half_cents():
    # Two bars, from 100.00 to 100.50. At today's 125.00 the rebased close is
    # exactly 125.625, a valid half-cent even though every input lies on the cent grid.
    feed = _price()
    prices = ["100.10" if i % 2 else "100.00" for i in range(len(feed.rows) - 5)]
    prices.extend(["100.00", "100.00", "100.50", "100.00", "125.00"])
    rows = [
        dict(row, value=price, high="126.00", low="99.00")
        for row, price in zip(feed.rows, prices, strict=True)
    ]
    feed = replace(feed, rows=rows)
    rule = contracts.propose(feed, now=START, steps=2, threshold="125.62").rule
    x = contracts.features(rule, feed, cutoff=START)
    assert x["horizon_steps"] == 2
    expected = engines.round_to_grid(Decimal("125.625"), feed.precision)
    assert expected == Decimal("125.63") > rule.threshold
    examples = research.counterexamples(feed, rule, x)
    match = [r for r in examples["hit_examples"] if r["end_utc"] == rows[-3]["at"][:16]]
    assert len(match) == 1 and Decimal(str(match[0]["rebased"])) == expected, examples


@pytest.mark.parametrize(
    "joint_batch", [False, True], ids=["clean-prefix", "oct-nov-2025-joint-release"]
)
def test_past_joint_payroll_release_does_not_erase_an_unrelated_future_driver(db, joint_batch):
    from predictor.nextgen import hypothesis_review
    from predictor.nextgen.sources import SERIES

    class LaborStudy(ScriptedStudy):
        def ask(self, purpose, prompt, payload, **kwargs):
            response = super().ask(purpose, prompt, payload, **kwargs)
            if purpose == "synthesis":
                response.update(
                    driver="labor", support="失业率有多期历史", against="历史上曾有下降"
                )
            return response

    class Payroll(Feeds):
        def fetch(self, name, *, end=None):
            assert name == "macro:PAYEMS"
            # Keep every intervening reference month. Only the old joint batch differs.
            observations = [
                (f"2026-{month:02d}-01", f"2026-{month + 1:02d}-05", str(149100 + month))
                for month in range(1, 11)
            ]
            observations = [
                ("2025-12-01", "2026-01-09", "149100"),
                *observations,
                ("2026-11-01", "2026-12-04", "150000"),
                ("2026-12-01", "2027-01-08", "150100"),
            ]
            if joint_batch:
                observations = [
                    ("2025-10-01", "2025-12-16", "149000"),
                    ("2025-11-01", "2025-12-16", "149050"),
                    *observations,
                ]
            rows = [dict(period=p, at=iso(_day(p)), vintage=v, value=x) for p, v, x in observations]
            url = FRED + "?series_id=PAYEMS&output_type=4"
            title, unit, _, precision = SERIES["PAYEMS"]
            doc = self.facts(
                Response(url, dumps(rows).encode(), db.clock(), db.clock()),
                title=title,
                summary="工资单就业人数初值",
                payload=rows,
            )
            return Feed(
                name,
                "macro",
                events.Identity("fred", "PAYEMS", title),
                title,
                "PAYEMS",
                unit,
                url,
                rows,
                [doc],
                db.clock(),
                precision=precision,
            )

    feeds = Payroll(db, settings=object())
    target = SERIES["UNRATE"][0]
    base = replace(_unrate(), entity=events.Identity("fred", "UNRATE", target), title=target)
    doc = feeds.facts(
        Response(base.source, dumps(base.rows).encode(), db.clock(), db.clock()),
        title=base.title,
        summary="前期失业率",
        payload=base.rows,
    )
    feed = replace(base, evidence=[doc])
    qid = contracts.live_proposal(db, feed).enroll(db, "benchmark")
    issued = forecasting.issue(db, qid, feed=feed, feeds=feeds, client=LaborStudy())
    assert issued["strict_blind"] and issued["decision"] == "forecast"
    db.clock = lambda: _day("2027-01-09", 12)
    checked = hypothesis_review.review(db, feeds=feeds)
    assert (checked["supported"], checked["refuted"], checked["uncertain"]) == (1, 1, 0), checked
    assert db.integrity()["scores"] == 0


def test_event_rationale_does_not_mix_elapsed_days_and_integer_microseconds():
    event = engines.predict(
        domain="tech",
        metric="stable_release",
        operator="occurs",
        threshold=None,
        measurement="event",
        precision=None,
        time_unit="days",
        history=[5, 8, 13, 16, 18],
        age_steps=2,
        horizon_steps=14,
    )["specialist"]
    assert event["parameters"]["incidence"] == pytest.approx(3 / 5)
    # The numerical comparison is done on the microsecond grid. Do not present
    # [2 days, 16 days) as [2, 1382400000000) steps in the public explanation.
    assert str(16 * 86_400_000_000) not in event["rationale"], event["rationale"]


def _preview_index(db, days):
    class PreviewIndex(Index):
        def request(self, url, params=None):
            response = super().request(url, params)
            data = response.json()
            for day in days:
                at = START + day * DAY
                if at > db.clock():
                    continue
                version = f"2.0.0rc{day}"
                filename = f"transformers-{version}.tar.gz"
                preview = dict(
                    data["releases"]["1.0.0"][0],
                    filename=filename,
                    url=f"https://files.pythonhosted.org/packages/{filename}",
                    upload_time_iso_8601=iso(at),
                    digests={"sha256": sha(filename.encode())},
                )
                data["releases"][version] = [preview]
            return replace(response, data=dumps(data).encode())

    return PreviewIndex(db)


@pytest.mark.parametrize(
    "days", [(1,), (4,), (1, 4)], ids=["known-only", "future-only", "known-and-repeated"]
)
def test_first_half_condition_already_true_at_freeze_cannot_be_rescued_by_a_second_hit(db, days):
    from predictor.nextgen import hypothesis_review

    feeds = _preview_index(db, days)
    qid, rule = _enroll(db, feeds)
    db.clock = lambda: START + 2 * DAY
    feeds.server_at = db.clock()
    frozen = forecasting.issue(db, qid, feeds=feeds, client=ScriptedStudy())
    assert frozen["strict_blind"] and frozen["decision"] == "forecast"
    with db.tx() as t:
        title = t.scalar("SELECT title FROM hypotheses WHERE title LIKE '观察期前半段%'")
    assert title == "观察期前半段该项目在 PyPI 出现新的预发布制品"
    db.clock = lambda: rule.window_start + 7 * DAY
    feeds.server_at = db.clock()
    counts = hypothesis_review.review(db, feeds=feeds)
    if 1 in days:
        assert counts["supported"] == counts["refuted"] == 0, counts
    else:
        assert counts["supported"] == counts["refuted"] == 1, counts
    assert db.integrity()["scores"] == 0


@pytest.mark.parametrize("widen", [False, True], ids=["structured-slate", "screened-rival"])
def test_discovery_tracks_the_whole_candidate_set_when_freezing_blind_status(
    db, monkeypatch, widen
):
    from predictor.nextgen import radar

    class PickFirst(ScriptedStudy):
        def ask(self, purpose, prompt, payload, **kwargs):
            assert purpose == "discover"
            assert len(payload["open_targets"]) == 1 + int(widen)
            assert set(payload["open_targets"]) == set(payload["past_context_only"])
            return dict(choice="1", value="版本规划", risk="发布延期", research="核对发行目录")

    class TwoProjects(Index):
        def fetch(self, name, *, end=None):
            assert name in ("tech:vllm", "tech:second-project")
            return Index(db, name.split(":")[1]).fetch(name)

    feeds = TwoProjects(db)
    first = contracts.live_proposal(db, feeds.fetch("tech:vllm"))
    alternate = dict(adapter="tech:second-project", reason="公开目录候选", evidence_ids=[])
    monkeypatch.setattr(discovery, "_candidates", lambda *args: ([first], []))
    monkeypatch.setattr(discovery, "search", lambda *args, **kwargs: [])
    monkeypatch.setattr(radar, "suggestions", lambda *args, **kwargs: [alternate])
    chosen = discovery.discover(db, "tech", feeds=feeds, client=PickFirst(), widen=widen)
    qid = chosen["question_id"]
    q, _, _ = events.question(db, qid)
    assert q["adapter"] == "tech:vllm" and q["cohort"] == "autonomous"
    issued = forecasting.issue(db, qid, feeds=feeds, client=ScriptedStudy())
    assert issued["decision"] == "forecast"
    assert issued["strict_blind"] is (not widen)


@pytest.mark.parametrize("kind", ["identical", "later-disclosure", "conflict", "reversed-conflict"])
def test_sec_revenue_cannot_depend_on_order_of_conflicting_same_filing_facts(db, kind):
    from predictor.nextgen import reading

    cik = "0000000999"
    tag = "RevenueFromContractWithCustomerExcludingAssessedTax"
    fact = dict(
        start="2026-07-01",
        end="2026-09-30",
        filed="2026-11-03",
        form="10-Q",
        accn="0000000999-26-000081",
        val=1000000,
    )
    second = dict(fact, val=1000000 if kind == "identical" else 1100000)
    if kind == "later-disclosure":
        second.update(filed="2026-11-12", accn="0000000999-26-000082")
    entries = [second, fact] if kind == "reversed-conflict" else [fact, second]
    feeds = Feeds(db, settings=object())

    def snapshot(url, params=None):
        if "companyconcept" in url:
            assert url.endswith(f"CIK{cik}/us-gaap/{tag}.json")
            raw = dict(cik=int(cik), tag=tag, taxonomy="us-gaap", units={"USD": entries})
        else:
            assert url.endswith(f"/CIK{cik}.json")
            raw = dict(
                cik=int(cik),
                name="Example Inc",
                filings={
                    "recent": dict(
                        form=["8-K"],
                        items=["2.02"],
                        acceptanceDateTime=[iso(START - 45 * DAY)],
                        accessionNumber=["0000000999-26-000080"],
                    )
                },
            )
        return Response(url, dumps(raw).encode(), db.clock(), db.clock())

    feeds.request = snapshot
    company = feeds.fetch(f"corporate:{cik}:2.02")
    if kind.endswith("conflict"):
        try:
            _, data = reading.document(feeds, company, "document:revenue")
        except DataError:
            return
        pytest.fail(f"Same accession and period have contradictory amounts: {data['rows']!r}")
    else:
        _, data = reading.document(feeds, company, "document:revenue")
        assert len(data["rows"]) == 1
        assert data["rows"][0]["value"] == str(second["val"])
        assert data["rows"][0]["accession"] == second["accn"]


@pytest.mark.parametrize(
    "inherits", [False, True], ids=["fresh-statistical-update", "used-prior-hypothesis"]
)
def test_withdrawn_blind_origin_cannot_leave_a_dependent_hypothesis_in_the_test_set(db, inherits):
    feeds = Index(db)
    qid, rule = _enroll(db, feeds)
    first = forecasting.issue(db, qid, feeds=feeds, client=ScriptedStudy())
    assert first["strict_blind"]
    with db.tx() as t:
        origin = {r["id"] for r in t.all("SELECT id FROM hypotheses WHERE question_id=?", [qid])}
    assert origin
    db.clock = lambda: START + 2 * DAY
    feeds.server_at = db.clock()
    second = ScriptedStudy() if inherits else SimpleNamespace(enabled=False, calls=[], history=[])
    later = forecasting.issue(db, qid, feeds=feeds, client=second)
    assert later["strict_blind"] and later["decision"] == "forecast"
    linked = [r["id"] for r in second.history if r["id"] in origin]
    assert bool(linked) is inherits
    db.clock = lambda: rule.window_end + 3 * DAY
    feeds.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    before = science.report(db, "benchmark", "7d")
    assert before["primary_rows"][0]["group_id"] == later["freeze_id"]
    assert before["primary"]["paired"]["n"] == 1
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id="withdraw-origin",
            kind="blind_exclusion",
            created_at=db.now(),
            detail=dumps({"freeze_id": first["freeze_id"], "reason": "原研究使用了市场信息"}),
        )
    strict = science.report(db, "benchmark", "7d")
    assert strict["primary"]["paired"]["n"] == int(not inherits), (linked, strict["primary_rows"])
    service = science.report(db, "benchmark", "7d", strict=False)
    assert service["primary_rows"][0]["group_id"] == later["freeze_id"]


@pytest.mark.parametrize("case", ["complete", "missing-clock", "future-server"])
def test_supplemental_imports_replay_requires_a_coherent_publication_receipt(
    tmp_path, monkeypatch, case
):
    from predictor.nextgen import additional_replay

    # Never invoke the network collector, and never read the default replay directory.
    monkeypatch.setattr(additional_replay, "ROOT", tmp_path)
    db = _review_ledger(tmp_path / "scratch")
    receipts = []
    _, feed = _weekly_imports(db, monkeypatch, captured=receipts)
    assert {r["url"] for r in receipts} == {transport.WORKBOOK, transport.TABLE, transport.CLOCK}
    if case == "missing-clock":
        receipts = [r for r in receipts if r["url"] != transport.CLOCK]
    if case == "future-server":
        for r in receipts:
            if r["url"] == transport.CLOCK:
                r["server_at"] = iso(db.clock() + DAY)
    saved = json.loads(dumps(dict(feed=asdict(feed), receipts=receipts)))
    if case == "complete":
        loaded = additional_replay._load_feed(transport.IMPORTS, saved)
        assert loaded.rows == feed.rows and loaded.fetched_at == feed.fetched_at
    else:
        with pytest.raises(DataError):
            additional_replay._load_feed(transport.IMPORTS, saved)


@pytest.mark.parametrize(
    "target",
    ["2025-12-12", "2025-12-26", "2024-12-27", "2023-11-10"],
    ids=["regular-week", "delayed-input", "same-day-input", "simultaneous-release"],
)
def test_crude_inventory_replay_and_supplement_agree_on_pre_release_inputs(db, target):
    from predictor.nextgen import additional_replay

    # The Dec 19, 2025 stock was public only on Dec 29. It cannot be a lag on Dec 26.
    end = date.fromisoformat(target)
    rows = []
    for i in range(105):
        period = str(end - (104 - i) * 7 * DAY)
        rows.append(dict(period=period, at=iso(_day(period)), value=405000 + (i * 173) % 3100))
    source = "https://ir.eia.gov/wpsr/psw00."
    title = "美国商业原油库存（不含战略储备）"
    feeds = Feeds(db, settings=object())
    docs = [
        feeds.facts(
            Response(source + ext, dumps(rows).encode(), START, START),
            title=title,
            summary="双表交叉核对库存",
            payload=rows,
        )
        for ext in ("json", "csv")
    ]
    feed = Feed(
        expansion.CRUDE,
        "supply",
        events.Identity("eia", "WCESTUS1", title),
        title,
        "WCESTUS1",
        "千桶",
        source + "json",
        rows,
        docs,
        START,
    )
    raw = list(expansion.replay(feed))
    supplement = additional_replay._samples(feed)

    for path, records in (("supplement", supplement), ("adapter", raw)):
        summary = replay.summarize(records)
        if target == "2025-12-12":
            assert summary["paired"] == summary["labels"] == 1
            continue
        if target == "2023-11-10":
            # Both WPSR weeks were published on Nov 15. No positive lead exists.
            assert summary["paired"] == summary["labels"] == 0, (path, summary)
            assert all(summary[arm]["service_brier"] is None for arm in replay.ARMS)
            continue
        available = _day("2025-12-30" if target == "2025-12-26" else "2024-12-28")
        # Keep the original facts for audit. Neither paired scores nor the
        # 0.5 service fallback may credit a forecast built on a future input.
        for record in records:
            if datetime.fromisoformat(record["cutoff_at"]) < available:
                scored = replay.summarize([record])
                assert scored["paired"] == scored["labels"] == 0, (
                    path,
                    record["cutoff_at"],
                    record["rule"]["period"],
                    scored["paired"],
                    scored["labels"],
                )
                assert all(scored[arm]["service_brier"] is None for arm in replay.ARMS)
        assert summary["paired"] == 0 or all(
            datetime.fromisoformat(r["cutoff_at"]) >= available for r in records
        )


def test_withdrawing_a_blind_origin_also_invalidates_downstream_driver_verification(db):
    from predictor.nextgen import hypothesis_review

    feeds = _preview_index(db, (4,))
    qid, rule = _enroll(db, feeds)
    first = forecasting.issue(db, qid, feeds=feeds, client=ScriptedStudy())
    db.clock = lambda: START + 2 * DAY
    feeds.server_at = db.clock()
    client = ScriptedStudy()
    second = forecasting.issue(db, qid, feeds=feeds, client=client)
    assert client.history and second["strict_blind"]
    reviewed_at = rule.window_start + 7 * DAY
    db.clock = lambda: reviewed_at
    feeds.server_at = db.clock()
    assert hypothesis_review.review(db, feeds=feeds)["supported"] == 2
    with db.tx() as t:
        hid = t.scalar(
            "SELECT h.id FROM hypotheses h JOIN freezes b ON b.research_id=h.research_id "
            "WHERE b.id=? AND h.title LIKE '观察期前半段%'",
            [second["freeze_id"]],
        )
        assert hypothesis_review.verified_status(t, hid, reviewed_at)["status"] == "supported"
    db.clock = lambda: reviewed_at + DAY
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id="withdraw-earlier",
            kind="blind_exclusion",
            created_at=db.now(),
            detail=dumps(dict(freeze_id=first["freeze_id"], reason="独立性已撤销")),
        )
    with db.tx() as t:
        assert second["freeze_id"] in t.dependent_freezes(db.now())
        assert hypothesis_review.verified_status(t, hid, reviewed_at)["status"] == "supported"
        current = hypothesis_review.verified_status(t, hid, db.now())
        assert current is None or current["status"] not in {"supported", "refuted"}, current


@pytest.mark.parametrize(
    "read_previews", [False, True], ids=["primary-only", "supplemental-preview"]
)
def test_preview_document_before_enrollment_does_not_block_verifying_a_new_distribution(
    db, read_previews
):
    from predictor.nextgen import hypothesis_review

    class PreviewResearch(ScriptedStudy):
        def ask(self, purpose, prompt, payload, **kwargs):
            result = super().ask(purpose, prompt, payload, **kwargs)
            if purpose == "plan" and read_previews and payload["round"] == 1:
                assert "document:previews" in payload["options"]
                result["next"] = "document:previews"
            if purpose == "synthesis" and read_previews:
                assert payload["evidence"]["B"]["rows"][-1]["version"] == "2.0.0rc0"
            return result

    feeds = _preview_index(db, (0, 4))
    qid, rule = _enroll(db, feeds)
    db.clock = lambda: START + 2 * DAY
    feeds.server_at = db.clock()
    issued = forecasting.issue(db, qid, feeds=feeds, client=PreviewResearch())
    assert issued["strict_blind"] and issued["decision"] == "forecast"
    db.clock = lambda: rule.window_start + 7 * DAY
    feeds.server_at = db.clock()
    counts = hypothesis_review.review(db, feeds=feeds)
    assert (counts["supported"], counts["refuted"], counts["uncertain"]) == (1, 1, 0), counts
