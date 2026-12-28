"""Independent offline acceptance tests for scheduling, host failure and recovery.

Use fresh pytest directories. Real queue and ledger code runs on synthetic
records. No service, external request or provider call is needed.
"""

import json
import os
import shutil
import socket
import subprocess
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from tempfile import mkdtemp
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
    sources,
)
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.contracts import propose
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import EvidenceStore, Source, replay
from scripts import resident, verify_recovery, watchdog

START = datetime(2026, 12, 1, 12, tzinfo=UTC)


def _forbid(*args, **kwargs):
    pytest.fail("Unexpected settings, network, provider or production access")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    def sqlite_only(config):
        assert config.database_url is None and config.home.resolve().is_relative_to(tmp_path)
        return None

    def scratch(*, dir=None, prefix=None):
        # Keep each artifact in this test's own directory, including failed drills.
        directory = Path(dir or tmp_path)
        assert directory.resolve().is_relative_to(tmp_path)
        return nullcontext(mkdtemp(dir=directory, prefix=prefix))

    def no_permission_change(path, mode):
        assert path.resolve().is_relative_to(tmp_path) and mode == 0o600

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Config, "dsn", sqlite_only)
    monkeypatch.setattr(Config, "__init__", _forbid)
    monkeypatch.setattr(Settings, "__init__", _forbid)
    monkeypatch.setattr(sources, "Settings", Settings.model_construct)
    monkeypatch.setattr(sources.Feeds, "request", _forbid)
    monkeypatch.setattr(socket.socket, "connect", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid)
    monkeypatch.setattr(models.ResearchClient, "_paid", _forbid)
    monkeypatch.setattr(models.ResearchClient, "_local", _forbid)
    monkeypatch.setattr(verify_recovery, "fresh_database", _forbid)
    monkeypatch.setattr(backup, "TemporaryDirectory", scratch)
    monkeypatch.setattr(Path, "chmod", no_permission_change)


def _ledger(home):
    config = Config.model_construct(
        home=home, database_url=None, offline=True, provider="none", model_enabled=False
    )
    return Ledger(config, clock=lambda: START)


@pytest.fixture
def db(tmp_path):
    ledger = _ledger(tmp_path / "origin")
    assert not ledger.pg and ledger.init()
    return ledger


def _at(db, when):
    db.clock = lambda: when


def _rows(db, sql, *args):
    with db.tx() as t:
        return t.all(sql, args)


def _enroll(db, monkeypatch, *, days=1):
    """Unchanging synthetic SEC directory, with fresh checks and a 48 h publication grace."""
    cik = "0000000001"
    dates = [iso(START - timedelta(days=d)) for d in (643, 552, 456, 365, 273, 183, 92, 1)]
    recent = dict(
        form=["10-Q"] * len(dates),
        items=[""] * len(dates),
        acceptanceDateTime=dates,
        accessionNumber=[f"{cik}-26-{i:06d}" for i in range(len(dates))],
    )
    content = dumps(dict(cik=cik, name="Audit Example", filings={"recent": recent})).encode()

    def request(feeds, url, params=None):
        assert url.endswith(f"/CIK{cik}.json")
        return sources.Response(url, content, db.clock(), db.clock())

    monkeypatch.setattr(sources.Feeds, "request", request)
    feed = sources.Feeds(db).fetch(f"corporate:{cik}:10-Q")
    proposal = propose(feed, now=db.clock(), days=days)
    return proposal.enroll(db), proposal.deadline


def _claim(db, kind):
    task = jobs.claim(db, kinds=(kind,))
    assert task and task["kind"] == kind
    return task


def _run(db, kind):
    task = _claim(db, kind)
    assert jobs.worker(db, task["id"], task["lease"]) == 0, _rows(
        db, "SELECT error FROM jobs WHERE id=?", task["id"]
    )
    return json.loads(_rows(db, "SELECT result FROM jobs WHERE id=?", task["id"])[0]["result"])


def _alerts(heartbeat, now):
    return watchdog.assess_heartbeat(
        dumps(heartbeat).encode(), now=now, max_age_seconds=1200, max_success_age_seconds=10800
    )


def test_resolve_retry_after_survives_slot_rollover(db, monkeypatch):
    qid, end = _enroll(db, monkeypatch)
    _at(db, end + timedelta(minutes=13))  # 12:14 UTC, one minute before the next slot
    until = db.clock() + timedelta(hours=2)
    calls = []

    def limited(feeds, url, params=None):
        calls.append(db.now())
        raise sources.RateLimited("data.sec.gov", until)

    monkeypatch.setattr(sources.Feeds, "request", limited)
    operations.schedule(db, new=False, urgent=True)
    task = _claim(db, "resolve")
    assert json.loads(task["payload"]) == {"qid": qid}
    assert jobs.worker(db, task["id"], task["lease"]) == 1
    assert _rows(db, "SELECT status,due_at FROM jobs WHERE kind='resolve'") == [
        {"status": "retry", "due_at": iso(until)}
    ]
    _at(db, end + timedelta(minutes=14))
    operations.schedule(db, new=False, urgent=True)
    duplicate = jobs.claim(db, kinds=("resolve",))
    if duplicate:
        jobs.worker(db, duplicate["id"], duplicate["lease"])
    assert len(calls) == 1, (calls, iso(until), _rows(db, "SELECT id,due_at FROM jobs"))
    _at(db, until)
    assert _claim(db, "resolve")["id"] == task["id"]


def test_resolve_running_lease_excludes_same_question_in_next_slot(db, monkeypatch):
    _, end = _enroll(db, monkeypatch)
    _at(db, end + timedelta(minutes=13, seconds=50))
    operations.schedule(db, new=False)
    original = _claim(db, "resolve")
    _at(db, end + timedelta(minutes=14))
    assert instant(original["lease_until"]) > db.clock()
    operations.schedule(db, new=False, urgent=True)
    second = jobs.claim(db, kinds=("resolve",))
    assert second is None, (original["id"], original["lease_until"], second)


def test_repeated_valid_pending_check_is_not_a_missing_settlement(db, monkeypatch):
    qid, end = _enroll(db, monkeypatch)
    discovery.queue_first(db, qid)
    _run(db, "research")
    for offset in (0, 3, 6, 9, 12, 15, 18, 21, 24, 27):
        _at(db, end + timedelta(hours=offset))
        operations.schedule(db, new=False, urgent=True)
        result = _run(db, "resolve")
        assert result["status"] == "pending" and result["question_id"] == qid
        assert "等待发布目录完成收录" in result["reason"]
    assert db.integrity()["resolutions"] == 0
    assert _rows(db, "SELECT MAX(checked_at) AS latest FROM checks") == [{"latest": db.now()}]
    beat = jobs.heartbeat(db)
    assert beat["details"]["overdue"] == beat["details"]["stale_exports"] == 0
    assert beat["details"]["missing_settlements"] == 0, (
        _rows(db, "SELECT status,created_at FROM adjudications"),
        _alerts(beat, db.clock()),
    )
    assert _alerts(beat, db.clock()) == []


def test_changing_stale_indexes_cannot_hide_unverified_results_indefinitely(db, monkeypatch):
    qid, end = _enroll(db, monkeypatch)
    discovery.queue_first(db, qid)
    _run(db, "research")
    original = sources.Feeds.request
    lag = timedelta(hours=2)

    # Old filings roll out of the recent index, which still covers the full
    # target period. Only the server timestamp fails the freshness check.
    def delayed(feeds, url, params=None):
        body = original(feeds, url, params).json()
        recent = body["filings"]["recent"]
        for field, values in recent.items():
            recent[field] = values[(db.clock() - end).days - 2 :]
        return sources.Response(url, dumps(body).encode(), db.clock(), db.clock() - lag)

    monkeypatch.setattr(sources.Feeds, "request", delayed)
    statuses = []
    for hours in range(49, 98, 3):
        _at(db, end + timedelta(hours=hours))
        operations.schedule(db, new=False, urgent=True)
        result = _run(db, "resolve")
        assert result["status"] == "pending" and "本次来源时间" in result["reason"]
        beat = jobs.heartbeat(db)
        statuses.append((beat["status"], beat["failed_jobs"], _alerts(beat, db.clock())))
    assert db.integrity()["adjudications"] == 3
    assert len(statuses) == 17
    assert db.integrity()["resolutions"] == db.integrity()["scores"] == 0
    # Repair only the clock. A genuine complete observation now closes the same question.
    lag = timedelta()
    _at(db, end + timedelta(hours=100))
    operations.schedule(db, new=False, urgent=True)
    result = _run(db, "resolve")
    assert (result["status"], result["outcome"]) == ("verified", 0)
    assert statuses[-1][0] == "degraded" and statuses[-1][2], (
        statuses.count(("ok", 0, [])),
        len(statuses),
        statuses[-1],
    )


def test_unacknowledged_research_is_not_skipped_after_deadline(db, monkeypatch):
    qid, end = _enroll(db, monkeypatch)
    operations.schedule(db, new=False)
    task = _claim(db, "research")
    prior = operations.dispatch(db, task)  # committed, worker exits before jobs.finish()
    assert prior["question_id"] == qid and prior["decision"] in {"forecast", "refuse"}
    assert prior["decision"] == "forecast" and prior["issued_at"] < iso(end)
    _at(db, end + timedelta(minutes=1))
    retry = _claim(db, "research")
    assert retry["id"] == task["id"] and retry["lease"] != task["lease"]
    monkeypatch.setattr(sources.Feeds, "request", _forbid)
    result = operations.dispatch(db, retry)
    status = jobs.finish(db, retry, result=result)
    assert db.integrity()["research"] == 1
    assert (status, result) == ("done", prior)


def test_last_attempt_crash_does_not_orphan_a_committed_resolution(db, monkeypatch):
    qid, end = _enroll(db, monkeypatch)
    discovery.queue_first(db, qid)
    issued = _run(db, "research")
    _at(db, end + timedelta(hours=49))
    operations.schedule(db, new=False, urgent=True)
    for delay in (25, 50):
        task = _claim(db, "resolve")
        assert jobs.finish(db, task, error="temporary outage") == "retry"
        _at(db, db.clock() + timedelta(seconds=delay))
    last = _claim(db, "resolve")
    assert last["attempts"] == last["max_attempts"]
    result = operations.dispatch(db, last)
    assert result["status"] == "verified" and result["question_id"] == qid
    _at(db, instant(last["lease_until"]) + timedelta(days=2))
    operations.schedule(db, new=False, urgent=True)
    recovered = jobs.claim(db, kinds=("resolve",))
    if recovered:
        assert jobs.worker(db, recovered["id"], recovered["lease"]) == 0
    assert db.integrity()["resolutions"] == 1
    assert db.integrity()["scores"] == len(issued["arms"]) > 0
    assert _rows(db, "SELECT status FROM jobs WHERE id=?", last["id"]) == [{"status": "done"}], (
        db.integrity()["scores"],
        jobs.progress(db)["failed_jobs"],
    )


def test_durable_lease_recovery_and_drill(db, monkeypatch):
    _enroll(db, monkeypatch)
    operations.schedule(db, new=False)
    issued = _run(db, "research")
    task = _claim(db, "backup")
    report = verify_recovery.run(db)
    assert report["ok"] and report["objects"] == 1
    [restored] = report["restores"]
    assert restored["requeued"] == 1 and restored["billing_locked"] is True
    assert restored["frozen_groups"] == report["counts"]["freezes"] == 1
    target = _ledger(db.home / "verify" / report["folder"] / "sqlite")
    receipt = json.loads((target.home / "recovery.json").read_text(encoding="utf-8"))
    _at(target, instant(receipt["restored_at"]))
    assert target.integrity() == report["counts"]
    assert replay(target, issued["freeze_id"]) == replay(db, issued["freeze_id"])
    assert models.budget(target)["recovery_blocked"]
    with pytest.raises(jobs.LostLease):
        jobs.finish(target, task, result={"ok": True})
    retry = _claim(target, "backup")
    assert retry["id"] == task["id"] and retry["attempts"] == task["attempts"]
    assert _rows(db, "SELECT status FROM jobs WHERE id=?", task["id"]) == [{"status": "running"}]


def test_post_commit_interruption_stays_locked_and_can_restore_elsewhere(db, tmp_path, monkeypatch):
    qid, _ = _enroll(db, monkeypatch)
    discovery.queue_first(db, qid)
    issued = _run(db, "research")
    snapshot = backup.backup(db, tmp_path / "known.zip")
    archive = Path(snapshot["archive"])
    pin = snapshot["sha256"]
    first = _ledger(tmp_path / "first")

    def abort():
        raise InterruptedError("after commit before recovery receipt")

    monkeypatch.setattr(first, "integrity", abort)
    with pytest.raises(InterruptedError, match="after commit"):
        backup.restore(archive, first, expected_sha256=pin)
    reopened = _ledger(first.home)
    assert reopened.integrity() == snapshot["counts"]
    assert not (first.home / "recovery.json").exists()
    assert (first.home / "objects" / backup._MARKER).is_file()
    assert models.budget(reopened)["recovery_blocked"]
    with pytest.raises(InvalidLedger):
        backup.restore(archive, reopened, expected_sha256=pin)
    other = _ledger(tmp_path / "second")
    assert backup.restore(archive, other, expected_sha256=pin)["restored"]
    assert replay(other, issued["freeze_id"]) == replay(db, issued["freeze_id"])
    assert models.budget(other)["recovery_blocked"]


def test_pin_mismatch_stops_before_target_creation(db, tmp_path):
    snapshot = backup.backup(db, tmp_path / "known.zip")
    target = _ledger(tmp_path / "restored")
    pin = snapshot["sha256"]
    wrong = ("1" if pin[0] == "0" else "0") + pin[1:]
    with pytest.raises(InvalidLedger, match="SHA-256"):
        backup.restore(snapshot["archive"], target, expected_sha256=wrong)
    assert not target.home.exists()
    assert backup.verify(snapshot["archive"], expected_sha256=pin)["counts"] == db.integrity()


def _headline(db, title):
    # The same metadata-only input shape as news.search, without any HTTP client.
    return EvidenceStore(db).collect(
        Source(
            url="https://example.invalid/article",
            title=title,
            summary=title,
            source="Synthetic News",
            fetched_at=db.clock(),
            retention="metadata",
        )
    )


def test_ordinary_public_headline_cannot_disable_future_exports(db, tmp_path):
    title = "AI pricing per token: a comparison of public rates"
    _headline(db, title.replace(":", " —"))
    baseline = backup.backup(db, tmp_path / "before.zip")
    _at(db, START + timedelta(minutes=1))
    assert _headline(db, title)["isolation"] == "screened"
    assert db.integrity()["evidence"] == 2
    failures = []
    for day in (1, 2):
        _at(db, START + timedelta(days=day))
        operations.schedule(db, new=False)
        for kind in ("backup", "analytics"):
            for delay in (0, 25, 50):
                _at(db, db.clock() + timedelta(seconds=delay))
                task = _claim(db, kind)
                assert task["created_at"][:10] == db.now()[:10]
                if not jobs.worker(db, task["id"], task["lease"]):
                    break
            failures.extend(
                _rows(
                    db,
                    "SELECT kind,status,error FROM jobs WHERE id=? AND status<>'done'",
                    task["id"],
                )
            )
    assert backup.verify(baseline["archive"], expected_sha256=baseline["sha256"])["objects"] == 1
    assert not failures, failures


def test_expired_backup_worker_cannot_publish_or_prune(db, monkeypatch):
    # Parent exits while the child is validating a snapshot. A different worker
    # reclaims the lease before the old child resumes. No archive is deleted.
    db.config.retain_backups = 2
    db.config.job_timeout = 5
    previous = set()
    for day in (0, 1):
        _at(db, START + timedelta(days=day))
        previous.add(Path(backup.backup(db)["archive"]))
    assert len(previous) == 2
    _at(db, START + timedelta(days=2))
    operations.schedule(db, new=False)
    original = _claim(db, "backup")
    capture = backup._capture
    unlink = Path.unlink
    attempted = []
    successor = []

    def slow_capture(*args, **kwargs):
        result = capture(*args, **kwargs)
        _at(db, instant(original["lease_until"]) + timedelta(seconds=1))
        successor.append(_claim(db, "backup"))
        return result

    def protect_archives(path, *args, **kwargs):
        if path.suffix == ".zip":
            attempted.append(path)
            raise PermissionError("synthetic deletion veto")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(backup, "_capture", slow_capture)
    monkeypatch.setattr(Path, "unlink", protect_archives)
    rc = jobs.worker(db, original["id"], original["lease"])
    assert len(successor) == 1 and successor[0]["id"] == original["id"]
    assert successor[0]["lease"] != original["lease"] and rc == 3
    current = set((db.home / "backups").glob("*.zip"))
    assert previous <= current
    assert not attempted and current == previous, (len(current - previous), len(attempted))


@pytest.mark.parametrize("takeover", [False, True])
def test_quote_publication_requires_current_lease(db, monkeypatch, takeover):
    """The responder has no network implementation. Interleave a lease handoff inside get()."""
    now = START + timedelta(days=14)
    _at(db, now)
    rows = []
    for i in range(35):
        period = date(2024 + i // 12, 1 + i % 12, 1)
        rows.append(
            dict(
                period=period.isoformat(),
                at=iso(sources._day(period.isoformat())),
                vintage=(period + timedelta(days=34)).isoformat(),
                value=f"4.{i % 5}",
            )
        )
    url = sources.FRED + "?series_id=UNRATE&output_type=4"
    feeds = sources.Feeds(db, settings=object())
    doc = feeds.facts(
        sources.Response(url, b"{}", now, now),
        title="Rates",
        summary="Synthetic releases",
        payload=rows,
    )
    feed = sources.Feed(
        "macro:UNRATE",
        "macro",
        events.Identity("fred", "UNRATE", "失业率"),
        "失业率",
        "UNRATE",
        "%",
        url,
        rows,
        [doc],
        now,
        precision=1,
    )
    proposal = propose(feed, now=now)
    qid = proposal.enroll(db)
    rule = proposal.rule
    ticker = market.contract(rule)
    assert ticker and rule.period == "2026-12-01"
    payload = dict(
        ticker=ticker,
        event_ticker=ticker.split("-T")[0],
        status="active",
        market_type="binary",
        strike_type="greater",
        floor_strike=str(rule.threshold),
        result="",
        is_provisional=False,
        open_time=iso(START),
        close_time=iso(rule.window_end),
        yes_bid_dollars="0.47",
        yes_ask_dollars="0.53",
        rules_primary=f"Seasonally adjusted unemployment rate (U-3) for December 2026 above {rule.threshold:.1f}% according to the Bureau of Labor Statistics.",
        rules_secondary="First official release, rounded to one decimal.",
    )
    successor = []

    def get(address, **kwargs):
        assert address == market.KALSHI + ticker
        if successor:
            return SimpleNamespace(status_code=404)  # New owner sees no available comparison.
        if takeover:
            _at(db, instant(task["lease_until"]) + timedelta(seconds=1))
            successor.append(_claim(db, "quote"))
            current = successor[0]
            assert jobs.worker(db, current["id"], current["lease"]) == 0
            assert _rows(db, "SELECT status FROM jobs WHERE id=?", current["id"]) == [
                {"status": "skipped"}
            ]
        return SimpleNamespace(
            status_code=200,
            headers={"date": format_datetime(db.clock(), usegmt=True)},
            json=lambda: {"market": payload},
        )

    # Exercise the actual outbox branch only after replacing the entire HTTP client.
    monkeypatch.setattr(sources.Feeds, "request", _forbid)
    client = SimpleNamespace(Client=lambda **kw: nullcontext(SimpleNamespace(get=get)))
    monkeypatch.setattr(market, "httpx", client)
    monkeypatch.setattr(db.config, "offline", False)
    issued = forecasting.issue(db, qid, feeds=feeds, feed=feed)
    assert issued["strict_blind"] and issued["decision"] == "forecast"
    _at(db, now + timedelta(seconds=1))
    task = _claim(db, "quote")
    rc = jobs.worker(db, task["id"], task["lease"])
    recorded = _rows(db, "SELECT arm FROM forecasts WHERE arm IN ('market','blend') ORDER BY arm")
    counts = db.integrity()
    if takeover:
        assert rc == 3 and successor[0]["lease"] != task["lease"]
        assert _rows(db, "SELECT status FROM jobs WHERE id=?", task["id"]) == [
            {"status": "skipped"}
        ]
        assert counts["quotes"] == counts["market_checks"] == 0 and not recorded, (
            counts["quotes"],
            recorded,
        )
    else:
        assert rc == 0 and counts["quotes"] == counts["market_checks"] == 1
        assert recorded == [{"arm": "blend"}, {"arm": "market"}]


def test_export_guard_still_blocks_synthetic_credential(db, tmp_path):
    fake = "EXAMPLE_ONLY_NOT_A_REAL_CREDENTIAL"
    _headline(db, "Authorization: Bearer " + fake)
    for export, path in (
        (backup.backup, tmp_path / "a.zip"),
        (backup.analytics, tmp_path / "b.duckdb"),
    ):
        with pytest.raises(InvalidLedger, match="凭证") as error:
            export(db, path)
        assert fake not in str(error.value) and not path.exists()


def test_unissued_research_after_deadline_cannot_backfill(db, monkeypatch):
    qid, end = _enroll(db, monkeypatch)
    discovery.queue_first(db, qid)
    _claim(db, "research")
    _at(db, end)
    monkeypatch.setattr(sources.Feeds, "request", _forbid)
    assert _run(db, "research")["skipped"]
    assert db.integrity()["research"] == db.integrity()["forecasts"] == 0


def test_missing_real_settlement_reaches_watchdog(db, monkeypatch):
    qid, end = _enroll(db, monkeypatch)
    discovery.queue_first(db, qid)
    _run(db, "research")
    _at(db, end + timedelta(hours=27))
    sources.Feeds(db).fetch("corporate:0000000001:10-Q")
    with db.tx(write=True) as t:
        jobs.enqueue(t, kind="evolve", payload={}, token="hourly", now=db.now())
    _run(db, "evolve")
    beat = jobs.heartbeat(db)
    assert beat["last_success_at"] == db.now()
    assert beat["details"]["missing_settlements"] == 1
    assert [item["code"] for item in _alerts(beat, db.clock())] == ["unhealthy"]


def test_restored_export_history_cannot_certify_an_empty_destination(db, tmp_path, monkeypatch):
    qid, _ = _enroll(db, monkeypatch)
    discovery.queue_first(db, qid)
    _run(db, "research")
    operations.schedule(db, new=False)
    zip_result = _run(db, "backup")
    duck_result = _run(db, "analytics")
    assert Path(zip_result["archive"]).is_file() and Path(duck_result["path"]).is_file()
    assert jobs.heartbeat(db)["status"] == "ok"
    manual = backup.backup(db, tmp_path / "transfer.zip")
    target = _ledger(tmp_path / "replacement")
    _at(target, START + timedelta(minutes=5))
    backup.restore(manual["archive"], target, expected_sha256=manual["sha256"])
    operations.schedule(target, new=False)
    beat = jobs.heartbeat(target)
    assert not any((target.home / name).exists() for name in ("analytics", "backups"))
    metrics = {}
    disk = watchdog.assess_disk(target.home, metrics)
    assert metrics["analytics_files"] == metrics["backups_files"] == 0
    active = _rows(
        target,
        """SELECT kind FROM jobs WHERE kind IN ('backup','analytics')
                           AND status IN ('queued','retry','running')""",
    )
    assert (
        {r["kind"] for r in active} == {"backup", "analytics"}
        or (beat["details"]["stale_exports"] == 2 and _alerts(beat, target.clock()))
        or {"backups_missing", "analytics_missing"} <= {x["code"] for x in disk}
    ), (beat["status"], beat["details"]["export_times"], active, disk)


@pytest.mark.parametrize("role", ["worker", "watchdog"])
def test_resident_retry_after_transient_marker_read_error(tmp_path, monkeypatch, role):
    active = tmp_path / "active-protocol"
    pause = tmp_path / "paused"
    active.write_text("prospective-1", encoding="ascii")
    monkeypatch.setattr(resident, "DATA", tmp_path)
    monkeypatch.setattr(resident, "ACTIVE", active)
    monkeypatch.setattr(resident, "PAUSE", pause)
    stamp = 0
    runs = []
    read_text = Path.read_text

    def read_marker(path, *args, **kwargs):
        if path == active and 5 <= stamp < 6:
            raise PermissionError("transient sharing violation")
        return read_text(path, *args, **kwargs)

    def advance(seconds):
        nonlocal stamp
        stamp += seconds
        assert 0 < seconds and stamp <= 650

    def fake_run(name):
        assert name == role
        runs.append(stamp)
        if len(runs) == 2:
            pause.write_text("explicit stop", encoding="ascii")
        return 0

    monkeypatch.setattr(Path, "read_text", read_marker)
    monkeypatch.setattr(resident, "time", SimpleNamespace(monotonic=lambda: stamp, sleep=advance))
    monkeypatch.setattr(resident, "_run", fake_run)
    code = resident.serve(role)
    stamp = max(6, stamp)
    assert len(runs) == 2 or code != 0, (
        code,
        runs,
        resident._enabled(),
        watchdog.read_state(tmp_path, role)["state"],
    )
    if code == 0:
        assert pause.exists() and not resident._enabled()


# Load a byte-for-byte copy under tmp_path. Substitute the pipe, network, timer
# and child boundary before the first import. The host cannot reach a live app.
_HOST = r"""
import fs from "node:fs";
import child from "node:child_process";
import http from "node:http";
import net from "node:net";
import { EventEmitter } from "node:events";
import { syncBuiltinESMExports } from "node:module";
let timer, closed = false, elapsed = 0, fault = false, reads = 0;
const started = [];
const original = fs.readFileSync;
fs.readFileSync = (path, ...rest) => {
  if (fault && String(path).endsWith("active-protocol")) {
    ++reads;
    throw Object.assign(new Error("sharing violation"), {code:"EBUSY"});
  }
  return original(path, ...rest);
};
Object.defineProperty(globalThis, "performance", {value:{now: () => elapsed}});
globalThis.setInterval = callback => { timer = callback; return 1; };
globalThis.clearInterval = () => { timer = undefined; };
net.createServer = () => Object.assign(new EventEmitter(), {
  listen(_name, onReady) { onReady(); }, close() { closed = true; }
});
http.get = () => Object.assign(new EventEmitter(), { destroy() {} });
child.spawn = (_program, args) => {
  const role = args.some(s => s.endsWith("watchdog.py")) ? "watchdog"
    : args.includes("--urgent") ? "verifier" : "worker";
  const proc = Object.assign(new EventEmitter(), {
    pid:process.pid, stdout:new EventEmitter(), stderr:new EventEmitter()
  });
  started.push({role, elapsed});
  queueMicrotask(() => proc.emit("exit", 0, null));
  return proc;
};
syncBuiltinESMExports();
const host = await import("./scripts/supervisor.mjs");
host.start();
await Promise.resolve();
elapsed = 5000;
const mode = process.argv[2];
if (mode === "pause") fs.writeFileSync("data/nextgen/paused","explicit stop");
fault = mode === "busy";
timer();
await Promise.resolve();
fault = false;
for (elapsed = 10000; elapsed <= 240000 && timer; elapsed += 5000) {
  timer();
  await Promise.resolve();
}
const state = JSON.parse(original("data/nextgen/supervisor.json","utf8"));
console.log(JSON.stringify({started,reads,closed,ticking:!!timer,running:state.running}));
"""


def _host_trace(tmp_path, mode):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    name = "supervisor.mjs"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "scripts" / name, scripts / name)
    home = tmp_path / "data" / "nextgen"
    home.mkdir(parents=True)
    (home / "active-protocol").write_text("prospective-1", encoding="ascii")
    result = subprocess.run(
        ["node", "--input-type=module", "-", mode],
        input=_HOST,
        cwd=tmp_path,
        timeout=10,
        text=True,
        encoding="utf-8",
        capture_output=True,
        env={
            k: os.environ[k]
            for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "TMPDIR")
            if k in os.environ
        },
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    trace = json.loads(result.stdout)
    assert {p["role"] for p in trace["started"] if p["elapsed"] == 0} >= {"worker", "verifier"}
    return trace


def test_supervisor_keeps_polling_after_one_busy_marker(tmp_path):
    trace = _host_trace(tmp_path, "busy")
    assert trace["reads"] >= 1
    assert not any(p["elapsed"] == 5000 and p["role"] != "watchdog" for p in trace["started"])
    assert trace["ticking"] and not trace["closed"] and trace["running"], trace
    assert {p["role"] for p in trace["started"] if p["elapsed"] > 5000} >= {
        "worker",
        "verifier",
        "watchdog",
    }


def test_supervisor_normal_tick_and_explicit_pause(tmp_path):
    normal, paused = tmp_path / "normal", tmp_path / "paused"
    normal.mkdir()
    paused.mkdir()
    trace = _host_trace(normal, "normal")
    assert trace["ticking"] and not trace["closed"] and trace["running"]
    assert {p["role"] for p in trace["started"] if p["elapsed"] > 5000} >= {
        "worker",
        "verifier",
        "watchdog",
    }
    stopped = _host_trace(paused, "pause")
    assert stopped["closed"] and not stopped["ticking"] and not stopped["running"]
    assert all(p["elapsed"] == 0 for p in stopped["started"])
