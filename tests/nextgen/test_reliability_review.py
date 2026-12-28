"""Offline prospective-ledger invariants. All wire data, clocks and worker exits are fixtures."""

import asyncio
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import (
    backup,
    discovery,
    events,
    forecasting,
    jobs,
    market,
    models,
    operations,
    science,
    settlement,
    sources,
    views,
)
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.contracts import propose
from predictor.nextgen.db import InvalidLedger, Ledger, Tx
from predictor.nextgen.evidence import EvidenceStore, Source, replay
from scripts.watchdog import assess_heartbeat

START = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _unexpected_io(*args, **kwargs):
    pytest.fail("External I/O or settings load in offline review")


def _ledger(home):
    config = Config.model_construct(home=home, database_url=None, provider="none")
    ledger = Ledger(config, clock=lambda: START)
    assert not ledger.pg
    return ledger


@pytest.fixture
def db(tmp_path, monkeypatch):
    # Guard BaseSettings constructors even on failures and retries. No inherited credentials.
    monkeypatch.setattr(Settings, "__init__", _unexpected_io)
    monkeypatch.setattr(Config, "__init__", _unexpected_io)
    monkeypatch.setattr(models, "Settings", Settings.model_construct)
    monkeypatch.setattr(sources, "Settings", Settings.model_construct)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _unexpected_io)
    monkeypatch.setattr(models.ResearchClient, "_post", _unexpected_io)
    monkeypatch.setattr(models.ResearchClient, "_local", _unexpected_io)
    ledger = _ledger(tmp_path)
    ledger.init()
    return ledger


@pytest.fixture
def index(db, monkeypatch):
    """Synthetic public index, using the real adapter, evidence store and rule builder."""
    state = SimpleNamespace(
        releases=[START - timedelta(days=d) for d in (58, 49, 41, 32, 24, 16, 8, 1)],
        server_at=None,
        reads=0,
    )

    def request(feeds, url, params=None):
        assert url.startswith("https://pypi.org/pypi/") and url.endswith("/json")
        package = url.split("/")[-2]
        state.reads += 1
        rows = {}
        for i, at in enumerate(state.releases):
            rows[f"1.0.{i}"] = [
                dict(
                    yanked=False,
                    packagetype="sdist",
                    filename=f"{package}-1.0.{i}.tar.gz",
                    url=f"https://files.pythonhosted.org/packages/{package}-1.0.{i}.tar.gz",
                    size=100,
                    digests={"sha256": f"{i:064x}"},
                    upload_time_iso_8601=iso(at),
                )
            ]
        content = dumps(dict(info={"name": package}, releases=rows)).encode()
        now = feeds.db.clock()
        return sources.Response(url, content, now, state.server_at or now)

    monkeypatch.setattr(sources.Feeds, "request", request)
    return state


@pytest.fixture
def qid(db, index):
    feed = sources.Feeds(db).fetch("tech:reviewlib")
    return propose(feed, now=db.clock(), days=7).enroll(db, "benchmark")


def _claim(db, kind, payload, token="review", **kwargs):
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind=kind, payload=payload, token=token, now=db.now(), **kwargs)
    task = jobs.claim(db, jid=jid)
    assert task
    return task


def _first(db, qid):
    return _claim(db, "research", {"qid": qid, "reason": "首次研究"}, "first:" + qid)


def _scalar(db, sql, *params):
    with db.tx() as t:
        return t.scalar(sql, params)


@contextmanager
def _interrupted_before(monkeypatch, target):
    """Stop only at the selected transaction boundary, then restore the real writer."""
    original = Tx.insert

    def interrupt(t, table, **fields):
        if table == target:
            raise InterruptedError(f"before inserting {table}")
        return original(t, table, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(Tx, "insert", interrupt)
        with pytest.raises(InterruptedError, match=f"before inserting {target}"):
            yield


def test_restore_after_freeze_before_ack_reuses_evidence_and_scores_once(db, qid, index):
    task = _first(db, qid)
    issued = operations.dispatch(db, task)
    assert issued["decision"] == "forecast" and issued["strict_blind"]
    reads = index.reads
    saved = backup.backup(db, db.home / "review.zip")
    restored = _ledger(db.home / "restored")
    result = backup.restore(saved["path"], restored, expected_sha256=saved["sha256"])
    assert result["requeued"] == 1
    with pytest.raises(jobs.LostLease):
        jobs.finish(restored, task, result=issued)
    again = jobs.claim(restored, jid=task["id"])
    recovered = operations.dispatch(restored, again)
    assert recovered == issued and index.reads == reads
    assert jobs.finish(restored, again, result=recovered) == "done"
    assert replay(restored, issued["freeze_id"]) == replay(db, issued["freeze_id"])
    assert restored.integrity()["updates"] == 1
    index.releases.append(START + timedelta(days=2))
    restored.clock = lambda: START + timedelta(days=8)
    label = settlement.settle(restored, qid)
    assert (label["status"], label["outcome"]) == ("verified", 1)
    assert settlement.settle(restored, qid)["reused"]
    assert restored.integrity()["scores"] == len(issued["arms"])
    assert db.integrity()["scores"] == 0


def test_verified_attribution_is_bound_to_the_frozen_forecast_and_idempotent(db, index, qid):
    issued = forecasting.issue(db, qid)
    index.releases.append(START + timedelta(days=2))
    db.clock = lambda: START + timedelta(days=8)
    assert settlement.settle(db, qid)["status"] == "verified"
    db.clock = lambda: START + timedelta(days=8, minutes=1)
    assert science.evolve(db)["attributions"] == 1
    assert science.evolve(db)["attributions"] == 0
    detail = _scalar(db, "SELECT detail FROM attributions WHERE question_id=?", qid)
    assert json.loads(detail)["freeze_id"] == issued["freeze_id"]
    assert db.integrity()["attributions"] == 1


def test_pre_window_cached_index_cannot_certify_absence_or_issue_scores(db, index, qid):
    forecasting.issue(db, qid)
    index.server_at = START  # Even precedes the start of the target window.
    db.clock = lambda: START + timedelta(days=8)
    try:
        result = settlement.settle(db, qid)
    except (sources.DataError, ConnectionError):
        pass  # A retryable source failure is also safe.
    else:
        assert result["status"] in {"pending", "review"}, (result, db.integrity()["scores"])
    counts = db.integrity()
    assert counts["resolutions"] == counts["scores"] == 0


def test_unchanged_but_freshly_confirmed_index_can_certify_absence(db, index, qid):
    db.clock = lambda: START + timedelta(days=8)
    result = settlement.settle(db, qid)
    assert (result["status"], result["outcome"]) == ("verified", 0)
    assert _scalar(db, "SELECT COUNT(*) FROM checks") == 2


def test_issue_rejects_adapter_rows_inconsistent_with_retained_history(db, qid):
    feed = sources.Feeds(db).fetch("tech:reviewlib")
    # A projection dropped one historical release after the official snapshot was stored.
    incomplete = replace(feed, rows=feed.rows[:2] + feed.rows[3:])
    try:
        result = forecasting.issue(db, qid, feed=incomplete)
    except (InvalidLedger, ValueError):
        assert db.integrity()["forecasts"] == 0
        return
    if result and result["decision"] == "forecast":
        item = replay(db, result["freeze_id"])
        read = next(r for r in item["inputs"] if r["consumer"] == "specialist")
        dates = [instant(r["at"]) for r in json.loads(read["document"]["content"])]
        assert read["payload"]["history"] == [
            (b - a).total_seconds() / 86400 for a, b in zip(dates, dates[1:])
        ]


def test_retry_after_deadline_never_reconstructs_missing_forecast(db, qid, index):
    task = _first(db, qid)
    reads = index.reads
    db.clock = lambda: START + timedelta(days=8)
    again = jobs.claim(db, jid=task["id"])
    assert operations.dispatch(db, again)["skipped"]
    assert index.reads == reads
    assert db.integrity()["forecasts"] == 0


@pytest.mark.parametrize("error", [False, True], ids=["success", "failure"])
def test_lost_lease_cannot_publish_research_or_change_next_schedule(db, qid, monkeypatch, error):
    task = _first(db, qid)
    original = sources.Feeds.fetch

    def slow_read(feeds, name, **kwargs):
        db.clock = lambda: instant(task["lease_until"]) + timedelta(seconds=1)
        successor = jobs.claim(db, jid=task["id"])
        assert successor and successor["lease"] != task["lease"]
        if error:
            raise sources.DataError("delayed source failure")
        return original(feeds, name, **kwargs)

    monkeypatch.setattr(sources.Feeds, "fetch", slow_read)
    with pytest.raises((jobs.LostLease, sources.DataError)):
        operations.dispatch(db, task)
    assert db.integrity()["freezes"] == 0
    assert _scalar(db, "SELECT COUNT(*) FROM research WHERE question_id=?", qid) == 0


def test_engine_abstention_is_one_refusal_without_retry_storm(db, qid, index):
    index.releases = index.releases[-3:]  # Two intervals cannot support this estimator.
    task = _first(db, qid)
    jobs.worker(db, task["id"], task["lease"])
    assert _scalar(db, "SELECT decision FROM research WHERE question_id=?", qid) == "refuse"
    assert db.integrity()["forecasts"] == 0
    assert _scalar(db, "SELECT status FROM jobs WHERE id=?", task["id"]) in {"done", "skipped"}


def test_no_freeze_abstention_is_monitored_without_inventing_a_forecast(db, qid, index):
    from predictor.nextgen.interaction import Request, ask

    complete = index.releases
    index.releases = complete[-3:]
    assert forecasting.issue(db, qid, token="initial")["decision"] == "refuse"
    current = ask(db, Request(action="question", question_id=qid))["latest"]
    assert current["decision"] == "refuse" and current["probability"] is None and current["reason"]
    assert "freeze_id" not in current
    assert not operations.watch(db, qid)["affected"]
    index.releases = complete
    assert qid in operations.watch(db, qid)["affected"]
    assert not db.integrity()["forecasts"] and not db.integrity()["scores"]


def test_temporary_source_outage_is_not_counted_as_voluntary_refusal(db, qid, monkeypatch):
    def unavailable(*args, **kwargs):
        raise sources.DataError("pypi.org HTTP 503")

    with monkeypatch.context() as patch:
        patch.setattr(sources.Feeds, "request", unavailable)
        task = _first(db, qid)
        jobs.worker(db, task["id"], task["lease"])
    assert _scalar(db, "SELECT status FROM jobs WHERE id=?", task["id"]) == "retry"
    db.clock = lambda: START + timedelta(minutes=1)
    retry = jobs.claim(db, jid=task["id"])
    assert retry["attempts"] == 2 and jobs.worker(db, retry["id"], retry["lease"]) == 0
    assert _scalar(db, "SELECT COUNT(*) FROM forecasts WHERE arm='official'") == 1
    assert _scalar(db, "SELECT COUNT(*) FROM research WHERE decision='refuse'") == 0


def test_explicit_refusal_is_durable_and_does_not_publish_an_official_probability(db, qid):
    def ask(purpose, *args, **kwargs):
        if purpose == "zero_shot":
            return {"probability": 0.5, "reason": "合成对照"}
        assert purpose == "plan"
        return dict(next="refuse", question="发行间隔", unknown="缺失版本", rationale="来源冲突")

    client = SimpleNamespace(enabled=True, model="fixture", calls=[], ask=ask)
    result = forecasting.issue(db, qid, token="decline", client=client)
    assert result["decision"] == "refuse" and result["probability"] is None
    assert set(result["arms"]) == {"baseline", "specialist", "zero_shot"}
    assert forecasting.issue(db, qid, token="decline", client=client) == result
    assert db.integrity()["research"] == 1
    assert jobs.progress(db)["coverage"] == 0


def test_discovery_retries_do_not_enroll_two_questions_for_one_token(db, index, monkeypatch):
    monkeypatch.setattr(discovery, "search", lambda *a, **kw: [])
    reply = dict(choice="1", value="追踪交付", risk="延期", research="核对发行目录")
    client = SimpleNamespace(enabled=True, calls=[], ask=lambda *a, **kw: reply.copy())
    with _interrupted_before(monkeypatch, "discoveries"):
        discovery.discover(db, "tech", token="one-selection", client=client)
    db.clock = lambda: START + timedelta(minutes=1)
    discovery.discover(db, "tech", token="one-selection", client=client)
    assert db.integrity()["discoveries"] == 1
    assert _scalar(db, "SELECT COUNT(*) FROM questions WHERE cohort='autonomous'") == 1
    assert _scalar(db, "SELECT COUNT(*) FROM jobs WHERE kind='research'") == 1


def test_two_discoveries_recheck_daily_limit_at_commit(db, index, monkeypatch):
    db.config.max_new_per_day = 1
    monkeypatch.setattr(discovery, "search", lambda *a, **kw: [])
    reply = dict(value="核对交付", risk="延期", research="核对发行目录")
    other = SimpleNamespace(enabled=True, calls=[], ask=lambda *a, **kw: dict(choice="2", **reply))

    def delayed_choice(*args, **kwargs):
        # Deterministic interleaving during the first task's model wait, with no threads.
        discovery.discover(db, "tech", token="second", client=other)
        return dict(choice="1", **reply)

    client = SimpleNamespace(enabled=True, calls=[], ask=delayed_choice)
    discovery.discover(db, "tech", token="first", client=client)
    assert _scalar(db, "SELECT COUNT(*) FROM questions WHERE cohort='autonomous'") == 1


def test_worker_cannot_inherit_an_unselected_database(db, monkeypatch):
    # Substitute the entire process environment locally. No subprocess and no actual DSN.
    marker = "unselected-test-backend"
    monkeypatch.setattr(jobs, "os", SimpleNamespace(environ={"FORESIGHT_DATABASE_URL": marker}))
    task = _claim(db, "digest", {})
    seen = {}

    def capture(args, *, env, **kwargs):
        seen.update(env)
        return SimpleNamespace(returncode=1)

    result = jobs.run_one(db, task, runner=capture)
    assert result["status"] == "retry"
    assert seen["FORESIGHT_HOME"] == str(db.home)
    assert seen["FORESIGHT_PROVIDER"] == "none"
    assert seen.get("FORESIGHT_DATABASE_URL") != marker


def test_existing_installation_without_ledger_does_not_silently_start_over(db, monkeypatch):
    # Simulate only metadata surviving a lost volume. Never remove a database.
    missing = _ledger(db.home / "partial")
    missing.home.mkdir()
    (missing.home / "active-protocol").write_text("prospective-1\n", encoding="ascii")
    heartbeat = missing.home / "heartbeat.json"
    heartbeat.write_bytes(dumps(jobs.heartbeat(db)).encode())
    before = heartbeat.read_bytes()
    monkeypatch.setattr(operations, "drain", lambda *args, **kwargs: [])
    try:
        operations.cycle(missing, new=False)
    except (InvalidLedger, FileNotFoundError):
        pass
    assert not missing.path.exists(), "existing deployment silently received a new empty ledger"
    assert heartbeat.read_bytes() == before or json.loads(heartbeat.read_bytes())["status"] != "ok"


def test_missing_research_cannot_be_masked_by_evolution_and_unrelated_checks(db, qid):
    db.clock = lambda: START + timedelta(hours=27)
    sources.Feeds(db).fetch("tech:other")
    task = _claim(db, "evolve", {})
    assert jobs.worker(db, task["id"], task["lease"]) == 0
    assert jobs.progress(db)["coverage"] == 0
    pulse = jobs.heartbeat(db)
    issues = assess_heartbeat(
        dumps(pulse).encode(), now=db.clock(), max_age_seconds=1200, max_success_age_seconds=10800
    )
    assert issues, pulse
    assert views.status(db)["status"] != "ok"


@pytest.mark.parametrize("failure", ["http", "empty"])
def test_settlement_outage_cannot_keep_reporting_healthy(db, qid, index, monkeypatch, failure):
    forecasting.issue(db, qid)
    db.clock = lambda: START + timedelta(days=9)
    sources.Feeds(db).fetch("tech:other")

    def unavailable(*args, **kwargs):
        raise sources.DataError("pypi.org HTTP 503")

    if failure == "empty":
        index.releases = []
    else:
        monkeypatch.setattr(sources.Feeds, "request", unavailable)
    for i in range(3):
        db.clock = lambda i=i: START + timedelta(days=9, hours=4 * i)
        task = _claim(db, "resolve", {"qid": qid}, f"outage-{i}")
        jobs.worker(db, task["id"], task["lease"])
    assert db.integrity()["resolutions"] == 0
    pulse = jobs.heartbeat(db)
    assert pulse["status"] != "ok", pulse


def test_reservations_survive_reopen_protect_followup_and_stop_at_month_cap(db):
    db.config.daily_cny = 1.0
    db.config.monthly_cny = 1.1
    db.config.reserve_fraction = 0.25
    models.reserve(db, 750_000, "discover", "fixture", None)
    restarted = Ledger(db.config, clock=db.clock)
    with pytest.raises(models.BudgetExceeded):
        models.reserve(restarted, 1, "discover", "fixture", None)
    models.reserve(restarted, 250_000, "refresh", "fixture", None, priority=True)
    with pytest.raises(models.BudgetExceeded):
        models.reserve(db, 1, "refresh", "fixture", None, priority=True)
    restarted.clock = lambda: START + timedelta(days=1)
    models.reserve(restarted, 100_000, "refresh", "fixture", None, priority=True)
    with pytest.raises(models.BudgetExceeded):
        models.reserve(restarted, 1, "refresh", "fixture", None, priority=True)
    assert models.budget(restarted)["uncertain"] == 3


class _Reply(models.ResearchClient):
    """Exercise only local parsing/accounting with a scripted result and no transport."""

    enabled = True

    def __init__(self, db, response):
        super().__init__(db, settings=SimpleNamespace(deepseek_model="deepseek-flash"))
        self.response = response

    def _post(self, *args, **kwargs):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _answer(**overrides):
    response = dict(
        model="deepseek-flash",
        usage=dict(prompt_tokens=20, completion_tokens=10, total_tokens=30),
        choices=[dict(finish_reason="stop", message={"content": '{"valid":true}'})],
    )
    return {**response, **overrides}


def test_timeout_retains_reservation_and_empty_answer_never_counts_as_success(db):
    timed_out = _Reply(db, models.ModelError("timeout"))
    with pytest.raises(models.ModelError):
        timed_out.ask("plan", "fixture", {})
    assert models.budget(db)["uncertain"] == 1
    assert (
        models.budget(db)["spent"]
        == _scalar(db, "SELECT reserved_micro FROM expenses") / models.SCALE
    )
    blank = _Reply(db, _answer(choices=[dict(finish_reason="stop", message={"content": "  "})]))
    with pytest.raises(models.ModelError):
        blank.ask("plan", "fixture", {})
    assert blank.calls == [] and timed_out.calls == []


def test_valid_reply_is_metered_and_only_documented_cost_remains(db):
    client = _Reply(db, _answer())
    assert client.ask("plan", "fixture", {}) == {"valid": True}
    rate_in, rate_out = models.RATES[client.model]
    expected = 20 * rate_in + 10 * rate_out
    assert models.budget(db)["spent"] == expected / models.SCALE
    assert models.budget(db)["uncertain"] == 0
    assert db.integrity()["receipts"] == 1


def test_contradictory_usage_must_not_release_the_reservation(db):
    response = _answer(usage=dict(prompt_tokens=0, completion_tokens=0, total_tokens=30))
    client = _Reply(db, response)
    try:
        client.ask("plan", "fixture", {})
    except (models.ModelError, models.BudgetExceeded):
        pass
    reserved = _scalar(db, "SELECT reserved_micro FROM expenses")
    budget = models.budget(db)
    assert budget["spent"] >= reserved / models.SCALE, budget
    assert budget["uncertain"] == 1


def test_unapproved_reply_model_must_not_be_used_as_the_requested_model(db):
    client = _Reply(db, _answer(model="unregistered-test-model"))
    with pytest.raises((models.ModelError, models.BudgetExceeded)):
        client.ask("plan", "fixture", {})
    assert not client.calls
    assert (
        models.budget(db)["spent"]
        >= _scalar(db, "SELECT reserved_micro FROM expenses") / models.SCALE
    )


def test_ambiguous_search_response_is_not_a_confirmed_zero_cost_call(db):
    client = _Reply(db, {"error": "incomplete response"})
    try:
        client.web(query="fixture")
    except models.ModelError:
        pass
    budget = models.budget(db)
    assert budget["uncertain"] == 1 and budget["spent"] >= models.WEB_CALL / models.SCALE, budget


def test_disabled_provider_never_reserves_or_requests_a_model(db):
    client = models.ResearchClient(db)
    assert not client.enabled
    with pytest.raises(models.ModelError):
        client.ask("plan", "fixture", {})
    with pytest.raises(models.ModelError):
        client.web(query="fixture")
    assert db.integrity()["expenses"] == 0


def test_mid_freeze_interruption_rolls_back_then_reissues_once(db, qid, monkeypatch):
    with _interrupted_before(monkeypatch, "updates"):
        forecasting.issue(db, qid, token="one-forecast")
    counts = db.integrity()
    assert all(counts[k] == 0 for k in ("freezes", "forecasts", "updates"))
    assert counts["registrations"] == 1
    db.clock = lambda: START + timedelta(minutes=1)
    result = forecasting.issue(db, qid, token="one-forecast")
    assert result["issued_at"] == db.now()
    assert forecasting.issue(db, qid, token="one-forecast") == result
    assert db.integrity()["updates"] == 1


def test_unavailable_documents_and_market_quotes_are_excluded_from_blind_inputs(db, qid):
    store = EvidenceStore(db)
    doc = _scalar(db, "SELECT id FROM evidence")
    with pytest.raises(ValueError):
        store.read(doc, as_of=START - timedelta(microseconds=1), strict=True)
    with pytest.raises(InvalidLedger):
        market.observe(db, "no-freeze", transport=httpx.MockTransport(_unexpected_io))
    forecasting.issue(db, qid)
    db.clock = lambda: START + timedelta(seconds=10)
    sid = _signal(db, qid, quote=True)
    quote_doc = _scalar(db, "SELECT evidence_id FROM signals WHERE id=?", sid)
    for strict in (True, False):
        with pytest.raises(ValueError):
            store.read(quote_doc, as_of=db.clock(), strict=strict)


def test_settlement_checks_adapter_rows_against_retained_evidence(db, qid):
    db.clock = lambda: START + timedelta(days=8)
    feed = sources.Feeds(db).fetch("tech:reviewlib")
    different = replace(feed, rows=feed.rows[1:])
    try:
        result = settlement.settle(db, qid, feeds=SimpleNamespace(fetch=lambda *a, **kw: different))
    except InvalidLedger:
        pass
    else:
        assert result["status"] in {"pending", "review"}
    assert db.integrity()["resolutions"] == 0


@pytest.mark.parametrize("interrupt", [False, True], ids=["restored", "post_commit_interrupt"])
def test_old_backup_must_not_reopen_the_same_spending_allowance(db, monkeypatch, interrupt):
    db.config.daily_cny = db.config.monthly_cny = 1.0
    saved = backup.backup(db, db.home / "prior.zip")
    # The original ledger consumes its entire allowance *after* the recovery point.
    rid = models.reserve(db, models.SCALE, "refresh", "fixture", None, priority=True)
    models.settle(db, rid, models.SCALE, "metered", {})
    assert models.budget(db)["spent"] == 1.0
    restored = _ledger(db.home / "restored")
    restored.config.daily_cny = restored.config.monthly_cny = 1.0
    restored.clock = lambda: START + timedelta(hours=1)
    if interrupt:

        def stop_after_commit():
            raise InterruptedError("interrupted at the post-commit integrity check")

        with monkeypatch.context() as patch:
            patch.setattr(restored, "integrity", stop_after_commit)
            with pytest.raises(InterruptedError):
                backup.restore(saved["path"], restored, expected_sha256=saved["sha256"])
    else:
        backup.restore(saved["path"], restored, expected_sha256=saved["sha256"])
    restored = Ledger(restored.config, clock=restored.clock)
    # No external reconciliation took place. A second authorization must fail closed.
    with pytest.raises((models.BudgetExceeded, InvalidLedger)):
        models.reserve(restored, models.SCALE, "refresh", "fixture", None, priority=True)


def test_public_and_internal_read_routes_are_separate_and_private_replay_is_uncached(
    db, qid, monkeypatch
):
    from predictor.web import server

    issued = forecasting.issue(db, qid)
    monkeypatch.setattr(
        server, "Settings", lambda: Settings.model_construct(db_path=str(db.home / "unused"))
    )
    monkeypatch.setattr(server, "Storage", _unexpected_io)
    public = server.create_app(mode="public")
    internal = server.create_app(mode="internal")
    internal.state.next_config = db.config
    routes = [r for r in internal.routes if r.path.startswith("/api/v2/")]
    assert routes and all(r.methods <= {"GET", "HEAD"} for r in routes)
    assert not any(r.path.startswith("/api/v2/") for r in public.routes)
    path = "/api/v2/replay/" + issued["freeze_id"]
    before = db.integrity()

    async def request(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.get(path)

    assert asyncio.run(request(public)).status_code == 404
    response = asyncio.run(request(internal))
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["freeze"]["question_id"] == qid
    assert db.integrity() == before


def test_inflight_resolution_cannot_bypass_a_new_manual_review(db, qid, index):
    forecasting.issue(db, qid)
    db.clock = lambda: START + timedelta(days=8)
    index.releases.append(START + timedelta(days=3))

    def conflicting(*args, **kwargs):
        raise sources.Conflict("official source identity changed")

    def delayed_fetch(*args, **kwargs):
        feed = sources.Feeds(db).fetch(*args, **kwargs)
        # A different verifier reports a conflict before the first verifier commits.
        db.clock = lambda: START + timedelta(days=8, seconds=1)
        review = settlement.settle(db, qid, feeds=SimpleNamespace(fetch=conflicting))
        assert review["status"] == "review"
        db.clock = lambda: START + timedelta(days=8, seconds=2)
        return feed

    result = settlement.settle(db, qid, feeds=SimpleNamespace(fetch=delayed_fetch))
    counts = db.integrity()
    assert (result["status"], counts["resolutions"], counts["scores"]) == ("review", 0, 0)


def _signal(db, qid, *, quote):
    source = Source(
        url="https://example.org/observation",
        source="local fixture",
        title="合成信号",
        summary="外部信号变化",
        fetched_at=db.clock(),
        content='{"state":"changed"}',
        retention="facts",
        trust="market" if quote else "primary",
    )
    doc = EvidenceStore(db).collect(source, structured=not quote, quote=quote)
    q, _, _ = events.question(db, qid)
    with db.tx(write=True) as t:
        assert events.signal(t, db.now(), q["event_id"], "变化", doc["id"], unique="change") == [
            qid
        ]
        return t.scalar("SELECT id FROM signals WHERE question_id=?", [qid])


def test_clock_rollback_cannot_consume_a_future_signal(db, qid):
    forecasting.issue(db, qid, token="initial")
    db.clock = lambda: START + timedelta(minutes=6)
    sid = _signal(db, qid, quote=False)
    db.clock = lambda: START + timedelta(minutes=3)
    operations.schedule(db, new=False)
    jid = _scalar(db, "SELECT id FROM jobs WHERE kind='refresh'")
    if jid:
        task = jobs.claim(db, jid=jid)
        if task:
            jobs.worker(db, task["id"], task["lease"])
    assert _scalar(db, "SELECT COUNT(*) FROM signal_receipts WHERE signal_id=?", sid) == 0
    assert db.integrity()["freezes"] == 1


def test_nonblind_hypotheses_do_not_enter_a_strict_followup(db, qid):
    forecasting.issue(db, qid, token="initial")
    db.clock = lambda: START + timedelta(minutes=1)
    sid = _signal(db, qid, quote=True)
    histories = []
    calls = []

    def answer(purpose, system, context, **kwargs):
        calls.append(dict(purpose=purpose, micro=0))
        if purpose == "zero_shot":
            return {"probability": 0.5, "reason": "合成对照"}
        if purpose == "plan":
            return dict(next="finish", question="交付", unknown="时间", rationale="完成")
        assert purpose == "synthesis"
        histories.append(context["previous_hypotheses"])
        return dict(
            support_id="A",
            against_id="A",
            check_id="A",
            support="历史有发布",
            against="间隔不稳定",
            driver="preview",
            unknown="发布节奏",
            h=0.5,
            yes_if_h=0.6,
            yes_other=0.4,
            reason="按历史估计",
            prior_check="uncertain",
            check_reason="尚未发生",
            data_quality="usable",
        )

    client = SimpleNamespace(enabled=True, model="fixture", calls=calls, ask=answer)
    triggered = forecasting.issue(db, qid, signals=(sid,), token="triggered", client=client)
    assert not triggered["strict_blind"] and not histories[-1]
    db.clock = lambda: START + timedelta(minutes=2)
    calls.clear()
    regular = forecasting.issue(db, qid, token="regular", client=client)
    assert not regular["strict_blind"] or not histories[-1], histories[-1]


def test_observed_event_does_not_generate_endless_refresh_jobs(db, index, qid):
    forecasting.issue(db, qid, token="initial")
    index.releases.append(START + timedelta(minutes=10))
    db.clock = lambda: START + timedelta(minutes=20)
    operations.watch(db, qid)
    operations.schedule(db, new=False)
    first = _scalar(db, "SELECT id FROM jobs WHERE kind='refresh'")
    if first:
        for i in range(3):
            db.clock = lambda i=i: START + timedelta(minutes=20 + i)
            task = jobs.claim(db, jid=first)
            if task:
                jobs.worker(db, first, task["lease"])
    db.clock = lambda: START + timedelta(minutes=25)
    operations.schedule(db, new=False)
    assert _scalar(db, "SELECT COUNT(*) FROM forecasts WHERE arm='official'") == 1
    assert _scalar(db, "SELECT COUNT(*) FROM jobs WHERE kind='refresh'") <= 1
    assert _scalar(db, "SELECT COUNT(*) FROM jobs WHERE kind='refresh' AND status='failed'") == 0


def test_critical_overrun_stops_new_calls_and_reaches_health_monitor(db, qid):
    task = _first(db, qid)
    assert jobs.worker(db, task["id"], task["lease"]) == 0
    rid = models.reserve(db, 400, "plan", "fixture", qid)
    models.settle(db, rid, 401, "metered", {})
    with pytest.raises(models.BudgetExceeded):
        models.reserve(db, 1, "plan", "fixture", qid, priority=True)
    assert jobs.heartbeat(db)["status"] != "ok"


@pytest.mark.parametrize("first_hit", [True, False], ids=["disappeared", "appeared_later"])
def test_retry_preserves_the_first_complete_post_window_observation(
    db, qid, index, monkeypatch, first_hit
):
    forecasting.issue(db, qid)
    if first_hit:
        index.releases.append(START + timedelta(days=3))
    db.clock = lambda: START + timedelta(days=8)
    with _interrupted_before(monkeypatch, "adjudications"):
        settlement.settle(db, qid)
    assert db.integrity()["resolutions"] == 0
    assert _scalar(db, "SELECT COUNT(*) FROM checks WHERE checked_at=?", db.now()) == 1
    if first_hit:
        index.releases.pop()
    else:
        index.releases.append(START + timedelta(days=3))
    db.clock = lambda: START + timedelta(days=8, minutes=1)
    retry = settlement.settle(db, qid)
    assert retry["status"] in {"review", "pending"} or (
        retry["status"] == "verified" and retry["outcome"] == int(first_hit)
    ), retry


def test_shifted_first_observation_must_not_requalify_a_late_forecast(db, qid, index, monkeypatch):
    db.clock = lambda: START + timedelta(days=4)
    forecasting.issue(db, qid)
    index.releases.append(START + timedelta(days=2))
    db.clock = lambda: START + timedelta(days=8)
    with _interrupted_before(monkeypatch, "adjudications"):
        settlement.settle(db, qid)
    index.releases[-1] = START + timedelta(days=6)
    db.clock = lambda: START + timedelta(days=8, minutes=1)
    settlement.settle(db, qid)
    report = science.report(db, "benchmark", "first")
    answered = sum(row["status"] == "answered" for row in report["primary_rows"])
    assert (db.integrity()["scores"], answered) == (0, 0), "forecast follows the first event"


def test_same_sec_url_different_form_cannot_create_a_false_conflict(db, monkeypatch):
    cik = "0000000001"

    def request(feeds, url, params=None):
        assert url == f"https://data.sec.gov/submissions/CIK{cik}.json"
        rows = dict(
            form=["10-Q", "8-K"],
            items=["", "2.02"],
            acceptanceDateTime=[iso(START + timedelta(days=3)), iso(START - timedelta(days=2))],
            accessionNumber=["0000000001-26-000002", "0000000001-26-000001"],
        )
        if db.clock() == START:
            rows = {k: v[1:] for k, v in rows.items()}
        payload = dumps(dict(cik=cik, name="Fixture Co", filings={"recent": rows}))
        return sources.Response(url, payload.encode(), db.clock(), db.clock())

    monkeypatch.setattr(sources.Feeds, "request", request)
    feeds = sources.Feeds(db)
    target = feeds.fetch(f"corporate:{cik}:2.02")
    qid = propose(target, now=START, days=7).enroll(db, "benchmark")
    db.clock = lambda: START + timedelta(days=10)
    other = feeds.fetch(f"corporate:{cik}:10-Q")
    assert other.source == target.source and other.metric != target.metric
    db.clock = lambda: START + timedelta(days=10, minutes=1)
    result = settlement.settle(db, qid)
    assert (result["status"], result["outcome"]) == ("verified", 0), result


def test_watch_cannot_publish_a_signal_after_lease_takeover(db, qid, index, monkeypatch):
    forecasting.issue(db, qid)
    db.clock = lambda: START + timedelta(hours=2)
    index.releases.append(START + timedelta(hours=1))
    task = _claim(db, "watch", {"qid": qid})
    original = sources.Feeds.fetch

    def slow_fetch(feeds, adapter, **kwargs):
        db.clock = lambda: instant(task["lease_until"]) + timedelta(seconds=1)
        assert jobs.claim(db, jid=task["id"])["lease"] != task["lease"]
        return original(feeds, adapter, **kwargs)

    monkeypatch.setattr(sources.Feeds, "fetch", slow_fetch)
    assert jobs.worker(db, task["id"], task["lease"]) == 3
    assert db.integrity()["signals"] == 0


def test_unacknowledged_engine_refusal_is_not_duplicated_on_reclaim(db, qid, index):
    index.releases = index.releases[-3:]
    task = _first(db, qid)
    decision = operations.dispatch(db, task)
    assert decision["decision"] == "refuse"
    db.clock = lambda: instant(task["lease_until"]) + timedelta(seconds=1)
    recovered = jobs.claim(db, jid=task["id"])
    if recovered:
        assert operations.dispatch(db, recovered)["decision"] == "refuse"
    assert _scalar(db, "SELECT COUNT(*) FROM research WHERE decision='refuse'") == 1
    assert db.integrity()["forecasts"] == 0


def test_routine_update_after_observation_does_not_retry_a_closed_target(db, qid, index):
    forecasting.issue(db, qid)
    index.releases.append(START + timedelta(minutes=10))
    db.clock = lambda: START + timedelta(minutes=20)
    operations.watch(db, qid)
    db.clock = lambda: START + timedelta(hours=37)
    operations.schedule(db, new=False)
    jid = _scalar(db, "SELECT id FROM jobs WHERE kind='refresh'")
    if jid:
        task = jobs.claim(db, jid=jid)
        if task:
            jobs.worker(db, jid, task["lease"])
    assert _scalar(db, "SELECT COUNT(*) FROM forecasts WHERE arm='official'") == 1
    assert (
        _scalar(
            db, "SELECT COUNT(*) FROM jobs WHERE kind='refresh' AND status IN ('retry','failed')"
        )
        == 0
    )


def test_observation_for_one_window_must_not_suppress_another_window(db, qid, index):
    forecasting.issue(db, qid)
    db.clock = lambda: START + timedelta(hours=1)
    feed = sources.Feeds(db).fetch("tech:reviewlib")
    later = propose(feed, now=db.clock(), days=7).enroll(db, "user")
    # An entry first seen later was uploaded inside the first window only.
    published = START + timedelta(minutes=30)
    index.releases.append(published)
    db.clock = lambda: START + timedelta(hours=2)
    assert (
        events.question(db, qid)[1].window_start
        < published
        < events.question(db, later)[1].window_start
    )
    operations.watch(db, qid)
    operations.schedule(db, new=False)
    with db.tx() as t:
        queued = t.all("SELECT payload FROM jobs WHERE kind='research' AND status='queued'")
    assert later in [json.loads(j["payload"])["qid"] for j in queued]


@pytest.mark.parametrize("first", ["refuse", "forecast"])
def test_one_issue_token_cannot_commit_both_a_refusal_and_a_forecast(db, qid, index, first):
    # The inner request completes while the outer one waits for a source.
    def slow_read(adapter):
        complete = index.releases
        index.releases = complete[-3:] if first == "refuse" else complete
        initial = forecasting.issue(db, qid, token="same-operation")
        assert initial["decision"] == first
        index.releases = complete if first == "refuse" else complete[-3:]
        return sources.Feeds(db).fetch(adapter)

    feeds = SimpleNamespace(fetch=slow_read)
    result = forecasting.issue(db, qid, token="same-operation", feeds=feeds)
    replayed = forecasting.issue(db, qid, token="same-operation")
    assert (result["decision"], replayed["decision"], db.integrity()["research"]) == (
        first,
        first,
        1,
    )
    assert _scalar(db, "SELECT COUNT(*) FROM forecasts WHERE arm='official'") == int(
        first == "forecast"
    )


def test_panel_cannot_enroll_or_enqueue_research_after_lease_takeover(db, index, monkeypatch):
    task = _claim(db, "panel", {"adapter": "tech:transformers"})
    original = sources.Feeds.fetch

    def slow_fetch(feeds, adapter, **kwargs):
        db.clock = lambda: instant(task["lease_until"]) + timedelta(seconds=1)
        assert jobs.claim(db, jid=task["id"])["lease"] != task["lease"]
        return original(feeds, adapter, **kwargs)

    monkeypatch.setattr(sources.Feeds, "fetch", slow_fetch)
    assert jobs.worker(db, task["id"], task["lease"]) == 3
    assert db.integrity()["questions"] == 0
    assert _scalar(db, "SELECT COUNT(*) FROM jobs WHERE kind='research'") == 0


def test_custom_active_home_health_does_not_use_archive_existence(db, monkeypatch):
    from predictor.web import server

    (db.home / "active-protocol").write_text("prospective-1\n", encoding="ascii")
    pulse = jobs.heartbeat(db)
    assert pulse["status"] == "degraded"
    # An existing file in the legacy slot cannot confer health on the private ledger.
    monkeypatch.setattr(server, "Settings", lambda: Settings.model_construct(db_path=str(db.path)))
    monkeypatch.setattr(server, "Storage", _unexpected_io)
    app = server.create_app(mode="internal")
    app.state.next_config = db.config

    async def read_health():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.get("/api/health")

    response = asyncio.run(read_health())
    assert response.status_code == 200 and response.json()["status"] == "degraded"


def test_disabled_models_and_zero_cap_also_apply_to_dashboard_probes(db, monkeypatch):
    from predictor.ops import probes
    from predictor.web import server

    db.config.offline = True
    db.config.daily_cny = db.config.monthly_cny = 0
    attempted = []
    fake = SimpleNamespace(
        chat=lambda *a, **k: attempted.append("chat"),
        search=lambda *a, **k: attempted.append("search") or [],
    )
    monkeypatch.setattr(
        server, "Settings", lambda: Settings.model_construct(db_path=str(db.home / "unused"))
    )
    monkeypatch.setattr(server, "Storage", _unexpected_io)
    monkeypatch.setattr(probes, "Settings", lambda: SimpleNamespace(llm_client_kwargs={}))
    monkeypatch.setattr(probes, "LLMClient", lambda **kw: fake)
    monkeypatch.setattr(probes, "_probe_quotes", lambda: {})
    monkeypatch.setattr(probes, "_probe_scheduler", lambda: {})
    monkeypatch.setattr(probes, "_cache", {})
    monkeypatch.setattr(probes, "_refreshing", False)
    app = server.create_app(mode="internal")
    app.state.next_config = db.config

    async def refresh():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            return await client.post("/api/ops/health/refresh")

    response = asyncio.run(refresh())
    assert response.status_code < 500
    assert not attempted
    assert db.integrity()["expenses"] == 0
