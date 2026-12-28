"""冻结规则、时间点、独立判定和逻辑冲突的离线回归。"""

import operator
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from itertools import product

import pytest
from pydantic import ValidationError

from predictor.nextgen.rules import Observation, Resolution, Rule, check_pair, resolve

END = datetime(2026, 12, 1, tzinfo=UTC)
START = END - timedelta(days=30)
NOW = END + timedelta(days=10)
SOURCE = "https://www.bls.gov/news.release/cpi.htm"
BASE = dict(
    subject="CPI-U",
    metric="all_items_sa_mom",
    measurement="first_release",
    unit="%",
    window_start=START,
    window_end=END,
    region="US",
    period="2026-11",
    source=SOURCE,
)


def rule(**kw) -> Rule:
    return Rule(
        **{**BASE, "claim": "美国 CPI 环比至少 0.3%", "operator": "ge", "threshold": "0.3", **kw}
    )


def obs(**kw) -> Observation:
    return Observation(
        **{
            **BASE,
            "evidence_id": "r1",
            "version": "first_release",
            "value": "0.3",
            "published_at": END,
            "available_at": END,
            "retrieved_at": END,
            **kw,
        }
    )


def event(**kw) -> Rule:
    return rule(measurement="event", operator="occurs", threshold=None, **kw)


def test_rule_json_roundtrip_is_immutable_and_replayable():
    original = rule(timezone="America/New_York", exceptions=["撤回"])
    frozen = Rule.model_validate_json(original.model_dump_json())
    assert frozen == original and frozen.exceptions == ("撤回",)
    with pytest.raises(ValidationError):
        frozen.threshold = Decimal(1)
    with pytest.raises(ValidationError):
        rule(llm_outcome=1)
    assert resolve(frozen, [obs()], now=NOW).status == "pending"
    record = obs(exceptions_checked=True)
    again = Observation.model_validate_json(record.model_dump_json())
    assert resolve(frozen, [again], now=NOW).status == "verified"


@pytest.mark.parametrize(
    "fields",
    [
        {"subject": "  "},
        {"claim": ""},
        {"unit": "usd "},
        {"metric": "\n"},
        {"timezone": "Earth/Nowhere"},
        {"window_start": END},
        {"window_start": START.replace(tzinfo=None)},
        {"window_end": "2026-12-01"},
        {"window_end": END.astimezone(timezone(timedelta(hours=8)))},
        {"threshold": True},
        {"threshold": None},
        {"threshold": "NaN"},
        {"threshold": float("inf")},
        {"threshold": "1e9999"},
        {"threshold": "0.35", "precision": 1},
        {"precision": True},
        {"operator": "occurs"},
        {"measurement": "event"},
        {"operator": "maybe"},
        {"operator": "eq", "measurement": "touch"},
        {"delay_policy": "negative"},
        {"cancel_policy": "negative"},
        {"revision_policy": "latest"},
        {"revision_policy": "final"},
        {"version": "revised"},
        {"measurement": "close", "revision_policy": "exact"},
        {"exclusive_group": "g"},
        {"event_id": "x", "implies": ["x"]},
    ],
)
def test_reject_invalid_rule(fields):
    with pytest.raises(ValidationError):
        rule(**fields)


@pytest.mark.parametrize(
    "source",
    [
        "llm",
        "http://www.bls.gov/report",
        "https://user@www.bls.gov/report",
        "https://www.bls.gov:444/report",
        "https://www.bls.gov/report#snapshot",
        "https://www.bls.gov/report?api_key=dummy",
        "https://localhost/secret",
        "https://127.0.0.1",
        "https://www.bls.gov\\@example.org",
        "https://foo.local",
        "https://gamma-api.polymarket.com",
        "https://kalshi.com/markets",
        "https://sub.metaculus.com/",
        "https://exam ple.org",
    ],
)
def test_ineligible_source(source):
    with pytest.raises(ValidationError):
        rule(source=source)
    with pytest.raises(ValidationError):
        obs(source=source)


@pytest.mark.parametrize(
    "fields",
    [
        {"published_at": NOW},
        {"available_at": NOW},
        {"retrieved_at": START},
        {"observed_at": NOW},
        {"published_at": "2026-12-01T13:00:00"},
        {"evidence_id": ""},
        {"value": "NaN"},
        {"value": None},
        {"value": True},
        {"value": "true"},
        {"value": float("-inf")},
        {"value": 1, "measurement": "event"},
        {"kind": "cancelled"},
        {"measurement": "touch"},
        {"statistic": "high"},
        {"complete": "true"},
        {"confidence": 1.0},
        {"version": ""},
    ],
)
def test_bad_observation(fields):
    with pytest.raises(ValidationError):
        obs(**fields)


@pytest.mark.parametrize(
    ("op", "expected"), [("ge", 1), ("gt", 0), ("le", 1), ("lt", 0), ("eq", 1)]
)
def test_decimal_threshold_equality(op, expected):
    r = rule(operator=op, threshold="0.300000000000000000000000000001")
    a = obs(value="0.300000000000000000000000000001")
    b = obs(value="0.3000000000000000000000000000010", evidence_id="a")
    outcome = resolve(r, [b, a, a], now=END)
    assert outcome.status == "verified" and outcome.outcome == expected
    assert outcome.evidence_ids == ("a", "r1")
    assert resolve(r, iter([a, b]), now=END) == outcome


@pytest.mark.parametrize(
    "fields",
    [
        {"subject": "CPI-W"},
        {"metric": "core"},
        {"unit": "bp"},
        {"region": "CN"},
        {"window_start": START + timedelta(seconds=1)},
        {"window_end": END - timedelta(seconds=1)},
        {"period": "2026-12"},
        {"measurement": "close"},
        {"version": "revised"},
        {"retrieved_at": NOW + timedelta(microseconds=1)},
        {"event_id": "different"},
    ],
)
def test_different_target_and_future_observations_never_enter_verdict(fields):
    stale = obs(evidence_id="other", value=1, **fields)
    missing = resolve(rule(), [stale], now=NOW)
    assert missing.status == "pending" and missing.evidence_ids == () and missing.outcome is None
    assert resolve(rule(), [stale, obs()], now=NOW).evidence_ids == ("r1",)


def test_no_peeking_and_no_raw_model_output():
    assert resolve(rule(), [obs()], now=END - timedelta(microseconds=1)).status == "pending"
    assert resolve(rule(), [obs(published_at=START)], now=NOW).status == "pending"
    assert resolve(rule(), [], now=NOW).status == "pending"
    with pytest.raises(ValueError):
        resolve(rule(), [], now=NOW.replace(tzinfo=None))
    with pytest.raises(TypeError):
        resolve(rule(), [obs().model_dump()], now=NOW)
    # Pydantic 的 model_copy(update=...) 默认不会检查更新值。
    with pytest.raises(ValidationError):
        resolve(rule(), [obs().model_copy(update={"value": True})], now=NOW)
    with pytest.raises(ValidationError):
        resolve(rule().model_copy(update={"threshold": None}), [obs()], now=NOW)


def test_wrong_source_and_conflicts_go_to_review_even_when_votes_agree():
    for bad in (
        obs(evidence_id="other", source=SOURCE + "?other=1"),
        obs(evidence_id="other", value="0.4"),
        obs(evidence_id="other", value="-0.4"),
        obs(evidence_id="other", value=None, kind="cancelled"),
        obs(evidence_id="other", value=None, kind="exception"),
    ):
        result = resolve(rule(), [obs(), bad], now=NOW)
        assert result.status == "review" and result.outcome is None
        assert result.evidence_ids == ("other", "r1")
    result = resolve(rule(), [obs(), obs(value="0.4")], now=NOW)
    assert result.status == "review" and result.evidence_ids == ("r1",)


def test_frozen_version_never_replaced_by_revision():
    a = obs(measurement="value", version="v1", value=7)
    b = obs(measurement="value", version="v2", value=0, evidence_id="r2")
    r = rule(measurement="value", revision_policy="exact", version="v2")
    assert resolve(r, [a, b], now=NOW).outcome == 0
    assert resolve(r, [a], now=NOW).status == "pending"
    final = rule(measurement="value", revision_policy="final")
    assert resolve(final, [b], now=NOW).status == "pending"
    assert resolve(final, [obs(measurement="value", version="final")], now=NOW).outcome == 1


def test_delay_waits_for_release_and_cancellation_never_means_no():
    delay = obs(kind="delayed", value=None, published_at=START, evidence_id="notice")
    cancel = obs(kind="cancelled", value=None)
    for policy in ("review", "void"):
        assert resolve(rule(delay_policy=policy), [delay], now=NOW).status == policy
        assert resolve(rule(cancel_policy=policy), [cancel], now=NOW).status == policy
    assert resolve(rule(), [cancel], now=NOW).outcome is None
    assert resolve(rule(), [delay], now=NOW).status == "pending"
    assert resolve(rule(), [delay, obs()], now=NOW).outcome == 1
    late = obs(kind="delayed", value=None, published_at=NOW, available_at=NOW, retrieved_at=NOW)
    assert resolve(rule(), [late, obs()], now=NOW).status == "review"


def test_event_requires_positive_occurrence_or_full_negative_coverage():
    positive = obs(measurement="event", value=True, observed_at=START, published_at=START)
    assert resolve(event(), [positive], now=END).outcome == 1
    assert resolve(event(), [positive], now=START).status == "pending"
    for timestamp in (None, START - timedelta(microseconds=1), END):
        record = obs(measurement="event", value=True, observed_at=timestamp)
        assert resolve(event(), [record], now=END).status == "pending"
    for complete in (True, False):
        negative = obs(measurement="event", value=False, complete=complete)
        assert resolve(event(), [negative], now=END).outcome == (0 if complete else None)
    premature = obs(measurement="event", value=False, complete=True, published_at=START)
    assert resolve(event(), [premature], now=END).status == "pending"


def test_close_settlement_and_touch_cannot_be_swapped():
    high = obs(measurement="touch", value=5, statistic="high", complete=True)
    low = obs(measurement="touch", value=-2, statistic="low", complete=True)
    close = obs(measurement="close", value="0.1", observed_at=END)
    settle = obs(measurement="settlement", value="0.4")
    records = [close, settle, high, low]
    assert resolve(rule(measurement="close"), records, now=END).outcome == 0
    assert resolve(rule(measurement="settlement"), records, now=END).outcome == 1
    assert resolve(rule(measurement="touch"), records, now=END).outcome == 1
    down = rule(measurement="touch", operator="le")
    assert resolve(down, records, now=END).outcome == 1
    assert resolve(down, [high], now=END).status == "pending"
    assert resolve(down, [low.model_copy(update={"complete": False})], now=END).status == "pending"
    intraday = obs(measurement="close", value=8, observed_at=START)
    assert resolve(rule(measurement="close"), [intraday], now=END).status == "pending"
    assert resolve(rule(precision=1), [obs(value="0.301")], now=END).status == "pending"
    assert resolve(rule(precision=1), [obs(value="0.300")], now=END).outcome == 1


def test_only_verified_can_have_outcomes():
    for status in ("void", "pending", "review"):
        with pytest.raises(ValidationError):
            Resolution(status=status, outcome=0, reason="错误", evidence_ids=("r1",))
    with pytest.raises(ValidationError):
        Resolution(status="verified", outcome=1, reason="无证据")
    for bad in (True, False, 1.0):
        with pytest.raises(ValidationError):
            Resolution(status="verified", outcome=bad, reason="非整数", evidence_ids=("id",))


def test_bls_historical_vintage_crosses_threshold_without_changing_first_release():
    """BLS 两份公告的真实数据。构造回放时钟，不把回放当成当时采集的证据。"""
    base = "https://www.bls.gov/news.release/archives/empsit_"
    period = dict(
        subject="US-BLS-CES",
        metric="total_nonfarm_mom_sa",
        unit="jobs",
        period="2023-12",
        region="US",
        measurement="first_release",
        window_start="2023-12-01T05:00:00Z",
        window_end="2024-01-01T05:00:00Z",
    )
    r = Rule(
        **period,
        source=base + "01052024.htm",
        claim="2023 年 12 月美国非农就业月增初值至少 25 万",
        timezone="America/New_York",
        operator="ge",
        threshold=250000,
    )
    first = Observation(
        **period,
        source=r.source,
        version="first_release",
        value=216000,
        evidence_id="USDL-24-0006",
        published_at="2024-01-05T13:30:00Z",
        available_at=NOW,
        retrieved_at=NOW,
    )
    revision = Observation(
        **period,
        source=base + "02022024.htm",
        version="revision",
        value=333000,
        evidence_id="BLS-2024-02-02",
        published_at="2024-02-02T13:30:00Z",
        available_at=NOW,
        retrieved_at=NOW,
    )
    assert resolve(r, [revision], now=NOW).status == "pending"
    result = resolve(r, [revision, first], now=NOW)
    assert result.outcome == 0 and result.evidence_ids == ("USDL-24-0006",)


def test_all_scalar_pair_checks_match_independent_finite_domain():
    ops = {
        "gt": operator.gt,
        "ge": operator.ge,
        "lt": operator.lt,
        "le": operator.le,
        "eq": operator.eq,
    }
    rules = [rule(operator=op, threshold=t) for op, t in product(ops, (-2, 0, 2))]
    for a, b in product(rules, repeat=2):
        for x, y in product((0, 1), repeat=2):
            possible = any(
                ops[a.operator](n, a.threshold) == x and ops[b.operator](n, b.threshold) == y
                for n in range(-3, 4)
            )
            assert (check_pair(a, x, b, y) is None) == possible


def test_pair_check_distinguishes_closing_price_and_any_touch():
    short = dict(window_start=START + timedelta(hours=1), threshold=10)
    for kind in ("close", "touch"):
        a = rule(measurement=kind, **short)
        b = rule(measurement=kind, threshold=5)
        assert bool(check_pair(a, 1, b, 0)) == (kind == "touch")
        assert check_pair(a, 0, b, 1) is None
        assert check_pair(a, 1, b, 0) == check_pair(b, 0, a, 1)
    up = rule(measurement="touch", operator="ge")
    down = rule(measurement="touch", operator="lt")
    assert check_pair(up, 1, down, 1) is None
    assert check_pair(up, 0, down, 0)
    assert check_pair(up, None, down, 0) is None


def test_decimal_grid_makes_adjacent_strict_inequalities_exclusive():
    a = rule(operator="gt", threshold="1.00", precision=2)
    b = rule(operator="lt", threshold="1.01", precision=2)
    c = rule(operator="lt", threshold="1.02", precision=2)
    assert check_pair(a, 1, b, 1) and check_pair(b, 1, a, 1)
    assert check_pair(a, 1, c, 1) is None
    assert (
        check_pair(
            rule(operator="gt", threshold="1.00"), 1, rule(operator="lt", threshold="1.01"), 1
        )
        is None
    )


def test_explicit_and_implicit_event_relationships():
    win = event(event_id="won", exclusive_group="match", implies=("qualified",))
    lose = event(event_id="lost", exclusive_group="match")
    qualified = event(event_id="qualified", metric="qualify")
    assert "互斥" in check_pair(win, 1, lose, 1)
    assert check_pair(win, 1, lose, 0) is None
    assert "包含" in check_pair(qualified, 0, win, 1)
    assert "重复" in check_pair(win, 1, win, 0)
    later = event(event_id="won", window_end=NOW)
    assert check_pair(win, 1, later, 0)
    assert check_pair(win, 0, later, 1) is None
    for key in ("subject", "period", "region", "unit", "metric"):
        assert check_pair(win, 1, event(event_id="won", **{key: "other"}), 0) is None
    with pytest.raises(ValueError):
        check_pair(win, 2, lose, 0)
