"""Reboot and memory-pressure regressions using isolated role and process boundaries."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from predictor.nextgen import common, local, models, operations
from predictor.nextgen.db import Ledger
from predictor.ops import lock
from scripts import service


@pytest.fixture
def config(tmp_path, monkeypatch):
    cfg = common.Config.model_construct(
        home=tmp_path / "private host", database_url=None, provider="local"
    )
    cfg.home.mkdir()
    private = cfg.home / "private"
    private.mkdir()
    (private / "cluster.port").write_text("25648", encoding="ascii")
    monkeypatch.setattr(common, "Config", lambda: cfg)
    monkeypatch.setattr(service, "os", SimpleNamespace(name="nt"))
    return cfg


@pytest.mark.parametrize("first", ["main", "urgent"])
def test_simultaneous_cold_start_serializes_only_private_database_start(monkeypatch, config, first):
    starting, release, contended = Event(), Event(), Event()
    done = []
    original = lock.wait_acquire

    @contextmanager
    def observe(path, **kw):
        if path.name == "cluster-start.lock" and starting.is_set():
            contended.set()
        with original(path, **kw) as held:
            yield held

    def boot(home):
        assert home == config.home
        if not starting.is_set():
            starting.set()
            assert release.wait(8)
        else:
            assert release.is_set(), "the verifier raced pg_ctl"
        done.append(home)

    def run(ledger, **kw):
        assert done and ledger.home == config.home
        return {"jobs": []}

    monkeypatch.setattr(lock, "wait_acquire", observe)
    monkeypatch.setattr(service, "_start_postgres", boot)
    monkeypatch.setattr(operations, "cycle", run)
    monkeypatch.setattr(operations, "urgent_cycle", run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(service.wake, urgent=first == "urgent", ensure_web=False)
        assert starting.wait(8)
        two = pool.submit(service.wake, urgent=first != "urgent", ensure_web=False)
        try:
            assert contended.wait(8)
            assert not two.done()
        finally:
            release.set()
        assert one.result()["jobs"] == two.result()["jobs"] == []
    assert done == [config.home, config.home]
    assert not (config.home / "heartbeat.json").exists()


def test_urgent_database_timeout_cannot_be_acknowledged_as_another_active_cycle(
    monkeypatch, config
):
    original = lock.wait_acquire

    def unavailable(path, **kwargs):
        if path.name == "cluster-start.lock":
            raise lock.LockWaitTimeout()
        return original(path, **kwargs)

    monkeypatch.setattr(lock, "wait_acquire", unavailable)
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        service.wake(urgent=True)
    assert not (config.home / "verifier-cycle.json").exists()


@pytest.mark.parametrize("urgent", [False, True])
def test_explicit_external_dsn_never_wakes_a_stale_private_cluster(monkeypatch, config, urgent):
    config.database_url = common.SecretStr("postgresql://127.0.0.1:1/unused")
    monkeypatch.setattr(service, "_start_postgres", lambda *_: pytest.fail("wrong cluster"))
    monkeypatch.setattr(operations, "cycle", lambda *_a, **_kw: {"jobs": []})
    monkeypatch.setattr(operations, "urgent_cycle", lambda *_a, **_kw: {"jobs": []})
    assert service.wake(urgent=urgent, ensure_web=False)["jobs"] == []


def _model_files(config, monkeypatch, available):
    monkeypatch.setattr(local, "commit_mib", lambda: available)
    local.key_path(config).write_text("test-only" * 5, encoding="ascii")
    runtime = config.home / "runtime"
    for kind in ("llama", "llama-cpu"):
        directory = runtime / kind
        directory.mkdir(parents=True)
        (directory / ("llama-server.exe" if os.name == "nt" else "llama-server")).touch()
    (runtime / (local.MODEL + ".gguf")).touch()
    monkeypatch.setattr(local, "MODEL_SHA", common.sha(b""))


def test_model_remeasured_after_a_service_restart_or_file_replacement(config, monkeypatch):
    _model_files(config, monkeypatch, 5000)
    monkeypatch.setattr(local, "ready", lambda *_: True)
    local.ensure(config)
    assert local._measured(config)
    model = config.home / "runtime" / (local.MODEL + ".gguf")
    with monkeypatch.context() as m:
        m.setattr(
            local.hashlib, "file_digest", lambda *_: pytest.fail("unchanged warm model reread")
        )
        local.ensure(config)
    model.write_bytes(b"wrong weights")
    assert not local._measured(config)
    with pytest.raises(RuntimeError, match="checksum"):
        local.ensure(config)
    assert not local._measured(config)
    model.write_bytes(b"")
    local.ensure(config)
    assert local._measured(config)
    monkeypatch.setattr(local, "ready", lambda *_: False)

    def rehashed(*args):
        raise ValueError("cold start rechecked")

    monkeypatch.setattr(local.hashlib, "file_digest", rehashed)
    with pytest.raises(ValueError, match="cold start rechecked"):
        local.ensure(config)


def test_invalid_initial_weights_cannot_create_a_credential(config, monkeypatch):
    monkeypatch.setattr(local, "ready", lambda *_: False)
    path = config.home / "runtime" / (local.MODEL + ".gguf")
    path.parent.mkdir()
    path.write_bytes(b"unexpected bytes")
    with pytest.raises(RuntimeError, match="checksum"):
        local.ensure(config, init=True)
    assert not local.key_path(config).exists()
    assert not local._measured(config)


@pytest.mark.parametrize(
    "available,cpu,conserve",
    [(1750, True, True), (3000, True, True), (6144, True, False), (8192, False, False)],
)
def test_cpu_memory_choices_leave_the_model_and_prediction_context_unchanged(
    monkeypatch, config, available, cpu, conserve
):
    _model_files(config, monkeypatch, available)
    calls = []

    def started(args, **opts):
        calls.append(args)
        assert "FORESIGHT_DATABASE_URL" not in opts["env"]
        return SimpleNamespace(pid=21675, poll=lambda: None)

    monkeypatch.setattr(local, "ready", lambda c: bool(calls))
    monkeypatch.setattr(local.subprocess, "Popen", started)
    local.ensure(config)
    (args,) = calls
    assert ("--no-repack" in args) == conserve
    assert ("--device" in args) == cpu
    if conserve:
        assert args[args.index("--load-mode") + 1] == "mmap"
    for name, value in (
        ("--ctx-size", "12288"),
        ("--parallel", "1"),
        ("--cache-type-k", "q8_0"),
        ("--alias", local.MODEL),
        ("--host", "127.0.0.1"),
        ("--port", "58766"),
    ):
        assert args[args.index(name) + 1] == value
    assert not any("test-only" in arg for arg in args)


def test_defer_before_allocation_and_report_no_model_delivery(monkeypatch, config):
    _model_files(config, monkeypatch, 1749)
    monkeypatch.setattr(local, "ready", lambda c: False)
    monkeypatch.setattr(local.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("allocation"))
    monkeypatch.setattr(models.ResearchClient, "_post", lambda *_a, **_kw: pytest.fail("remote"))
    db = Ledger(config)
    db.init()
    client = models.ResearchClient(db)
    with pytest.raises(models.ModelError, match="内存") as exc:
        client.ask("plan", "offline fixture", {})
    assert exc.value.code == "local_low_memory" and not client.calls
    assert models.budget(db)["last_error"] == "local_low_memory"
    assert db.integrity()["expenses"] == 0
    with db.tx() as tx:
        assert json.loads(tx.scalar("SELECT response_json FROM local_calls")) == {
            "error": "local_low_memory"
        }


@pytest.mark.parametrize("changed", [False, True])
def test_transient_windows_sharing_conflict_checks_ownership_on_every_retry(
    tmp_path, monkeypatch, changed
):
    marker = tmp_path / "role.lock"
    original = type(marker).unlink
    attempts = []

    def sharing_failure(path, **kwargs):
        if path == marker:
            attempts.append(path)
            if len(attempts) == 1:
                if changed:
                    path.write_text("replacement", encoding="utf-8")
                exc = PermissionError()
                exc.winerror = 32
                raise exc
        return original(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(marker), "unlink", sharing_failure)
        with lock.acquire_lock(marker):
            assert lock.lock_state(marker) == "active"
    if changed:
        assert len(attempts) == 1 and marker.read_text(encoding="utf-8") == "replacement"
    else:
        assert len(attempts) == 2 and not marker.exists()
        assert lock.lock_state(marker) == "none"


def test_permanent_release_failure_is_not_silenced(tmp_path, monkeypatch):
    marker = tmp_path / "role.lock"
    with monkeypatch.context() as patch:

        def denied(*args, **kwargs):
            raise PermissionError("permanent")

        patch.setattr(type(marker), "unlink", denied)
        with pytest.raises(PermissionError, match="permanent"), lock.acquire_lock(marker):
            assert marker.exists()
    assert marker.exists()
