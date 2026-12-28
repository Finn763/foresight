"""Initialize or operate only Foresight's private Windows PostgreSQL cluster.

Use the official EDB Windows ZIP, verify the vendor checksum, extract pgsql beneath
data/nextgen/runtime. No system service, no access to existing servers or other apps.
"""

import argparse
import os
import secrets
import socket
import subprocess
from pathlib import Path

from psycopg import connect, sql

from predictor.nextgen.windows_pg import init_args, is_cluster

ROOT = Path(__file__).resolve().parents[1]


def run(action: str, home: Path, port: int) -> int:
    if os.name != "nt":
        raise SystemExit("Use a dedicated PostgreSQL database and FORESIGHT_DATABASE_URL on Unix.")
    home = home.resolve()
    private = home / "private"
    pg = private / "cluster"
    bindir = home / "runtime" / "pgsql" / "bin"
    admin = private / "admin.secret"
    dbfile = private / "database.url"
    portfile = private / "cluster.port"
    if not (bindir / "pg_ctl.exe").is_file():
        raise SystemExit(f"PostgreSQL binaries missing in {bindir}")

    def execute(*args, **kwargs):
        return subprocess.run(
            [str(a) for a in args], creationflags=subprocess.CREATE_NO_WINDOW, **kwargs
        )

    def control(op, *opts, **kwargs):
        return execute(bindir / "pg_ctl.exe", "-D", pg, op, *opts, **kwargs)

    if action == "init" and not pg.exists():
        if dbfile.exists() or (home / "ledger.sqlite3").exists():
            raise SystemExit("Existing ledger configuration detected. Use a new home and restore.")
        with socket.socket() as s:
            s.bind(("127.0.0.1", port))
        private.mkdir(parents=True, exist_ok=True)
        # The directory is created solely for this application. Limit it before writing secrets.
        who = execute("whoami.exe", capture_output=True, text=True, check=True).stdout.strip()
        execute(
            "icacls.exe",
            private,
            "/inheritance:r",
            "/grant:r",
            f"{who}:(OI)(CI)F",
            "*S-1-5-18:(OI)(CI)F",
            check=True,
            capture_output=True,
        )
        if not admin.exists():
            admin.write_text(secrets.token_hex(32), encoding="ascii")
        portfile.write_text(str(port), encoding="ascii")
        with init_args(bindir.parent / "share") as extra:
            initialized = execute(
                bindir / "initdb.exe",
                *extra,
                "-D",
                pg,
                "-U",
                "foresight_owner",
                "--no-locale",
                "--encoding=UTF8",
                "--auth=scram-sha-256",
                f"--pwfile={admin}",
                "--data-checksums",
                timeout=120,
                capture_output=True,
            )
            if initialized.returncode:
                raise RuntimeError(
                    f"initdb 返回 {initialized.returncode}，请核对模板、路径编码、临时目录和写权限"
                )
    if not (pg / "PG_VERSION").is_file() or not portfile.is_file():
        raise SystemExit("No Foresight cluster initialized at this location")
    port = int(portfile.read_text(encoding="ascii"))
    if action == "status":
        return control("status").returncode
    running = control("status", capture_output=True).returncode == 0
    if action == "stop":
        if running:
            control("stop", "-m", "fast", "-w", check=True)
        return 0
    if not running:
        control(
            "start",
            "-w",
            "-t",
            "60",
            "-l",
            private / "postgres.log",
            "-o",
            f"-h 127.0.0.1 -p {port} -c max_connections=30 -c shared_buffers=32MB "
            "-c log_min_error_statement=panic -c log_statement=none "
            "-c logging_collector=on -c log_rotation_age=1440 -c log_truncate_on_rotation=on "
            "-c log_filename=postgresql-%a.log",
            check=True,
        )
    if action != "init" or dbfile.exists():
        return 0
    # The application owns only its database. The bootstrap login is never handed to the agent.
    pwd = secrets.token_hex(32)
    with connect(
        host="127.0.0.1",
        port=port,
        user="foresight_owner",
        dbname="postgres",
        password=admin.read_text(encoding="ascii").strip(),
        connect_timeout=5,
        autocommit=True,
    ) as c:
        if not is_cluster(c, pg):
            raise RuntimeError("unexpected database location")
        role = c.execute("SELECT 1 FROM pg_roles WHERE rolname='foresight_app'").fetchone()
        cmd = "ALTER" if role else "CREATE"
        c.execute(
            sql.SQL(
                cmd + " ROLE foresight_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
            ).format(sql.Literal(pwd))
        )
        if not c.execute("SELECT 1 FROM pg_database WHERE datname='foresight'").fetchone():
            c.execute("CREATE DATABASE foresight OWNER foresight_app")
        c.execute("REVOKE ALL ON DATABASE foresight FROM PUBLIC")
    with dbfile.open("x", encoding="ascii") as f:
        f.write(f"postgresql://foresight_app:{pwd}@127.0.0.1:{port}/foresight\n")
    print(f"Private Foresight cluster ready on 127.0.0.1:{port}")
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["init", "start", "status", "stop"])
    p.add_argument("--home", type=Path, default=ROOT / "data" / "nextgen")
    p.add_argument("--port", type=int, default=58765)
    a = p.parse_args()
    raise SystemExit(run(a.action, a.home, a.port))
