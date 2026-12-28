"""Multi-cycle scheduling with a real SQLite ledger and an in-memory upstream."""

import json
import os
import shutil
import socket
import subprocess
import sys
from datetime import timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
from test_associations import _macro
from test_host_recovery import NODE_FIXTURE
from test_host_recovery import host as host
from test_transport_feed import VOLUMES, _files
from test_unrate_terms import _pair

from predictor.config import Settings
from predictor.nextgen import contracts, forecasting, jobs, market, operations, sources, transport
from predictor.nextgen.common import Config, instant, iso
from predictor.nextgen.db import Ledger

START = instant("2026-12-10T05:00:00Z")
MIDNIGHT = instant("2026-12-11T00:00:00Z")
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)


class _Clock:
    at = START

    def __call__(self):
        return self.at


class _SQLite(Config):
    def dsn(self):
        return None


def _forbid(*args, **kwargs):
    pytest.fail("Unexpected settings, network or process access")


def _inline(db, task):
    # Keep claim, lease checks, dispatch, exception handling and acknowledgements real.
    jobs.worker(db, task["id"], task["lease"])
    with db.tx() as t:
        return t.one("SELECT id,kind,status,attempts,error FROM jobs WHERE id=?", [task["id"]])


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Config, "__init__", _forbid)
    monkeypatch.setattr(Settings, "__init__", _forbid)
    monkeypatch.setattr(sources, "Settings", Settings.model_construct)
    monkeypatch.setattr(socket.socket, "connect", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid)
    monkeypatch.setattr(jobs, "run_one", _inline)
    cfg = _SQLite.model_construct(
        home=tmp_path,
        database_url=None,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    clock = _Clock()
    monkeypatch.setattr(jobs, "time", SimpleNamespace(monotonic=lambda: clock().timestamp()))
    ledger = Ledger(cfg, clock=clock)
    assert not ledger.pg and ledger.init()
    return ledger


@pytest.fixture
def routes(monkeypatch):
    handlers = {}
    client = httpx.Client

    def respond(request):
        if request.url.host not in handlers:
            pytest.fail("Unexpected HTTP destination")
        return handlers[request.url.host](request)

    def offline(**options):
        options["transport"] = httpx.MockTransport(respond)
        options["trust_env"] = False
        return client(**options)

    monkeypatch.setattr(httpx, "Client", offline)
    return handlers


@pytest.fixture
def sec(db, routes):
    """Different issuers, each with a complete, unchanged SEC filing history."""
    state = SimpleNamespace(calls=[], limits=[], delay=0)
    dates = [iso(START - timedelta(days=d)) for d in (1, 92, 183, 273, 365, 456, 552, 643)]

    def respond(request):
        cik = request.url.path.split("CIK")[1].removesuffix(".json")
        state.calls.append(db.now())
        if state.limits:
            return httpx.Response(429, headers={"Retry-After": str(state.limits.pop(0))})
        db.clock.at += state.delay * SECOND
        recent = dict(
            form=["10-Q"] * len(dates),
            items=[""] * len(dates),
            acceptanceDateTime=dates,
            accessionNumber=[f"{cik}-26-{i:06d}" for i in range(len(dates))],
        )
        return httpx.Response(
            200,
            json=dict(cik=cik, name=f"Company {cik}", filings={"recent": recent}),
            headers={"Date": format_datetime(db.clock())},
        )

    routes["data.sec.gov"] = respond
    return state


def _enroll(db, until, number=1):
    feed = sources.Feeds(db).fetch(f"corporate:{number:010d}:10-Q")
    return contracts.propose(feed, now=db.clock(), until=until).enroll(db)


def _value(db, sql, *params):
    with db.tx() as t:
        return t.scalar(sql, params)


def test_exhausted_resolve_still_honors_retry_after_across_utc_midnight(db, sec):
    end = MIDNIGHT - 5 * MINUTE
    qid = _enroll(db, end)
    sec.calls.clear()
    sec.limits = [60, 60, 1800]
    for elapsed in (0, 61, 122):
        db.clock.at = end + elapsed * SECOND
        [attempt] = operations.urgent_cycle(db)["jobs"]
        assert attempt["kind"] == "resolve"
    assert attempt["status"] == "failed" and len(sec.calls) == 3
    reset = db.clock() + 1801 * SECOND
    assert _value(db, "SELECT due_at FROM jobs WHERE id=?", attempt["id"]) == iso(reset)

    reopened = Ledger(db.config, clock=db.clock)
    for when in (MIDNIGHT, reset - SECOND):
        db.clock.at = when
        operations.urgent_cycle(reopened)
    assert len(sec.calls) == 3, (sec.calls, iso(reset))
    db.clock.at = reset
    operations.urgent_cycle(reopened)
    assert sec.calls[3:] == [iso(reset)]
    assert _value(db, "SELECT status FROM adjudications WHERE question_id=?", qid) == "pending"


def test_watch_slot_cannot_overtake_an_earlier_rate_limited_watch(db, sec):
    db.clock.at = MIDNIGHT - 10 * MINUTE
    qid = _enroll(db, MIDNIGHT + timedelta(days=1))
    assert forecasting.issue(db, qid)["decision"] == "forecast"
    sec.calls.clear()
    sec.limits = [600]
    before = MIDNIGHT - 10 * SECOND
    reset = before + 601 * SECOND
    for when in (before, MIDNIGHT, MIDNIGHT + 2 * MINUTE, reset):
        db.clock.at = when
        operations.schedule(db, new=False)
        jobs.drain(db, kinds=("watch",))
    assert sec.calls == [iso(before), iso(reset)]
    assert _value(db, "SELECT COUNT(*) FROM freezes WHERE question_id=?", qid) == 1


def test_expired_unissued_study_cannot_look_healthy_for_six_hours(db, sec):
    db.clock.at = MIDNIGHT - 10 * MINUTE
    qid = _enroll(db, MIDNIGHT)
    operations.schedule(db, new=False)
    # A power loss spans the last possible issue. The SEC check can still succeed.
    reopened = Ledger(db.config, clock=db.clock)
    db.clock.at = MIDNIGHT + MINUTE
    operations.schedule(reopened, new=False)
    jobs.drain(reopened, kinds=("resolve", "research", "evolve"))
    assert _value(db, "SELECT status FROM jobs WHERE kind='research'") == "skipped"
    assert _value(db, "SELECT status FROM adjudications WHERE question_id=?", qid) == "pending"
    assert not _value(db, "SELECT COUNT(*) FROM freezes")
    beat = jobs.heartbeat(reopened)
    assert beat["last_success_at"] == db.now()
    assert beat["status"] == "degraded" and beat["details"]["missing_studies"] == 1


@pytest.mark.parametrize("lost_attempt", [1, 3], ids=["first-lease", "last-lease"])
def test_restart_uses_the_last_available_eia_edition_in_the_first_cycle(db, routes, lost_attempt):
    """At the next wake the workbook will already describe a different week."""
    publish = instant("2026-12-16T15:30:00Z")
    rollover = instant("2026-12-23T15:30:00Z")
    editions = [_files(VOLUMES[:n]) for n in (154, 155, 156)]
    calls = []

    def respond(request):
        now = db.clock()
        if publish <= now < publish + 2 * MINUTE:
            return httpx.Response(429, headers={"Retry-After": "60"})
        edition = int(now >= publish) + int(now >= rollover)
        calls.append((now, edition))
        return httpx.Response(
            200,
            content=editions[edition][str(request.url)],
            headers={"Date": format_datetime(now)},
        )

    for url in editions[0]:
        routes[httpx.URL(url).host] = respond
    feed = sources.Feeds(db).fetch(transport.IMPORTS)
    proposal = contracts.propose(feed, now=db.clock())
    assert proposal.rule.window_end == publish
    qid = proposal.enroll(db)
    issued = forecasting.issue(db, qid, feed=feed)
    assert issued["decision"] == "forecast"
    db.clock.at = publish
    for _ in range(lost_attempt - 1):
        [job] = operations.urgent_cycle(db)["jobs"]
        assert job["status"] == "retry"
        db.clock.at += 61 * SECOND
    operations.schedule(db, new=False, urgent=True)
    lost = jobs.claim(db, kinds=("resolve",))
    assert lost["attempts"] == lost_attempt
    # Power off before dispatch. Both schedulers can wake before either starts draining.
    reopened = Ledger(db.config, clock=db.clock)
    db.clock.at = rollover - 45 * SECOND
    operations.schedule(reopened, new=False)
    first = operations.urgent_cycle(reopened)
    db.clock.at += MINUTE
    second = operations.urgent_cycle(reopened)
    assert jobs.worker(reopened, lost["id"], lost["lease"]) == 3
    assert _value(db, "SELECT outcome FROM resolutions WHERE question_id=?", qid) == int(
        VOLUMES[-2] > VOLUMES[-3]
    ), (first["jobs"], second["jobs"], calls)
    assert _value(db, "SELECT COUNT(*) FROM scores") == len(issued["arms"]) > 0
    assert {edition for _, edition in calls} == {0, 1}


def _verifier_rounds(host):
    """Replay launch times from the isolated host, with the main worker still busy."""
    if not shutil.which("node"):
        # Also exercise the queue on Python-only installations.
        return [(minute * 60, 40) for minute in range(8)]
    trace = """
    const rounds = [];
    globalThis.setTimeout = () => ({unref(){}});
    await start();
    for (let seconds = 0; seconds <= 420; seconds += 5) {
      if (seconds) { now += 5000; tick(); }
      if (of('verifier').length > rounds.length) {
        const verifier = of('verifier').at(-1);
        const budget = Number(verifier.args[verifier.args.indexOf('--seconds') + 1]);
        rounds.push([seconds, budget]);
        verifier.emit('exit', 0, null);
      }
      of('watchdog').at(-1)?.emit('exit', 0, null);
    }
    assert.equal(of('worker').length, 1);
    console.log(JSON.stringify(rounds));
    """
    result = subprocess.run(
        ["node", "--input-type=module", "-", sys.executable],
        cwd=host.root,
        input=NODE_FIXTURE + trace,
        env={
            k: os.environ[k]
            for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
            if k in os.environ
        },
        text=True,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("backlog", [0, 30], ids=["empty", "simultaneous-deadlines"])
def test_supervised_verifier_keeps_the_five_minute_quote_window(db, sec, routes, host, backlog):
    rounds = _verifier_rounds(host)
    end = instant("2026-12-15T23:59:55Z")
    for number in range(1, backlog + 1):
        _enroll(db, end, number)
    db.clock.at = end
    assert operations.schedule(db, new=False, urgent=True)["slots"] == backlog

    db.clock.at += SECOND
    feed = _macro(db, "UNRATE")
    proposal = contracts.propose(feed, now=db.clock(), threshold=4)
    qid = proposal.enroll(db)
    _, book = _pair()
    seen = []

    def quote(request):
        assert str(request.url) == market.KALSHI + book["ticker"]
        seen.append(db.clock())
        return httpx.Response(
            200, json={"market": book}, headers={"Date": format_datetime(db.clock())}
        )

    routes[httpx.URL(market.KALSHI).host] = quote
    issued = forecasting.issue(db, qid, feed=feed)
    assert issued["strict_blind"] and issued["decision"] == "forecast" and not seen
    frozen = instant(issued["issued_at"])
    sec.calls.clear()
    sec.delay = 8  # Five complete polls per 40-second verifier round.
    for offset, budget in rounds:
        db.clock.at = frozen + (offset + 1) * SECOND
        operations.urgent_cycle(db, seconds=budget, limit=26)
    assert len(sec.calls) == backlog
    assert _value(db, "SELECT COUNT(*) FROM adjudications WHERE status='pending'") == backlog
    result = _value(db, "SELECT result FROM jobs WHERE kind='quote'")
    assert len(seen) == 1 and frozen < seen[0] <= frozen + market.MAX_SKEW, (rounds, result)
    assert _value(db, "SELECT COUNT(*) FROM quotes WHERE freeze_id=?", issued["freeze_id"]) == 1
    assert (
        _value(
            db,
            "SELECT COUNT(*) FROM forecasts WHERE question_id=? AND arm IN ('market','blend')",
            qid,
        )
        == 2
    )


def test_source_recovery_leaves_time_to_issue_after_first_jobs_retries_are_spent(db, sec):
    deadline = START + timedelta(days=14)
    qid = _enroll(db, deadline)
    sec.limits = [60, 60, 60]
    for elapsed in (0, 61, 122):
        db.clock.at = START + elapsed * SECOND
        operations.schedule(db, new=False)
        [attempt] = jobs.drain(db, kinds=("research",))
    assert attempt["status"] == "failed"
    assert not _value(db, "SELECT COUNT(*) FROM freezes")

    # The endpoint has recovered, no human compensates the job and the question stays open.
    reopened = Ledger(db.config, clock=db.clock)
    sec.calls.clear()
    for day in (1, 2, 7, 12):
        db.clock.at = START + timedelta(days=day)
        operations.schedule(reopened, new=False)
        jobs.drain(reopened, kinds=("research",))
    with reopened.tx() as t:
        issued = t.all(
            "SELECT created_at FROM forecasts WHERE question_id=? AND arm='official'", [qid]
        )
    assert len(issued) == 1, (sec.calls, jobs.progress(reopened)["failed_jobs"])
    assert iso(START + timedelta(days=1)) <= issued[0]["created_at"] < iso(deadline)


@pytest.mark.parametrize("kind", ["watch", "resolve"])
@pytest.mark.parametrize("attempts", [1, 3], ids=["exhausted", "retry"])
def test_already_queued_sibling_cannot_overtake_or_repeat_a_poll(db, sec, kind, attempts):
    end = MIDNIGHT if kind == "resolve" else MIDNIGHT + timedelta(days=1)
    qid = _enroll(db, end)
    if kind == "watch":
        forecasting.issue(db, qid)
    db.clock.at = MIDNIGHT

    def submit(token, question=qid):
        with db.tx(write=True) as t:
            return jobs.enqueue(
                t,
                kind=kind,
                token=token,
                payload={"qid": question},
                now=db.now(),
                max_attempts=attempts,
            )

    first = jobs.claim(db, jid=submit("original"))
    sibling = submit("another slot")
    assert jobs.claim(db, jid=sibling) is None
    reset = db.clock() + 10 * MINUTE
    jobs.finish(db, first, error="busy", retry_at=iso(reset))
    other = jobs.claim(db, jid=submit("other question", "unrelated"))
    assert other and other["id"] != first["id"]
    jobs.finish(db, other, result={"skipped": True})
    reopened = Ledger(db.config, clock=db.clock)
    db.clock.at = reset - SECOND
    assert jobs.claim(reopened, jid=sibling) is None
    assert _value(db, "SELECT attempts FROM jobs WHERE id=?", sibling) == 0
    sec.calls.clear()
    db.clock.at = reset
    jobs.drain(reopened, kinds=(kind,))
    assert sec.calls == [iso(reset)]
    assert not _value(db, "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','retry')")


def test_recovered_watch_counts_for_its_actual_slot(db, sec):
    db.clock.at = MIDNIGHT - 10 * MINUTE
    qid = _enroll(db, MIDNIGHT + timedelta(days=1))
    forecasting.issue(db, qid)
    sec.calls.clear()
    sec.limits = [600]
    before = MIDNIGHT - SECOND
    reset = MIDNIGHT + 10 * MINUTE
    next_slot = MIDNIGHT + 60 * MINUTE
    for when in (before, reset, reset + MINUTE, next_slot):
        db.clock.at = when
        operations.schedule(db, new=False)
        jobs.drain(db, kinds=("watch",))
    assert sec.calls == [iso(before), iso(reset), iso(next_slot)]


def test_compensation_cannot_shorten_retry_after(db, sec):
    qid = _enroll(db, MIDNIGHT)
    db.clock.at = MIDNIGHT
    with db.tx(write=True) as t:
        jid = jobs.enqueue(
            t, kind="resolve", token="lost", payload={"qid": qid}, now=db.now(), max_attempts=1
        )
    task = jobs.claim(db, jid=jid)
    reset = MIDNIGHT + 15 * MINUTE
    assert jobs.finish(db, task, error="limited", retry_at=iso(reset)) == "failed"
    jobs.compensate(db, jid)
    assert jobs.claim(db, jid=jid) is None
    db.clock.at = reset
    assert jobs.claim(db, jid=jid)["attempts"] == 2


def test_first_study_recovery_waits_and_rechecks_for_intervening_issue(db, sec):
    qid = _enroll(db, MIDNIGHT)
    sec.limits = [60, 60, 3600]
    for offset in (0, 61, 122):
        db.clock.at = START + offset * SECOND
        operations.schedule(db, new=False)
        [attempt] = jobs.drain(db, kinds=("research",))
    assert attempt["status"] == "failed"
    reset = db.clock() + 3601 * SECOND
    db.clock.at = reset - SECOND
    operations.schedule(db, new=False)
    assert not jobs.drain(db, kinds=("research",))
    db.clock.at = reset
    operations.schedule(db, new=False)
    operations.schedule(db, new=False)
    assert (
        _value(
            db, "SELECT COUNT(*) FROM jobs WHERE kind='research' AND status IN ('retry','queued')"
        )
        == 1
    )
    issued = forecasting.issue(db, qid, token="independent")
    sec.calls.clear()
    jobs.drain(db, kinds=("research",))
    assert not sec.calls
    assert _value(db, "SELECT COUNT(*) FROM freezes") == 1
    assert _value(db, "SELECT id FROM freezes") == issued["freeze_id"]
    assert _value(db, "SELECT COUNT(*) FROM jobs WHERE kind='research'") == 1


def _reservation(db, qid):
    with db.tx(write=True) as t:
        t.insert(
            "expenses",
            id="synthetic",
            question_id=qid,
            created_at=db.now(),
            purpose="zero_shot",
            model="fixture",
            reserved_micro=1,
        )


@pytest.mark.parametrize("interrupted", [False, True])
def test_first_study_with_unreconciled_reservation_is_never_replayed(db, sec, interrupted):
    qid = _enroll(db, START + timedelta(days=14))
    operations.schedule(db, new=False)
    job = jobs.claim(db, kinds=("research",))
    _reservation(db, qid)
    if not interrupted:
        jobs.finish(db, job, error="unknown delivery")
    sec.calls.clear()
    for day in (1, 2, 7):
        db.clock.at = START + timedelta(days=day)
        operations.schedule(db, new=False)
        jobs.drain(db, kinds=("research",))
    assert not sec.calls
    assert _value(db, "SELECT COUNT(*) FROM expenses") == 1
    assert not _value(db, "SELECT COUNT(*) FROM freezes")
    assert jobs.progress(db)["failed_jobs"] == 1
    assert "费用" in _value(db, "SELECT title FROM alerts WHERE level='error'")


def test_restored_first_study_reuses_its_own_receipt_despite_a_reservation(db, sec):
    from predictor.nextgen import backup

    qid = _enroll(db, MIDNIGHT)
    operations.schedule(db, new=False)
    task = jobs.claim(db, kinds=("research",))
    _reservation(db, qid)
    issued = operations.dispatch(db, task)
    assert issued["decision"] == "forecast"
    sec.calls.clear()
    db.clock.at = MIDNIGHT + MINUTE
    with db.tx(write=True) as t:
        assert backup._requeue(t, db.now()) == 1
    reopened = Ledger(db.config, clock=db.clock)
    [ack] = jobs.drain(reopened, kinds=("research",))
    assert ack["id"] == task["id"] and ack["status"] == "done"
    assert json.loads(_value(db, "SELECT result FROM jobs WHERE id=?", task["id"])) == issued
    assert not sec.calls
    assert _value(db, "SELECT COUNT(*) FROM expenses") == 1
    assert _value(db, "SELECT COUNT(*) FROM freezes") == 1


def test_missed_study_is_reported_exactly_at_cutoff_only_for_unanswered_questions(db, sec):
    db.clock.at = MIDNIGHT - 10 * MINUTE
    _enroll(db, MIDNIGHT)
    forecasting.issue(db, _enroll(db, MIDNIGHT, 2))
    _enroll(db, MIDNIGHT + MINUTE, 3)
    db.clock.at = MIDNIGHT - SECOND
    assert jobs.progress(db)["details"]["missing_studies"] == 0
    db.clock.at = MIDNIGHT
    assert jobs.progress(db)["details"]["missing_studies"] == 1
    db.clock.at += MINUTE
    assert jobs.progress(db)["details"]["missing_studies"] == 2


def test_older_live_quote_yields_to_immediate_verification_then_gets_a_turn(db, sec, routes):
    end = instant("2026-12-15T23:59:55Z")
    for number in (1, 2):
        _enroll(db, end, number)
    db.clock.at = end - MINUTE
    feed = _macro(db, "UNRATE")
    qid = contracts.propose(feed, now=db.clock(), threshold=4).enroll(db)
    issued = forecasting.issue(db, qid, feed=feed)
    assert issued["strict_blind"]
    routes[httpx.URL(market.KALSHI).host] = lambda request: httpx.Response(404)
    db.clock.at = end
    batch = operations.urgent_cycle(db, limit=2)["jobs"]
    assert [job["kind"] for job in batch] == ["resolve", "quote"]
    assert batch[1]["status"] == "skipped"
    assert _value(db, "SELECT COUNT(*) FROM adjudications") == 1
    assert not _value(db, "SELECT COUNT(*) FROM quotes")
    assert operations.urgent_cycle(db, limit=1)["jobs"][0]["kind"] == "resolve"


@pytest.mark.parametrize("minutes", [0, 30], ids=["same-slot", "next-slot"])
def test_reaping_final_lease_does_not_lose_a_wake_or_leave_a_false_failure(db, sec, minutes):
    _enroll(db, MIDNIGHT)
    db.clock.at = MIDNIGHT
    operations.schedule(db, new=False, urgent=True)
    for wait in (25, 50):
        task = jobs.claim(db, kinds=("resolve",))
        assert jobs.finish(db, task, error="transient") == "retry"
        db.clock.at += wait * SECOND
    lost = jobs.claim(db, kinds=("resolve",))
    assert lost["attempts"] == lost["max_attempts"]
    db.clock.at = instant(lost["lease_until"]) + minutes * MINUTE
    sec.calls.clear()
    reopened = Ledger(db.config, clock=db.clock)
    operations.schedule(reopened, new=False)
    assert operations.urgent_cycle(reopened)["jobs"]
    assert sec.calls == [db.now()]
    assert jobs.worker(db, lost["id"], lost["lease"]) == 3
    assert jobs.progress(reopened)["failed_jobs"] == 0


@pytest.mark.parametrize("restored", [False, True], ids=["expired", "restored"])
def test_restart_acknowledges_old_pending_receipt_before_planning_a_fresh_poll(db, sec, restored):
    from predictor.nextgen import backup

    _enroll(db, MIDNIGHT)
    db.clock.at = MIDNIGHT
    operations.schedule(db, new=False, urgent=True)
    task = jobs.claim(db, kinds=("resolve",))
    previous = operations.dispatch(db, task)
    assert previous["status"] == "pending"
    sec.calls.clear()
    db.clock.at += 30 * MINUTE
    if restored:
        with db.tx(write=True) as t:
            assert backup._requeue(t, db.now()) == 1
    reopened = Ledger(db.config, clock=db.clock)
    [current] = operations.urgent_cycle(reopened)["jobs"]
    assert current["id"] != task["id"] and current["status"] == "done"
    assert sec.calls == [db.now()]
    assert json.loads(_value(db, "SELECT result FROM jobs WHERE id=?", task["id"])) == previous
    assert not operations.urgent_cycle(reopened)["jobs"]


def test_queued_research_checks_for_a_late_reservation_before_dispatch(db, sec):
    qid = _enroll(db, MIDNIGHT)
    operations.schedule(db, new=False)
    job = jobs.claim(db, kinds=("research",))
    assert jobs.finish(db, job, error="unknown delivery") == "retry"
    # A previously queued retry and an unacknowledged paid operation can coexist on restore.
    _reservation(db, qid)
    db.clock.at += MINUTE
    sec.calls.clear()
    reopened = Ledger(db.config, clock=db.clock)
    jobs.drain(reopened, kinds=("research",))
    assert not sec.calls and not _value(db, "SELECT COUNT(*) FROM freezes")
    assert jobs.progress(reopened)["failed_jobs"] == 1


def test_same_instant_quote_waits_for_strictly_post_freeze_time_and_late_quote_stays_unmatched(
    db,
    routes,
):
    db.clock.at = instant("2026-12-15T23:59:55Z")
    feed = _macro(db, "UNRATE")
    qid = contracts.propose(feed, now=db.clock(), threshold=4).enroll(db)
    issued = forecasting.issue(db, qid, feed=feed)
    assert issued["strict_blind"]
    assert not operations.urgent_cycle(db)["jobs"]
    db.clock.at += 5 * MINUTE + SECOND
    [expired] = operations.urgent_cycle(db)["jobs"]
    assert expired["kind"] == "quote" and expired["status"] == "skipped"
    assert not _value(db, "SELECT COUNT(*) FROM quotes")
    assert not _value(db, "SELECT COUNT(*) FROM forecasts WHERE arm IN ('market','blend')")


def test_expired_quote_does_not_take_the_only_live_quote_slot(db, routes):
    db.clock.at = instant("2026-12-15T23:50:00Z")
    feed = _macro(db, "UNRATE")
    qid = contracts.propose(feed, now=db.clock(), threshold=4).enroll(db)
    old = forecasting.issue(db, qid, feed=feed)
    db.clock.at += 6 * MINUTE
    live = forecasting.issue(db, qid, feed=feed, token="follow-up")
    assert _value(db, "SELECT COUNT(*) FROM jobs WHERE kind='quote'") == 2
    _, book = _pair()

    def quote(request):
        return httpx.Response(
            200, json={"market": book}, headers={"Date": format_datetime(db.clock())}
        )

    routes[httpx.URL(market.KALSHI).host] = quote
    db.clock.at += SECOND
    [current] = operations.urgent_cycle(db, limit=1)["jobs"]
    assert current["status"] == "done"
    assert _value(db, "SELECT freeze_id FROM quotes") == live["freeze_id"]
    [missed] = operations.urgent_cycle(db, limit=1)["jobs"]
    assert missed["status"] == "skipped"
    assert not _value(db, "SELECT COUNT(*) FROM quotes WHERE freeze_id=?", old["freeze_id"])
