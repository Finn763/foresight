"""Small, parameterized transaction boundary for a private Postgres or embedded ledger.

All write sections are short. No network or model call runs under the database lock.
Acquiring the same transaction lock also fences concurrent writers across service processes.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from . import PROTOCOL
from .common import Clock, Config, iso, sha, utcnow

MIGRATIONS = {
    name: Path(__file__).with_name(name + ".sql").read_text(encoding="utf-8")
    for name in ("001", "002", "003")
}
_HASHES = {name: sha(code.encode()) for name, code in MIGRATIONS.items()}
TABLES = tuple(re.findall(r"^CREATE TABLE ([a-z_]+) ", "\n".join(MIGRATIONS.values()), re.M))
SCHEMA_NAME = "foresight_v1"


class InvalidLedger(RuntimeError):
    pass


class Tx:
    def __init__(self, connection, pg: bool, *, home: Path | None = None):
        self.connection = connection
        self.pg = pg
        self._home = home
        self._blind_chain = None
        self._stream_number = 0

    def evidence_body(self, record: dict) -> str:
        """Follow a validated reference from this transaction's own object store."""
        from .evidence import read_body

        if self._home is None:
            raise InvalidLedger("事务没有绑定证据归档")
        return read_body(self._home, record)

    def execute(self, sql: str, params: Sequence = ()):
        # Only static application queries. No string literals containing ? or % in this dialect.
        if self.pg:
            sql = sql.replace("?", "%s")
        return self.connection.execute(sql, tuple(params))

    def all(self, sql: str, params: Sequence = ()) -> list[dict]:
        return [dict(row) for row in self.execute(sql, params)]

    def stream(self, sql: str, params: Sequence = ()) -> Iterator[dict]:
        """Iterate large reports within this snapshot without a full client-side result."""
        if not self.pg:
            for row in self.execute(sql, params):
                yield dict(row)
            return
        self._stream_number += 1
        with self.connection.cursor(f"ledger_scan_{self._stream_number}", binary=True) as cursor:
            cursor.itersize = 64
            cursor.execute(sql.replace("?", "%s"), tuple(params))
            yield from cursor

    def one(self, sql: str, params: Sequence = ()) -> dict | None:
        row = self.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def scalar(self, sql: str, params: Sequence = ()):
        row = self.one(sql, params)
        return next(iter(row.values())) if row else None

    def dependent_freezes(self, as_of: str | None = None) -> set[str]:
        """Walk only actual read edges between hypotheses and later studies of the same contract."""
        if as_of is None and self._blind_chain is not None:
            return set(self._blind_chain)
        at = as_of or "9999-12-31T23:59:59.999999Z"
        roots = {
            json.loads(r["detail"])["freeze_id"]
            for r in self.all(
                "SELECT detail FROM artifacts WHERE kind IN ('forecast_exclusion','blind_exclusion') AND created_at<=?",
                [at],
            )
        }
        result = set()
        if roots:
            detail = "CAST(a.detail AS jsonb)" if self.pg else "a.detail"
            records = self.all(
                f"""SELECT z.id,z.question_id,s.plan,h.id AS hypothesis_id
                FROM freezes z JOIN research s ON s.id=z.research_id
                LEFT JOIN hypotheses h ON h.research_id=s.id
                WHERE z.frozen_at<=? AND z.question_id IN (
                    SELECT b.question_id FROM freezes b JOIN artifacts a ON ({detail} ->> 'freeze_id')=b.id
                    WHERE a.kind IN ('forecast_exclusion','blind_exclusion') AND a.created_at<=?)
                ORDER BY z.frozen_at,z.id""",
                [at, at],
            )
            by_id = {
                r["hypothesis_id"]: (r["id"], r["question_id"])
                for r in records
                if r["hypothesis_id"]
            }
            children = {}
            for row in records:
                for action in json.loads(row["plan"]):
                    if not isinstance(action, dict) or action.get("action") != "memory":
                        continue
                    for hid in action.get("independent_hypotheses", []):
                        if hid not in by_id or by_id[hid][1] != row["question_id"]:
                            raise InvalidLedger("假设引用缺失或跨题")
                        children.setdefault(by_id[hid][0], set()).add(row["id"])
            queue = list(roots)
            while queue:
                for child in children.get(queue.pop(), set()) - roots - result:
                    if not re.fullmatch(r"batch_[0-9a-f]{24}", child):
                        raise InvalidLedger("无效的依赖冻结编号")
                    result.add(child)
                    queue.append(child)
        if as_of is None:
            self._blind_chain = result
        return set(result)

    def eligible(self, column: str, *, strict=False, as_of: str | None = None) -> str:
        """A historical filter takes one bound timestamp. Writers always use current eligibility."""
        if not re.fullmatch(r"[a-z_]+\.(?:freeze_id|id)", column):
            raise ValueError("expected qualified freeze column")
        detail = "CAST(fx.detail AS jsonb)" if self.pg else "fx.detail"
        scope = "('forecast_exclusion','blind_exclusion')" if strict else "('forecast_exclusion')"
        cutoff = "AND fx.created_at<=? " if as_of is not None else ""
        allow = (
            f"NOT EXISTS (SELECT 1 FROM artifacts fx WHERE fx.kind IN {scope} "
            f"{cutoff}AND ({detail} ->> 'freeze_id')={column})"
        )
        if strict and (blocked := self.dependent_freezes(as_of)):
            # Only application-generated IDs with the format checked above can reach this list.
            ids = ",".join("'" + b + "'" for b in sorted(blocked))
            allow += f" AND ({column} IS NULL OR {column} NOT IN ({ids}))"
        return allow

    def insert(self, table: str, *, ignore: bool = False, **fields) -> bool:
        if table in ("freezes", "artifacts", "hypotheses"):
            self._blind_chain = None
        if table not in TABLES or not all(re.fullmatch("[a-z_]+", c) for c in fields):
            raise ValueError("invalid table or column")
        suffix = " ON CONFLICT(id) DO NOTHING" if ignore else ""
        sql = f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})"
        return self.execute(sql + suffix, tuple(fields.values())).rowcount == 1


class Ledger:
    def __init__(self, config: Config, *, clock: Clock = utcnow):
        self.config = config
        self.clock = clock
        self.home = config.home.resolve()
        self.path = self.home / "ledger.sqlite3"
        self._dsn = config.dsn()
        self.pg = self._dsn is not None

    def now(self) -> str:
        return iso(self.clock())

    @contextmanager
    def tx(self, *, write: bool = False, install: bool = False) -> Iterator[Tx]:
        if install and not write:
            raise ValueError("schema setup needs a transaction")
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row

            conn = psycopg.connect(
                self._dsn, row_factory=dict_row, connect_timeout=6, application_name="foresight"
            )
        else:
            if not install and not self.path.is_file():
                raise InvalidLedger("ledger missing; run foresight-lab init")
            conn = sqlite3.connect(self.path, isolation_level=None, timeout=12)
            conn.row_factory = sqlite3.Row
        try:
            t = Tx(conn, self.pg, home=self.home)
            if self.pg:
                if not write:
                    t.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                t.execute("SET LOCAL statement_timeout='30s'")
                t.execute("SET LOCAL lock_timeout='12s'")
                if write:
                    t.execute("SELECT pg_advisory_xact_lock(76456134, 1)")
                if install:
                    t.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA_NAME}")
                t.execute(f"SET LOCAL search_path TO {SCHEMA_NAME}, pg_catalog")
            else:
                # Scope SQLite work tables to this connection. Do not depend on
                # the host's temp directory or spill private ledger data there.
                t.execute("PRAGMA temp_store=MEMORY")
                t.execute("PRAGMA foreign_keys=ON")
                t.execute("PRAGMA recursive_triggers=ON")
                if install:
                    t.execute("PRAGMA journal_mode=WAL")
                if not write:
                    t.execute("PRAGMA query_only=ON")
                t.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if not install:
                self.check_version(t)
            yield t
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def check_version(self, t: Tx) -> None:
        rows = t.all("SELECT * FROM meta")
        if (
            any(r["protocol"] != PROTOCOL for r in rows)
            or {r["id"]: r["checksum"] for r in rows} != _HASHES
        ):
            raise InvalidLedger("unexpected database version; refusing to read or change protocol")

    def init(self) -> bool:
        self.home.mkdir(parents=True, exist_ok=True)
        with self.tx(write=True, install=True) as t:
            if self.pg:
                exists = t.scalar("SELECT to_regclass('foresight_v1.meta')")
            else:
                exists = t.scalar(
                    "SELECT name FROM sqlite_master WHERE name='meta' AND type='table'"
                )
            rows = t.all("SELECT * FROM meta ORDER BY id") if exists else []
            if [r["id"] for r in rows] != list(MIGRATIONS)[: len(rows)] or any(
                r["protocol"] != PROTOCOL or r["checksum"] != _HASHES[r["id"]] for r in rows
            ):
                raise InvalidLedger("unsupported or altered migrations")
            for name, code in list(MIGRATIONS.items())[len(rows) :]:
                for statement in code.split(";"):
                    if statement.strip():
                        t.execute(statement)
                t.insert(
                    "meta",
                    id=name,
                    installed_at=self.now(),
                    protocol=PROTOCOL,
                    checksum=_HASHES[name],
                )
                self._protect(t, re.findall(r"^CREATE TABLE ([a-z_]+) ", code, re.M))
            self.check_version(t)
            self._indexes(t)
            return len(rows) < len(MIGRATIONS)

    @staticmethod
    def _indexes(t: Tx) -> None:
        # Rebuildable access paths only. Supplied migrations and their sealed
        # checksums remain portable to older readers. Early evidence used a
        # lexical fingerprint, which cannot substitute for an exact digest.
        t.execute("CREATE INDEX IF NOT EXISTS ix_evidence_digest ON evidence(digest,fetched_at,id)")
        t.execute("CREATE INDEX IF NOT EXISTS ix_artifact_time ON artifacts(kind,created_at)")
        t.execute("CREATE INDEX IF NOT EXISTS ix_job_history ON jobs(kind,status,updated_at,id)")

    @staticmethod
    def _protect(t: Tx, tables: list[str]) -> None:
        if t.pg and "meta" in tables:
            t.execute("""CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS
                $$ BEGIN RAISE EXCEPTION 'immutable protocol record'; END; $$""")
        for table in tables:
            if table == "jobs":
                continue
            if t.pg:
                t.execute(f"""CREATE TRIGGER protect_{table}
                  BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
                  FOR EACH STATEMENT EXECUTE FUNCTION forbid_change()""")
            else:
                for op in ("UPDATE", "DELETE"):
                    t.execute(f"""CREATE TRIGGER protect_{table}_{op} BEFORE {op} ON {table}
                        BEGIN SELECT RAISE(ABORT,'immutable protocol record'); END""")

    def integrity(self) -> dict:
        with self.tx() as t:
            if not self.pg:
                if t.scalar("PRAGMA integrity_check") != "ok" or t.one("PRAGMA foreign_key_check"):
                    raise InvalidLedger("SQLite integrity failure")
            for name, statement in {
                "late": """SELECT COUNT(*) FROM forecasts f JOIN questions q ON q.id=f.question_id
                    WHERE f.created_at>=q.deadline OR f.cutoff>f.created_at""",
                "future": """SELECT COUNT(*) FROM readings r JOIN evidence e ON e.id=r.evidence_id
                    JOIN research x ON x.id=r.research_id WHERE e.fetched_at>x.cutoff
                    OR e.available_at>x.cutoff OR e.isolation IN ('blocked','quote')""",
                "incorrect_score": """SELECT COUNT(*) FROM scores s JOIN resolutions r ON r.id=s.resolution_id
                    JOIN forecasts f ON f.id=s.forecast_id WHERE r.status<>'verified'
                    OR r.question_id<>f.question_id OR f.created_at>=r.observed_at
                    OR abs(s.brier-(f.probability-r.outcome)*(f.probability-r.outcome))>0.000000000001""",
                "market_order": """SELECT COUNT(*) FROM quotes m JOIN freezes z ON z.id=m.freeze_id
                    WHERE m.fetched_at<=z.frozen_at""",
            }.items():
                if t.scalar(statement):
                    raise InvalidLedger(name)
            return {name: t.scalar(f"SELECT COUNT(*) FROM {name}") for name in TABLES}
