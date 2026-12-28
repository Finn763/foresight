"""Process boundary for the private desktop distribution. No model keys in arguments."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def doctor():
    from importlib import import_module

    import duckdb
    import psycopg

    from predictor.nextgen import shadow
    from predictor.nextgen.common import sha
    from predictor.nextgen.db import MIGRATIONS
    from predictor.web.server import STATIC_DIR

    required = (
        "pydantic_settings",
        "httpx",
        "defusedxml",
        "xlrd",
        "uvicorn",
        "tzdata",
        "predictor.nextgen.operations",
        "predictor.nextgen.settlement",
        "predictor.nextgen.science",
        "predictor.nextgen.grounding",
        "predictor.nextgen.review",
    )
    for name in required:
        import_module(name)
    for name in ("next.js", "next.html", "next.css", "next-mark.svg"):
        if not (STATIC_DIR / name).is_file():
            raise ValueError("static assets missing")
    with duckdb.connect(":memory:") as connection:
        if connection.execute("SELECT 40+2").fetchone()[0] != 42:
            raise ValueError("DuckDB diagnostic failed")
    print(
        json.dumps(
            dict(
                ok=True,
                migrations=list(MIGRATIONS),
                postgres=psycopg.pq.__impl__,
                packaged=bool(getattr(sys, "frozen", False)),
                dashboard_identity="home-sha256-24",
                challenger_design=sha(shadow._design().encode()),
            )
        )
    )
    return 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("role", choices=["doctor", "job", "cycle", "urgent", "web", "lab"])
    role = p.parse_args(args[:1]).role
    rest = args[1:]
    if role == "doctor":
        return doctor()
    if role == "job":
        from predictor.nextgen.jobs import worker_main

        return worker_main(rest)
    if role == "lab":
        from predictor.nextgen.cli import main as cli

        return cli(rest)
    if role == "web":
        from predictor.nextgen.common import Config
        from predictor.web.server import create_app, serve_private

        command = argparse.ArgumentParser(allow_abbrev=False)
        command.add_argument(
            "--port", type=int, required=True, choices=range(1024, 65536), metavar="PORT"
        )
        port = command.parse_args(rest).port
        app = create_app(mode="internal")
        app.state.next_config = Config()
        serve_private(app, port)
        return 0
    import service

    if not (Path.cwd() / "data" / "nextgen" / "active-protocol").is_file():
        p.error("use the enabled checkout as working directory")
    return service.main(["--no-dashboard", *(["--urgent"] if role == "urgent" else []), *rest])


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
