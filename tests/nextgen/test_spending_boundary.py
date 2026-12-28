"""Offline boundary checks for paid attempts. Only the clock and external I/O are scripted."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import localcontext
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import local, models
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger

MIDNIGHT = datetime(2027, 1, 1, tzinfo=UTC)
FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
EMPTY = {"type": "text", "results": []}
SEARCH = {"type": "text", "results": [{"title": "Update", "url": "https://example.org/item"}]}


@pytest.fixture
def db(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected configuration, credentials, model startup or network access")

    for cls in (Config, Settings):
        monkeypatch.setattr(cls, "__init__", forbidden)
    # Even the default SQLite DSN lookup checks for a credentials file.
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    for name in ("key_path", "ensure", "headers"):
        monkeypatch.setattr(local, name, forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    config = Config.model_construct(home=tmp_path, provider="deepseek", reserve_fraction=0.0)
    ledger = Ledger(config, clock=lambda: MIDNIGHT)
    assert not ledger.pg and ledger.home == tmp_path.resolve()
    ledger.init()
    return ledger


def client_for(db, *replies, model=FLASH):
    script = iter(replies)
    sent = []

    def respond(request):
        sent.append(request.content)
        reply = next(script, None)
        if reply is None:
            pytest.fail("unexpected additional attempt")
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = reply(request.content)
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    settings = SimpleNamespace(
        deepseek_model=model,
        deepseek_base_url="https://api.deepseek.com",
        deepseek_api_key=__name__,
    )
    return models.ResearchClient(
        db, settings=settings, transport=httpx.MockTransport(respond)
    ), sent


def answer(prompt=20, completion=10, model=FLASH):
    return {
        "model": model,
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
        "choices": [{"finish_reason": "stop", "message": {"content": '{"valid":true}'}}],
    }


def reserve(db, amount):
    return models.reserve(db, amount, "plan", FLASH, None)


def charges(db):
    with db.tx() as t:
        return t.all(
            """SELECT e.id,e.reserved_micro,e.purpose,e.question_id,r.status,r.cost_micro
               FROM expenses e LEFT JOIN receipts r ON r.expense_id=e.id"""
        )


@pytest.mark.parametrize(("daily", "monthly"), [(0.010, 0.020), (0.020, 0.014)])
def test_competing_claims_share_the_last_allowance_across_new_year(db, daily, monthly):
    # Both starts precede the daily carry window by one tick. Only the second
    # receives an unknown receipt exactly on its inclusive boundary.
    edge = MIDNIGHT - timedelta(hours=1)
    db.clock = lambda: edge - timedelta(microseconds=1)
    old = reserve(db, 4_000)
    late = reserve(db, 3_000)
    db.clock = lambda: edge
    models.settle(db, late, 0, "unknown", {})
    reserve(db, 2_000)
    db.config.daily_cny, db.config.monthly_cny = daily, monthly
    reopened = Ledger(db.config, clock=lambda: MIDNIGHT)
    report = models.budget(reopened)
    assert (report["spent_micro"], report["month_spent_micro"]) == (5_000, 9_000)
    assert (report["pending"], report["uncertain"], report["uncertain_micro"]) == (2, 3, 9_000)

    barrier = Barrier(3)

    def claim(_):
        other = Ledger(db.config, clock=reopened.clock)
        barrier.wait(timeout=10)
        try:
            return reserve(other, 5_000)
        except models.BudgetExceeded:
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sum(bool(rid) for rid in pool.map(claim, range(3))) == 1
    assert len(charges(reopened)) == 4
    with pytest.raises(models.BudgetExceeded):
        reserve(reopened, 1)
    reopened.clock = lambda: MIDNIGHT + timedelta(days=31)
    feb = models.budget(reopened)
    assert (feb["spent_micro"], feb["month_spent_micro"], feb["uncertain"]) == (0, 14_000, 4)
    models.confirm_charge(reopened, old, 200, evidence_sha256="a" * 64)
    assert models.budget(reopened)["month_spent_micro"] == 10_000
    with reopened.tx() as t:
        assert models.committed(t, "2026-12") == 10_200


@pytest.mark.parametrize("receipt_first", [True, False], ids=["reconciled", "late-conflict"])
def test_equal_timestamps_do_not_erase_a_late_conflicting_charge(db, receipt_first):
    db.clock = lambda: MIDNIGHT - timedelta(hours=1)
    rid = reserve(db, 5_000)
    db.clock = lambda: MIDNIGHT
    if receipt_first:
        models.settle(db, rid, 0, "unknown", {})
    models.confirm_charge(db, rid, 0, evidence_sha256="b" * 64)
    if not receipt_first:
        models.settle(db, rid, 0, "unknown", {})
    (charge,) = charges(db)
    assert (charge["status"], charge["cost_micro"]) == ("unknown", 5_000)
    report = models.budget(Ledger(db.config, clock=db.clock))
    assert report["billing_conflicts"] == int(not receipt_first)
    assert report["blocked"] is (not receipt_first)
    expected = 0 if receipt_first else 5_000
    assert (report["spent_micro"], report["month_spent_micro"]) == (expected, expected)


@pytest.mark.parametrize("cap", ["daily_cny", "monthly_cny"])
def test_callers_decimal_context_cannot_round_a_hard_cap_up(db, cap):
    setattr(db.config, cap, 1.000009)
    with localcontext(prec=6):
        reserve(db, 1_000_009)
        with pytest.raises(models.BudgetExceeded):
            reserve(db, 1)
    assert models.budget(db)["spent_micro"] == 1_000_009


@pytest.mark.parametrize(("model", "input_rate", "output_rate"), [(FLASH, 2, 8), (PRO, 9, 27)])
@pytest.mark.parametrize("extra", [0, 1], ids=["exact", "one-extra-input-token"])
def test_full_output_and_utf8_input_share_one_prepaid_bound(
    db, model, input_rate, output_rate, extra
):
    def bill(body):
        return answer(len(body) + 1024 + extra, json.loads(body)["max_tokens"], model)

    client, sent = client_for(db, bill, model=model)

    def ask():
        return client.ask("plan", "事件核验", {"text": '换行\n"测试"'}, max_tokens=64)

    if extra:
        with pytest.raises(models.BudgetExceeded):
            ask()
        assert not client.calls
        with pytest.raises(models.BudgetExceeded):
            client.web(query="follow up", priority=True)
    else:
        assert ask() == {"valid": True}
    (body,) = sent
    (charge,) = charges(db)
    bound = (len(body) + 1024) * input_rate + 64 * output_rate
    assert charge["reserved_micro"] == bound
    assert charge["cost_micro"] == bound + extra * input_rate
    assert charge["status"] == ("unknown" if extra else "metered")
    report = models.budget(db)
    assert report["overrun"] == extra and report["blocked"] is bool(extra)
    assert report["spent_micro"] == charge["cost_micro"]


@pytest.mark.parametrize("status", ["metered", "invalid"])
def test_understated_settlement_cannot_hide_a_known_overrun(db, status):
    rid = reserve(db, 5_000)
    # The declared cost is too low. The same token counts at the pinned rates
    # imply 6,080 micro-CNY, above both the declaration and the reservation.
    models.settle(
        db,
        rid,
        120,
        status,
        answer(prompt=3_000)["usage"],
        request={"model": FLASH, "max_tokens": 16},
        model=FLASH,
    )
    (charge,) = charges(db)
    report = models.budget(db)
    assert charge["status"] == "unknown"
    assert (charge["cost_micro"], report["uncertain_micro"], report["overrun"]) == (6_080, 6_080, 1)
    assert report["blocked"]
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1)


@pytest.mark.parametrize(
    ("requested", "max_tokens", "expected"),
    [(FLASH, 10, 120), (FLASH, 9, 5_000), (PRO, 10, 5_000)],
    ids=["consistent", "excess-output", "contradictory-model"],
)
def test_settlement_checks_the_request_against_all_billing_declarations(
    db, requested, max_tokens, expected
):
    rid = reserve(db, 5_000)
    usage = dict(answer()["usage"], requested_model=FLASH, reported_model=FLASH)
    models.settle(
        db,
        rid,
        120,
        "metered",
        usage,
        request={"model": requested, "max_tokens": max_tokens},
        model=FLASH,
    )
    (charge,) = charges(db)
    assert (charge["cost_micro"], charge["status"]) == (
        expected,
        "metered" if expected == 120 else "unknown",
    )
    assert models.budget(db)["spent_micro"] == expected


@pytest.mark.parametrize(
    ("details", "total", "minimum"),
    [
        ({"prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 10_000}, 10_010, 20_080),
        ({"completion_tokens_details": {"reasoning_tokens": 2_000}}, 2_020, 16_040),
    ],
    ids=["cache-breakdown", "reasoning-breakdown"],
)
def test_conflicting_counts_cannot_hide_an_overrun_corroborated_by_the_total(
    db, details, total, minimum
):
    reply = answer()
    # The small top-level counts disagree with *both* the total and its detail.
    # Charge the larger plausible estimate once, never add overlapping counters.
    reply["usage"].update(details, total_tokens=total)
    client, sent = client_for(db, reply)
    with pytest.raises((models.ModelError, models.BudgetExceeded)):
        client.ask("plan", "fixture", {}, max_tokens=16)
    (charge,) = charges(db)
    assert len(sent) == 1 and not client.calls
    assert charge["status"] == "unknown" and charge["reserved_micro"] < minimum
    report = models.budget(db)
    assert (charge["cost_micro"], report["uncertain_micro"]) == (minimum, minimum)
    assert report["overrun"] == 1 and report["blocked"]
    with pytest.raises(models.BudgetExceeded):
        reserve(db, 1)


@pytest.mark.parametrize("misses", [21, 10_000], ids=["within-reservation", "over-month-cap"])
def test_unresolved_usage_affects_next_month_authorization_after_restart(db, misses):
    db.config.monthly_cny = 0.010
    db.clock = lambda: MIDNIGHT - timedelta(seconds=1)
    reply = answer()
    reply["usage"].update(
        prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=misses, total_tokens=misses + 10
    )
    first, attempts = client_for(db, reply)
    with pytest.raises((models.ModelError, models.BudgetExceeded)):
        first.ask("plan", "fixture", {}, max_tokens=16)
    assert len(attempts) == 1 and not first.calls
    (initial,) = charges(db)
    assert initial["status"] == "unknown" and initial["reserved_micro"] < 5_000

    # Outside the daily carry window. The new client has no in-memory denial state.
    reopened = Ledger(db.config, clock=lambda: MIDNIGHT + timedelta(days=1))
    second, sent = client_for(reopened, SEARCH)
    if misses == 21:
        assert second.web(query="updates") == SEARCH
        assert len(sent) == 1
        assert models.budget(reopened)["month_spent_micro"] == initial["reserved_micro"] + 5_000
    else:
        with pytest.raises(models.BudgetExceeded):
            second.web(query="updates")
        assert not sent and charges(reopened) == [initial]


@pytest.mark.parametrize("where", ["error", "search", "chat", "choice"])
def test_explicit_service_errors_cannot_be_delivered_as_success(db, where):
    reply = EMPTY.copy() if where == "search" else answer()
    failure = {"code": 503, "message": "untrusted-diagnostics"}
    if where == "error":
        reply["error"] = failure
    elif where == "choice":
        reply["choices"][0]["error"] = failure
    else:
        reply["errors"] = [failure]
    client, sent = client_for(db, reply)
    with pytest.raises(models.ModelError) as exc:
        if where == "search":
            client.web(query="updates")
        else:
            client.ask("plan", "fixture", {})
    assert len(sent) == 1 and not client.calls
    (charge,) = charges(db)
    assert charge["status"] == "unknown"
    assert charge["cost_micro"] == models.budget(db)["uncertain_micro"] == charge["reserved_micro"]
    with db.tx() as t:
        audit = t.one(
            "SELECT usage_json,response_json FROM receipts JOIN model_calls USING(expense_id)"
        )
    assert "untrusted-diagnostics" not in dumps([str(exc.value), audit])


@pytest.mark.parametrize("status", [402, 503])
def test_intervening_denial_is_rechecked_before_retrying_a_connect_failure(db, monkeypatch, status):
    client, sent = client_for(db, httpx.ConnectError("offline"), httpx.Response(status), EMPTY)

    def intervening_operation(_delay):
        # Deterministically interleave another operation on this client during backoff.
        with pytest.raises(models.ModelError) as exc:
            client.web(query="second")
        assert exc.value.code == f"http_{status}"

    clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=intervening_operation)
    monkeypatch.setattr(models, "time", clock)
    if status == 402:
        with pytest.raises(models.ModelError) as exc:
            client.web(query="first")
        assert exc.value.code == "http_402"
        assert not client.calls
        expected = ["first", "second"]
    else:
        assert client.web(query="first") == EMPTY
        expected = ["first", "second", "first"]
    assert [json.loads(body)["query"] for body in sent] == expected
    assert len(charges(db)) == len(expected)
    assert models.budget(db)["uncertain_micro"] == 10_000


@pytest.mark.parametrize("exhausted", ["deadline", "day", "month"])
def test_retry_after_midnight_cannot_create_an_unsent_charge(db, monkeypatch, exhausted):
    db.clock = lambda: MIDNIGHT - timedelta(milliseconds=100)
    db.config.http_timeout = 1
    if exhausted == "day":
        db.config.daily_cny = 0.005
    elif exhausted == "month":
        db.config.monthly_cny = 0.005
    client, sent = client_for(db, httpx.ConnectTimeout("offline"))
    tick = 0.0

    def backoff(delay):
        nonlocal tick
        # A suspended worker can resume after its operation deadline.
        tick = 1.1 if exhausted == "deadline" else delay
        db.clock = lambda: MIDNIGHT + timedelta(seconds=tick - 0.1)

    monkeypatch.setattr(models, "time", SimpleNamespace(monotonic=lambda: tick, sleep=backoff))
    if exhausted == "deadline":
        with pytest.raises(models.ModelError) as exc:
            client.web(query="updates")
        assert exc.value.code == "timeout"
    else:
        with pytest.raises(models.BudgetExceeded):
            client.web(query="updates")
    assert db.clock() > MIDNIGHT
    assert len(sent) == 1 and not client.calls
    report = models.budget(Ledger(db.config, clock=db.clock))
    assert (len(charges(db)), report["uncertain"], report["uncertain_micro"]) == (1, 1, 5_000)
    assert report["spent_micro"] == report["month_spent_micro"] == 5_000


@pytest.mark.parametrize("purpose", ["discovery", "search"])
def test_unattached_work_cannot_claim_followup_only_allowance(db, purpose):
    db.config.reserve_fraction = 1.0
    client, sent = client_for(db, SEARCH if purpose == "search" else answer())
    with pytest.raises(models.BudgetExceeded):
        if purpose == "search":
            client.web(query="new topics", priority=True)
        else:
            client.ask("discovery", "fixture", {}, priority=True)
    assert not sent and not charges(db)


def test_issue_protects_followup_allowance_then_stops_on_service_denial(db):
    from predictor.nextgen import forecasting, sources
    from predictor.nextgen.contracts import propose

    def index(request):
        assert request.url.path == "/pypi/spendfixture/json"
        releases = {
            f"1.0.{i}": [
                {
                    "yanked": False,
                    "packagetype": "sdist",
                    "filename": f"spendfixture-1.0.{i}.tar.gz",
                    "url": f"https://files.pythonhosted.org/packages/spendfixture-1.0.{i}.tar.gz",
                    "size": 100,
                    "digests": {"sha256": f"{i:064x}"},
                    "upload_time_iso_8601": iso(MIDNIGHT - timedelta(days=day)),
                }
            ]
            for i, day in enumerate([58, 49, 38, 30, 24, 14, 8, 1], 1)
        }
        return httpx.Response(200, json={"info": {"name": "spendfixture"}, "releases": releases})

    feeds = sources.Feeds(db, settings=SimpleNamespace(), transport=httpx.MockTransport(index))
    feed = feeds.fetch("tech:spendfixture")
    qid = propose(feed, now=MIDNIGHT, days=7).enroll(db, "user")
    db.config.reserve_fraction = 1.0
    client, sent = client_for(db, httpx.Response(402))

    def issue(token):
        return forecasting.issue(db, qid, feed=feed, feeds=feeds, client=client, token=token)

    with pytest.raises(models.BudgetExceeded):
        issue("first")
    assert not sent and not charges(db)
    # Create the first real freeze with only the statistical engine in the isolated ledger.
    db.config.model_enabled = False
    initial = issue("statistical")
    assert initial["decision"] == "forecast" and not sent and not charges(db)
    db.clock = lambda: MIDNIGHT + timedelta(minutes=1)
    db.config.model_enabled = True
    with pytest.raises(models.ModelError) as exc:
        issue("followup")
    assert exc.value.code == "http_402"
    (charge,) = charges(db)
    assert len(sent) == 1 and not client.calls
    assert (charge["question_id"], charge["purpose"], charge["status"]) == (
        qid,
        "zero_shot",
        "unknown",
    )
    assert models.budget(db)["uncertain_micro"] == charge["reserved_micro"] > 0
    with db.tx() as t:
        assert t.all("SELECT id FROM freezes") == [{"id": initial["freeze_id"]}]
