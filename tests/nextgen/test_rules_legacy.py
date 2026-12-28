"""真实旧库接口仅使用内存库，Gamma 与 V2 使用 MockTransport。"""

import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from predictor.data.polymarket_source import (
    SettlementFeed,
    binary_payout,
    parse_market_resolution,
    select_candidates,
)
from predictor.data.storage import Storage
from predictor.resolution import auto_resolve, llm_resolver, registry
from predictor.resolution.llm_resolver import LLMAdvice, LLMResolver
from predictor.resolution.market_resolver import MarketResolver
from predictor.timeutil import CN_TZ
from scripts import pm_resolve

NOW = datetime(2026, 12, 20, tzinfo=UTC)
CONDITION = "0x" + "ab" * 32


def market(**kw):
    return {
        "id": "123",
        "closed": True,
        "acceptingOrders": False,
        "active": True,
        "umaResolutionStatus": "resolved",
        "umaResolutionStatuses": '["proposed"]',
        "conditionId": CONDITION,
        "clobTokenIds": '["100", "101"]',
        "outcomes": '["Yes", "No"]',
        "outcomePrices": '["1", "0"]',
        **kw,
    }


def tokens(**first):
    return [
        {
            "token_id": "100",
            "condition_id": CONDITION,
            "closed": True,
            "resolved": True,
            "outcome_index": 0,
            "outcome": "Yes",
            "final_price": 1.0,
            **first,
        },
        {
            "token_id": "101",
            "condition_id": CONDITION,
            "closed": True,
            "resolved": True,
            "outcome_index": 1,
            "outcome": "No",
            "final_price": 0.0,
        },
    ]


@pytest.mark.parametrize(
    ("prices", "labels", "expected"),
    [
        ('["1","0"]', '["Yes","No"]', True),
        ('["0","1"]', ["YES", "no"], False),
        (["1.0", "0.00"], ["No", "Yes"], False),
        ("[0,1]", ["No", "Yes"], True),
        (["0.5", "0.5"], ["Yes", "No"], None),
        ("[0.9999999999999999999999999,0]", ["Yes", "No"], None),
        ([False, True], ["Yes", "No"], None),
        ([float("nan"), 1], ["Yes", "No"], None),
        (["1", "0"], ["Up", "Down"], None),
        (["1", "0"], ["Yes", "Yes"], None),
        (["1", "0"], [], None),
        (["1", "0"], None, None),
        ([1, 0, 0], ["Yes", "No"], None),
        ("not-json", ["Yes", "No"], None),
    ],
)
def test_binary_direction(prices, labels, expected):
    assert binary_payout(prices, labels) is expected


@pytest.mark.parametrize(
    "fields",
    [
        {"closed": False},
        {"closed": "true"},
        {"acceptingOrders": True},
        {"id": "321"},
        {"umaResolutionStatus": "proposed"},
        {"umaResolutionStatus": "disputed"},
        {"invalid": True},
        {"cancelled": True},
        {"disputed": True},
        {"outcomes": None},
        {"outcomes": ["No", "Yes"]},
        {"conditionId": "0x0"},
        {"clobTokenIds": '["101","100"]'},
        {"outcomePrices": [0, 1]},
    ],
)
def test_unfinalized_wrong_or_contradictory_gamma_never_wins(fields):
    assert parse_market_resolution(market(**fields), "123", tokens()) is None


@pytest.mark.parametrize(
    "bad_tokens",
    [
        [],
        tokens()[:1],
        tokens() * 2,
        tokens(token_id="101"),
        tokens(condition_id="other"),
        tokens(outcome_index=1),
        tokens(outcome_index=False),
        tokens(resolved=False),
        tokens(closed=False),
        tokens(final_price=0),
        tokens(outcome="No"),
        tokens(final_price=None),
    ],
)
def test_missing_conflicting_or_duplicate_settlements_go_unresolved(bad_tokens):
    assert parse_market_resolution(market(), "123", bad_tokens) is None


def test_newer_market_without_uma_field_still_requires_settled_tokens():
    no_uma = market(umaResolutionStatus=None)
    assert parse_market_resolution(no_uma, "123") is None
    assert parse_market_resolution(no_uma, "123", tokens()[::-1]) is True
    assert parse_market_resolution(market(), "123", tokens()) is True


def test_candidate_requires_explicit_open_yes_no_valid_date_and_volume_no_input_mutation():
    good = {
        "id": "1",
        "question": "Will the action occur?",
        "volume": 9999,
        "closed": False,
        "endDate": (NOW + timedelta(days=14, minutes=30)).isoformat(),
        "outcomes": '["No","Yes"]',
        "events": [],
    }
    for bad in (
        {"outcomes": ["A", "B"]},
        {"umaResolutionStatus": "resolved"},
        {"closed": None},
        {"active": False},
        {"endDate": NOW.isoformat()},
        {"endDate": "2026-12-30"},
        {"volume": "inf"},
        {"volume": "nan"},
    ):
        assert select_candidates([{**good, **bad}], now=NOW) == []
    assert [c.market_id for c in select_candidates([good], now=NOW)] == ["1"]
    assert "_norm_key" not in good
    thresholds = [
        {**good, "id": str(price), "question": f"Will the price exceed ${price} in 2027?"}
        for price in (2026, 2027, 5000, 5500)
    ]
    assert len(select_candidates(thresholds, now=NOW)) == 4


def _old_time(t):
    # 旧 DuckDB TIMESTAMP 按北京墙钟保存。
    return t.astimezone(CN_TZ).replace(tzinfo=None)


@pytest.fixture
def db():
    st = Storage(":memory:")
    st.create_schema()
    try:
        yield st
    finally:
        st.close()


def _add(st, mid):
    return st.add_question(
        "历史市场题",
        _old_time(NOW - timedelta(days=12)),
        resolution_spec={"source": "polymarket", "market_id": mid},
    )


def test_pm_round_rejects_bare_prices_and_never_calls_llm_even_after_grace(db, monkeypatch):
    one, two, three = [_add(db, mid) for mid in ("123", "456", "789")]
    monkeypatch.setattr(pm_resolve, "LLMClient", lambda **k: pytest.fail("禁止调用模型"))
    calls = []

    def reply(req):
        calls.append(req.url.path)
        if req.url.path == "/markets/456":
            return httpx.Response(200, json={"outcomePrices": [1, 0]})
        if req.url.path == "/markets/789":
            return httpx.Response(200, json=market(id="789", closed=False))
        if req.url.path == "/markets/123":
            return httpx.Response(200, json=market())
        assert req.url.path == "/v2/tokens" and req.url.params["token_id"] == "100,101"
        return httpx.Response(200, json={"data": tokens()})

    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        feed = SettlementFeed(http)
        assert pm_resolve._run(db, dry_run=True, now=NOW, feed=feed) == 0
        assert db.get_question(one).outcome is None
        for _ in range(2):
            assert pm_resolve._run(db, dry_run=False, now=NOW, feed=feed) == 0
        assert feed.outcome("../123") is None
        assert feed.outcome("") is None
    assert calls.count("/markets/123") == 2
    assert calls.count("/v2/tokens") == 2
    assert db.get_question(one).outcome is True
    assert db.get_question(two).outcome is db.get_question(three).outcome is None


def test_failed_pm_read_returns_nonzero_and_continues(db):
    first = _add(db, "456")
    second = _add(db, "123")

    def reply(req):
        if req.url.path == "/markets/456":
            raise httpx.ReadTimeout("timeout")
        if req.url.path == "/markets/123":
            return httpx.Response(200, json=market())
        return httpx.Response(200, json={"data": tokens()})

    with httpx.Client(transport=httpx.MockTransport(reply)) as http:
        assert pm_resolve._run(db, dry_run=False, now=NOW, feed=SettlementFeed(http)) == 1
    assert db.get_question(first).outcome is None
    assert db.get_question(second).outcome is True


def test_pm_round_does_not_overwrite_interleaved_resolution(db, monkeypatch):
    qid = _add(db, "123")

    def settle_elsewhere(*a):
        db.resolve_question(qid, False, "review")
        return True

    monkeypatch.setattr(pm_resolve, "market_outcome", settle_elsewhere)
    assert pm_resolve._run(db, dry_run=False, now=NOW, feed=None) == 0
    assert db.get_question(qid).outcome is False


@pytest.mark.parametrize(
    "source", ["llm_websearch", "llm fallback (llm_websearch)", "polymarket gamma"]
)
def test_new_a_result_cannot_retrain_legacy_llm_or_market_labels(db, source, monkeypatch):
    then = _old_time(NOW)
    old = db.add_question("历史未核验", then)
    db.resolve_question(old, True, source)
    fresh = db.add_question("行情题", then, resolution_spec={"class": "A"})
    resolver = SimpleNamespace(resolve=lambda *a: (False, "sina"))
    monkeypatch.setattr(auto_resolve, "get_resolver", lambda *a: resolver)
    monkeypatch.setattr(
        auto_resolve, "refresh_from_storage", lambda *a: pytest.fail("旧记录不应进入重训")
    )
    assert auto_resolve.auto_resolve(db, then)["resolved"] == 1
    assert db.get_question(fresh).outcome is False
    assert (
        db._conn.execute(
            "SELECT COUNT(*) FROM evolution_log WHERE event_type='calibrator_refresh_skipped'"
        ).fetchone()[0]
        == 1
    )


def test_real_pm_dry_run_is_read_only_and_cannot_create_db(tmp_path, monkeypatch):
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(sys, "argv", ["pm_resolve", "--db", str(missing), "--dry-run"])
    assert pm_resolve.main() == 1 and not missing.exists()
    st = Storage(str(missing))
    st.create_schema()
    st.close()
    before = missing.read_bytes()
    assert pm_resolve.main() == 0
    assert missing.read_bytes() == before


def test_llm_advice_cannot_write_in_registry_or_wrapped_path(db, monkeypatch):
    qid = db.add_question("B", _old_time(NOW), resolution_spec={"class": "B"})
    monkeypatch.setattr(registry, "_default_client", lambda: pytest.fail("禁止构造自动模型"))
    assert registry.get_resolver("B", db) is None
    advice = LLMAdvice(True, "llm_websearch", {"confidence": 1, "citations": ["https://a"]})
    for helper in (LLMResolver(object()), SimpleNamespace(resolve=lambda *a: advice)):
        monkeypatch.setattr(auto_resolve, "get_resolver", lambda *a, resolver=helper: resolver)
        assert auto_resolve.auto_resolve(db, _old_time(NOW))["pending"] == 1
        assert db.get_question(qid).outcome is None
    assert db._conn.execute("SELECT COUNT(*) FROM evolution_log").fetchone()[0] == 0


@pytest.mark.parametrize("conf", [True, "0.99", float("nan"), float("inf"), 1.01])
def test_even_advisory_llm_rejects_invalid_confidence(conf, monkeypatch):
    monkeypatch.setattr(llm_resolver, "search_evidence", lambda *a, **k: ("", ["https://a"]))
    answer = json.dumps({"outcome": True, "confidence": conf, "citations": ["https://a"]})
    fake = SimpleNamespace(
        responses_create=lambda **k: {"output": [{"type": "output_text", "content": answer}]}
    )
    q = SimpleNamespace(id=1, title="event", closes_at=NOW)
    assert LLMResolver(fake).resolve(q, {}, NOW) is None


def _legacy_price(fetch, *, kline=None, **changes):
    q = SimpleNamespace(opens_at=NOW - timedelta(days=4), closes_at=NOW)
    spec = {
        "instrument": "spx",
        "close_timezone": "Asia/Shanghai",
        "condition": "gt_threshold",
        "value": 100,
        "source_primary": "sina",
        "source_backup": "tencent",
        **changes,
    }
    return MarketResolver(fetch, lambda *a: 100, fetch_kline=kline).resolve(q, spec, NOW)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, 0, True])
def test_old_price_failure_is_not_no(bad):
    assert _legacy_price(lambda *a: bad) is None
    assert _legacy_price(lambda *a: 101, value=bad) is None
    assert _legacy_price(lambda p, s: 101 if p == "sina" else bad) is None


def test_price_disagreement_even_within_tolerance():
    def fetch(provider, _symbol):
        return 100.01 if provider == "sina" else 99.99

    assert _legacy_price(fetch) is None
    assert _legacy_price(fetch, condition="gt_prev_close") is None
    assert _legacy_price(fetch, condition="lt_threshold") is None
    assert _legacy_price(lambda *a: 101, measurement="touch") is None
    assert _legacy_price(lambda *a: 101, measurement="settlement") is None


def test_invalid_or_conflicting_bars_must_not_settle():
    last = NOW.date() - timedelta(days=1)
    for values in ((99, 101), (99, float("nan")), (float("inf"),)):
        assert (
            _legacy_price(None, kline=lambda *a, prices=values: [(last, x) for x in prices]) is None
        )


def test_only_explicit_final_close_can_settle_close_measurement():
    last = NOW.date() - timedelta(days=1)
    earlier = (last - timedelta(days=1), 110)
    later = (last + timedelta(days=1), 101)
    prices = [earlier, later]
    assert _legacy_price(None, kline=lambda *a: prices, measurement="close") is None
    prices.append((last, 90))
    assert _legacy_price(None, kline=lambda *a: prices, measurement="close") == (False, "yahoo")
