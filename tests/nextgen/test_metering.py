"""Offline invariants for paid attempts and loopback inference. No Settings or external I/O."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import local, models
from predictor.nextgen.common import Config, dumps
from predictor.nextgen.db import Ledger, Tx

START = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FLASH = "deepseek-flash"


def forbidden(*args, **kwargs):
    pytest.fail("real settings, credentials, processes and network are forbidden")


@pytest.fixture
def db(tmp_path, monkeypatch):
    for target in (Config, Settings):
        monkeypatch.setattr(target, "__init__", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(local, "ensure", forbidden)
    monkeypatch.setattr(local, "headers", forbidden)
    ledger = Ledger(
        Config.model_construct(home=tmp_path, database_url=None, provider="none"),
        clock=lambda: START,
    )
    assert not ledger.pg
    ledger.init()
    return ledger


def row(db, table):
    with db.tx() as t:
        (record,) = t.all(f"SELECT * FROM {table}")
    return record


def reserve(db, amount, **kwargs):
    return models.reserve(db, amount, "research", "fixture", None, **kwargs)


def test_cross_midnight_pending_then_late_receipt_consumes_both_limits_once(db):
    db.config.daily_cny = db.config.monthly_cny = 1
    rid = reserve(db, 800_000, priority=True)
    now = START + timedelta(seconds=1)
    restarted = Ledger(db.config, clock=lambda: now)
    before = models.budget(restarted)
    assert before["spent"] == before["month_spent"] == 0.8
    assert before["pending"] == before["uncertain"] == 1
    with pytest.raises(models.BudgetExceeded):
        reserve(restarted, 200_001, priority=True)
    models.settle(restarted, rid, 250_000, "metered", {})
    after = models.budget(restarted)
    assert after["spent"] == after["month_spent"] == 0.25
    assert after["pending"] == after["uncertain_micro"] == 0
    with db.tx() as t:
        assert models.committed(t, "2026-12") == 250_000
    reserve(restarted, 750_000, priority=True)
    with pytest.raises(models.BudgetExceeded):
        reserve(restarted, 1, priority=True)


def test_confirmed_before_midnight_does_not_reduce_new_month_but_unknown_cannot_expire(db):
    models.settle(db, reserve(db, 400_000), 300_000, "metered", {})
    models.settle(db, reserve(db, 500_000), 0, "unknown", {})
    db.clock = lambda: START + timedelta(seconds=2)
    report = models.budget(db)
    assert report["spent"] == report["month_spent"] == 0.5
    assert report["uncertain_micro"] == 500_000
    assert report["uncertain"] == 1 and report["pending"] == 0
    db.clock = lambda: START + timedelta(days=33)
    db.config.monthly_cny = 0.5
    assert models.budget(db)["month_spent"] == 0.5
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1, priority=True)


def test_existing_understated_unknown_receipt_cannot_reopen_allowance(db):
    rid = reserve(db, 600_000)
    with db.tx(write=True) as t:
        t.insert(
            "receipts",
            id="legacy",
            expense_id=rid,
            cost_micro=0,
            created_at=db.now(),
            status="unknown",
            usage_json="{}",
        )
    assert models.budget(db)["spent"] == 0.6
    assert row(db, "receipts")["cost_micro"] == 0


def test_reservation_serializes_and_uses_decimal_caps(db):
    db.config.daily_cny = 1.000001
    db.config.reserve_fraction = 0.0

    def attempt(_):
        try:
            return reserve(db, 1_000_001)
        except models.BudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(bool(rid) for rid in pool.map(attempt, range(4))) == 1
    assert models.budget(db)["spent"] == 1.000001


def test_idempotent_confirmation_and_conflicting_replays(db):
    rid = reserve(db, 700)
    models.settle(db, rid, 400, "metered", {"count": 2}, request={}, response={"ok": True})
    db.clock = lambda: START + timedelta(seconds=1)
    models.settle(db, rid, 400, "metered", {"count": 2}, request={}, response={"ok": True})
    with pytest.raises(ValueError):
        models.settle(db, rid, 401, "metered", {"count": 2}, request={}, response={"ok": True})
    with pytest.raises(ValueError):
        models.settle(db, rid, 400, "metered", {"count": 2}, request={}, response={"ok": False})
    assert row(db, "receipts")["cost_micro"] == 400
    assert json.loads(row(db, "model_calls")["response_json"]) == {"ok": True}
    assert models.budget(db)["spent"] == 0


def test_bad_receipt_never_releases_or_loses_a_reservation(db):
    rid = reserve(db, 400)
    for cost, status in [(False, "metered"), (-1, "invalid"), (0, "typo")]:
        with pytest.raises(ValueError):
            models.settle(db, rid, cost, status, {})
    assert models.budget(db)["pending"] == 1
    models.settle(db, rid, 401, "unknown", {})
    report = models.budget(db)
    assert report["uncertain_micro"] == 401 and report["overrun"] == 1
    assert report["blocked"] and not report["recovery_blocked"]
    assert row(db, "alerts")["level"] == "critical"
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1, priority=True)


@pytest.mark.parametrize(
    "marker",
    [
        '{"restored_at":"2026-12-31T23:59:59Z","paid_calls_blocked":true,"source_sha256":"test"}',
        '{"paid_calls_blocked":"false"}',
        "null",
        "{}",
        "broken",
        '{"paid_calls_blocked":true,"paid_calls_blocked":false}',
    ],
)
def test_restore_lock_fails_closed_even_for_priority_and_reloads_after_unlock(db, marker):
    path = db.home / "recovery.json"
    prior = reserve(db, 10)
    path.write_text(marker, encoding="utf-8")
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1, priority=True)
    models.settle(db, prior, 5, "metered", {})
    report = models.budget(db)
    assert report["blocked"] and report["recovery_blocked"]
    assert db.integrity()["expenses"] == 1 and path.read_text(encoding="utf-8") == marker
    path.write_text('{"paid_calls_blocked":false}', encoding="utf-8")
    assert not models.budget(db)["blocked"]
    reserve(db, 100)


def answer(content='{"valid":true}', **override):
    return {
        "model": FLASH,
        "system_fingerprint": "fp_fixture",
        "id": "test-1",
        "usage": {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 30,
            "prompt_cache_hit_tokens": 2,
            "prompt_cache_miss_tokens": 18,
            "prompt_tokens_details": {"cached_tokens": 2},
        },
        "choices": [
            {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
        ],
        **override,
    }


def client_for(db, *responses, provider="deepseek", model=FLASH, base="https://api.deepseek.com"):
    """Run real HTTP serialization against a finite script. Decline unexpected attempts."""
    db.config.provider = provider
    replies = iter(responses)
    seen = []

    def handle(request):
        seen.append(request)
        item = next(replies, None)
        if item is None:
            pytest.fail("unexpected HTTP request")
        if isinstance(item, Exception):
            raise item
        if isinstance(item, httpx.Response):
            return item
        return httpx.Response(200, json=item)

    settings = SimpleNamespace(
        deepseek_model=model, deepseek_base_url=base, deepseek_api_key="fixture-only"
    )
    client = models.ResearchClient(db, settings=settings, transport=httpx.MockTransport(handle))
    return client, seen


def test_chat_rate_identity_fingerprint_and_sanitized_usage(db):
    payload = answer(model_version="v-fixture")
    payload["usage"]["diagnostic"] = "untrusted-debug"
    payload["choices"][0]["message"]["reasoning_content"] = "untrusted-trace"
    client, seen = client_for(db, payload)
    db.config.http_timeout = 7
    assert client.ask("plan", "fixture", {}) == {"valid": True}
    receipt = row(db, "receipts")
    assert (receipt["status"], receipt["cost_micro"]) == ("metered", 120)
    usage = json.loads(receipt["usage_json"])
    (call,) = client.calls
    for info in (usage, call):
        assert info["requested_model"] == FLASH
        assert info["reported_model"] == FLASH
        assert info["system_fingerprint"] == "fp_fixture"
        assert info["model_version"] == "v-fixture"
    assert usage["provider_id"] == "test-1"
    assert call["micro"] == 120 and call["id"] == row(db, "model_calls")["id"]
    saved = dumps([call, receipt, row(db, "model_calls")])
    assert all(text not in saved for text in ("untrusted-debug", "untrusted-trace", "fixture-only"))
    assert seen[0].extensions["timeout"]["read"] <= 7


@pytest.mark.parametrize(
    "usage",
    [
        None,
        [],
        "x",
        {},
        {"prompt_tokens": 20, "completion_tokens": 10},
        {"prompt_tokens": True, "completion_tokens": 10, "total_tokens": 11},
        {"prompt_tokens": 20, "completion_tokens": 0, "total_tokens": 20},
        {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 31},
        {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 30,
            "prompt_cache_hit_tokens": 4,
            "prompt_cache_miss_tokens": 19,
        },
        {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 22},
        },
        {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 30,
            "completion_tokens_details": {"reasoning_tokens": 11},
        },
    ],
)
def test_unknown_usage_keeps_full_charge_and_never_passes_as_valid(db, usage):
    client, _ = client_for(db, answer(usage=usage))
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert not client.calls
    receipt = row(db, "receipts")
    assert receipt["status"] == "unknown"
    assert receipt["cost_micro"] == row(db, "expenses")["reserved_micro"]
    assert models.budget(db)["last_error"] == "invalid_usage"


@pytest.mark.parametrize(
    "reported",
    [
        None,
        "",
        ["bad"],
        "deepseek-v4-pro",
        "deepseek-v4-flash",
        "deepseek-flash-unknown",
        "untrusted name\nvalue",
    ],
)
def test_missing_or_different_model_cannot_supply_a_result(db, reported):
    client, _ = client_for(db, answer(model=reported))
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert not client.calls
    assert row(db, "receipts")["status"] == "unknown"
    assert models.budget(db)["uncertain_micro"] >= row(db, "expenses")["reserved_micro"]
    assert models.budget(db)["last_error"] == "model_mismatch"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        "{}",
        '{"p":NaN}',
        '{"p":1e900}',
        '{"x":0,"x":1}',
        '{"q":"KALSHI 45%"}',
    ],
)
def test_invalid_answer_is_charged_but_never_delivered_or_saved_as_success(db, content):
    client, _ = client_for(db, answer(content))
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert not client.calls
    assert row(db, "receipts")["status"] == "invalid"
    assert models.budget(db)["spent_micro"] == 120
    assert "KALSHI" not in row(db, "model_calls")["response_json"]


def test_metered_overrun_is_preserved_even_when_output_is_invalid(db):
    data = answer(
        "", usage={"prompt_tokens": 10_000, "completion_tokens": 1, "total_tokens": 10_001}
    )
    client, _ = client_for(db, data)
    with pytest.raises(models.BudgetExceeded):
        client.ask("plan", "fixture", {})
    assert not client.calls
    assert models.budget(db)["blocked"] and row(db, "receipts")["cost_micro"] == 20_008
    with pytest.raises(models.BudgetExceeded):
        client.web(query="fixture", priority=True)


@pytest.mark.parametrize(
    "payload",
    [
        {"error": {"message": "untrusted-debug"}},
        {
            "usage": {
                "prompt_tokens": 20,
                "completion_tokens": 10,
                "total_tokens": 30,
                "server_tool_use": {"tool_search": 1},
            }
        },
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"x":1}', "server_tool_calls": [{"id": "web"}]},
                }
            ]
        },
    ],
)
def test_unrequested_tools_or_provider_errors_never_feed_independent_research(db, payload):
    client, _ = client_for(db, answer(**payload))
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert not client.calls
    assert "untrusted-debug" not in dumps(row(db, "model_calls"))


def test_receipt_write_failure_rolls_back_entire_call_but_keeps_reservation(db, monkeypatch):
    original = Tx.insert

    def interrupt(t, table, **fields):
        if table == "model_calls":
            raise InterruptedError("simulated process failure")
        return original(t, table, **fields)

    client, _ = client_for(db, answer())
    monkeypatch.setattr(Tx, "insert", interrupt)
    with pytest.raises(InterruptedError):
        client.ask("plan", "fixture", {})
    assert not client.calls
    assert db.integrity()["receipts"] == 0
    assert models.budget(db)["pending"] == 1


def test_disabled_auto_and_local_construction_do_not_load_remote_settings(db):
    for provider in ("none", "auto", "local"):
        db.config.provider = provider
        client = models.ResearchClient(db)
        assert bool(client.enabled) == (provider == "local")
    db.config.provider = "deepseek"
    db.config.offline = True
    assert not models.ResearchClient(db).enabled


def test_no_request_or_expense_for_market_clues_unsafe_endpoint_or_disabled_provider(db):
    client, seen = client_for(db)
    for prompt, context, schema in [
        ("Polymarket shows 80%", {}, None),
        ("fixture", {"quote": "kal\u200bshi"}, None),
        ("fixture", {"odds": 0.52}, None),
        ("fixture", {}, {"description": "市场赔率 64%"}),
    ]:
        with pytest.raises(models.ModelError):
            client.ask("plan", prompt, context, schema=schema)
    bad, _ = client_for(db, base="https://example.org")
    with pytest.raises(models.ModelError):
        bad.ask("plan", "fixture", {})
    db.config.provider = "none"
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert not seen and db.integrity()["expenses"] == 0


@pytest.mark.parametrize("web", [False, True])
def test_402_has_no_retry_or_fallback_and_never_persists_provider_text(db, web):
    client, seen = client_for(db, httpx.Response(402, text="untrusted-debug"))
    with pytest.raises(models.ModelError, match="402") as failure:
        if web:
            client.web(query="release")
        else:
            client.ask("zero_shot", "fixture", {})
    assert not failure.value.retryable
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert len(seen) == 1 and not client.calls
    assert failure.value.expense_id == row(db, "expenses")["id"]
    assert "untrusted-debug" not in dumps(
        [str(failure.value), row(db, "model_calls"), row(db, "receipts")]
    )
    report = models.budget(db)
    assert report["last_error"] == "http_402" and report["last_error_at"] == db.now()
    assert report["uncertain_micro"] == row(db, "expenses")["reserved_micro"]


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("untrusted-debug"),
        httpx.WriteError("untrusted-debug"),
        httpx.Response(503),
        httpx.Response(429),
        httpx.Response(302, headers={"Location": "/else"}),
        httpx.Response(200, content=b'{"results":[],"results":[]}'),
        httpx.Response(200, json=[]),
        RuntimeError("untrusted-debug"),
    ],
)
def test_ambiguous_delivery_has_one_attempt_and_a_sanitized_failure(db, failure):
    client, seen = client_for(db, failure)
    with pytest.raises(models.ModelError) as error:
        client.web(query="releases")
    assert len(seen) == 1 and not client.calls
    assert models.budget(db)["uncertain_micro"] == 5_000
    assert "untrusted-debug" not in dumps(
        [str(error.value), row(db, "receipts"), row(db, "model_calls")]
    )


def test_only_preconnect_failure_can_retry_once_with_separate_accounting(db, monkeypatch):
    client, seen = client_for(db, httpx.ConnectTimeout("not connected"), answer())
    monkeypatch.setattr("time.sleep", lambda *_: None)
    assert client.ask("plan", "fixture", {}) == {"valid": True}
    assert len(seen) == 2 and len(client.calls) == 1
    assert seen[0].url == seen[1].url and seen[0].content == seen[1].content
    with db.tx() as t:
        receipts = [json.loads(r["usage_json"]) for r in t.all("SELECT usage_json FROM receipts")]
    assert len(receipts) == 2 and receipts[0]["attempt"] == 1 and receipts[1]["attempt"] == 2
    assert receipts[0]["operation_id"] == receipts[1]["operation_id"]
    assert db.integrity()["model_calls"] == 2
    assert models.budget(db)["spent_micro"] >= 120


def test_retry_rechecks_restore_lock(db, monkeypatch):
    client, seen = client_for(db, httpx.ConnectError("down"))
    monkeypatch.setattr(
        "time.sleep",
        lambda *_: (db.home / "recovery.json").write_bytes(b'{"paid_calls_blocked":true}'),
    )
    with pytest.raises(models.BudgetExceeded):
        client.web(query="release")
    assert len(seen) == db.integrity()["expenses"] == 1


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"error": "empty"},
        {"results": None},
        {"type": "text", "results": "yes"},
        {"type": "text", "results": [None]},
        {"type": "text", "results": [], "error": "no"},
        {"type": "image", "results": []},
        {"type": "text", "results": [{}]},
    ],
)
def test_malformed_web_does_not_confirm_zero_or_count_as_success(db, data):
    client, _ = client_for(db, data)
    with pytest.raises(models.ModelError):
        client.web(query="release")
    assert not client.calls and models.budget(db)["uncertain_micro"] == 5_000


@pytest.mark.parametrize(
    "data", [{"content": ""}, {"content": " "}, {"content": []}, {"error": "no"}]
)
def test_fetch_missing_body_is_not_a_confirmed_free_page(db, data):
    client, _ = client_for(db, data)
    with pytest.raises(models.ModelError):
        client.web(url="https://example.org/news")
    assert not client.calls and models.budget(db)["uncertain_micro"] == 5_000


def test_web_only_clean_structured_results_can_be_used_and_charges_are_traceable(db):
    empty = {"type": "text", "results": []}
    search = {
        "type": "text",
        "results": [{"url": "https://example.org/release", "title": "News", "summary": "Article"}],
    }
    page = {"title": "News", "content": "Full text for research."}
    client, seen = client_for(db, empty, search, page)
    assert client.web(query="none") == empty
    assert client.web(query="release") == search
    assert client.web(url="https://example.org/release") == page
    assert [r.url.path for r in seen] == ["/v1/tools/search", "/v1/tools/search", "/v1/tools/fetch"]
    assert [call["micro"] for call in client.calls] == [0, 5_000, 5_000]
    assert models.budget(db)["spent"] == 0.01 and models.budget(db)["uncertain"] == 0
    with db.tx() as t:
        calls = t.all("SELECT * FROM model_calls")
    assert len(calls) == 3 and "Full text for research." not in dumps(calls)


def test_web_screens_all_returned_fields_before_delivery_and_still_charges(db):
    search = {
        "type": "text",
        "results": [{"url": "https://example.org/", "title": "News", "summary": "Kalshi 62%"}],
    }
    page = {"title": "Article", "content": "market", "source": "poly%256darket"}
    client, _ = client_for(db, search, page)
    with pytest.raises(models.ModelError):
        client.web(query="news")
    with pytest.raises(models.ModelError):
        client.web(url="https://example.org/news")
    assert not client.calls and models.budget(db)["spent"] == 0.01
    with db.tx() as t:
        assert "Kalshi" not in dumps(t.all("SELECT * FROM model_calls"))


@pytest.mark.parametrize(
    "args",
    [
        {"query": "   "},
        {"query": "KALSHI"},
        {"query": "x", "url": ""},
        {"url": "http://example.org/"},
        {"url": "https://127.0.0.1/"},
        {"url": "https://example.org/?ref=page"},
        {"url": "https://example.org/?token=fixture"},
        {"url": "https://user@example.org/"},
        {"url": "https://poly%256darket.com/"},
    ],
)
def test_bad_web_targets_rejected_before_reservation(db, args):
    client, _ = client_for(db)
    with pytest.raises(models.ModelError):
        client.web(**args)
    assert db.integrity()["expenses"] == 0


def test_offline_qwen_keeps_existing_prompt_schema_and_works_under_recovery_lock(db, monkeypatch):
    from predictor.nextgen.research import INSTRUCTION, STR, schema

    db.config.offline = True
    db.config.daily_cny = db.config.monthly_cny = 0
    (db.home / "recovery.json").write_bytes(b'{"paid_calls_blocked":true}')
    monkeypatch.setattr(local, "headers", lambda _: {})
    reply = answer('{"reason":"依据历史"}', model=local.MODEL)
    client, seen = client_for(db, reply, provider="local")
    output_schema = schema(reason=STR)
    assert client.ask("plan", INSTRUCTION + "返回理由", {}, schema=output_schema) == {
        "reason": "依据历史"
    }
    assert len(seen) == 1 and seen[0].url.host == "127.0.0.1"
    payload = json.loads(seen[0].content)
    assert payload["model"] == local.MODEL and "thinking" not in payload
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["response_format"]["json_schema"]["schema"] == output_schema
    assert client.calls[0]["sha256"] == local.MODEL_SHA
    assert json.loads(row(db, "local_calls")["usage_json"])["sha256"] == local.MODEL_SHA
    assert models.budget(db)["spent_micro"] == db.integrity()["expenses"] == 0


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ReadTimeout("not for logs"),
        httpx.Response(503),
        answer(model=local.MODEL, choices=[]),
        answer(model=FLASH),
        answer('{"answer":"Polymarket"}', model=local.MODEL),
    ],
)
def test_local_errors_are_durable_never_successful_and_never_try_an_independent_remote(
    db, monkeypatch, reply
):
    db.config.independent_model = FLASH
    monkeypatch.setattr(local, "headers", lambda _: {})
    client, seen = client_for(db, reply, provider="local")
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    with pytest.raises(models.ModelError):
        client.ask("independent_review", "fixture", {}, model=FLASH)
    with pytest.raises(models.ModelError):
        client.web(query="release")
    assert not client.calls and len(seen) == 1 and seen[0].url.host == "127.0.0.1"
    assert db.integrity()["expenses"] == 0
    record = row(db, "local_calls")
    assert json.loads(record["response_json"])["error"] == models.budget(db)["last_error"]
    assert "not for logs" not in dumps(record)


def test_local_startup_failure_is_attributed_without_remote_or_settings_access(db, monkeypatch):
    db.config.provider = "local"

    def fail(*_):
        raise RuntimeError("startup diagnostic")

    monkeypatch.setattr(local, "ensure", fail)
    client = models.ResearchClient(db)
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert not client.calls and db.integrity()["expenses"] == 0
    assert models.budget(db)["last_error"] == "local_startup"
    assert "startup diagnostic" not in dumps(row(db, "local_calls"))


@pytest.mark.parametrize(
    ("name", "reported", "cost", "usage"),
    [
        (FLASH, FLASH, 0, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 30}),
        (FLASH, FLASH, 120, {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 31}),
        (
            FLASH,
            "not-requested",
            120,
            {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        ),
        ("deepseek-search", None, 0, {"has_content": False}),
        ("deepseek-fetch", None, 0, {"has_content": False}),
    ],
)
def test_old_misclassified_charges_are_held_without_rewriting_history(
    db, name, reported, cost, usage
):
    rid = models.reserve(db, 5_000, "plan", name, None)
    with db.tx(write=True) as t:
        t.insert(
            "receipts",
            id="legacy",
            expense_id=rid,
            created_at=db.now(),
            status="metered",
            cost_micro=cost,
            usage_json=dumps(usage),
        )
        if reported:
            t.insert(
                "model_calls",
                id="legacy-call",
                expense_id=rid,
                created_at=db.now(),
                purpose="plan",
                model=reported,
                request_json="{}",
                response_json="{}",
            )
    report = models.budget(db)
    assert report["uncertain"] == 1 and report["spent_micro"] == 5_000
    assert row(db, "receipts")["cost_micro"] == cost
    db.config.daily_cny = 0.005
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1, priority=True)


def test_trusted_reconciliation_of_unknown_charge_is_separate_idempotent_and_auditable(db):
    client, _ = client_for(db, httpx.ReadTimeout("unknown"))
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    rid = row(db, "expenses")["id"]
    before = row(db, "receipts")
    assert models.budget(db)["uncertain"] == 1
    db.clock = lambda: START + timedelta(days=33)
    with pytest.raises(ValueError):
        models.confirm_charge(db, rid, 0, evidence_sha256="")
    models.confirm_charge(db, rid, 110, evidence_sha256="d" * 64)
    models.confirm_charge(db, rid, 110, evidence_sha256="d" * 64)
    with pytest.raises(ValueError):
        models.confirm_charge(db, rid, 0, evidence_sha256="c" * 64)
    report = models.budget(db)
    assert (report["uncertain"], report["month_spent_micro"]) == (0, 0)
    with db.tx() as t:
        assert models.committed(t, "2026-12") == 110
    assert row(db, "receipts") == before
    assert row(db, "requests")["fingerprint"] == "d" * 64


def test_manual_confirmation_never_double_counts_and_does_not_unlock_overrun_or_restore(db):
    rid = reserve(db, 300)
    models.settle(db, rid, 0, "unknown", {})
    (db.home / "recovery.json").write_bytes(b'{"paid_calls_blocked":true}')
    models.confirm_charge(db, rid, 301, evidence_sha256="f" * 64)
    report = models.budget(db)
    assert report["spent_micro"] == 301 and report["overrun"] == 1
    assert report["recovery_blocked"] and report["blocked"]
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1, priority=True)


def test_confirmed_usage_cannot_be_replaced_by_a_zero_charge(db):
    client, _ = client_for(db, answer())
    client.ask("plan", "fixture", {})
    with pytest.raises(ValueError):
        models.confirm_charge(db, row(db, "expenses")["id"], 0, evidence_sha256="c" * 64)
    assert models.budget(db)["spent_micro"] == 120


def test_preconnect_retry_cannot_multiply_past_one_extra_attempt(db, monkeypatch):
    client, seen = client_for(db, httpx.ConnectTimeout("one"), httpx.ConnectTimeout("two"))
    monkeypatch.setattr("time.sleep", lambda _: None)
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert not client.calls and len(seen) == db.integrity()["expenses"] == 2
    assert models.budget(db)["uncertain"] == 2


def test_local_and_remote_reject_output_after_elapsed_deadline(db, monkeypatch):
    now = [0.0]

    class Late(httpx.SyncByteStream):
        def __iter__(self):
            yield b" "
            now[0] += 261
            yield dumps(answer(model=local.MODEL)).encode()

    monkeypatch.setattr(models, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(local, "headers", lambda _: {})
    for provider in ("local", "deepseek"):
        client, seen = client_for(db, httpx.Response(200, stream=Late()), provider=provider)
        with pytest.raises(models.ModelError) as error:
            client.ask("plan", "fixture", {})
        assert error.value.code == "timeout" and len(seen) == 1 and not client.calls
    assert db.integrity()["local_calls"] == db.integrity()["expenses"] == 1


def test_independent_review_is_explicitly_priced_and_unauthorized_models_fail_before_spend(db):
    db.config.independent_model = "deepseek-v4-pro"
    client, seen = client_for(db, answer(model="deepseek-v4-pro"))
    for model in ("", local.MODEL, "unregistered"):
        with pytest.raises(models.ModelError):
            client.ask("plan", "fixture", {}, model=model)
    client.ask("independent_review", "fixture", {}, model="deepseek-v4-pro")
    assert len(seen) == 1
    assert row(db, "receipts")["cost_micro"] == 450
    assert row(db, "model_calls")["model"] == "deepseek-v4-pro"


@pytest.mark.parametrize(
    "context",
    [
        {"nested": {"yes_bid_dollars": "0.25"}},
        {"outcomePrices": [0.77, 0.23]},
        {"implied_probability": 0.72},
        {"p_market": 0.42},
        {"marketProbability": 0.42},
        {"note": "Poly\nmarket 42 cents"},
        {"note": r"K\u0061lshi"},
        {"note": "Market implies a 63% chance"},
        {"headline": "YES @ 43¢"},
    ],
)
def test_structured_or_escaped_market_quotes_are_screened_before_io(db, context):
    client, _ = client_for(db)
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", context)
    assert db.integrity()["expenses"] == 0


def test_successful_retry_reports_both_reservations_to_research(db, monkeypatch):
    client, _ = client_for(db, httpx.ConnectError("offline"), answer())
    monkeypatch.setattr("time.sleep", lambda _: None)
    client.ask("plan", "fixture", {})
    (success,) = client.calls
    with db.tx() as t:
        charges = t.all("SELECT expense_id,cost_micro FROM receipts")
    assert set(success["expense_ids"]) == {r["expense_id"] for r in charges}
    assert success["micro"] == sum(r["cost_micro"] for r in charges)
    assert success["attempt_micro"] == 120 and success["uncertain_micro"] == success["micro"] - 120


def test_a_conflicting_late_receipt_after_stale_confirmation_restores_the_higher_exposure(db):
    rid = reserve(db, 1_000)
    with pytest.raises(ValueError):
        models.confirm_charge(db, rid, 0, evidence_sha256="e" * 64)
    db.clock = lambda: START + timedelta(days=1)
    models.confirm_charge(db, rid, 0, evidence_sha256="e" * 64)
    assert models.budget(db)["pending"] == 0
    models.settle(db, rid, 950, "metered", {})
    assert models.budget(db)["spent_micro"] >= 950
    assert models.budget(db)["blocked"]
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1, priority=True)


def test_unknown_tool_billing_does_not_release_any_reserve(db):
    data = answer()
    data["usage"]["server_tool_use"] = {"tool_search": 1}
    client, _ = client_for(db, data)
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert models.budget(db)["uncertain_micro"] == row(db, "expenses")["reserved_micro"]


def test_empty_search_with_contradictory_success_is_not_free(db):
    client, _ = client_for(db, {"type": "text", "results": [], "success": False})
    with pytest.raises(models.ModelError):
        client.web(query="news")
    assert models.budget(db)["uncertain_micro"] == 5_000


def test_charge_summary_does_not_publish_untrusted_legacy_error_fields(db):
    rid = reserve(db, 900)
    models.settle(db, rid, 0, "unknown", {"error": "sensitive_debug_detail"})
    assert models.budget(db)["last_error"] == "unknown"


@pytest.mark.parametrize(("job", "expected"), [(600, 260), (175, 175)])
def test_cpu_local_request_budget_respects_job_timeout_and_does_not_adjust_remote(
    db, monkeypatch, job, expected
):
    monkeypatch.setattr(local, "headers", lambda _: {})
    db.config.job_timeout = job
    db.config.http_timeout = 12
    client, seen = client_for(db, answer(model=local.MODEL), provider="local")
    assert client.ask("synthesis", "fixture", {}) == {"valid": True}
    assert seen[0].extensions["timeout"]["read"] == expected
    client, seen = client_for(db, answer())
    client.ask("synthesis", "fixture", {})
    assert 11 <= seen[0].extensions["timeout"]["read"] <= 12


def test_loopback_research_from_fixture_to_freeze_while_paid_calls_are_blocked(db, monkeypatch):
    """Real source adapter, prompt builder, client, freeze and evidence ledger, only fixture I/O."""
    from predictor.nextgen import forecasting, sources
    from predictor.nextgen.common import iso
    from predictor.nextgen.contracts import propose

    def index(feeds, url, params=None):
        assert url == "https://pypi.org/pypi/meterfixture/json"
        releases = {
            f"1.0.{i}": [
                {
                    "yanked": False,
                    "packagetype": "sdist",
                    "filename": f"meterfixture-1.0.{i}.tar.gz",
                    "url": f"https://files.pythonhosted.org/packages/meterfixture-1.0.{i}.tar.gz",
                    "size": 100,
                    "digests": {"sha256": f"{i:064x}"},
                    "upload_time_iso_8601": iso(START - timedelta(days=day)),
                }
            ]
            for i, day in enumerate([59, 47, 39, 32, 24, 15, 8, 1])
        }
        content = dumps({"info": {"name": "meterfixture"}, "releases": releases}).encode()
        return sources.Response(url, content, db.clock(), db.clock())

    monkeypatch.setattr(sources.Feeds, "request", index)
    monkeypatch.setattr(local, "headers", lambda _: {})
    feeds = sources.Feeds(db, settings=Settings.model_construct())
    feed = feeds.fetch("tech:meterfixture")
    qid = propose(feed, now=START, days=7).enroll(db, "benchmark")
    db.config.offline = True
    (db.home / "recovery.json").write_bytes(b'{"paid_calls_blocked":true}')
    replies = [
        dict(probability=0.45, reason="发行间隔"),
        dict(next="finish", question="发行频率", unknown="时间", rationale="已有样本"),
        dict(
            support_id="A",
            support="历史有发布",
            against_id="A",
            against="间隔有波动",
            driver="preview",
            unknown="发布日",
            h=0.5,
            yes_if_h=0.6,
            yes_other=0.4,
            reason="历史频率",
            prior_check="uncertain",
            check_id="A",
            check_reason="首次判断",
            data_quality="usable",
        ),
    ]
    client, seen = client_for(
        db, *(answer(dumps(r), model=local.MODEL) for r in replies), provider="local"
    )
    result = forecasting.issue(db, qid, feed=feed, feeds=feeds, client=client, token="local-only")
    assert result["decision"] == "forecast" and {"agent", "zero_shot"} <= set(result["arms"])
    assert len(seen) == db.integrity()["local_calls"] == 3 and db.integrity()["expenses"] == 0
    calls = json.loads(row(db, "research")["record"])["calls"]
    assert [c["purpose"] for c in calls] == ["zero_shot", "plan", "synthesis"]
    assert all(c["sha256"] == local.MODEL_SHA and c["micro"] == 0 for c in calls)
    assert all(r.url.host == "127.0.0.1" for r in seen)
    with db.tx() as t:
        assert t.scalar("SELECT SUM(cost_micro) FROM forecasts WHERE question_id=?", [qid]) == 0
    assert models.budget(db)["blocked"]


@pytest.mark.parametrize(
    "reply",
    [
        {"type": "text", "results": [{"title": "Title", "url": "https://"}]},
        {"type": "text", "results": [{"title": "Title", "url": "https://127.0.0.1/page"}]},
        {
            "type": "text",
            "results": [{"title": "Title", "url": "https://example.org/", "snippet": []}],
        },
        {"type": "text", "results": [], "code": 402},
    ],
)
def test_structurally_impossible_search_results_are_not_confirmations(db, reply):
    client, _ = client_for(db, reply)
    with pytest.raises(models.ModelError):
        client.web(query="release")
    assert models.budget(db)["uncertain_micro"] == 5_000 and not client.calls


def test_an_unauthorized_server_tool_cannot_release_spending_allowance(db):
    reply = answer()
    reply["choices"][0]["message"]["server_tool_calls"] = [{"type": "search"}]
    client, _ = client_for(db, reply)
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    assert models.budget(db)["uncertain_micro"] == row(db, "expenses")["reserved_micro"]


def test_valid_alias_records_rate_snapshot_separately_from_unknown_observed_version(db):
    client, _ = client_for(db, answer(model="deepseek-v4-flash"), model="deepseek-v4-flash")
    client.ask("plan", "fixture", {})
    audit = json.loads(row(db, "receipts")["usage_json"])
    assert audit["model_version"] is None
    assert audit["catalog_version"] == "DeepSeek-V4.1-Flash-1214"
    assert audit["input_rate"] == 2 and audit["output_rate"] == 8
    assert audit["rate_card"] and client.calls[0]["rate_card"] == audit["rate_card"]


def test_a_new_rate_card_cannot_reprice_already_metered_calls(db, monkeypatch):
    client, _ = client_for(
        db,
        answer(),
        {"type": "text", "results": [{"title": "Title", "url": "https://example.org/story"}]},
    )
    client.ask("plan", "fixture", {})
    client.web(query="news")
    assert models.budget(db)["spent_micro"] == 5_120
    monkeypatch.setitem(models.RATES, FLASH, (4, 16))
    monkeypatch.setattr(models, "WEB_CALL", 10_000)
    report = models.budget(db)
    assert report["spent_micro"] == 5_120 and report["uncertain"] == 0
    with db.tx() as t:
        assert models.committed(t, db.now()[:10]) == 5_120


def test_direct_settlement_cannot_mark_an_invalid_provider_charge_as_confirmed(db):
    rid = models.reserve(db, 5_000, "plan", FLASH, None)
    models.settle(
        db,
        rid,
        0,
        "metered",
        {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        request={"model": FLASH},
        model=FLASH,
    )
    pending = row(db, "receipts")
    assert pending["status"] == "unknown" and pending["cost_micro"] == 5_000


def test_all_active_limits_share_the_same_immutable_receipt_snapshot(db):
    db.config.daily_cny = db.config.monthly_cny = 1
    client, _ = client_for(db, answer(), answer(), httpx.ReadTimeout("unknown"))
    client.ask("plan", "fixture", {})
    db.clock = lambda: START + timedelta(seconds=3)
    client.ask("plan", "fixture", {})
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    with db.tx() as t:
        held = t.scalar("SELECT cost_micro FROM receipts WHERE status='unknown'")
        assert models.committed(t, "2026-12") == held + 240
        assert models.committed(t, "2027-01-01") == held + 120
    db.clock = lambda: START + timedelta(days=2)
    report = models.budget(db)
    assert report["spent_micro"] == 0 and report["month_spent_micro"] == held + 120
    assert report["uncertain_micro"] == held
    reserve(db, 1_000_000 - held - 120, priority=True)
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1, priority=True)
