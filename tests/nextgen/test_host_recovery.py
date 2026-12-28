"""Host fault injection. Only copied scripts, synthetic signals and disposable child processes."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
MIB = 1024 * 1024


def stamp(seconds_ago=0):
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()


def put(home, name, **fields):
    (home / name).write_text(json.dumps(fields), encoding="utf-8")


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=8 * 1024**3))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("watchdog.py", "resident.py", "supervisor.mjs"):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    home = tmp_path / "data/nextgen"
    home.mkdir(parents=True)
    (home / "active-protocol").write_text("prospective-1\n", encoding="ascii")
    now = stamp()
    put(
        home,
        "heartbeat.json",
        updated_at=now,
        last_success_at=now,
        status="ok",
        failed_jobs=0,
        details={"unused": "do-not-export"},
    )
    for role in ("worker", "watchdog"):
        put(home, role + ".json", at=now, state="idle", exit_code=0)
    return SimpleNamespace(
        root=tmp_path,
        home=home,
        scripts=scripts,
        resident=load(scripts / "resident.py"),
        monitor=load(scripts / "watchdog.py"),
    )


def desktop(home, at=None):
    at = at or stamp()
    put(home, "supervisor.json", pid=os.getpid(), at=at, running=True, version="source")
    put(home, "web.json", at=at, state="running", health="ok", port=18765, version="source")
    (home / "dashboard.port").write_text("18765", encoding="ascii")
    put(home, "verifier.json", at=at, state="idle", exit_code=0, version="source")
    put(home, "verifier-cycle.json", finished_at=at, jobs=[])


def monitor(host, capsys, *args):
    rc = host.monitor.main(
        ["--skip-deps", "--json", "--alert-dir", str(host.home / "alerts"), *args]
    )
    output = capsys.readouterr().out
    assert "do-not-export" not in output
    return rc, json.loads(output)


@pytest.mark.parametrize(
    "bad",
    [
        {"state": "failed", "exit_code": 1},
        {"state": "idle", "exit_code": 1},
        {"state": "idle", "exit_code": False},
        {"state": "idle", "exit_code": 0, "age": 500},
        {"state": "idle", "exit_code": 0, "age": -600},
        {"state": "checking", "pid": os.getpid(), "age": 3100},
        {"state": "checking", "pid": 0},
    ],
)
def test_lock_or_recent_mtime_does_not_mask_a_bad_worker(host, capsys, bad):
    fields = bad.copy()
    put(host.home, "worker.json", at=stamp(fields.pop("age", 0)), **fields)
    with host.resident.held("worker") as acquired:
        assert acquired
        assert host.resident.main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["worker"] is False


def test_status_reads_valid_live_progress_and_rejects_damaged_or_missing_files(host, capsys):
    put(host.home, "worker.json", state="checking", at=stamp(440), pid=os.getpid())
    assert host.resident.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["worker"] is True
    (host.home / "watchdog.json").write_bytes(b"{")
    assert host.resident.main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["watchdog"] is False
    assert not list(host.home.glob("*.guard"))


def test_degraded_service_explains_the_problem_without_exposing_host_data(host, capsys):
    when = stamp()
    desktop(host.home, when)
    put(
        host.home,
        "heartbeat.json",
        updated_at=when,
        last_success_at=when,
        status="degraded",
        failed_jobs=0,
        details={"calendar_errors": 2, "unrelated": "do-not-export"},
    )
    put(
        host.home,
        "web.json",
        at=when,
        state="running",
        health="degraded",
        port=18765,
        version="source",
    )
    put(host.home, "watchdog.json", at=when, state="failed", exit_code=1)
    assert host.resident.main(["status"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert not result["worker"] and result["worker_receipt_ok"]
    assert not result["web"] and not result["watchdog"]
    issues = {item["code"]: item["message"] for item in result["issues"]}
    assert "已响应" in issues["web_unhealthy"] and "已报告异常" in issues["watchdog_unhealthy"]
    assert "日历" in issues["unhealthy"] and "2 项" in issues["unhealthy"]
    assert result["metrics"]["failed_jobs"] == 0
    assert "do-not-export" not in str(result)


@pytest.mark.parametrize(
    ("name", "changes", "code"),
    [
        ("supervisor.json", {"running": False}, "supervisor_unhealthy"),
        ("supervisor.json", {"at": 50}, "supervisor_unhealthy"),
        ("supervisor.json", {"faults": ["log_write_failed"]}, "supervisor_unhealthy"),
        ("worker.json", {"state": "failed", "exit_code": 1}, "worker_unhealthy"),
        ("web.json", {"health": "degraded"}, "web_unhealthy"),
        ("web.json", {"port": 8765}, "web_unhealthy"),
        ("web.json", {"at": 65}, "web_unhealthy"),
        ("verifier.json", {"state": "failed", "exit_code": 1}, "verifier_unhealthy"),
        ("verifier-cycle.json", {"finished_at": 301}, "verifier_stale"),
        ("verifier-cycle.json", {"finished_at": -90}, "verifier_stale"),
        (
            "verifier-cycle.json",
            {"jobs": [{"kind": "resolve", "status": "retry"}]},
            "verifier_failed",
        ),
        ("verifier-cycle.json", {"jobs": [{"kind": "other", "status": "done"}]}, "verifier_failed"),
        ("verifier-cycle.json", None, "verifier_invalid"),
        ("web.json", {"pid": -1}, "web_unhealthy"),
        ("web.json", {"version": "20261227-010000"}, "web_unhealthy"),
    ],
)
def test_fresh_business_heartbeat_cannot_mask_a_partial_outage(host, capsys, name, changes, code):
    desktop(host.home)
    path = host.home / name
    original = path.read_bytes()
    if changes is None:
        path.write_bytes(b'{"finished_at":"do-not-export",')
    else:
        # Collection can precede this test by minutes. Materialize offsets only here.
        fields = {k: stamp(v) if k in ("at", "finished_at") else v for k, v in changes.items()}
        put(host.home, name, **{**json.loads(original), **fields, "error": "do-not-export"})
    rc, report = monitor(host, capsys)
    assert rc == 1 and code in {issue["code"] for issue in report["issues"]}
    (alert,) = (host.home / "alerts").glob("alert-*.md")
    assert "do-not-export" not in alert.read_text(encoding="utf-8")
    assert host.resident.main(["status"]) == 1
    capsys.readouterr()
    path.write_bytes(original)
    assert monitor(host, capsys)[0] == 0
    assert host.resident.main(["status"]) == 0
    assert alert.is_file()


@pytest.mark.parametrize(
    ("finished", "expected"),
    [
        ("2026-12-27T00:01:00Z", []),
        ("2026-12-26T23:56:00+00:00", []),
        ("2026-12-26T23:55:59Z", ["verifier_stale"]),
        ("2026-12-27T00:02:30Z", ["verifier_stale"]),
        ("2026-12-27T00:01:00", ["verifier_stale"]),
        ("2026-12-27T08:01:00+08:00", ["verifier_stale"]),
    ],
)
def test_verifier_utc_window_across_midnight(host, finished, expected):
    now = datetime(2026, 12, 27, 0, 1, tzinfo=UTC)
    desktop(host.home, now.isoformat())
    put(host.home, "worker.json", at=now.isoformat(), state="idle", exit_code=0)
    put(host.home, "verifier-cycle.json", finished_at=finished, jobs=[])
    issues = host.monitor.assess_host(host.home, now, include_watchdog=False)
    assert [i["code"] for i in issues] == expected


def test_shared_heartbeat_does_not_discover_desktop_files(host, capsys):
    (host.home / "supervisor.json").write_bytes(b"bad")
    assert monitor(host, capsys, "--heartbeat", str(host.home / "heartbeat.json"))[0] == 0


def test_explicit_local_storage_check_does_not_require_a_windows_supervisor(
    host, capsys, monkeypatch
):
    (host.home / "supervisor.json").write_bytes(b"bad")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=1024))
    args = ["--heartbeat", str(host.home / "heartbeat.json")]
    rc, report = monitor(host, capsys, *args)
    assert rc == 0 and "disk_free_bytes" not in report
    rc, report = monitor(host, capsys, *args, "--storage-dir", str(host.home))
    assert rc == 1 and {i["code"] for i in report["issues"]} == {"disk_low"}


@pytest.mark.parametrize(
    ("probe", "code"), [("heartbeat", "heartbeat_timeout"), ("disk", "host_timeout")]
)
def test_slow_local_io_cannot_prevent_reporting_on_a_desktop(
    host, capsys, monkeypatch, probe, code
):
    desktop(host.home)
    gate = threading.Event()

    def slow(*args):
        gate.wait(0.5)
        raise OSError("do-not-export")

    if probe == "heartbeat":
        monkeypatch.setattr(host.monitor, "_read", slow)
    else:
        monkeypatch.setattr(shutil, "disk_usage", slow)
    try:
        rc, report = monitor(host, capsys, "--timeout", "0.1")
    finally:
        gate.set()
    assert rc == 1 and [i["code"] for i in report["issues"]] == [code]
    (alert,) = (host.home / "alerts").glob("alert-*.md")
    assert code in alert.read_text(encoding="utf-8")


def test_missing_supervisor_cannot_fall_back_to_two_role_status(host, capsys):
    desktop(host.home)
    (host.home / "supervisor.json").rename(host.home / "old-state")
    assert host.resident.main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["supervisor"] is False
    rc, report = monitor(host, capsys)
    assert rc == 1 and "supervisor_unhealthy" in {i["code"] for i in report["issues"]}


def test_standalone_resident_worker_failure_is_visible_to_its_monitor(host, capsys):
    put(host.home, "worker.json", state="failed", at=stamp(), exit_code=124)
    rc, report = monitor(host, capsys)
    assert rc == 1 and {i["code"] for i in report["issues"]} == {"worker_unhealthy"}


def test_supervised_monitor_can_recover_its_own_previous_failure(host, capsys):
    desktop(host.home)
    put(host.home, "watchdog.json", state="failed", at=stamp(), exit_code=2)
    assert monitor(host, capsys)[0] == 1
    assert monitor(host, capsys, "--check-host")[0] == 0


def test_status_under_isolation_reports_unreadable_monitor_without_traceback(host):
    (host.scripts / "watchdog.py").rename(host.scripts / "unavailable.py")
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(host.scripts / "resident.py"), "status"],
        cwd=host.root,
        capture_output=True,
        timeout=8,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 1 and result.stderr == b""
    assert json.loads(result.stdout)["watchdog"] is False


def test_healthy_label_cannot_hide_active_alerts_or_stale_business_progress(host, capsys):
    when = stamp()
    put(
        host.home,
        "heartbeat.json",
        updated_at=when,
        last_success_at=when,
        failed_jobs=0,
        status="ok",
        details={"critical": 2, "unused": "do-not-export"},
    )
    rc, report = monitor(host, capsys)
    assert rc == 1 and "unhealthy" in {item["code"] for item in report["issues"]}
    when = stamp(1250)
    put(
        host.home,
        "heartbeat.json",
        updated_at=when,
        last_success_at=when,
        failed_jobs=0,
        status="ok",
        details={},
    )
    assert host.resident.main(["status"]) == 1
    assert json.loads(capsys.readouterr().out)["worker"] is False


def test_resident_reports_log_failure_but_still_drains_worker(host, monkeypatch):
    monkeypatch.setattr(host.resident, "VENV", Path(sys.executable))
    (host.home / "worker.log").write_bytes(b"x" * MIB)
    (host.home / "worker.log.1").mkdir()
    (host.scripts / "service.py").write_text(
        "print('x'*200000)\nopen('finished', 'w').close()\n", encoding="ascii"
    )
    assert host.resident._run("worker") != 0
    assert (host.root / "finished").is_file()
    assert (host.home / "worker.log").stat().st_size == MIB


@pytest.mark.skipif(os.name != "nt", reason="Windows-only host launcher")
def test_host_launch_does_not_accept_a_previous_process_snapshot(host, monkeypatch):
    desktop(host.home)
    proc = SimpleNamespace(poll=lambda: 3, pid=os.getpid())
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: proc)
    assert host.resident.host() == 1


def test_low_space_and_unreadable_volume_alert_without_pruning_files(host, monkeypatch, capsys):
    desktop(host.home)
    alert = host.home / "alerts/alert-20010101-000000-watchdog-000000000000.ack.md"
    alert.parent.mkdir()
    alert.write_bytes(b"history")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=33 * MIB))
    rc, report = monitor(host, capsys)
    assert rc == 1 and "disk_low" in {i["code"] for i in report["issues"]}
    assert report["disk_free_bytes"] == 33 * MIB

    def unavailable(path):
        raise OSError("do-not-export")

    monkeypatch.setattr(shutil, "disk_usage", unavailable)
    rc, report = monitor(host, capsys)
    assert rc == 1 and "disk_unavailable" in {i["code"] for i in report["issues"]}
    assert alert.read_bytes() == b"history"


def test_daily_exports_are_counted_by_metadata_and_room_for_next_pair_is_checked(
    host, monkeypatch, capsys
):
    desktop(host.home)
    for folder, suffix, count in (("analytics", "duckdb", 16), ("backups", "zip", 2)):
        base = host.home / folder
        base.mkdir()
        for day in range(1, count + 1):
            file = base / f"foresight-202612{day:02d}T000000000000Z-{'a' * 32}.{suffix}"
            file.write_bytes(b"x" * 1024)
        (base / ("manual." + suffix)).write_bytes(b"do-not-export")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=1024**3 + 1800))
    rc, report = monitor(host, capsys)
    assert rc == 1 and "disk_low" in {i["code"] for i in report["issues"]}
    assert report["analytics_bytes"] == 16384 and report["backups_bytes"] == 2048
    assert len(list((host.home / "analytics").iterdir())) == 17
    assert len(list((host.home / "backups").iterdir())) == 3
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=1024**3 + 4096))
    assert monitor(host, capsys)[0] == 0


def test_alert_write_error_on_windows_does_not_leave_open_temporary_files(
    host, monkeypatch, capsys
):
    desktop(host.home)
    (host.home / "web.json").write_bytes(b"{")
    original = host.monitor.tempfile.NamedTemporaryFile

    def disk_full(*args, **kwargs):
        stream = original(*args, **kwargs)

        def fail(message):
            raise OSError("do-not-export")

        stream.write = fail
        return stream

    monkeypatch.setattr(host.monitor.tempfile, "NamedTemporaryFile", disk_full)
    rc, report = monitor(host, capsys)
    assert rc == 2 and "alert_write_failed" in {i["code"] for i in report["issues"]}
    assert not list((host.home / "alerts").iterdir())


def test_resident_rotates_during_one_child_and_keeps_final_output(host, monkeypatch):
    # A test-only producer in the copy, never the application's service.py.
    monkeypatch.setattr(host.resident, "VENV", Path(sys.executable))
    (host.scripts / "service.py").write_text(
        "import sys\nsys.stdout.buffer.write(b'a' * (2**21 + 43))\n"
        "print('end-of-output', file=sys.stderr)\nsys.exit(7)\n",
        encoding="ascii",
    )
    assert host.resident._run("worker") == 7
    log = host.home / "worker.log"
    assert log.stat().st_size <= MIB
    assert 0 < (host.home / "worker.log.1").stat().st_size <= MIB
    assert log.read_bytes().strip().endswith(b"end-of-output")


def test_resident_state_failure_leaves_no_partial_file(host):
    (host.home / "verifier.json").mkdir()
    with pytest.raises(OSError):
        host.resident._write("verifier", state="checking")
    assert not list(host.home.glob("*.part"))


def test_watchdog_still_reports_when_its_own_status_is_unwritable(host, monkeypatch):
    (host.home / "watchdog.json").rename(host.home / "old-status")
    (host.home / "watchdog.json").mkdir()
    monkeypatch.setattr(host.resident, "_base", lambda: sys.executable)
    host.resident.WATCH.write_text(
        "print('test-diagnostic')\nraise SystemExit(2)\n", encoding="ascii"
    )
    assert host.resident._once("watchdog") == 2
    assert b"test-diagnostic" in (host.home / "watchdog.log").read_bytes()
    assert not list(host.home.glob("*.part"))


# No server, listener, process control or real timeouts. Keep the actual host state
# machine, filesystem, streams and JSON. A test child owns only in-memory streams.
NODE_FIXTURE = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import net from 'node:net';
import http from 'node:http';
import child from 'node:child_process';
import {createHash} from 'node:crypto';
import {syncBuiltinESMExports} from 'node:module';
import {EventEmitter} from 'node:events';
import {PassThrough} from 'node:stream';
const home = 'data/nextgen/';
const dataKey = createHash('sha256').update(process.cwd().replaceAll('\\','/').toLowerCase()+'/data/nextgen').digest('hex').slice(0,24);
const state = name => JSON.parse(fs.readFileSync(home + name + '.json'));
const calls = [], requests = [];
const of = name => calls.filter(x => x.role === name);
let tick, closed = false;
let now = Date.now();
let clockShift = 0;
Date.now = () => now + clockShift;
Object.defineProperty(globalThis, 'performance', {value:{now: () => now}});
globalThis.setInterval = f => { tick = f; return 1; };
globalThis.clearInterval = () => {};
net.createServer = () => Object.assign(new EventEmitter(), {
  listen(_pipe, cb) { cb(); }, close() { closed = true; }
});
child.spawn = (program, args, options) => {
  const role = args.some(s => s.endsWith('watchdog.py')) ? 'watchdog'
    : args.includes('--urgent') || args.includes('urgent') ? 'verifier'
    : args.includes('--port') ? 'web' : 'worker';
  const proc = Object.assign(new EventEmitter(), {
    role, args, options, pid: process.pid, kills: 0, kill() { this.kills++; return true; },
    stdout: new PassThrough(), stderr: new PassThrough()
  });
  calls.push(proc);
  return proc;
};
http.get = (options, cb) => {
  const request = Object.assign(new EventEmitter(), {
    options, destroy() { this.destroyed = true; },
    refuse() { this.emit('error', {code: 'ECONNREFUSED'}); },
    async reply(body, header='private-v2', key=dataKey) {
      const res = Object.assign(new PassThrough(), {statusCode:200, headers:{'x-foresight':header,'x-foresight-instance':key}});
      cb(res);
      res.end(body);
      await new Promise(resolve => setImmediate(resolve));
    }
  });
  requests.push(request);
  return request;
};
syncBuiltinESMExports();
const start = async () => {
  const mod = await import('./scripts/supervisor.mjs');
  mod.start();
};
"""


def node(host, body):
    result = subprocess.run(
        ["node", "--input-type=module", "-", sys.executable],
        input=NODE_FIXTURE + body,
        cwd=host.root,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=12,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr


def test_status_write_failure_does_not_release_a_running_child(host):
    node(
        host,
        """
    fs.renameSync(home + 'worker.json', home + 'worker.saved');
    fs.mkdirSync(home + 'worker.json');
    await start();
    now += 130000;
    tick();
    assert.equal(of('worker').length, 1);
    assert.equal(fs.readdirSync(home).some(n => n.endsWith('.part')), false);
    assert.ok(state('supervisor').faults.length);
    const [worker] = of('worker');
    worker.emit('error', {code:'EPERM'}); // failed termination, process still alive
    now += 180000;
    tick();
    assert.equal(of('worker').length, 1);
    worker.emit('exit', 1, null);
    now += 61000;
    tick();
    assert.equal(of('worker').length, 2);
    """,
    )


@pytest.mark.parametrize("code", ["EPERM", "EBUSY", "EACCES"])
def test_status_publication_retries_short_sharing_violations_without_respawn(host, code):
    node(
        host,
        """
    const rename = fs.renameSync;
    let tries = 0;
    fs.renameSync = (src,dst) => {
      if (dst.endsWith("supervisor.json") && ++tries <= 2) {
        throw Object.assign(Error("busy"), {code: """
        + json.dumps(code)
        + """});
      }
      return rename(src,dst);
    };
    syncBuiltinESMExports();
    await start();
    assert.equal(tries,3);
    assert.deepEqual(state('supervisor').faults,[]);
    assert.equal(state('supervisor').running,true);
    assert.equal(of('worker').length,1);
    assert.equal(of('verifier').length,1);
    assert.equal(fs.readdirSync(home).some(n => n.endsWith(".part")), false);
    const entries=fs.readFileSync(home+"host.log","utf8").trim().split("\\n").map(JSON.parse);
    assert.ok(entries.some(e=>e.kind==="status_write_recovered" && e.retries===2));
    """,
    )


def test_prior_self_write_error_clears_on_publication_but_never_masks_other_failures(host):
    node(
        host,
        """
    const rename=fs.renameSync;
    let busy=true, tries=0;
    fs.renameSync=(src,dst)=>{
      if (busy && dst.endsWith('supervisor.json')) {
        tries++;
        throw Object.assign(Error("sharing conflict"),{code:'EPERM'});
      }
      return rename(src,dst);
    };
    syncBuiltinESMExports();
    await start();
    assert.equal(tries,4);
    assert.ok(!fs.existsSync(home+'supervisor.json'));
    assert.ok(fs.readFileSync(home+'host.log','utf8').includes('status_write_failed'));
    busy=false;
    fs.renameSync(home+'worker.json',home+'worker.saved');
    fs.mkdirSync(home+'worker.json');
    of('worker')[0].emit('exit',0,null);
    now+=5000; tick();
    assert.deepEqual(state("supervisor").faults,["worker.json"]);
    assert.equal(of('worker').length,1);
    """,
    )


def test_latest_exit_is_republished_after_an_interrupted_status_write(host):
    node(
        host,
        """
    fs.renameSync(home + 'worker.json', home + 'worker.saved');
    fs.mkdirSync(home + 'worker.json');
    await start();
    const [worker] = of('worker');
    worker.emit('exit', 7, null);
    fs.renameSync(home + 'worker.json', home + 'unblocked');
    tick();
    assert.equal(state('worker').exit_code, 7);
    assert.equal(state('worker').state, 'failed');
    assert.deepEqual(state('supervisor').faults, []);
    assert.equal(of('worker').length, 1);
    """,
    )


def test_supervisor_outputs_are_consumed_by_isolated_monitor_and_status(host):
    put(
        host.home,
        "verifier-cycle.json",
        finished_at=stamp(),
        jobs=[{"kind": "quote", "status": "done"}],
    )
    node(
        host,
        """
    await start();
    const [worker] = of('worker'), [verifier] = of('verifier');
    assert.ok(worker.args.includes('--no-dashboard'));
    assert.ok(verifier.args.includes('--urgent'));
    worker.emit('exit',0,null);
    verifier.emit('exit',0,null);
    await requests.at(-1).reply('{"status":"ok"}');
    tick();
    const [watch] = of('watchdog');
    assert.ok(watch.args.includes('--check-host'));
    const python = args => {
      const out = child.spawnSync(process.argv[2],args,{
        windowsHide:true,encoding:'utf8',timeout:5000
      });
      assert.equal(out.stderr,'');
      return [out.status, JSON.parse(out.stdout)];
    };
    // Only the copied stdlib monitor and read-only status command run for real.
    const check = () => python([...watch.args,'--skip-deps']);
    const status = () => python(['-I','-S','-B','scripts/resident.py','status']);
    const [rc, report] = check();
    assert.equal(rc,0, JSON.stringify(report));
    assert.equal(report.status, 'ok');
    watch.emit('exit',rc,null);
    assert.equal(status()[0],0);
    await requests.at(-1).reply('{"status":"degraded"}');
    const [failed, error] = check();
    assert.equal(failed,1);
    assert.deepEqual(error.issues.map(i=>i.code),['web_unhealthy']);
    const [code, roles] = status();
    assert.equal(code,1);
    assert.equal(roles.web,false);
    assert.equal(roles.worker,true);
    """,
    )


def test_browser_degradation_and_port_collision_do_not_kill_a_live_server(host):
    node(
        host,
        """
    await start();
    await requests.at(-1).reply('{"status":"ok"}','other');
    tick();
    assert.equal(requests.at(-1).options.port, 18765);
    requests.at(-1).refuse();
    const [web] = of('web');
    assert.ok(web.args.includes('18765'));
    now += 50000;
    for (let i=0;i<4;i++) {
      tick();
      await requests.at(-1).reply('{"status":"degraded"}');
      assert.equal(state('web').health, 'degraded');
    }
    assert.equal(web.kills, 0);
    assert.equal(fs.readFileSync(home + 'dashboard.port', 'ascii'), '18765');
    tick();
    await requests.at(-1).reply('{"status":"ok"}');
    assert.equal(state('web').health, 'ok');
    assert.equal(state('web').state, 'running');
    for (const bad of ['{','x'.repeat(65537),'{"status":"unknown"}']) {
      tick();
      await requests.at(-1).reply(bad);
      assert.equal(state('web').state, 'failed');
    }
    assert.equal(web.kills, 1);
    """,
    )


def test_web_log_is_bounded_before_exit_and_busy_archive_does_not_stop_probes(host):
    node(
        host,
        """
    await start();
    requests.at(-1).refuse();
    const [web] = of('web');
    const file = home + 'host-web.log', limit = 2**20;
    assert.equal(web.options.stdio[1], 'pipe');
    web.stdout.write(Buffer.alloc(2 * limit + 13, 65));
    web.stderr.write('end-of-output');
    assert.ok(fs.statSync(file).size <= limit);
    assert.ok(fs.statSync(file+'.1').size <= limit);
    assert.ok(fs.readFileSync(file,'utf8').endsWith('end-of-output'));
    fs.renameSync(file+'.1', file+'.saved');
    fs.mkdirSync(file+'.1');
    web.stderr.write(Buffer.alloc(limit + 97));
    tick();
    assert.ok(fs.statSync(file).size <= limit);
    assert.ok(state('supervisor').faults.length);
    assert.equal(of('web').length, 1);
    assert.equal(requests.length, 2);
    """,
    )


def test_pause_cancels_pending_web_launch_and_can_resume_while_worker_drains(host):
    node(
        host,
        """
    await start();
    const req = requests.at(-1);
    fs.writeFileSync(home + 'paused', 'pause');
    tick();
    req.refuse();
    assert.equal(of('web').length, 0);
    assert.equal(state('supervisor').running, false);
    fs.renameSync(home+'paused', home+'pause-record');
    tick();
    assert.equal(requests.length, 2);
    requests.at(-1).refuse();
    assert.equal(of('web').length, 1);
    assert.equal(of('worker').length, 1);
    """,
    )


def test_runtime_failure_is_reported_and_does_not_silence_independent_monitor(host):
    node(
        host,
        """
    fs.writeFileSync(home+'runtime.version', 'invalid-do-not-export');
    await start();
    assert.equal(of('worker').length, 0);
    assert.equal(of('watchdog').length, 1);
    assert.equal(state('supervisor').running, false);
    assert.ok(!JSON.stringify(state('supervisor')).includes('do-not-export'));
    fs.writeFileSync(home+'runtime.version', 'source');
    tick();
    assert.equal(of('worker').length, 1);
    assert.equal(state('supervisor').running, true);
    """,
    )


def test_invalidated_manifest_cannot_be_hidden_by_a_cached_release(host):
    node(
        host,
        """
    const version = '20261227-000001', here = home + 'releases/' + version + '/';
    const manifest = {version,sha256:createHash('sha256').update('fixture').digest('hex')};
    fs.mkdirSync(here+'ForesightLab',{recursive:true});
    fs.writeFileSync(here+'ForesightLab/ForesightLab.exe','fixture');
    fs.writeFileSync(here+'release.json',JSON.stringify(manifest));
    fs.writeFileSync(home+'runtime.version',version);
    await start();
    assert.equal(state('supervisor').version,version);
    fs.writeFileSync(here+'release.json','{}');
    tick();
    assert.equal(state('supervisor').running,false);
    assert.equal(of('watchdog').length,1);
    fs.writeFileSync(here+'release.json',JSON.stringify(manifest));
    tick();
    assert.equal(state('supervisor').running,true);
    """,
    )


def test_failed_spawn_retries_once_despite_wall_clock_rollback(host):
    node(
        host,
        """
    await start();
    const [v] = of('verifier');
    v.pid = undefined;
    v.emit('error', {code:'ENOENT'});
    assert.equal(state('verifier').state, 'failed');
    clockShift = -3600000;
    now += 59000;
    tick();
    assert.equal(of('verifier').length, 1);
    now += 2000;
    tick();
    assert.equal(of('verifier').length, 2);
    assert.equal(state('verifier').retrying, true);
    of('verifier')[1].emit('exit',0,null);
    assert.equal(state('verifier').state, 'idle');
    assert.equal(of('worker').length, 1);
    """,
    )


def test_timeout_then_late_error_cannot_consume_a_different_probe(host):
    node(
        host,
        """
    let expire;
    globalThis.setTimeout = fn => { expire = fn; return {unref(){}}; };
    globalThis.clearTimeout = () => {};
    await start();
    const req = requests.at(-1);
    expire();
    assert.ok(req.destroyed);
    assert.equal(state('web').state, 'failed');
    tick();
    req.refuse();
    assert.equal(of('web').length, 0);
    const next = requests.at(-1);
    await next.reply('{"status":"ok"}');
    assert.equal(state('web').port, 18765);
    assert.equal(state('web').health, 'ok');
    """,
    )
