"""仅使用发布源码、临时目录和模拟端点。禁止部署、启动服务或连接 PostgreSQL。"""

import ast
import hashlib
import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
LINUX = ROOT / "deploy/linux"
EXAMPLE = (LINUX / "foresight.conf.example").read_text(encoding="utf-8")


def load(name):
    spec = importlib.util.spec_from_file_location(name, LINUX / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


admin = load("admin")
release = load("release")
verify = load("verify")


def unit(name):
    return (LINUX / "systemd" / name).read_text(encoding="utf-8")


def starts(name):
    return [
        shlex.split(line[10:]) for line in unit(name).splitlines() if line.startswith("ExecStart=")
    ]


def script_flags(script):
    tree = ast.parse((ROOT / "scripts" / script).read_text(encoding="utf-8"))
    return {
        arg.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"
        for arg in node.args
        if isinstance(arg, ast.Constant)
    }


def test_units_match_actual_entrypoints():
    assert {p.name for p in (LINUX / "systemd").iterdir()} == set(release.UNITS)
    for name in release.UNITS:
        if name.endswith(".timer"):
            continue
        content = unit(name)
        for setting in (
            "User=foresight",
            "Group=foresight",
            "UMask=0077",
            "ProtectSystem=strict",
            "NoNewPrivileges=yes",
            "ProtectHome=yes",
            "StandardOutput=journal",
        ):
            assert setting in content.splitlines()
        if "watchdog" not in name:
            assert "EnvironmentFile=/etc/foresight/foresight.conf" in content.splitlines()
            assert "deploy/linux/admin.py ready" in content
            assert "Restart=always" in content
        assert "0.0.0.0" not in content and "--mode public" not in content

    flags = script_flags("service.py")
    for name, urgent in (("foresight.service", False), ("foresight-urgent.service", True)):
        [cmd] = starts(name)
        assert cmd[0] == "/opt/foresight/current/.venv/bin/python"
        assert cmd[cmd.index("scripts/service.py") + 1 :][:2] == ["--serve", "--no-dashboard"]
        assert ("--urgent" in cmd) is urgent
        assert {a for a in cmd if a.startswith("--")} <= flags
        assert int(cmd[cmd.index("--interval") + 1]) == (60 if urgent else 300)
        assert "PrivateNetwork=yes" in unit(name)
        assert "RestrictAddressFamilies=AF_UNIX" in unit(name).splitlines()
    assert "Environment=DISCOVERY=--existing" in unit("foresight.service")
    assert "--existing" in flags
    assert starts("foresight.service")[0][-1] == "$DISCOVERY"

    [dashboard] = starts("foresight-dashboard.service")
    assert dashboard[-3:] == ["-m", "predictor.nextgen.cli", "dashboard"]
    assert "--home" not in dashboard
    assert "IPAddressAllow=127.0.0.1/32" in unit("foresight-dashboard.service")
    assert "IPAddressDeny=any" in unit("foresight-dashboard.service")
    cli = ast.parse((ROOT / "src/predictor/nextgen/cli.py").read_text(encoding="utf-8"))
    [call] = [
        n for n in ast.walk(cli) if isinstance(n, ast.Call) and ast.unparse(n.func) == "uvicorn.run"
    ]
    kwargs = {arg.arg: ast.literal_eval(arg.value) for arg in call.keywords}
    assert (kwargs["host"], kwargs["port"]) == ("127.0.0.1", 8765)
    assert "app.state.next_config = db.config" in ast.unparse(cli)


def test_monitor_independence_and_urgent_contract():
    name = "foresight-watchdog.service"
    monitor, check = starts(name)
    for cmd in (monitor, check):
        assert cmd[:3] == ["/usr/bin/python3", "-I", "-S"]
        assert "--url" not in cmd
    assert "/opt/foresight/monitor/scripts/watchdog.py" in monitor
    assert "/opt/foresight/monitor/verify.py" in check
    assert {a for a in monitor if a.startswith("--")} <= script_flags("watchdog.py")
    assert monitor[monitor.index("--python") + 1] == "/opt/foresight/current/.venv/bin/python"
    assert monitor[monitor.index("--heartbeat") + 1] == "/var/lib/foresight/nextgen/heartbeat.json"
    assert monitor[monitor.index("--alert-dir") + 1] == "/var/lib/foresight/nextgen/alerts"
    assert not any(
        key in unit(name) for key in ("Requires=", "PartOf=", "EnvironmentFile=", "After=")
    )
    assert "Unit=" + name in unit("foresight-watchdog.timer")
    assert "OnUnitActiveSec=5min" in unit("foresight-watchdog.timer")

    tree = ast.parse((ROOT / "src/predictor/nextgen/operations.py").read_text(encoding="utf-8"))
    urgent = next(node for node in tree.body if getattr(node, "name", None) == "urgent_cycle")
    assert verify.VERIFIER.name in {
        n.value for n in ast.walk(urgent) if isinstance(n, ast.Constant)
    }
    assert not any(
        isinstance(n, ast.Call) and ast.unparse(n.func) == "heartbeat" for n in ast.walk(urgent)
    )


def test_actual_config_and_libpq_without_connecting(monkeypatch):
    from psycopg.conninfo import conninfo_to_dict

    from predictor.nextgen.common import Config

    values, database = admin.parse_config(EXAMPLE)
    monkeypatch.setattr(os, "environ", values)
    config = Config(_env_file=None)
    assert database == "foresight"
    assert config.offline and config.provider == "none"
    assert config.daily_cny == config.monthly_cny == config.max_new_per_day == 0
    assert not config.model_enabled and not config.search_enabled
    assert config.home.as_posix() == "/var/lib/foresight/nextgen"
    assert config.backup_dir.as_posix() == "/var/lib/foresight/backups"
    assert config.database_url is not None
    assert conninfo_to_dict(config.dsn()) == {
        "host": "/run/postgresql",
        "port": "5432",
        "user": "foresight",
        "dbname": "foresight",
        "requirepeer": "postgres",
    }


@pytest.mark.parametrize(
    "old,new",
    [
        ("FORESIGHT_DATABASE_URL", "OTHER_DSN"),
        ("///foresight?", "//host/foresight?"),
        ("///foresight?", "///postgres?"),
        ("/run/postgresql", "127.0.0.1"),
        ("user=foresight", "user=postgres"),
        ("FORESIGHT_DAILY_CNY=0", "FORESIGHT_DAILY_CNY=2"),
        ("FORESIGHT_MONTHLY_CNY=0", "FORESIGHT_MONTHLY_CNY=NaN"),
        ("PROVIDER=none", "PROVIDER=auto"),
        ("ENABLED=false", "ENABLED=true"),
        ("RETAIN_BACKUPS=14", "RETAIN_BACKUPS=1"),
        ("OFFLINE=true", "OFFLINE=true\nFORESIGHT_OFFLINE=false"),
        ("OFFLINE=true", "OFFLINE=true\nDEEPSEEK_API_KEY=placeholder"),
    ],
)
def test_guard_rejects_drift(old, new):
    with pytest.raises(SystemExit):
        admin.parse_config(EXAMPLE.replace(old, new))


def test_pg_identity_checks_actual_attributes_before_init(monkeypatch):
    import psycopg

    rows = []
    conn = SimpleNamespace(execute=lambda sql: SimpleNamespace(fetchone=lambda: rows.pop(0)))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: nullcontext(conn))
    valid = (33, "foresight", "foresight", True, True, False)
    rows.append(valid)
    assert admin.identify("fixture", "foresight", fresh=False) == 33
    for field, bad in ((1, "postgres"), (2, "postgres"), (3, False), (4, False), (5, True)):
        rows.append(valid[:field] + (bad,) + valid[field + 1 :])
        with pytest.raises(SystemExit):
            admin.identify("fixture", "foresight", fresh=False)
    rows.extend([valid, ("foresight_v1",)])
    with pytest.raises(SystemExit):
        admin.identify("fixture", "foresight", fresh=True)


def test_ready_checks_environment_cluster_and_migrations_without_loading_research(
    tmp_path, monkeypatch
):
    import builtins

    from predictor.nextgen import PROTOCOL, common, db

    config = tmp_path / "foresight.conf"
    config.write_text(EXAMPLE, encoding="utf-8")
    expected, database = admin.parse_config(EXAMPLE)
    monkeypatch.setattr(admin, "CONFIG", config)
    monkeypatch.setattr(os, "environ", expected.copy())
    seen = []

    def identify(dsn, name, fresh):
        assert dsn == expected["FORESIGHT_DATABASE_URL"] and name == database and not fresh
        seen.append("server")
        return 123

    def readonly():
        seen.append("migrations")
        return nullcontext()

    model = SimpleNamespace(
        home=tmp_path, database_url="set", dsn=lambda: expected["FORESIGHT_DATABASE_URL"]
    )
    monkeypatch.setattr(admin, "identify", identify)
    monkeypatch.setattr(common, "Config", lambda **kw: model)
    monkeypatch.setattr(
        db, "Ledger", lambda config: SimpleNamespace(pg=True, home=tmp_path, tx=readonly)
    )
    original = builtins.__import__

    def guard(name, *args, **kwargs):
        if name.startswith("predictor.nextgen"):
            assert not any(
                key in name or key in str(args[2:]) for key in ("cli", "backup", "models")
            )
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guard)
    marker = tmp_path / "active-protocol"
    args = SimpleNamespace(action="ready")
    for oid in (122, 123):
        marker.write_text(json.dumps(dict(database=database, protocol=PROTOCOL, oid=oid)))
        if oid != 123:
            with pytest.raises(SystemExit):
                admin.run(args)
        else:
            assert admin.run(args) == {"ready": True}
    assert seen == ["server", "server", "migrations"]
    os.environ["FORESIGHT_OFFLINE"] = "wrong"
    with pytest.raises(SystemExit):
        admin.run(args)
    assert seen == ["server", "server", "migrations"]


def test_reader_identity_is_published_only_for_the_bound_ledger(tmp_path, monkeypatch, capsys):
    from predictor.nextgen import PROTOCOL, common, db, reader

    config = tmp_path / "foresight.conf"
    config.write_text(EXAMPLE, encoding="utf-8")
    values, database = admin.parse_config(EXAMPLE)
    model = SimpleNamespace(
        home=tmp_path, database_url="set", dsn=lambda: values["FORESIGHT_DATABASE_URL"]
    )
    ledger = SimpleNamespace(pg=True, home=tmp_path)
    seen = []
    monkeypatch.setattr(admin, "CONFIG", config)
    monkeypatch.setattr(os, "environ", values.copy())
    monkeypatch.setattr(admin, "identify", lambda dsn, name, fresh: 123)
    monkeypatch.setattr(common, "Config", lambda **kw: model)
    monkeypatch.setattr(db, "Ledger", lambda config: ledger)
    monkeypatch.setattr(reader, "identity", lambda value: seen.append(value) or "a" * 32)
    monkeypatch.setattr(admin.sys, "platform", "linux")
    monkeypatch.setattr(admin.os, "geteuid", lambda: 207, raising=False)
    monkeypatch.setattr(admin.os, "umask", lambda m: None)
    monkeypatch.setattr(admin.sys, "argv", ["admin.py", "reader-id"])
    marker = tmp_path / "active-protocol"
    for oid in (124, 123):
        marker.write_text(json.dumps(dict(database=database, protocol=PROTOCOL, oid=oid)))
        if oid != 123:
            with pytest.raises(SystemExit, match="不匹配"):
                admin.main()
            assert not seen
        else:
            admin.main()
    assert seen == [ledger]
    assert json.loads(capsys.readouterr().out) == {"protocol": PROTOCOL, "identity": "a" * 32}


@pytest.mark.parametrize("state", ["complete", "unlocked", "wrong_digest", "interrupted"])
def test_restore_never_selects_source_and_requires_cost_lock(tmp_path, monkeypatch, state):
    import psycopg

    from predictor.nextgen import backup, models

    config = tmp_path / "foresight.conf"
    config.write_text(EXAMPLE.replace("OFFLINE=true", "OFFLINE=false"), encoding="utf-8")
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(admin, "CONFIG", config)
    monkeypatch.setattr(admin, "STATE", tmp_path)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: pytest.fail("unexpected database"))
    target = tmp_path / "restore-foresight_r3"
    args = SimpleNamespace(
        action="restore", database="foresight", sha256="b" * 64, archive=tmp_path / "archive.zip"
    )
    with pytest.raises(SystemExit):
        admin.run(args)
    args.database = "foresight_r3"

    def identify(dsn, database, fresh):
        assert dsn == "postgresql:///foresight_r3" + admin.SOCKET
        assert database == args.database and fresh
        return 41

    def restore(archive, db, *, expected_sha256):
        assert archive == args.archive and expected_sha256 == args.sha256
        assert db.pg and db.home == target and db.config.offline
        assert db.config.daily_cny == db.config.monthly_cny == 0
        db.home.mkdir()
        if state == "interrupted":
            (db.home / "objects").mkdir()
            (db.home / "objects/.foresight-restore").touch()
        lock = {
            "paid_calls_blocked": state != "unlocked",
            "source_sha256": "a" * 64 if state == "wrong_digest" else expected_sha256,
        }
        (db.home / "recovery.json").write_text(json.dumps(lock), encoding="utf-8")
        return {"restored": True, "target_engine": "postgresql", "sha256": expected_sha256}

    monkeypatch.setattr(admin, "identify", identify)
    monkeypatch.setattr(backup, "restore", restore)
    monkeypatch.setattr(
        models, "budget", lambda db: {"recovery_blocked": models._recovery_blocked(db)}
    )
    marker = target / "active-protocol"
    if state == "complete":
        assert admin.run(args)["restored"] is True
        assert json.loads(marker.read_bytes())["oid"] == 41
        assert (target / "alerts").is_dir()
    else:
        with pytest.raises(SystemExit):
            admin.run(args)
        assert not marker.exists()


def test_real_reservation_fails_closed_before_any_charge(tmp_path):
    from predictor.nextgen import models

    db = SimpleNamespace(home=tmp_path, tx=lambda **kwargs: nullcontext(None))
    interrupted = tmp_path / "objects/.foresight-restore"
    interrupted.parent.mkdir()
    interrupted.touch()
    with pytest.raises(models.BudgetExceeded):
        models.reserve(db, 1, "fixture", "none", None, priority=True)
    interrupted.unlink()
    for value in ('{"paid_calls_blocked":true}', "{}", "bad"):
        (tmp_path / "recovery.json").write_text(value, encoding="utf-8")
        with pytest.raises(models.BudgetExceeded):
            models.reserve(db, 1, "fixture", "none", None)


def test_real_watchdog_only_on_fake_heartbeat(tmp_path):
    now = datetime.now(UTC)
    heartbeat = tmp_path / "sample.json"
    alerts = tmp_path / "alerts"
    base = [
        sys.executable,
        "-I",
        "-S",
        "-B",
        "-X",
        "utf8",
        str(ROOT / "scripts/watchdog.py"),
        "--heartbeat",
        str(heartbeat),
        "--alert-dir",
        str(alerts),
        "--json",
    ]
    for seconds, args, expected in (
        (1, ["--skip-deps"], set()),
        (1300, ["--skip-deps"], {"heartbeat_stale"}),
        (1, ["--python", str(tmp_path / "missing")], {"python_missing"}),
    ):
        stamp = (now - timedelta(seconds=seconds)).isoformat()
        heartbeat.write_text(
            json.dumps(
                {
                    "status": "ok",
                    "updated_at": stamp,
                    "last_success_at": stamp,
                    "failed_jobs": 0,
                    "details": {},
                }
            ),
            encoding="utf-8",
        )
        result = subprocess.run(
            [*base, "--max-age-seconds", "1200", *args],
            capture_output=True,
            cwd=tmp_path,
            timeout=15,
        )
        assert result.returncode == int(bool(expected))
        assert {item["code"] for item in json.loads(result.stdout)["issues"]} == expected
    assert len(list(alerts.glob("alert-*.md"))) == 2


NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
BASIC = {"status": "ok"}
HEALTH = {
    "status": "ok",
    "age_seconds": 1,
    "database": "PostgreSQL",
    "cap": 0.0,
    "month_cap": 0,
    "blocked": False,
    "recovery_blocked": False,
}
URGENT = {"finished_at": NOW.isoformat(), "jobs": [{"kind": "quote", "status": "done"}]}


@pytest.mark.parametrize(
    "basic,health,urgent,code",
    [
        ({}, {}, {}, None),
        ({"status": "degraded"}, {}, {}, "DASHBOARD_DEGRADED"),
        ({}, {"database": "SQLite"}, {}, "DATABASE_INVALID"),
        ({}, {"status": "degraded"}, {}, "HEALTH_DEGRADED"),
        ({}, {"age_seconds": 1200}, {}, "HEALTH_DEGRADED"),
        ({}, {"cap": False}, {}, "BUDGET_INVALID"),
        ({}, {"month_cap": 1}, {}, "BUDGET_INVALID"),
        ({}, {"recovery_blocked": True}, {}, "COST_REVIEW_REQUIRED"),
        ({}, {"blocked": None}, {}, "COST_REVIEW_REQUIRED"),
        ({}, {}, {"finished_at": "invalid"}, "VERIFIER_MISSING_OR_INVALID"),
        ({}, {}, {"finished_at": (NOW - timedelta(seconds=301)).isoformat()}, "VERIFIER_STALE"),
        ({}, {}, {"finished_at": (NOW + timedelta(seconds=1)).isoformat()}, "VERIFIER_STALE"),
        (
            {},
            {},
            {"jobs": [{"kind": "resolve", "status": "retry"}]},
            "VERIFIER_JOBS_INVALID_OR_FAILED",
        ),
        (
            {},
            {},
            {"jobs": [{"kind": "research", "status": "done"}]},
            "VERIFIER_JOBS_INVALID_OR_FAILED",
        ),
    ],
)
def test_health_requires_all_signals(basic, health, urgent, code):
    assert verify.assess(BASIC | basic, HEALTH | health, URGENT | urgent, NOW) == (
        [code] if code else []
    )


def test_loopback_check_rejects_extra_listener(monkeypatch):
    local = "LISTEN 0 2048 127.0.0.1:8765 0.0.0.0:*\n"
    result = SimpleNamespace(stdout=local)
    monkeypatch.setattr(verify.subprocess, "run", lambda *args, **kwargs: result)
    assert verify.loopback_only()
    result.stdout += local.replace("127.0.0.1", "0.0.0.0")
    assert not verify.loopback_only()
    result.stdout = ""
    assert not verify.loopback_only()


def test_monitor_rejects_redirects_spoofs_and_large_payloads(monkeypatch):
    requests = []

    class Response(io.BytesIO):
        status = 200
        tag = "private-v2"

        def getheader(self, name):
            assert name == "X-Foresight"
            return self.tag

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8765) and 0 < timeout < 30

        def request(self, method, path, headers):
            requests.append((method, path))

        def getresponse(self):
            return Response(json.dumps(BASIC).encode())

        def close(self):
            pass

    monkeypatch.setattr(verify.http.client, "HTTPConnection", Connection)
    assert verify.fetch(verify.BASIC) == BASIC
    Response.status = 302
    assert verify.fetch(verify.BASIC) == {}
    Response.status, Response.tag = 200, "other"
    assert verify.fetch(verify.BASIC) == {}
    assert requests == [("GET", "/api/health")] * 3
    assert verify.read_json(io.BytesIO(b'{"status":"ok"}' + b" " * verify.MAX_BYTES)) == {}


def test_pack_only_release_inputs(tmp_path):
    archive = tmp_path / "release.tar.gz"
    digest = release.pack(ROOT, archive)
    assert digest == hashlib.sha256(archive.read_bytes()).hexdigest()
    with tarfile.open(archive) as bundle:
        names = set(bundle.getnames())
        assert set(release.PACKAGE) <= names
        assert {
            "src/predictor/web/static/next.html",
            "src/predictor/nextgen/001.sql",
            "src/predictor/nextgen/db.py",
            "src/predictor/ops/lock.py",
        } <= names
        for item in bundle:
            path = Path(item.name)
            assert item.isfile() and not path.is_absolute()
            assert not set(path.parts) & {".env", "private", ".git", ".venv", ".."}
            assert not item.name.startswith(("data/", "tests/"))
            assert item.name in release.PACKAGE or item.name.startswith("src/predictor/")
    with pytest.raises(FileExistsError):
        release.pack(ROOT, archive)


def test_release_flow_without_system_or_uv(tmp_path, monkeypatch):
    base = tmp_path / "opt"
    releases = base / "releases"
    releases.mkdir(parents=True)
    for attr, path in dict(
        BASE=base,
        RELEASES=releases,
        CURRENT=base / "current",
        CONFIG=tmp_path / "etc/foresight.conf",
        STATE=tmp_path / "state",
        SYSTEMD=tmp_path / "systemd",
    ).items():
        monkeypatch.setattr(release, attr, path)
    commands = []
    failures = []
    active = SimpleNamespace(stdout=b"")

    if os.name == "nt":
        # Windows 目录链接需要额外权限。只替代临时 current 链接，保留真实文件替换。
        resolve = Path.resolve
        is_link = Path.is_symlink

        def fake_link(path, target, *, target_is_directory):
            assert path.name == "current" and target.parent == releases and target_is_directory
            path.write_text(str(target), encoding="utf-8")

        def resolve_link(path, strict=False):
            if path == release.CURRENT and path.is_file():
                return Path(path.read_text(encoding="utf-8"))
            return resolve(path, strict=strict)

        monkeypatch.setattr(Path, "symlink_to", fake_link)
        monkeypatch.setattr(Path, "resolve", resolve_link)
        monkeypatch.setattr(
            Path,
            "is_symlink",
            lambda path: path.is_file() if path == release.CURRENT else is_link(path),
        )

    def fake_run(argv, **kwargs):
        commands.append(tuple(argv))
        if argv[0] == "uv":
            assert argv[1:3] == ("sync", "--frozen")
            python = kwargs["cwd"] / ".venv/bin/python"
            python.parent.mkdir(parents=True)
            python.touch()
        elif argv[0] == "install" and "-D" in argv:
            release.CONFIG.parent.mkdir()
            release.CONFIG.write_text(EXAMPLE, encoding="utf-8")
        elif argv[0] == "systemd-analyze" and failures:
            raise failures.pop()
        elif argv[0] == "systemctl":
            assert argv[1] in ("list-units", "daemon-reload")
        return active

    monkeypatch.setattr(release.subprocess, "run", fake_run)
    release.switch("install", "v1", False)
    assert release.CURRENT.resolve() == releases / "v1"
    assert "--offline" in next(c for c in commands if c[0] == "uv")
    active.stdout = b"foresight.service running"
    with pytest.raises(SystemExit):
        release.switch("update", "v2", True)
    active.stdout = b""
    release.switch("update", "v2", True)
    assert release.CURRENT.resolve() == releases / "v2"
    assert "--offline" not in [c for c in commands if c[0] == "uv"][-1]
    failures.append(subprocess.CalledProcessError(1, "systemd-analyze"))
    with pytest.raises(subprocess.CalledProcessError):
        release.switch("rollback", "v1", False)
    assert release.CURRENT.resolve() == releases / "v2"
    release.switch("rollback", "v1", False)
    assert release.CURRENT.resolve() == releases / "v1"
    assert release.CONFIG.read_text(encoding="utf-8") == EXAMPLE
    assert sum(c[0] == "uv" for c in commands) == 2
    with pytest.raises(SystemExit):
        release.switch("rollback", "../current", False)
    (release.SYSTEMD / "foresight.service").write_text("edited", encoding="utf-8")
    with pytest.raises(SystemExit):
        release.switch("rollback", "v2", False)
