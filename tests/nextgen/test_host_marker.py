"""Host marker fault injection on copies, with virtual clocks and in-memory children."""

import json
import os
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_host_recovery import host as host
from test_host_recovery import node

from predictor.nextgen.common import dashboard_instance


@pytest.mark.parametrize("role", ["worker", "watchdog"])
def test_resident_monitors_until_repair_and_only_pause_stops_it(host, monkeypatch, role):
    app = host.resident
    now = 0
    runs = []
    observed = {}
    read_text = Path.read_text

    def read(path, *args, **kwargs):
        if path == app.ACTIVE and 15 <= now < 325:
            raise PermissionError("do-not-export")
        return read_text(path, *args, **kwargs)

    def advance(seconds):
        nonlocal now
        assert 0 < seconds <= 5 and now < 660
        state = host.monitor.read_state(host.home, role)
        observed[now] = state
        if now < 325:
            assert not host.monitor.role_ready(host.home, role, datetime.now(UTC))
        now += seconds
        if now == 5:
            app.ACTIVE.write_bytes(b"\xff")
        if now == 15:
            app.ACTIVE.write_bytes(b"\xef\xbb\xbfprospective-1\r\n")
        if now >= 630:
            app.PAUSE.touch()

    def run(name):
        assert name == role
        runs.append(now)
        return 0

    app.ACTIVE.rename(host.home / "saved-marker")
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(app, "_run", run)
    assert app.serve(role) == 0 and app.PAUSE.exists()
    assert observed[0]["marker"] == "missing"
    assert observed[10]["marker"] == "invalid"
    assert observed[320]["marker"] == "read_error"
    assert "do-not-export" not in json.dumps(observed)
    if role == "worker":
        assert runs == [325, 505]
        log = (host.home / "worker.log").read_text(encoding="utf-8")
        assert log.count("marker_read_error") == 1 and "do-not-export" not in log
    else:
        assert runs[0] == 0 and any(0 < t < 325 for t in runs)
    assert observed[625]["state"] == "idle"
    assert host.monitor.read_state(host.home, role)["state"] == "stopped"


@pytest.mark.parametrize("fault", ["missing", "invalid", "read_error", "pause_read_error"])
def test_one_shot_and_status_do_not_hide_marker_faults(host, monkeypatch, capsys, fault):
    app = host.resident
    if fault == "missing":
        app.ACTIVE.rename(host.home / "saved-marker")
    elif fault == "invalid":
        app.ACTIVE.write_text("wrong-do-not-export", encoding="ascii")
    else:
        target = app.PAUSE if fault == "pause_read_error" else app.ACTIVE
        lstat = Path.lstat

        def fail(path, *args, **kwargs):
            if path == target:
                raise PermissionError("do-not-export")
            return lstat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", fail)
    runs = []
    monkeypatch.setattr(app, "_run", lambda name: runs.append(name) or 0)
    assert app.main(["status"]) != 0
    status = json.loads(capsys.readouterr().out)
    assert status["enabled"] is False and status["marker"] == fault
    assert app.main(["once-worker"]) != 0
    assert app.main(["once-watchdog"]) != 0
    assert runs == ["watchdog"]
    for role in app.ROLES:
        state = host.monitor.read_state(host.home, role)
        assert state["marker"] == fault and "do-not-export" not in json.dumps(state)
        assert not host.monitor.role_ready(host.home, role, datetime.now(UTC))
    (alert,) = (host.home / "alerts").glob("alert-*.md")
    text = alert.read_text(encoding="utf-8")
    assert f"[marker_{fault}]" in text and "do-not-export" not in text


@pytest.mark.parametrize("role", ["worker", "watchdog"])
def test_recovery_while_idle_keeps_the_original_receipt_and_due_time(host, monkeypatch, role):
    app = host.resident
    now = 0
    runs = []
    snapshots = {}

    def advance(seconds):
        nonlocal now
        assert 0 < seconds <= 5 and now < 310
        snapshots[now] = host.monitor.read_state(host.home, role)
        now += seconds
        if now == 5:
            app.ACTIVE.write_bytes(b"")
        elif now == 10:
            app.ACTIVE.write_bytes(b"prospective-1")

    def run(name):
        runs.append(now)
        if len(runs) == 2:
            app.PAUSE.touch()
        return 0

    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(app, "_run", run)
    assert app.serve(role) == 0
    assert snapshots[5]["marker"] == "invalid"
    assert snapshots[10] == snapshots[0]
    assert runs == [0, 180 if role == "worker" else 300]


@pytest.mark.skipif(os.name != "nt", reason="Windows host launcher")
def test_ensure_starts_only_the_monitor_when_marker_is_missing(host, monkeypatch):
    app = host.resident
    app.ACTIVE.rename(host.home / "saved-marker")
    launches = []

    def start(args, **kwargs):
        launches.append(args)
        return SimpleNamespace(poll=lambda: None, pid=os.getpid())

    monkeypatch.setattr(app.subprocess, "Popen", start)
    monkeypatch.setattr(app, "time", SimpleNamespace(sleep=lambda _: None))
    assert app.main(["ensure"]) != 0
    app.PAUSE.touch()
    assert app.main(["host"]) != 0
    assert len(launches) == 1 and Path(launches[0][1]).name == "supervisor.mjs"


def test_pause_during_last_active_read_ends_the_guard_even_if_removed(host, monkeypatch):
    app = host.resident
    read = Path.read_text
    write = app._write
    checking = False

    def pause(path, *args, **kwargs):
        data = read(path, *args, **kwargs)
        if path == app.ACTIVE and checking:
            app.PAUSE.touch()
        return data

    def publish(role, **fields):
        nonlocal checking
        write(role, **fields)
        checking = fields["state"] == "checking"
        if fields["state"] == "stopped":
            app.PAUSE.rename(host.home / "saved-pause")

    monkeypatch.setattr(Path, "read_text", pause)
    monkeypatch.setattr(app, "_write", publish)
    monkeypatch.setattr(app, "_run", lambda _: pytest.fail("worker started after pause"))
    monkeypatch.setattr(app.time, "sleep", lambda _: pytest.fail("pause lost"))
    assert app.serve("worker") == 0
    with app.held("worker") as free:
        assert free
    assert host.monitor.read_state(host.home, "worker")["state"] == "stopped"


def test_resident_checks_again_after_writing_checking(host, monkeypatch):
    app = host.resident
    write = app._write

    def invalidate(role, **fields):
        write(role, **fields)
        if fields["state"] == "checking":
            app.ACTIVE.write_bytes(b"")

    monkeypatch.setattr(app, "_write", invalidate)
    monkeypatch.setattr(app, "_run", lambda _: pytest.fail("worker started without approval"))
    assert app.main(["once-worker"]) != 0
    assert host.monitor.read_state(host.home, "worker")["marker"] == "invalid"
    app.PAUSE.touch()
    assert app.main(["once-watchdog"]) == 0


def test_non_file_and_oversized_markers_never_authorize_business(host, monkeypatch):
    app = host.resident
    monkeypatch.setattr(app, "_run", lambda _: pytest.fail("unexpected dispatch"))

    def check(reason):
        assert app.main(["once-worker"]) != 0
        assert host.monitor.read_state(host.home, "worker")["marker"] == reason
        node(
            host,
            f"await start(); assert.equal(state('supervisor').marker, '{reason}');"
            + "assert.deepEqual(calls.map(p => p.role), ['watchdog']); assert.ok(!closed);",
        )

    app.PAUSE.mkdir()
    check("pause_invalid")
    app.PAUSE.rename(host.home / "saved-pause")
    app.ACTIVE.write_bytes(b"prospective-1" + b" " * 65536)
    check("invalid")
    app.ACTIVE.rename(host.home / "saved-marker")
    app.ACTIVE.mkdir()
    check("invalid")


def test_watchdog_is_not_ready_if_marker_changes_during_status_write(host, monkeypatch):
    app = host.resident
    write = app._write
    runs = []

    def invalidate(role, **fields):
        write(role, **fields)
        if fields["state"] == "checking":
            app.ACTIVE.write_bytes(b"")

    def inspect(role):
        runs.append(role)
        assert not host.monitor.role_ready(host.home, role, datetime.now(UTC))
        assert host.monitor.read_state(host.home, role)["marker"] == "invalid"
        return 0

    monkeypatch.setattr(app, "_write", invalidate)
    monkeypatch.setattr(app, "_run", inspect)
    assert app.main(["once-watchdog"]) != 0
    assert runs == ["watchdog"]


@pytest.mark.parametrize("role", ["worker", "watchdog"])
def test_contended_single_shot_keeps_the_owners_receipt_and_reports_faults(host, role, monkeypatch):
    app = host.resident
    monkeypatch.setattr(app, "_run", lambda _: pytest.fail("duplicate launch"))
    previous = host.monitor.read_state(host.home, role)
    with app.held(role) as acquired:
        assert acquired
        assert app.main(["once-" + role]) == 0
        app.ACTIVE.write_bytes(b"")
        assert app.main(["once-" + role]) != 0
        app.PAUSE.touch()
        assert app.main(["once-" + role]) == 0
    assert host.monitor.read_state(host.home, role) == previous


def test_watchdog_retries_an_unwritable_marker_alert_without_losing_its_schedule(host, monkeypatch):
    app = host.resident
    now = 0
    runs = []
    alerts = host.home / "alerts"
    alerts.write_bytes(b"busy")

    def advance(seconds):
        nonlocal now
        assert 0 < seconds <= 5 and now < 80
        state = host.monitor.read_state(host.home, "watchdog")
        if now == 5:
            assert state["marker"] == "invalid" and state["alert_write_failed"]
            alerts.rename(host.home / "old-alerts")
        if now == 10:
            assert list(alerts.glob("alert-*.md"))
        now += seconds
        if now == 5:
            app.ACTIVE.write_bytes(b"")
        if now == 20:
            app.PAUSE.touch()

    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    monkeypatch.setattr(app, "_run", lambda _: runs.append(now) or 0)
    assert app.serve("watchdog") == 0
    assert runs == [0]


def test_supervisor_keeps_monitoring_and_rejects_late_probe_after_repair(host):
    node(
        host,
        r"""
    const marker = home + 'active-protocol';
    const read = fs.readFileSync, stat = fs.lstatSync;
    let busy;
    fs.readFileSync = (path, ...args) => {
      if (busy === 'active' && String(path).endsWith('active-protocol'))
        throw Object.assign(Error('do-not-export'), {code:'EBUSY'});
      return read(path, ...args);
    };
    fs.lstatSync = (path, ...args) => {
      if (busy === 'pause' && String(path).endsWith('paused'))
        throw Object.assign(Error('do-not-export'), {code:'EACCES'});
      return stat(path, ...args);
    };
    syncBuiltinESMExports();
    await start();
    const old = requests.at(-1);
    for (const child of calls) child.emit('exit',0,null);
    function blocked(reason) {
      now += 185000;
      const count = of('watchdog').length;
      tick();
      const status = state('supervisor');
      assert.equal(closed, false);
      assert.equal(status.marker, reason);
      assert.ok(status.faults.includes('marker_' + reason));
      assert.equal(of('worker').length, 1);
      assert.equal(of('verifier').length, 1);
      assert.equal(of('web').length, 0);
      assert.equal(requests.length, 1);
      assert.equal(of('watchdog').length, count + 1);
      of('watchdog').at(-1).emit('exit',0,null);
    }
    fs.renameSync(marker, marker + '.saved');
    blocked('missing');
    fs.writeFileSync(marker, 'do-not-export');
    blocked('invalid');
    fs.writeFileSync(marker, Buffer.from([255]));
    blocked('invalid');
    fs.writeFileSync(marker, '\uFEFFprospective-1\r\n');
    busy = 'active';
    blocked('read_error');
    busy = 'pause';
    blocked('pause_read_error');
    assert.ok(old.destroyed);
    assert.ok(!read(home+'host.log','utf8').includes('do-not-export'));
    busy = undefined;
    now += 5000;
    tick();
    assert.equal(of('worker').length, 2);
    assert.equal(of('verifier').length, 2);
    assert.equal(requests.length, 2);
    assert.equal(state('supervisor').running, true);
    assert.deepEqual(state('supervisor').faults, []);
    old.refuse();
    assert.equal(of('web').length, 0);
    requests.at(-1).refuse();
    assert.equal(of('web').length, 1);
    """,
    )


def test_fault_after_successful_watchdog_gets_one_prompt_check(host):
    node(
        host,
        """
    await start();
    of('verifier')[0].emit('exit',0,null);
    await requests.at(-1).reply('{"status":"ok"}');
    tick();
    assert.equal(of('watchdog').length, 1);
    of('watchdog')[0].emit('exit',0,null);
    fs.writeFileSync(home+'active-protocol', '');
    now += 5000;
    tick();
    assert.equal(of('watchdog').length, 2);
    of('watchdog')[1].emit('exit',1,null);
    for (let i=0; i<11; ++i) { now += 5000; tick(); }
    assert.equal(of('watchdog').length, 2);
    now += 5000;
    tick();
    assert.equal(of('watchdog').length, 3);
    """,
    )


def test_supervisor_rechecks_between_launches_and_before_web_callback(host):
    node(
        host,
        """
    const marker = home + 'active-protocol';
    const spawn = child.spawn;
    child.spawn = (...args) => {
      const proc = spawn(...args);
      if (proc.role === 'worker') fs.writeFileSync(marker, '');
      return proc;
    };
    syncBuiltinESMExports();
    await start();
    assert.deepEqual(calls.map(p => p.role), ['worker', 'watchdog']);
    assert.equal(requests.length, 0);
    assert.equal(state('supervisor').marker, 'invalid');
    fs.writeFileSync(marker, 'prospective-1');
    now += 5000;
    tick();
    assert.equal(of('verifier').length, 1);
    fs.writeFileSync(marker, '');
    requests.at(-1).refuse();
    assert.equal(of('web').length, 0);
    assert.equal(state('supervisor').marker, 'invalid');
    fs.writeFileSync(marker, 'prospective-1');
    now += 5000;
    tick();
    requests.at(-1).refuse();
    fs.writeFileSync(marker, '');
    now += 120000;
    tick();
    assert.equal(of('web').length, 1);
    assert.ok(calls.every(p => !p.kills));
    """,
    )


def test_cold_host_reports_an_unhealthy_supervisor_to_the_real_watchdog(host):
    node(
        host,
        """
    fs.renameSync(home+'active-protocol', home+'saved-marker');
    await start();
    assert.equal(closed, false);
    assert.equal(state('supervisor').marker, 'missing');
    assert.deepEqual(calls.map(p => p.role), ['watchdog']);
    assert.equal(requests.length, 0);
    const result = child.spawnSync(process.argv[2], [...calls[0].args, '--skip-deps'], {
        windowsHide:true, encoding:'utf8', timeout:5000
    });
    assert.equal(result.status, 1, result.stderr);
    assert.ok(JSON.parse(result.stdout).issues.some(x => x.code === 'supervisor_unhealthy'));
    """,
    )
    # Faults must also be sufficient on their own with a live PID and running=true.
    state = host.monitor.read_state(host.home, "supervisor")
    state.update(pid=os.getpid(), running=True)
    assert not host.monitor.supervisor_ready(state, datetime.now(UTC))
    (alert,) = (host.home / "alerts").glob("alert-*.md")
    assert "supervisor_unhealthy" in alert.read_text(encoding="utf-8")


def test_supervisor_honors_pause_created_during_last_marker_read(host):
    node(
        host,
        """
    const read = fs.readFileSync;
    fs.readFileSync = (path, ...args) => {
      const value = read(path, ...args);
      if (String(path).endsWith('active-protocol') && of('worker').length)
        fs.writeFileSync(home+'paused', '');
      return value;
    };
    syncBuiltinESMExports();
    await start();
    assert.deepEqual(calls.map(p => p.role), ['worker']);
    assert.equal(state('supervisor').marker, 'paused');
    assert.equal(requests.length, 0);
    assert.equal(of('worker')[0].kills, 0);
    """,
    )


def test_dashboard_requires_the_exact_windows_instance_header(host):
    # Cross-check the host's Windows path normalization against the dashboard itself.
    expected = sha256(host.home.resolve().as_posix().lower().encode()).hexdigest()[:24]
    if os.name == "nt":
        assert expected == dashboard_instance(host.home)
    node(
        host,
        f"const expected = {json.dumps(expected)};"
        + """
    const get = http.get;
    http.get = (options, callback) => get(options, res => {
      if (res.headers['x-foresight-instance'] === null)
        delete res.headers['x-foresight-instance'];
      callback(res);
    });
    syncBuiltinESMExports();
    await start();
    assert.equal(dataKey, expected);
    for (const key of [null, '', expected.slice(0,16), expected + '0', 'x'.repeat(24)]) {
      await requests.at(-1).reply('{"status":"ok"}', 'private-v2', key);
      assert.equal(state('web').state, 'failed');
      assert.ok(!fs.existsSync(home + 'dashboard.port'));
      tick();
    }
    await requests.at(-1).reply('{"status":"ok"}', 'private-v2', expected);
    assert.equal(state('web').state, 'running');
    """,
    )
