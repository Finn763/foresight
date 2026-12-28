"""Cross-component regressions for a long-running private instance. No real network."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from predictor.nextgen import benchmark, calendars, discovery, jobs, operations
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import DataError, Feeds, RateLimited, retry_after

NOW = datetime(2026, 12, 27, 9, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    state = Ledger(
        Config.model_construct(
            home=tmp_path / "independent", database_url=None, provider="none", model_enabled=False
        ),
        clock=lambda: NOW,
    )
    state.init()
    return state


def queue(db, kind, payload=None):
    with db.tx(write=True) as t:
        return jobs.enqueue(t, kind=kind, payload=payload or {}, token="service", now=db.now())


def test_worker_from_unrelated_dotenv_uses_parent_ledger(db, tmp_path, monkeypatch):
    """Exercise the actual child interpreter. An unrelated dotenv cannot select a new DB."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "FORESIGHT_DATABASE_URL=postgresql://127.0.0.1:1/wrong\n", encoding="ascii"
    )
    monkeypatch.setenv("FORESIGHT_DATABASE_URL", "postgresql://127.0.0.1:1/bad")
    # Use real time for a cross-process lease.
    db.clock = lambda: datetime.now(UTC)
    jid = queue(db, "digest")
    item = jobs.claim(db, jid=jid)
    child = jobs.run_one(db, item)
    assert child["status"] == "done", child
    assert (db.home / "daily-brief.md").is_file()
    assert not (tmp_path / "data").exists()


def test_urgent_cycle_has_own_progress_and_cannot_mask_stopped_worker(db):
    db.config.offline = True
    regular = queue(db, "digest")
    bad = queue(db, "resolve", {"qid": "not-registered"})
    before = {"status": "degraded", "updated_at": iso(NOW - timedelta(days=1))}
    (db.home / "heartbeat.json").write_text(dumps(before), encoding="utf-8")
    db.clock = lambda: datetime.now(UTC)
    if db.clock() < NOW:
        with db.tx(write=True) as t:
            t.execute("UPDATE jobs SET due_at=?", [db.now()])
    result = operations.urgent_cycle(db, seconds=3, limit=1)
    assert [j["id"] for j in result["jobs"]] == [bad]
    assert result["jobs"][0]["status"] == "retry"
    assert json.loads((db.home / "verifier-cycle.json").read_bytes()) == result
    assert json.loads((db.home / "heartbeat.json").read_bytes()) == before
    with db.tx() as t:
        assert t.scalar("SELECT status FROM jobs WHERE id=?", [regular]) == "queued"


def test_external_limit_is_durable_across_workers_and_honors_latest_deadline(db, monkeypatch):
    reset = NOW + timedelta(minutes=24)
    requests = []

    def serve(request):
        requests.append(request.url.host)
        return httpx.Response(
            403,
            headers={
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": str(int(reset.timestamp())),
                "retry-after": "75",
            },
        )

    feeds = Feeds(db, transport=httpx.MockTransport(serve), settings=object())
    url = "https://api.github.com/repos/duckdb/duckdb/releases"

    def external(*args):
        feeds.request(url)

    monkeypatch.setattr(operations, "dispatch", external)
    jid = queue(db, "research")
    task = jobs.claim(db, jid=jid)
    assert jobs.worker(db, jid, task["lease"]) == 1
    with db.tx() as t:
        row = t.one("SELECT * FROM jobs WHERE id=?", [jid])
        assert row["status"] == "retry" and instant(row["due_at"]) > reset
    other = Ledger(db.config, clock=lambda: reset - timedelta(seconds=1))
    with pytest.raises(RateLimited):
        Feeds(other, transport=feeds.transport, settings=object()).request(url)
    assert requests == ["api.github.com"] and jobs.claim(other, jid=jid) is None
    other.clock = lambda: reset + timedelta(seconds=2)
    assert jobs.claim(other, jid=jid)["attempts"] == 2


def test_invalid_or_extreme_provider_clock_and_forbidden_are_distinct():
    assert retry_after({}, 403, NOW) is None
    assert retry_after({"retry-after": "invalid"}, 429, NOW) > NOW + timedelta(seconds=59)
    with pytest.raises(DataError):
        retry_after({"retry-after": "999999"}, 503, NOW)


def test_imported_reference_does_not_change_failure_or_mask_new_dates(db):
    url = calendars.EMPLOYMENT
    original = calendars.install_reference(db)
    assert calendars.install_reference(db) == original
    denied = calendars._failure(url, DataError("www.bls.gov HTTP 403"), offline=False)
    calendars._record(db, url, denied, db.now())
    with db.tx() as t:
        with pytest.raises(DataError):
            calendars.lookup(t, "UNRATE", "2026-12-01", NOW)
        manual, reference, is_manual = calendars.for_enrollment(t, "UNRATE", "2026-12-01", NOW)
        assert manual[1] == datetime(2027, 1, 8, 13, 30, tzinfo=UTC)
        assert reference == original and is_manual
        with pytest.raises(DataError):
            calendars.for_enrollment(t, "UNRATE", "2027-12-01", NOW)
    assert jobs.progress(db)["details"]["calendar_errors"] == 1


def test_extension_frozen_once_staggered_and_tamper_evident(db, monkeypatch):
    with db.tx(write=True) as t:
        first = discovery.due_panel(t, db.now())
        nxt = discovery.due_panel(t, iso(NOW + timedelta(minutes=20)))
        assert len(first) == len(discovery.ORIGINAL_PANEL) + 1
        assert first == nxt[:-1]
        assert t.scalar("SELECT count(*) FROM cohorts") == 1
        assert t.scalar("SELECT count(*) FROM artifacts WHERE kind='panel_protocol'") == 1
    monkeypatch.setitem(discovery.EXTENSION, "tech:outcome-picked", {"days": 9})
    with db.tx(write=True) as t, pytest.raises(ValueError, match="预登记"):
        discovery.due_panel(t, db.now())


def test_forecastbench_transitive_purge_and_renaming():
    graph = benchmark._components(
        [
            ("id:PM-a", "title1"),
            ("id:PM-a", "title2"),
            ("id:PM-b", "title2"),
            ("id:PM-b", "title3"),
            ("id:other", "title4"),
        ]
    )
    assert graph["title1"] == graph["title3"] == graph["id:PM-b"]
    assert graph["id:other"] != graph["title1"]


def test_deployed_veto_rejects_one_shock_even_with_many_successes(db):
    from predictor.nextgen import governance, metrics

    with db.tx(write=True) as t:
        assert not governance.enabled(t, db.now())
        governance.register(t, db.now())
        governance.register(t, db.now())
        assert governance.enabled(t, db.now())
        assert not governance.enabled(t, iso(NOW - timedelta(microseconds=1)))
    samples = [
        (
            metrics.Question(
                str(i),
                str(i),
                "tech",
                "benchmark",
                NOW,
                NOW + timedelta(days=10),
                outcome=1,
                resolved_at=NOW + timedelta(days=11),
                verified=True,
                source_id="catalog",
            ),
            NOW + timedelta(days=1),
            0.6,
        )
        for i in range(300)
    ]
    events = metrics.clustered_test([(q.event_id, g) for q, _, g in samples])
    assert events["ci"][0] > 0.015
    info = metrics.timing_sensitivity(samples, alpha=0.025, min_gain=0.015)
    assert info["public_days"] == info["sequential"]["events"] == 1
    assert len(governance.veto(info, 0.015)) == 5


def test_deployed_veto_cannot_grant_or_relax_statistical_authority():
    from predictor.nextgen import governance, metrics

    samples = []
    for i in range(356):
        start = NOW + timedelta(days=i)
        q = metrics.Question(
            str(i),
            str(i),
            "tech",
            "benchmark",
            start,
            start + timedelta(days=8),
            outcome=1,
            resolved_at=start + timedelta(days=9),
            verified=True,
            source_id=str(i % 5),
        )
        samples.append((q, start + timedelta(minutes=10), 0.65))
    info = metrics.timing_sensitivity(samples, alpha=0.025, min_gain=0.015)
    assert not governance.veto(info, 0.015)
    assert governance.veto(info, 0.9)
    info["without_largest_source"]["events"] = 0
    assert governance.veto(info, 0.015) and not governance.veto(info, 0.015, single_source=True)
