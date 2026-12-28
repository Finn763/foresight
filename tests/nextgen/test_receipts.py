from datetime import UTC, datetime, timedelta

from predictor.nextgen.common import Config, iso, write_json
from predictor.nextgen.db import Ledger
from predictor.nextgen.views import _host_receipts, status


def test_service_reporting_does_not_suppress_a_real_source_outage(tmp_path):
    now = datetime(2026, 12, 27, tzinfo=UTC)
    db = Ledger(Config.model_construct(home=tmp_path, provider="none"), clock=lambda: now)
    db.init()
    assert _host_receipts(db) == []
    common = dict(at=iso(now), other_private_data="do not surface")
    for role, record in {
        "worker": dict(state="checking"),
        "web": dict(state="running", health="degraded"),
        "supervisor": dict(running=True, faults=[]),
        "watchdog": dict(state="failed", exit_code=1),
        "verifier-cycle": dict(finished_at=iso(now), jobs=[]),
    }.items():
        write_json(tmp_path / (role + ".json"), common | record)
    health = status(db)
    assert "do not surface" not in str(health)
    assert health["status"] == "degraded"

    def states():
        return {r["name"]: r["state"] for r in _host_receipts(db)}

    assert states() == {
        "supervisor": "running",
        "worker": "checking",
        "web": "responding_degraded",
        "watchdog": "alerted",
        "verifier-cycle": "done",
    }
    write_json(tmp_path / "worker.json", dict(state="idle", exit_code=False, at=iso(now)))
    write_json(
        tmp_path / "web.json",
        dict(state="running", health="ok", at=iso(now + timedelta(seconds=1))),
    )
    write_json(tmp_path / "supervisor.json", ["invalid"])
    write_json(
        tmp_path / "verifier-cycle.json",
        dict(finished_at=iso(now), jobs=[dict(kind="quote", status="retry")]),
    )
    assert states() == {
        "supervisor": "invalid",
        "worker": "invalid",
        "web": "invalid",
        "watchdog": "alerted",
        "verifier-cycle": "failed",
    }
    db.clock = lambda: now + timedelta(minutes=8)
    assert states()["watchdog"] == "stale" and states()["verifier-cycle"] == "stale"


def test_successful_backup_with_rotation_failure_keeps_a_visible_warning(tmp_path):
    from predictor.nextgen import jobs

    now = datetime(2026, 12, 27, tzinfo=UTC)
    db = Ledger(Config.model_construct(home=tmp_path, provider="none"), clock=lambda: now)
    db.init()

    def record(token, count):
        with db.tx(write=True) as t:
            jobs.enqueue(t, kind="backup", token=token, payload={}, now=db.now())
        task = jobs.claim(db)
        assert (
            jobs.finish(db, task, result={"rotation_skipped": count, "archive": "private_path"})
            == "done"
        )

    record("a", 2)
    initial = status(db)
    assert initial["details"]["rotation_skipped"] == 2 and "private_path" not in str(initial)
    assert initial["details"]["export_times"]["backup"] == db.now()
    db.clock = lambda: now + timedelta(hours=27)
    assert status(db)["details"]["stale_exports"] == 1
    record("b", 0)
    after = status(db)["details"]
    assert after["rotation_skipped"] == after["stale_exports"] == 0
