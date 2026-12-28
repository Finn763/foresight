"""新协议可移植逻辑快照。只信任随代码发布的迁移，不执行归档中的 SQL。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from uuid import uuid4

from . import PROTOCOL
from .common import Config, dumps, instant, iso, key, sha, write_json
from .db import MIGRATIONS, SCHEMA_NAME, TABLES, InvalidLedger, Ledger, Tx
from .evidence import object_path
from .publication import publish_path

_FORMAT = "foresight-ledger-1"
_MAX_ROW = 32 << 20
_MAX_OBJECT = 8 << 20  # EvidenceStore.collect 的单对象上限
_MAX_TOTAL = 64 << 30
_FOOTER = b"foresight-sha256="
_MANIFEST = "manifest.json"
_MARKER = ".foresight-restore"
_ARCHIVE_ERRORS = (
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
    OverflowError,
    RecursionError,
    EOFError,
    RuntimeError,
    sqlite3.Error,
    zipfile.BadZipFile,
    zlib.error,
)
_HEX = re.compile("[0-9a-f]{64}")
_NAME = re.compile(r"foresight-\d{8}T\d{12}Z-[0-9a-f]{32}\.zip")
_RECEIPT = re.compile(r"foresight-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{32}\.duckdb\.json")
# 只将明确的计价语句识别为正文。带引号的字段、赋值、单独的 token: x 等仍拒绝，
# 即使值很短。逐项扫描，不能因一处正文就放过同一负载中后面的凭证。
_SECRET = re.compile(
    rb"""(?ix) -----BEGIN[ A-Z]*PRIVATE[ ]KEY----- | \bsk-[a-z0-9_-]{20,}
        | \bbearer\s+[a-z0-9._~+/-]{8,}
        | (?:https?|postgres(?:ql)?)://[^\s/:@]+:[^\s/@]+@
        | (?<![a-z0-9])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|
               client[_-]?secret|x-amz-credential|x-amz-signature|authorization)
            [\\'"]*\s*[:=]\s*[\\'"]*[^\s\\'",}\]]+
        | (?P<pricing>\bper[ \t]+(?:(?:input|output)[ \t]+)?token[ \t]*:[ \t]+
              (?:an?|the)(?=[ \t]+[a-z]{2,}\b))
        | \b(?:token|secret|private[_-]?key)
            [\\'"]*\s*[:=]\s*[\\'"]*[^\s\\'",}\]]+
    """
)
_JSON_ESCAPE = re.compile(rb"\\(?:[bfnrt]|u00([0-7][a-fA-F0-9]))")


def _require(ok: object, message: str) -> None:
    if not ok:
        raise InvalidLedger(message)


def _private(data: bytes, *, table: str | None = None) -> None:
    def found(payload: bytes) -> bool:
        return any(not m["pricing"] for m in _SECRET.finditer(payload))

    # 先检查原字节。JSON 行及 JSON 证据另查转义后的字段边界（如 \ntoken:），
    # 不反序列化不可信大对象，也不对普通正文中的反斜杠做 JSON 解释。
    if not found(data):
        if b"\\" not in data or not (table or data.lstrip().startswith((b"{", b"[", b'"'))):
            return
        decoded = _JSON_ESCAPE.sub(lambda m: bytes([int(m[1], 16)]) if m[1] else b" ", data)
        if decoded == data or not found(decoded):
            return
    location = f"表 {table}" if table else "证据对象"
    raise InvalidLedger(
        f"发现疑似明文凭证，停止导出，请隔离排查（{location}，SHA-256 {sha(data)[:16]}）"
    )


def _sync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def _export_lock(db: Ledger, lease) -> Iterator[Callable[[], None]]:
    """耗时校验在锁外完成。锁内先复查身份，再紧贴每个文件操作确认租约。"""
    if lease is None:
        yield lambda: None
    else:
        with db.tx(write=True) as t:
            yield lambda: lease(t)


def _check_lease(db: Ledger, lease) -> None:
    if lease is not None:
        with db.tx(write=True) as t:
            lease(t)


def _sync_file(staged: Path) -> None:
    with staged.open("rb+") as fp:
        os.fsync(fp.fileno())


def _publish(staged: Path, dest: Path) -> None:
    """同卷、单次发布。即使并发选择同名文件，也绝不覆盖已有文件。"""
    if os.name == "nt":
        staged.rename(dest)  # Windows rename 对已存在的目标报错
    else:
        os.link(staged, dest)
        staged.unlink()
    _sync_dir(dest.parent)


def _digest(path: Path) -> str:
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def _path_id(path: Path) -> str:
    return sha(os.fsencode(os.path.normcase(path.resolve())))


def _source_id(t: Tx, home: Path) -> str:
    if not t.pg:
        return _path_id(home / "ledger.sqlite3")
    # 从服务端获取身份，不收集 DSN、用户名或密码。
    identity = t.one("""SELECT current_database() AS db, oid, inet_server_addr()::text AS ip,
                       inet_server_port() AS port FROM pg_catalog.pg_database
                       WHERE datname=current_database()""")
    return sha(dumps(identity).encode())


def _tables(t: Tx, *, target: bool = False) -> set[str]:
    if not t.pg:
        return {
            r["name"]
            for r in t.all(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view') "
                "AND name NOT GLOB 'sqlite_*'"
            )
        }
    rows = t.all("""SELECT n.nspname AS ns, c.relname AS name
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON c.relnamespace=n.oid
        WHERE c.relkind IN ('r','p','v','m','f','S')
        AND left(n.nspname, 3)<>'pg_' AND n.nspname<>'information_schema'""")
    if target:
        _require(all(r["ns"] == SCHEMA_NAME for r in rows), "目标 PostgreSQL 含其他业务对象")
    return {r["name"] for r in rows if r["ns"] == SCHEMA_NAME}


def _rows(t: Tx, table: str) -> Iterator[dict]:
    # id 按 UTF-8 字节序排列，避免不同数据库 locale 影响行摘要。父版本先于子版本。
    order = ("version," if table == "evidence" else "") + "id"
    sql = f'SELECT * FROM "{table}" ORDER BY {order}'
    if t.pg:
        with t.connection.cursor("foresight_snapshot", binary=True) as cursor:
            cursor.itersize = 128
            cursor.execute(sql + ' COLLATE "C"')
            yield from cursor
    elif table == "evidence":
        # A full-row sort spills the largest file catalogs into the Windows
        # system temp directory. Sort only stable keys in this snapshot.
        cursor = t.execute("SELECT rowid AS k FROM evidence ORDER BY version,id")
        while keys := cursor.fetchmany(256):
            for item in keys:
                row = t.one("SELECT * FROM evidence WHERE rowid=?", [item["k"]])
                _require(row is not None, "快照中的证据索引不完整")
                yield row
    else:
        for row in t.execute(sql):
            yield dict(row)


def _summary(rows, output=None, *, table: str | None = None) -> dict:
    digest = hashlib.sha256()
    count = 0
    for row in rows:
        line = (dumps(row) + "\n").encode()
        if output is not None:
            _private(line, table=table)
            _require(len(line) <= _MAX_ROW, "单行数据超过备份上限")
            output.write(line)
        digest.update(line)
        count += 1
    return {"rows": count, "sha256": digest.hexdigest()}


def _object(home: Path, digest: str) -> bytes:
    path = object_path(home, digest)
    for item in (path.parent.parent, path.parent, path):
        _require(not item.is_symlink() and not item.is_junction(), "拒绝证据目录中的链接")
    _require(path.is_file(), "缺少证据对象")
    info = path.stat()
    _require(info.st_nlink == 1 and 0 < info.st_size <= _MAX_OBJECT, "证据对象大小或链接异常")
    with path.open("rb") as fp:
        data = fp.read(_MAX_OBJECT + 1)
    _require(sha(data) == digest, "证据对象摘要不符")
    _private(data)
    return data


def _members(t: Tx):
    for row in t.execute("SELECT DISTINCT digest FROM evidence ORDER BY digest"):
        digest = row["digest"]
        _require(_HEX.fullmatch(digest), "证据对象标识无效")
        yield digest, f"objects/{digest[:2]}/{digest[2:]}"


def _seal(fp, *, write=False) -> str:
    """ZIP 注释最后 64 字节为其前所有字节的摘要，外部 pin 则覆盖整个文件。"""
    size = fp.seek(0, os.SEEK_END) - 64
    _require(size > 0, "备份已截断")
    fp.seek(0)
    digest = hashlib.sha256()
    while size:
        data = fp.read(min(size, 1 << 20))
        _require(data, "备份已截断")
        digest.update(data)
        size -= len(data)
    value = digest.hexdigest().encode("ascii")
    if write:
        fp.write(value)
    else:
        _require(fp.read(64) == value, "备份整体摘要不符")
    digest.update(value)
    return digest.hexdigest()


def _capture(db: Ledger, path: Path, managed: str | None) -> str:
    with path.open("xb+") as fp:
        path.chmod(0o600)
        # tx() 在 yield 前已读 meta，固定了 SQLite WAL / PG REPEATABLE READ 快照。
        # 在进入事务前取保守时间，不能让预检把旧快照推到次日。
        created_at = db.now()
        with db.tx() as t, zipfile.ZipFile(fp, "w", zipfile.ZIP_DEFLATED) as z:
            if t.pg:
                t.execute("SET LOCAL row_security=off")
            else:
                _require(t.scalar("PRAGMA integrity_check") == "ok", "源库完整性检查失败")
            _require(_tables(t) == set(TABLES), "源库表集合与协议不一致")
            tables = {}
            manifest = dict(
                format=_FORMAT,
                protocol=PROTOCOL,
                created_at=created_at,
                engine="postgresql" if t.pg else "sqlite",
                home=_path_id(db.home),
                source=_source_id(t, db.home),
                managed=managed,
                tables=tables,
                objects=0,
            )
            for table in TABLES:
                with z.open(f"tables/{table}.jsonl", "w", force_zip64=True) as out:
                    info = _summary(_rows(t, table), out, table=table)
                _require(
                    info["rows"] == t.scalar(f'SELECT COUNT(*) FROM "{table}"'), f"{table} 行数不符"
                )
                tables[table] = info
            for digest, member in _members(t):
                with z.open(member, "w") as out:
                    out.write(_object(db.home, digest))
                manifest["objects"] += 1
            with z.open(_MANIFEST, "w") as out:
                out.write(dumps(manifest).encode())
            z.comment = _FOOTER + b"0" * 64
        value = _seal(fp, write=True)
        fp.flush()
        os.fsync(fp.fileno())
        return value


def _schema(t: Tx) -> None:
    for migration in MIGRATIONS.values():
        for statement in migration.split(";"):
            if statement.strip():
                t.execute(statement)
    Ledger._protect(t, list(TABLES))
    Ledger._indexes(t)


def _columns(t: Tx, table: str) -> dict[str, str]:
    # 始终取自本地迁移创建的 SQLite 验证库。
    return {r["name"]: r["type"] for r in t.execute(f'PRAGMA table_info("{table}")')}


def _parse_rows(z: zipfile.ZipFile, table: str, columns: dict, expected: str) -> Iterator[tuple]:
    digest = hashlib.sha256()
    with z.open(f"tables/{table}.jsonl") as fp:
        while line := fp.readline(_MAX_ROW + 1):
            digest.update(line)
            _require(len(line) <= _MAX_ROW and line.endswith(b"\n"), f"{table} 行不完整或过长")
            _private(line, table=table)
            row = json.loads(line.decode())
            _require(
                type(row) is dict and row.keys() == columns.keys() and row["id"], f"{table} 列不符"
            )
            _require((dumps(row) + "\n").encode() == line, f"{table} 不是规范 JSON 行")
            for field, kind in columns.items():
                val = row[field]
                if val is None:
                    continue  # NOT NULL 由真实表约束检查
                if kind == "TEXT":
                    _require(type(val) is str and "\0" not in val, f"{table}.{field} 文本无效")
                    if field.endswith("_at") or field in {
                        "at",
                        "cutoff",
                        "deadline",
                        "lease_until",
                        "source_date",
                    }:
                        _require(iso(val) == val, f"{table}.{field} 非规范 UTC 时间")
                elif kind == "DOUBLE PRECISION":
                    _require(type(val) is float, f"{table}.{field} 非双精度数")
                else:
                    bits = {"INTEGER": 31, "BIGINT": 63}[kind]
                    _require(
                        type(val) is int and -(1 << bits) <= val < (1 << bits),
                        f"{table}.{field} 整数越界",
                    )
            yield tuple(row[k] for k in columns)
    _require(digest.hexdigest() == expected, f"{table} 文件摘要不符")


def _insert(t: Tx, table: str, columns: dict, rows) -> None:
    bind = "%s" if t.pg else "?"
    sql = f'INSERT INTO "{table}" ({",".join(columns)}) VALUES ({",".join([bind] * len(columns))})'
    with closing(t.connection.cursor()) as cursor:
        cursor.executemany(sql, rows)


def _commitments(t: Tx, *, freeze_id: str | None = None) -> None:
    """按发行端写入的清单重算实际读取内容、研究记录和独立预测，市场臂在冻结后另记。"""
    query = """SELECT f.*,q.rule_json,q.rule_hash,r.record,r.cutoff,r.strict_blind,
                      r.question_id AS study_question,r.finished_at
                FROM freezes f JOIN questions q ON q.id=f.question_id
                JOIN research r ON r.id=f.research_id"""
    if freeze_id is not None:
        query += " WHERE f.id=?"
    found = False
    for row in t.stream(query, (freeze_id,) if freeze_id is not None else ()):
        found = True
        _require(
            sha(row["manifest"].encode()) == row["digest"]
            and sha(row["rule_json"].encode()) == row["rule_hash"]
            and row["study_question"] == row["question_id"]
            and row["finished_at"] == row["frozen_at"] >= row["cutoff"],
            "冻结摘要、研究身份或时钟不符",
        )
        manifest = json.loads(row["manifest"])
        _require(isinstance(manifest, dict), "冻结清单格式不符")
        inputs = [
            [i["evidence_id"], i["consumer"], json.loads(i["payload"])]
            for i in t.execute(
                """SELECT evidence_id,consumer,payload FROM readings
                WHERE research_id=? ORDER BY evidence_id,consumer""",
                (row["research_id"],),
            )
        ]
        expected = {
            "question": row["question_id"],
            "study": row["research_id"],
            "rule_hash": row["rule_hash"],
            "cutoff": row["cutoff"],
            "frozen_at": row["frozen_at"],
            "record_sha256": sha(row["record"].encode()),
            "reads_sha256": sha(dumps(inputs).encode()),
        }
        _require(
            all(manifest.get(k) == v for k, v in expected.items())
            and sorted(manifest["evidence_ids"]) == sorted({i[0] for i in inputs}),
            "冻结清单与实际研究或证据不符",
        )
        arms = {
            r["arm"]: r
            for r in t.execute("SELECT * FROM forecasts WHERE freeze_id=?", (row["id"],))
        }
        # Diagnostic rows are exported separately in experiment.forecasts.
        # They cannot stand in for a committed arm in a replay.
        independent = {
            "official",
            "baseline",
            "specialist",
            "agent",
            "zero_shot",
            "raw",
            "calibrated",
        }
        _require(
            set(arms) & independent == set(manifest["arms"])
            and all(r["question_id"] == row["question_id"] for r in arms.values()),
            "预测与冻结承诺不一致",
        )
        for arm, commitment in manifest["arms"].items():
            saved = arms[arm]
            method = commitment["method"]
            if arm != "official":
                method += "@" + str(commitment["version"])
            _require(
                saved["probability"] == commitment["probability"]
                and saved["method"] == method
                and saved["parameters"] == dumps(commitment["parameters"])
                and saved["rationale"] == commitment["rationale"]
                and saved["strict_blind"] == row["strict_blind"]
                and saved["cutoff"] == row["cutoff"]
                and saved["created_at"] == row["frozen_at"],
                "预测与冻结承诺不一致",
            )
    _require(found or freeze_id is None, "未找到冻结承诺")


def _relations(t: Tx) -> None:
    from .market import verify_attempts

    # 物理外键之外的承诺摘要、复合关系和 JSON 中的证据引用。
    checks = {
        "版本链": """SELECT 1 FROM evidence e LEFT JOIN evidence p ON p.id=e.prior_id
             WHERE (e.version=1 AND e.prior_id IS NOT NULL) OR
                   (e.version>1 AND (p.id IS NULL OR p.url<>e.url OR p.version+1<>e.version
                     OR p.fetched_at>e.fetched_at))""",
        "研究": """SELECT 1 FROM freezes f JOIN research r ON f.research_id=r.id
             WHERE r.question_id<>f.question_id OR r.cutoff>f.frozen_at""",
        "预测": """SELECT 1 FROM forecasts a JOIN freezes f ON a.freeze_id=f.id
             WHERE a.question_id<>f.question_id""",
        "揭晓": """SELECT 1 FROM resolutions r JOIN adjudications a ON r.adjudication_id=a.id
             JOIN questions q ON q.id=r.question_id WHERE r.question_id<>a.question_id
             OR r.status<>a.status OR a.rule_hash<>q.rule_hash""",
        "实验配对": """SELECT 1 FROM experiment_pairs p JOIN freezes f ON p.freeze_id=f.id
             WHERE p.question_id<>f.question_id""",
    }
    for name, sql in checks.items():
        _require(not t.one(sql + " LIMIT 1"), f"{name}引用关系错误")
    for row in t.stream("""SELECT rule_json AS data,rule_hash AS hash FROM questions
                            UNION ALL SELECT manifest,digest FROM freezes"""):
        _require(sha(row["data"].encode()) == row["hash"], "冻结承诺摘要不符")
    _commitments(t)
    verify_attempts(t)
    for row in t.stream(
        "SELECT evidence_ids FROM updates UNION ALL SELECT evidence_ids FROM adjudications"
    ):
        ids = json.loads(row["evidence_ids"])
        _require(
            isinstance(ids, list)
            and all(
                isinstance(i, str) and t.scalar("SELECT 1 FROM evidence WHERE id=?", (i,))
                for i in ids
            ),
            "存在未登记的证据引用",
        )


def _manifest(z: zipfile.ZipFile, fp) -> dict:
    _require(len(z.comment) == len(_FOOTER) + 64 and z.comment.startswith(_FOOTER), "备份封印缺失")
    fp.seek(-64, os.SEEK_END)
    _require(z.comment.endswith(fp.read()), "备份尾部异常")
    entries = z.infolist()
    _require(len(entries) == len(set(z.namelist())), "归档包含重复成员")
    _require(sum(e.file_size for e in entries) <= _MAX_TOTAL, "归档解压大小超限")
    for e in entries:
        _require(
            e.orig_filename == e.filename
            and e.compress_type == zipfile.ZIP_DEFLATED
            and not e.flag_bits & 1
            and stat.S_IFMT(e.external_attr >> 16) in (0, stat.S_IFREG),
            "拒绝异常备份成员",
        )
    _require(z.getinfo(_MANIFEST).file_size <= 1 << 20, "归档清单过大")
    data = z.read(_MANIFEST)
    m = json.loads(data.decode())
    _require(
        isinstance(m, dict)
        and dumps(m).encode() == data
        and set(m)
        == {
            "format",
            "protocol",
            "created_at",
            "engine",
            "source",
            "home",
            "managed",
            "tables",
            "objects",
        }
        and m["format"] == _FORMAT
        and m["protocol"] == PROTOCOL
        and m["engine"] in ("sqlite", "postgresql")
        and _HEX.fullmatch(m["source"])
        and _HEX.fullmatch(m["home"])
        and (m["managed"] is None or _HEX.fullmatch(m["managed"]))
        and iso(m["created_at"]) == m["created_at"]
        and type(m["objects"]) is int
        and m["objects"] >= 0
        and set(m["tables"]) == set(TABLES),
        "归档清单或协议不符",
    )
    return m


def _materialize(z: zipfile.ZipFile, scratch: Ledger, manifest: dict, *, objects: bool) -> None:
    scratch.home.mkdir(mode=0o700)
    with scratch.tx(write=True, install=True) as t:
        _schema(t)
        for table in TABLES:
            columns = _columns(t, table)
            _insert(
                t,
                table,
                columns,
                _parse_rows(z, table, columns, manifest["tables"][table]["sha256"]),
            )
            actual = _summary(_rows(t, table))
            _require(
                dumps(actual) == dumps(manifest["tables"][table]), f"{table} 读回摘要或行数不符"
            )
        scratch.check_version(t)
        _relations(t)
        seen = 0
        for digest, member in _members(t):
            _require(0 < z.getinfo(member).file_size <= _MAX_OBJECT, "证据对象大小异常")
            data = z.read(member)
            _require(sha(data) == digest, "证据内容与账本摘要不符")
            data.decode("utf-8")
            _private(data)
            if objects:
                path = object_path(scratch.home, digest)
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with path.open("xb") as out:
                    path.chmod(0o600)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
            seen += 1
        # 逐一成功读取全部预期成员，且总数相等、无重名，即成员集合完全相等。
        _require(
            seen == manifest["objects"] and len(z.infolist()) == len(TABLES) + seen + 1,
            "归档成员与账本引用集合不符",
        )
    counts = scratch.integrity()
    _require(counts == _counts(manifest), "验证库实际计数不符")


def _counts(manifest: dict) -> dict:
    return {name: manifest["tables"][name]["rows"] for name in TABLES}


def _load(
    archive: Path, root: Path, expected: str | None, *, objects=False
) -> tuple[Ledger, dict, dict]:
    # 不调用 BaseSettings.__init__，验证时不加载宿主 .env、DSN、付费服务或生产库。
    scratch = Ledger(Config.model_construct(home=root / "validated", database_url=None))
    try:
        with archive.open("rb") as fp:
            value = _seal(fp)
            if expected is not None:
                _require(value == expected.lower(), "归档与外部可信 SHA-256 不符")
            with zipfile.ZipFile(fp) as z:
                manifest = _manifest(z, fp)
                _materialize(z, scratch, manifest, objects=objects)
            _require(value == _seal(fp), "核验期间归档发生变化")
        result = dict(
            ok=True,
            verified=True,
            protocol=PROTOCOL,
            path=str(archive),
            archive=str(archive),
            sha256=value,
            created_at=manifest["created_at"],
            engine=manifest["engine"],
            counts=_counts(manifest),
            objects=manifest["objects"],
        )
        return scratch, manifest, result
    except InvalidLedger as exc:
        if str(exc).isascii():
            raise InvalidLedger("归档的协议版本、预测时点、市场顺序或评分校验失败") from None
        raise
    except _ARCHIVE_ERRORS as exc:
        raise InvalidLedger(f"备份结构、内容或引用校验失败（{type(exc).__name__}）") from None


def verify(archive: Path, *, expected_sha256: str | None = None) -> dict:
    """在无外部依赖的独立 SQLite 中重建并验证，返回可记录在可信存储的归档摘要。"""
    with TemporaryDirectory(prefix="foresight-check-") as root:
        return _load(Path(archive).resolve(), Path(root), expected_sha256)[2]


def _destination(db: Ledger, dest: Path | None, suffix: str) -> tuple[Path, bool]:
    default = (
        (db.config.backup_dir or db.home / "backups") if suffix == ".zip" else db.home / "analytics"
    )
    path = Path(dest if dest is not None else default).absolute()
    managed = dest is None or path.is_dir() or path.suffix.lower() != suffix
    if managed:
        stamp = instant(db.now()).strftime("%Y%m%dT%H%M%S%fZ")
        path /= f"foresight-{stamp}-{uuid4().hex}{suffix}"
    path = path.parent.resolve() / path.name
    _require(
        not any(path.is_relative_to(db.home / p) for p in ("objects", "private", "runtime")),
        "导出位置不得位于证据、私有配置或模型目录内",
    )
    if path.exists() or path.is_symlink():
        raise FileExistsError("导出文件已存在，拒绝覆盖")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path, managed


@dataclass
class _Rotation:
    pruned: list[str] = field(default_factory=list)
    errors: Counter[str] = field(default_factory=Counter)

    def skip(self, exc: Exception) -> None:
        if isinstance(exc, PermissionError):
            self.errors["permission"] += 1
        elif isinstance(exc, OSError):
            self.errors["io"] += 1
        else:
            self.errors["invalid"] += 1

    def report(self) -> dict:
        return dict(
            pruned=self.pruned,
            rotation_skipped=self.errors.total(),
            rotation_errors=dict(self.errors),
        )


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
        "拒绝非常规文件或共享链接",
    )
    return info


def _archive_inventory(path: Path, keep: int, rotation: _Rotation):
    """Pin identities before publication. Only potential prunes need a preflight hash."""
    try:
        candidates = [p for p in path.parent.iterdir() if p != path and _NAME.fullmatch(p.name)]
    except OSError as exc:
        rotation.skip(exc)
        return
    if len(candidates) < keep:
        return
    # Names are reserved before the read transaction. The manifest clock is
    # only a hint until checked again against the sealed archive after publication.
    ordered = []
    for old in candidates:
        try:
            stamp = _file_stamp(old)
            with old.open("rb") as fp, zipfile.ZipFile(fp) as z:
                created = _manifest(z, fp)["created_at"]
            ordered.append((created, stamp.mtime_ns, old, stamp))
        except (OSError, *_ARCHIVE_ERRORS) as exc:
            rotation.skip(exc)
    for position, (created, _, old, stamp) in enumerate(sorted(ordered, reverse=True)):
        try:
            # The current package and the last acknowledged daily may each use a slot.
            _require(_file_stamp(old) == stamp, "准备轮换时归档发生变化")
            pin = None
            if position >= keep - 2:
                pin = _digest(old)
                _require(_file_stamp(old) == stamp, "计算摘要时归档发生变化")
            yield old, stamp, pin, created
        except (OSError, InvalidLedger) as exc:
            rotation.skip(exc)


def _validation_id(path: Path, digest: str) -> str:
    return key("archive_check", _path_id(path), digest)


def _validation_detail(digest: str, snapshot: str) -> str:
    return dumps(dict(sha256=digest, snapshot=snapshot))


def scheduled_backup(db: Ledger, *, lease) -> dict:
    """Only the scheduler can record completion of a full archive reconstruction."""
    result, manifest = _backup(db, None, lease)
    result.update(source=manifest["source"], home=manifest["home"])
    path = Path(result["path"])
    with db.tx(write=True) as t:
        lease(t)
        t.insert(
            "artifacts",
            id=_validation_id(path, result["sha256"]),
            kind="backup_validation",
            created_at=db.now(),
            detail=_validation_detail(result["sha256"], result["created_at"]),
        )
    return result


def _retained_manifest(path: Path, validations: dict):
    """Reuse a complete prior restore only for exactly the same file bytes and location."""
    with path.open("rb") as fp:
        digest = _seal(fp)
        pin = validations.get(_validation_id(path, digest))
        if pin is None:
            return None
        with zipfile.ZipFile(fp) as z:
            manifest = _manifest(z, fp)
        _require(pin == _validation_detail(digest, manifest["created_at"]), "归档复验收据不符")
        return manifest, digest


@dataclass(frozen=True)
class _Archive:
    path: Path
    stamp: _FileStamp
    digest: str
    manifest: dict
    reused: bool = False

    def matches(self, result: dict) -> bool:
        if result.get("archive") != str(self.path) or result.get("sha256") != self.digest:
            return False
        fields = ("created_at", "protocol", "objects", "engine")
        # Pre-upgrade jobs recorded neither origin field. Their ZIP still binds both.
        if "source" in result or "home" in result:
            fields += ("source", "home")
        expected = {k: self.manifest[k] for k in fields}
        expected["counts"] = _counts(self.manifest)
        return dumps(expected) == dumps({k: result.get(k) for k in expected})


def _verified_archives(
    db: Ledger, inventory: list, manifest: dict, keep: int, rotation: _Rotation, lease
) -> Iterator[_Archive]:
    if not inventory:
        return
    with db.tx() as t:
        validations = {
            r["id"]: r["detail"]
            for r in t.all(
                """SELECT id,detail FROM artifacts WHERE kind='backup_validation'
                   AND created_at<=? ORDER BY created_at DESC,id DESC LIMIT ?""",
                [db.now(), 2 * keep],
            )
        }
    verified = 0
    for old, stamp, pin, created in inventory:
        _check_lease(db, lease)
        try:
            _require(_file_stamp(old) == stamp, "归档发布期间旧包发生变化")
            # A retained daily may reuse validation of these exact bytes. Every
            # other archive is reconstructed before it can count toward retention.
            cached = None
            if verified < keep - 1 and validations:
                cached = _retained_manifest(old, validations)
            if cached is None:
                with TemporaryDirectory(dir=old.parent) as root:
                    _, other, report = _load(old, Path(root), pin)
                digest = report["sha256"]
            else:
                other, digest = cached
                _require(pin is None or pin == digest, "归档发布期间旧包发生变化")
            _require(other["created_at"] == created, "归档快照时间发生变化")
            if (
                other["managed"] != _path_id(old)
                or other["engine"] != manifest["engine"]
                or other["source"] != manifest["source"]
                or other["home"] != manifest["home"]
                or other["created_at"] > manifest["created_at"]
                or other["tables"]["meta"] != manifest["tables"]["meta"]
            ):
                continue
            _require(_file_stamp(old) == stamp, "轮换期间归档发生变化")
            verified += 1
            yield _Archive(old, stamp, digest, other, cached is not None)
        except (OSError, InvalidLedger) as exc:
            rotation.skip(exc)


def _last_completed(t: Tx, copies: dict[str, _Archive], now: str) -> _Archive | None:
    """Match a finished job to local, verified bytes and its independent validation."""
    earliest = min(item.manifest["created_at"] for item in copies.values())
    best = None
    finished = None
    for row in t.stream(
        """SELECT created_at,updated_at,result FROM jobs WHERE kind='backup' AND status='done'
           AND updated_at BETWEEN ? AND ? ORDER BY updated_at DESC,id DESC""",
        [earliest, now],
    ):
        if finished is not None and row["updated_at"] < finished:
            break
        try:
            result = json.loads(row["result"] or "{}")
            if not isinstance(result, dict) or result.get("verified") is not True:
                continue
            # Never resolve or open a path supplied by a transferred job.
            raw = result.get("path")
            item = copies.get(raw) if isinstance(raw, str) else None
            if item is None or not item.matches(result):
                continue
        except (ValueError, TypeError, RecursionError):
            continue
        snapshot = item.manifest["created_at"]
        checked = t.scalar(
            """SELECT created_at FROM artifacts WHERE kind='backup_validation'
               AND id=? AND detail=?""",
            [_validation_id(item.path, item.digest), _validation_detail(item.digest, snapshot)],
        )
        if not checked or not row["created_at"] <= snapshot <= checked <= row["updated_at"]:
            continue
        # On the same completion tick, the newest snapshot wins.
        if best is None or snapshot > best.manifest["created_at"]:
            best, finished = item, row["updated_at"]
    return best


def backup(db: Ledger, dest: Path | None = None, *, lease=None) -> dict:
    """dest 可以是目录或新的 .zip 文件。仅轮换按目录自动命名且通过复验的包。"""
    return _backup(db, dest, lease)[0]


def _backup(db: Ledger, dest: Path | None, lease) -> tuple[dict, dict]:
    _check_lease(db, lease)
    path, managed = _destination(db, dest, ".zip")
    rotation = _Rotation()
    with TemporaryDirectory(dir=path.parent, prefix=".backup-") as tmp:
        root = Path(tmp)
        staged = root / "archive.part"
        value = _capture(db, staged, _path_id(path) if managed else None)
        stamp = _file_stamp(staged)
        _, manifest, report = _load(staged, root, value)
        keep = db.config.retain_backups
        inventory = list(_archive_inventory(path, keep, rotation)) if managed else []
        # _capture 已刷新归档，文件命名和轮换不能依赖锁外的旧租约或文件身份。
        with _export_lock(db, lease) as confirm:
            _require(_file_stamp(staged) == stamp, "发布前归档发生变化")
            _require(not managed or _path_id(path) == manifest["managed"], "备份目录已更换")
            confirm()
            _publish(staged, path)
        _require(
            _digest(path) == value and _file_stamp(path) == stamp, "发布后归档校验失败，停止轮换"
        )
    verified = list(_verified_archives(db, inventory, manifest, keep, rotation, lease))
    if len(verified) >= keep:
        current = _Archive(path, stamp, value, manifest)
        _rotate_archives(db, current, verified, keep, rotation, lease)
    result = dict(report, path=str(path), archive=str(path), **rotation.report())
    _check_lease(db, lease)
    return result, manifest


def _rotate_archives(
    db: Ledger,
    current: _Archive,
    verified: list[_Archive],
    keep: int,
    rotation: _Rotation,
    lease,
) -> None:
    copies = {str(item.path): item for item in verified}
    with db.tx() as t:
        protected = _last_completed(t, copies, db.now())
    # Reserve one of the existing slots until a newer job is acknowledged.
    # All other copies remain in verified snapshot order.
    if protected is not None:
        verified.remove(protected)
        verified.insert(0, protected)
    retained = verified[: keep - 1]
    for item in verified[keep - 1 :]:
        old = item.path
        if item.reused:
            # A protected daily displaced a would-be retained copy. A validation
            # receipt alone must never authorize removal.
            _check_lease(db, lease)
            try:
                _require(_file_stamp(old) == item.stamp, "轮换期间归档发生变化")
                with TemporaryDirectory(dir=old.parent) as root:
                    _load(old, Path(root), item.digest)
            except (OSError, InvalidLedger) as exc:
                rotation.skip(exc)
                continue
        # Serialize the last check with jobs.finish, including for manual exports.
        with db.tx(write=True) as t:
            try:
                _require(_last_completed(t, copies, db.now()) is protected, "轮换期间任务回执已变")
                _require(
                    _path_id(current.path) == current.manifest["managed"]
                    and _file_stamp(current.path) == current.stamp
                    and all(_file_stamp(p.path) == p.stamp for p in retained)
                    and _file_stamp(old) == item.stamp,
                    "轮换期间归档发生变化",
                )
            except (OSError, InvalidLedger) as exc:
                rotation.skip(exc)
                continue
            if lease is not None:
                lease(t)
            try:
                old.unlink()
                rotation.pruned.append(old.name)
            except OSError as exc:
                rotation.skip(exc)


def _fresh_home(target: Ledger, archive: Path, manifest: dict) -> bool:
    home = target.home
    _require(
        not target.config.home.is_symlink()
        and not target.config.home.is_junction()
        and _path_id(home) != manifest["home"]
        and not archive.is_relative_to(home),
        "恢复必须使用独立的新目录，不能覆盖来源或归档",
    )
    home.mkdir(mode=0o700, exist_ok=True)
    allowed = (
        {"runtime", "private"}
        if target.pg
        else {target.path.name + suffix for suffix in ("", "-wal", "-shm", "-journal")}
    )
    for child in home.iterdir():
        _require(not child.is_symlink() and not child.is_junction(), "目标目录存在链接")
        if child.name == "objects":
            _require(child.is_dir() and (child / _MARKER).is_file(), "目标已有证据目录")
        elif target.pg:
            _require(child.is_dir() and child.name in allowed, "目标目录非空")
        else:
            _require(
                child.is_file()
                and child.name in allowed
                and child.stat().st_nlink == 1
                and target.path.is_file(),
                "目标目录非空或含链接",
            )
    if target.pg or not target.path.exists():
        return True
    # Ledger.tx(install=True) 会设置 WAL，先只读拒绝其他 SQLite 文件。
    with closing(sqlite3.connect(target.path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        tables = _tables(Tx(conn, False))
        _require(not tables or tables == set(TABLES), "目标含非协议数据")
        return not tables


def _prepare(t: Tx, target: Ledger, src: Tx, manifest: dict) -> bool:
    _require(_source_id(t, target.home) != manifest["source"], "禁止向原库恢复")
    tables = _tables(t, target=True)
    if not tables:
        _schema(t)
        return True
    _require(tables == set(TABLES), "目标库不是全新的空协议库")
    target.check_version(t)
    # A compatible empty installation may predate the secondary indexes.
    # Install them in the same transaction before comparing the exact schema.
    target._indexes(t)
    if t.pg:
        t.execute("SET LOCAL row_security=off")
        t.execute("LOCK TABLE " + ",".join(TABLES) + " IN ACCESS EXCLUSIVE MODE")
        protections = t.all(
            """SELECT c.relname AS relation_name, g.tgname AS trigger_name,
                 g.tgenabled::text AS enabled, g.tgtype AS kind, p.proname AS function_name
            FROM pg_catalog.pg_trigger g JOIN pg_catalog.pg_class c ON g.tgrelid=c.oid
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_catalog.pg_proc p ON p.oid=g.tgfoid
            WHERE NOT g.tgisinternal AND n.nspname=?""",
            [SCHEMA_NAME],
        )
        # pg_trigger.h 中 BEFORE | DELETE | UPDATE | TRUNCATE，语句级。
        wanted = {
            (name, "protect_" + name, "O", 2 | 8 | 16 | 32, "forbid_change")
            for name in TABLES
            if name != "jobs"
        }
        _require({tuple(r.values()) for r in protections} == wanted, "目标不可变保护不匹配")
    else:
        schema = """SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL
                    AND name NOT GLOB 'sqlite_*' ORDER BY type,name"""
        _require(t.all(schema) == src.all(schema), "目标表结构或不可变保护不匹配")
    for table in TABLES:
        if table != "meta":
            _require(not t.one(f'SELECT 1 FROM "{table}" LIMIT 1'), "拒绝写入已有业务数据的目标库")
    # 允许 CLI 已经 init 的空壳。仅在独占写事务中还原安装时间，绝不解除业务表保护。
    if _summary(_rows(t, "meta")) != manifest["tables"]["meta"]:
        if t.pg:
            t.execute("ALTER TABLE meta DISABLE TRIGGER protect_meta")
        else:
            for op in ("UPDATE", "DELETE"):
                t.execute(f"DROP TRIGGER protect_meta_{op}")
        for row in _rows(src, "meta"):
            t.execute("UPDATE meta SET installed_at=? WHERE id=?", (row["installed_at"], row["id"]))
        if t.pg:
            t.execute("ALTER TABLE meta ENABLE TRIGGER protect_meta")
        else:
            Ledger._protect(t, ["meta"])
    return False


def _publish_objects(scratch: Ledger, target: Ledger, src: Tx, value: str) -> Path:
    """提交数据库前先发布 CAS。中断后只认同一档案、同一目标且逐字节吻合的对象树。"""
    staged = scratch.home / "objects"
    dest = target.home / "objects"
    marker = dest / _MARKER
    payload = dumps({"archive": value, "home": _path_id(target.home)}).encode()
    if not dest.exists():
        staged.mkdir(mode=0o700, exist_ok=True)
        with (staged / _MARKER).open("xb") as fp:
            fp.write(payload)
            fp.flush()
            os.fsync(fp.fileno())
        for child in staged.iterdir():
            if child.is_dir():
                _sync_dir(child)
        _sync_dir(staged)
        publish_path(staged, dest)
        _sync_dir(target.home)
    _require(
        not dest.is_symlink()
        and not dest.is_junction()
        and not marker.is_symlink()
        and marker.is_file()
        and marker.stat().st_size == len(payload)
        and marker.read_bytes() == payload,
        "已有证据目录不属于本次恢复",
    )
    # 按白名单核对目录内容，不遍历外部树。
    expected = {_MARKER}
    for digest, _ in _members(src):
        _object(target.home, digest)
        expected.update((digest[:2], digest[:2] + "/" + digest[2:]))
    for child in dest.iterdir():
        _require(child.name in expected, "目标证据目录含额外文件")
        if child.name != _MARKER:
            _require(
                all(child.name + "/" + leaf.name in expected for leaf in child.iterdir()),
                "目标证据目录含额外对象",
            )
    return marker


def _requeue(t: Tx, now: str) -> int:
    # 回收的是已取得但未交付的本次尝试，保留任务上限、日志、原幂等键及所有终态。
    return t.execute(
        """UPDATE jobs SET status='retry', lease=NULL, lease_until=NULL,
        due_at=?, updated_at=?, attempts=CASE WHEN attempts>0 THEN attempts-1 ELSE 0 END
        WHERE status='running'""",
        (now, now),
    ).rowcount


def restore(archive: Path, target: Ledger, *, expected_sha256: str | None = None) -> dict:
    """全量还原至独立空库。校验完成前不向目标库写行，不自动启动任何任务。"""
    archive = Path(archive).resolve()
    target.home.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.home.parent, prefix=".restore-") as tmp:
        scratch, manifest, report = _load(archive, Path(tmp), expected_sha256, objects=True)
        install = _fresh_home(target, archive, manifest)
        with scratch.tx() as src, target.tx(write=True, install=install) as t:
            empty = _prepare(t, target, src, manifest)
            for table in TABLES:
                if empty or table != "meta":
                    columns = _columns(src, table)
                    _insert(t, table, columns, (tuple(row.values()) for row in _rows(src, table)))
            target.check_version(t)
            for table in TABLES:
                _require(
                    _summary(_rows(t, table)) == manifest["tables"][table],
                    f"目标 {table} 与源快照不一致",
                )
            requeued = _requeue(t, target.now())
            marker = _publish_objects(scratch, target, src, report["sha256"])
        # 提交可能已在服务端成功，失败时保留 CAS 和标记，切勿盲目删除。
        _require(target.integrity() == report["counts"], "恢复后实际行数不符，禁止启动服务")
        write_json(
            target.home / "recovery.json",
            {
                "restored_at": target.now(),
                "paid_calls_blocked": True,
                "source_sha256": report["sha256"],
            },
        )
        marker.unlink()
        _sync_dir(marker.parent)
    return dict(
        report,
        restored=True,
        target=str(target.home),
        requeued=requeued,
        target_engine="postgresql" if target.pg else "sqlite",
    )


_VIEWS = """
CREATE SCHEMA official;
CREATE SCHEMA comparison;
CREATE SCHEMA experiment;
CREATE VIEW official.questions AS
    SELECT q.*, g.registered_at FROM audit.questions q
    JOIN audit.registrations g ON g.question_id=q.id
    CROSS JOIN audit.snapshot s
    WHERE q.cohort<>'replay' AND g.protocol=s.protocol AND g.registered_at<=s.created_at;
CREATE VIEW audit.issued AS
    SELECT f.* REPLACE (CASE WHEN f.freeze_id IN (SELECT freeze_id FROM audit.memory_exclusions)
                  OR EXISTS (SELECT 1 FROM audit.artifacts x WHERE x.kind='blind_exclusion'
                  AND json_extract_string(x.detail,'$.freeze_id')=f.freeze_id AND x.created_at<=s.created_at)
                  THEN 0 ELSE f.strict_blind END AS strict_blind), q.cohort FROM audit.forecasts f
    JOIN official.questions q ON q.id=f.question_id
    JOIN audit.freezes z ON z.id=f.freeze_id AND z.question_id=q.id
    JOIN audit.research r ON r.id=z.research_id AND r.question_id=q.id
    CROSS JOIN audit.snapshot s
    WHERE r.decision='forecast' AND q.registered_at<=f.cutoff AND r.cutoff=f.cutoff
      AND f.cutoff<=z.frozen_at AND z.frozen_at<=f.created_at
      AND f.created_at<q.deadline AND f.created_at<=s.created_at
      AND NOT EXISTS (SELECT 1 FROM audit.artifacts x WHERE x.kind='forecast_exclusion'
                      AND json_extract_string(x.detail,'$.freeze_id')=f.freeze_id AND x.created_at<=s.created_at);
CREATE VIEW official.forecasts AS
    SELECT * FROM audit.issued WHERE arm='official' AND method='policy-v1';
CREATE VIEW official.inputs AS
    SELECT f.id AS forecast_id, f.cutoff, i.consumer, i.evidence_id, i.payload,
           e.digest, e.fetched_at, e.available_at, e.isolation
    FROM official.forecasts f JOIN audit.freezes z ON z.id=f.freeze_id
    JOIN audit.readings i ON i.research_id=z.research_id JOIN audit.evidence e ON e.id=i.evidence_id
    WHERE e.available_at<=f.cutoff AND e.fetched_at<=f.cutoff
      AND e.isolation IN ('structured','screened') AND e.retention<>'metadata';
CREATE VIEW official.scores AS
    SELECT s.*, f.cohort, f.question_id, r.outcome, r.observed_at, r.verified_at
    FROM audit.scores s JOIN official.forecasts f ON f.id=s.forecast_id
    JOIN audit.resolutions r ON r.id=s.resolution_id AND r.question_id=f.question_id
    JOIN audit.adjudications a ON a.id=r.adjudication_id
    CROSS JOIN audit.snapshot d
    WHERE r.status='verified' AND a.status='verified' AND f.created_at<r.observed_at
      AND r.observed_at<=r.verified_at AND a.created_at<=r.verified_at
      AND r.verified_at<=s.created_at AND s.created_at<=d.created_at
      AND NOT EXISTS (SELECT 1 FROM audit.exclusions x
                      WHERE x.resolution_id=r.id AND x.created_at<=d.created_at);
CREATE VIEW comparison.forecasts AS
    SELECT * FROM audit.issued
    WHERE arm IN ('baseline','specialist','zero_shot','agent','market','blend','raw','calibrated');
CREATE VIEW experiment.forecasts AS
    SELECT f.*, q.cohort FROM audit.forecasts f JOIN audit.questions q ON q.id=f.question_id
    WHERE q.cohort='replay' OR (f.arm='official' AND f.method<>'policy-v1')
       OR f.arm NOT IN ('official','baseline','specialist','zero_shot','agent',
                        'market','blend','raw','calibrated');
CREATE VIEW experiment.pairs AS SELECT p.* FROM audit.experiment_pairs p
    WHERE p.freeze_id NOT IN (SELECT freeze_id FROM audit.memory_exclusions)
      AND NOT EXISTS (SELECT 1 FROM audit.artifacts x WHERE x.kind IN ('forecast_exclusion','blind_exclusion')
                      AND json_extract_string(x.detail,'$.freeze_id')=p.freeze_id);
CREATE VIEW experiment.decisions AS SELECT * FROM audit.decisions;
CREATE VIEW experiment.plans AS SELECT * FROM audit.experiments;
"""


def _duck_batches(rows, *, bytes_limit: int = 2 << 20, rows_limit: int = 1024):
    """Bound serialized input batches. A single already-validated large row travels alone."""
    parts = []
    size = 2
    for row in rows:
        raw = dumps(row)
        n = len(raw.encode("utf-8"))
        if parts and (size + n + 1 > bytes_limit or len(parts) >= rows_limit):
            yield "[" + ",".join(parts) + "]"
            parts.clear()
            size = 2
        size += n + bool(parts)
        parts.append(raw)
    if parts:
        yield "[" + ",".join(parts) + "]"


def _duck_qualifier(con) -> Callable[[str], str]:
    """Disambiguate a schema matching the file's catalog name, including inside views."""
    catalog = con.execute("SELECT current_database()").fetchone()[0].lower()
    if catalog in ("audit", "official", "comparison", "experiment"):
        return lambda sql: sql.replace(catalog + ".", catalog + "." + catalog + ".")
    return lambda sql: sql


def _duck_copy(con, src: Tx, name: str, qualify=None) -> None:
    qualify = qualify or _duck_qualifier(con)
    columns = _columns(src, name)
    ddl = ",".join(f'"{k}" {v}' for k, v in columns.items())
    con.execute(qualify(f'CREATE TABLE audit."{name}" ({ddl})'))
    # A pair of scalar parameters avoids per-value optional Python adapter lookups.
    # The schema comes only from migrations, in their original column order.
    spec = json.dumps([columns], separators=(",", ":"))
    sql = qualify(
        f'INSERT INTO audit."{name}" SELECT unnest(json_transform_strict(?, ?), recursive:=true)',
    )
    for batch in _duck_batches(_rows(src, name)):
        con.execute(sql, [batch, spec])


def _duck_rows(con, name: str, qualify=None):
    qualify = qualify or _duck_qualifier(con)
    order = "version,id" if name == "evidence" else "id"
    data = con.execute(qualify(f'SELECT * FROM audit."{name}" ORDER BY {order}'))
    columns = [field[0] for field in data.description]
    # The cursor does not expose byte sizes before a fetch. A single row can
    # contain a full catalog or model request. Avoid a 128-fold memory spike
    # on readback, including rows above the writer's single-row exception.
    while batch := data.fetchmany(1):
        for row in batch:
            yield dict(zip(columns, row, strict=True))


def _no_wal(path: Path) -> None:
    try:
        path.with_name(path.name + ".wal").lstat()
    except FileNotFoundError:
        return
    raise InvalidLedger("分析快照旁存在 WAL，拒绝发布或轮换")


def _analytics_directory(db: Ledger) -> Path:
    directory = db.home / "analytics"
    # Ledger 已经解析过 home；原配置中的链接和穿越也要拒绝。
    _require(
        ".." not in db.config.home.parts
        and db.config.home.absolute() == db.home
        and not directory.is_symlink()
        and not directory.is_junction()
        and directory.resolve() == directory,
        "拒绝分析目录链接或路径穿越",
    )
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def _analytics_scope(db: Ledger, directory: Path) -> str:
    info = directory.lstat()
    _require(
        directory == db.home / "analytics"
        and directory.resolve(strict=True) == directory
        and stat.S_ISDIR(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
        "分析目录被重定向",
    )
    # 路径相同也可能已换目录或原地重装了 SQLite。PG 身份在采集事务内取得。
    identity = [_path_id(directory), info.st_dev, info.st_ino]
    if not db.pg:
        source = _regular(db.path)
        identity.extend((source.st_dev, source.st_ino))
    return sha(dumps(identity).encode())


class _FileStamp(NamedTuple):
    device: int
    inode: int
    size: int
    mtime_ns: int


def _file_stamp(path: Path) -> _FileStamp:
    info = _regular(path)
    return _FileStamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _read_receipt(path: Path) -> tuple[_FileStamp, bytes]:
    stamp = _file_stamp(path)
    _require(stamp.size <= 4096, "分析凭据过大")
    with path.open("rb") as fp:
        raw = fp.read(4097)
    _require(len(raw) == stamp.size and _file_stamp(path) == stamp, "分析凭据发生变化")
    return stamp, raw


def _analytics_receipt(
    scope: str, manifest: dict, created_at: str, value: str, stamp: _FileStamp
) -> tuple[str, bytes]:
    record = dict(
        format="foresight-analytics-1",
        protocol=PROTOCOL,
        engine=manifest["engine"],
        home=manifest["home"],
        source=manifest["source"],
        meta=manifest["tables"]["meta"]["sha256"],
        scope=scope,
        created_at=created_at,
        file=stamp,
        sha256=value,
    )
    # 目录已绑定在 scope 中。把摘要也绑定到原文件名，原地重写快照并重算 JSON 仍会失配。
    time = instant(created_at).strftime("%Y%m%dT%H%M%S%fZ")
    tag = sha(dumps(record).encode())[:32]
    record["name"] = f"foresight-{time}-{tag}.duckdb"
    record["seal"] = sha(dumps(record).encode())
    return record["name"], dumps(record).encode()


@dataclass(frozen=True)
class _AnalyticsPair:
    path: Path
    created_at: str
    digest: str
    stamp: _FileStamp
    proof: tuple[_FileStamp, bytes]

    def order(self) -> tuple[str, int, str]:
        return self.created_at, self.stamp.mtime_ns, self.path.name

    def check(self) -> None:
        _no_wal(self.path)
        _require(
            _read_receipt(self.path.with_suffix(".duckdb.json")) == self.proof
            and _file_stamp(self.path) == self.stamp,
            "轮换期间分析快照或凭据已变",
        )


def _analytics_pair(old: Path, scope: str, manifest: dict) -> _AnalyticsPair:
    witness = _read_receipt(old.with_suffix(".duckdb.json"))
    _, raw = witness
    try:
        record = json.loads(raw.decode())
        _require(isinstance(record, dict), "分析凭据格式不符")
        created, digest = record.get("created_at"), record.get("sha256")
        _require(
            isinstance(created, str)
            and iso(created) == created <= manifest["created_at"]
            and isinstance(digest, str)
            and _HEX.fullmatch(digest),
            "分析凭据时间或摘要无效",
        )
    except (ValueError, OverflowError, RecursionError):
        raise InvalidLedger("分析凭据无法解析") from None
    stamp = _file_stamp(old)
    name, data = _analytics_receipt(scope, manifest, created, digest, stamp)
    _require(old.name == name and raw == data, "分析凭据、来源或位置不符")
    return _AnalyticsPair(old, created, digest, stamp, witness)


def _verified_analytics(
    db: Ledger, path: Path, scope: str, manifest: dict, rotation: _Rotation
) -> Iterator[_AnalyticsPair]:
    receipt = path.with_suffix(".duckdb.json")
    try:
        _require(_analytics_scope(db, path.parent) == scope, "分析目录或来源已更换")
        entries = {p.name for p in path.parent.iterdir()}
    except (OSError, InvalidLedger) as exc:
        rotation.skip(exc)
        return

    # 只枚举新格式凭据。绝不把 JSON 里的字符串当路径，也不连接目录中的旧 DuckDB。
    candidates = []
    for name in entries:
        if name == receipt.name or not _RECEIPT.fullmatch(name):
            continue
        old = path.parent / name.removesuffix(".json")
        try:
            _require(old.name in entries, "分析快照缺失或已改名")
            candidates.append(_analytics_pair(old, scope, manifest))
        except (OSError, InvalidLedger) as exc:
            rotation.skip(exc)

    for pair in sorted(candidates, key=_AnalyticsPair.order, reverse=True):
        old = pair.path
        try:
            _no_wal(old)
            _require(
                _file_stamp(old) == pair.stamp and _digest(old) == pair.digest, "分析快照摘要不符"
            )
            pair.check()
            yield pair
        except (OSError, InvalidLedger) as exc:
            rotation.skip(exc)


def _rotate_analytics(
    db: Ledger,
    current: _AnalyticsPair,
    scope: str,
    verified: list[_AnalyticsPair],
    rotation: _Rotation,
    lease,
) -> None:
    keep = db.config.retain_backups
    retained = verified[: keep - 1]
    for pair in verified[keep - 1 :]:
        old = pair.path
        sidecar = old.with_suffix(".duckdb.json")
        with _export_lock(db, lease) as confirm:
            try:
                _require(_analytics_scope(db, old.parent) == scope, "分析目录或来源已更换")
                current.check()
                for saved in retained:
                    saved.check()
                pair.check()
            except (OSError, InvalidLedger) as exc:
                rotation.skip(exc)
                continue
            confirm()
            try:
                old.unlink()
                rotation.pruned.append(old.name)
                _require(_read_receipt(sidecar) == pair.proof, "删除快照后凭据已变")
            except (OSError, InvalidLedger) as exc:
                rotation.skip(exc)
                continue
            confirm()
            try:
                sidecar.unlink()
            except OSError as exc:
                rotation.skip(exc)


def analytics(db: Ledger, dest: Path | None = None, *, lease=None) -> dict:
    """只导出独立 DuckDB，审计表保留原值。正式视图不混入实验或回放。"""
    _check_lease(db, lease)
    import duckdb

    if dest is None:
        directory = _analytics_directory(db)
        scope = _analytics_scope(db, directory)
    else:
        path, _ = _destination(db, dest, ".duckdb")
        _no_wal(path)
        directory = path.parent
        scope = None
    rotation = _Rotation()
    with TemporaryDirectory(dir=directory, prefix=".analytics-") as tmp:
        root = Path(tmp)
        bundle = root / "snapshot.part"
        value = _capture(db, bundle, None)
        scratch, manifest, report = _load(bundle, root, value)
        # A manual filename determines the catalog name on the next open.
        # Verify that very name before publishing rather than just a staging alias.
        staged = root / (path.name if dest is not None else "analytics.part")
        config = {"enable_external_access": "false", "threads": "2"}
        with scratch.tx() as src, duckdb.connect(str(staged), config=config) as con:
            qualify = _duck_qualifier(con)
            staged.chmod(0o600)
            con.execute(
                qualify(
                    """BEGIN TRANSACTION;
                CREATE SCHEMA audit;
                CREATE TABLE audit.snapshot(protocol VARCHAR, created_at VARCHAR,
                    engine VARCHAR, objects BIGINT, diagnostic_only BOOLEAN);
                CREATE TABLE audit.table_counts(table_name VARCHAR, row_count BIGINT, sha256 VARCHAR)""",
                )
            )
            con.execute(
                qualify("INSERT INTO audit.snapshot VALUES (?,?,?,?,true)"),
                [PROTOCOL, manifest["created_at"], manifest["engine"], manifest["objects"]],
            )
            for name, description in manifest["tables"].items():
                _duck_copy(con, src, name, qualify)
                con.execute(
                    qualify("INSERT INTO audit.table_counts VALUES (?,?,?)"),
                    [name, description["rows"], description["sha256"]],
                )
            con.execute(
                qualify("CREATE TABLE audit.memory_exclusions(freeze_id VARCHAR PRIMARY KEY)")
            )
            for fid in sorted(src.dependent_freezes()):
                con.execute(qualify("INSERT INTO audit.memory_exclusions VALUES (?)"), [fid])
            con.execute(qualify(_VIEWS))
            con.execute("COMMIT")
            con.execute("CHECKPOINT")
        _no_wal(staged)
        with duckdb.connect(str(staged), read_only=True, config=config) as con:
            qualify = _duck_qualifier(con)
            for name in TABLES:
                _require(
                    _summary(_duck_rows(con, name, qualify)) == manifest["tables"][name],
                    f"DuckDB {name} 精度或行数不符",
                )
            views = {
                view: con.execute(qualify(f"SELECT COUNT(*) FROM {view}")).fetchone()[0]
                for view in (
                    "official.questions",
                    "official.forecasts",
                    "official.scores",
                    "official.inputs",
                    "comparison.forecasts",
                    "experiment.forecasts",
                    "experiment.pairs",
                )
            }
        value = _digest(staged)
        stamp = _file_stamp(staged)
        if scope is not None:
            _require(_analytics_scope(db, directory) == scope, "分析目录或来源已更换")
            name, data = _analytics_receipt(scope, manifest, manifest["created_at"], value, stamp)
            path = directory / name
            verified = list(_verified_analytics(db, path, scope, manifest, rotation))
        _sync_file(staged)
        with _export_lock(db, lease) as confirm:
            if scope is not None:
                _require(_analytics_scope(db, directory) == scope, "分析目录或来源已更换")
            _require(_file_stamp(staged) == stamp, "发布前分析快照发生变化")
            _no_wal(staged)
            _no_wal(path)
            confirm()
            _publish(staged, path)
        _require(_digest(path) == value and _file_stamp(path) == stamp, "分析快照发布后校验失败")
        _no_wal(path)
        if scope is not None:
            receipt = root / "receipt.part"
            try:
                with receipt.open("xb") as fp:
                    receipt.chmod(0o600)
                    fp.write(data)
                _sync_file(receipt)
            except OSError as exc:
                rotation.skip(exc)
            else:
                with _export_lock(db, lease) as confirm:
                    _require(_analytics_scope(db, directory) == scope, "分析目录或来源已更换")
                    _require(_file_stamp(path) == stamp, "发布凭据前分析快照发生变化")
                    _no_wal(path)
                    confirm()
                    try:
                        _publish(receipt, path.with_suffix(".duckdb.json"))
                        current = _analytics_pair(path, scope, manifest)
                        _require(current.proof[1] == data, "凭据发布失败")
                    except (OSError, InvalidLedger) as exc:
                        rotation.skip(exc)
                        current = None
                if current is not None:
                    _rotate_analytics(db, current, scope, verified, rotation, lease)
    report.pop("archive")
    result = dict(
        report, path=str(path), sha256=value, diagnostic_only=True, views=views, **rotation.report()
    )
    _check_lease(db, lease)
    return result
