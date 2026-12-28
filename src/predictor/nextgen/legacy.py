"""旧协议隔离归档。仅连接经清单验证的只读备份，绝不调用旧库迁移或计分入口。"""

import argparse
import base64
import ctypes
import hashlib
import itertools
import json
import math
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import duckdb
import httpx

from .publication import publish_path as _publish_path

ROOT = Path("data/nextgen")
GAMMA = "https://gamma-api.polymarket.com/markets"
RESOLUTIONS = "https://data-api.polymarket.com/v2/resolutions"
CLOB = "https://clob.polymarket.com/markets/"
PROTOCOL = "legacy-v2"
_CN = timezone(timedelta(hours=8))
_HEX = re.compile(r"0x[0-9a-f]{64}", re.I)
_MARKET = re.compile(r"[1-9][0-9]{0,15}")
_SHA = re.compile(r"[0-9a-f]{64}")
_GUARD = re.compile(
    r"(?i)\bsk-[A-Za-z0-9_-]{16,}|bearer\s+|-----BEGIN .*PRIVATE KEY|"
    r"(?:token|sessionid|\bkey|api[_-]?key|password|secret|sig|sign|signature|authorization)[\"']?\s*[:=]|"
    r"https?://[^\s/]+:[^\s/]+@"
)
_PREFIX = "legacy-protected:"


def _require(test, message: str) -> None:
    if not test:
        raise ValueError(message)


def _utc(value: datetime) -> datetime:
    _require(value.tzinfo is not None and value.utcoffset() is not None, "必须指定时区")
    return value.astimezone(UTC)


def _parse(value: str | None) -> datetime | None:
    try:
        return _utc(datetime.fromisoformat(value))
    except (ValueError, TypeError):
        return None


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat().replace("+00:00", "Z") if value else None


def _digest(value: bytes | str) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def _sha(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _json(value) -> bytes:
    return (
        json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        + "\n"
    ).encode()


def _read(path: Path):
    return json.loads(path.read_bytes().decode("utf-8-sig"))


def _decode(value, expected: type):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, expected) else None


def _backup(root: Path) -> tuple[Path, str]:
    source = root / "preflight" / "foresight.db"
    items = [r for r in _read(source.parent / "manifest.json") if r["file"] == source.name]
    _require(len(items) == 1 and not source.is_symlink(), "备份清单必须唯一对应原始快照")
    _require(not source.with_suffix(".db.wal").exists(), "存在未归档 WAL，请使用已检查点的备份")
    fingerprint = _sha(source)
    _require(
        items[0]["sha256"].lower() == fingerprint and items[0]["bytes"] == source.stat().st_size,
        "备份与清单不符，已停止",
    )
    return source, fingerprint


def _dpapi(data: bytes, protect: bool) -> bytes:
    """Windows 用户级 DPAPI，禁止弹窗。仅对可能含令牌的单元格调用。"""

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    src, dst = Blob(len(data), ctypes.addressof(buf)), Blob()
    lib = ctypes.windll.crypt32
    fn = lib.CryptProtectData if protect else lib.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ValueError("无法使用当前 Windows 用户保护或读取敏感字段")
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def _protect(value: str) -> str:
    if not (_GUARD.search(value) or value.startswith((_PREFIX, '"' + _PREFIX))):
        return value
    _require(sys.platform == "win32", "存在敏感字段，须在 Windows 上用 DPAPI 生成归档")
    return _PREFIX + base64.b64encode(_dpapi(value.encode(), True)).decode()


def _restore(value: str) -> str:
    if not value.startswith(_PREFIX):
        return value
    _require(sys.platform == "win32", "加密字段须使用原 Windows 用户解密")
    return _dpapi(base64.b64decode(value[len(_PREFIX) :], validate=True), False).decode()


def _select(db, source: str, table: str, schema: list, *, seal: bool) -> str:
    # 在临时表映射需要保护的单元格，避免 UDF 引入 numpy 依赖或把字段内容拼接进 SQL。
    projections = []
    for idx, (name, typ) in enumerate(schema):
        col = '"' + name.replace('"', '""') + '"'
        if typ not in {"VARCHAR", "JSON"}:
            projections.append(col)
            continue
        mapping = []
        values = db.execute(f"SELECT DISTINCT {col}::VARCHAR FROM {source} WHERE {col} IS NOT NULL")
        for (value,) in values.fetchall():
            if seal:
                coded = _protect(value)
                if coded != value:
                    mapping.append((_digest(value), json.dumps(coded) if typ == "JSON" else coded))
            elif value.startswith('"' + _PREFIX if typ == "JSON" else _PREFIX):
                coded = json.loads(value) if typ == "JSON" else value
                mapping.append((_digest(value), _restore(coded)))
        if not mapping:
            projections.append(col)
            continue
        lookup = f"legacy_{table}_{idx}_{int(seal)}"
        db.execute(f"CREATE OR REPLACE TEMP TABLE {lookup}(digest VARCHAR, val VARCHAR)")
        db.executemany(f"INSERT INTO {lookup} VALUES (?, ?)", mapping)
        projections.append(
            f"coalesce((SELECT val::{typ} FROM temp.main.{lookup} "
            f"WHERE digest=sha256(original.{col}::VARCHAR)), original.{col}) AS {col}"
        )
    return "SELECT " + ", ".join(projections) + " FROM " + source + " AS original"


def _tables(db) -> list[str]:
    rows = db.execute(
        "SELECT schema_name, table_name FROM duckdb_tables() WHERE NOT internal ORDER BY 1,2"
    ).fetchall()
    _require(
        all(s == "main" and re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", t) for s, t in rows),
        "发现旧版以外的表名或模式，拒绝遗漏表",
    )
    names = [t for _, t in rows]
    _require({"questions", "predictions", "source_documents"} <= set(names), "缺少核心旧表")
    return names


def _relation(path: Path) -> str:
    file = path.resolve().as_posix().replace("'", "''")
    _require(not any(ch in file for ch in "*?["), "归档路径含通配符")
    return f"read_parquet('{file}')"


def _reconcile(db, path: Path, table: str, *, create: bool) -> dict:
    file = path / f"{table}.parquet"
    source = f'main."{table}"'
    schema = [[r[0], r[1]] for r in db.execute(f"DESCRIBE {source}").fetchall()]
    if create:
        projection = _select(db, source, table, schema, seal=True)
        db.execute(f"COPY ({projection}) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(file)])
    _require(file.is_file() and not file.is_symlink(), f"{table} 归档文件缺失或为链接")
    archive = _relation(file)
    restored = [[r[0], r[1]] for r in db.execute(f"DESCRIBE SELECT * FROM {archive}").fetchall()]
    _require(schema == restored, f"{table} 列名或类型不符")
    recovered = _select(db, archive, table, schema, seal=False)
    before, after, lost, extra = db.execute(f"""
        WITH original AS (SELECT * FROM {source}), copy_rows AS ({recovered})
        SELECT (SELECT count(*) FROM original), (SELECT count(*) FROM copy_rows),
            (SELECT count(*) FROM (FROM original EXCEPT ALL FROM copy_rows)),
            (SELECT count(*) FROM (FROM copy_rows EXCEPT ALL FROM original))
    """).fetchone()
    _require(before == after and lost == extra == 0, f"{table} 完整行对账失败")
    protected = db.execute(
        f"SELECT count(*) FROM {archive} t WHERE contains(to_json(t)::VARCHAR, '{_PREFIX}')"
    ).fetchone()[0]
    return {
        "rows": before,
        "parquet_rows": after,
        "missing": lost,
        "extra": extra,
        "protected_rows": protected,
        "columns": schema,
        "sha256": _sha(file),
    }


def _archive(db, out: Path, fingerprint: str, verify: bool) -> dict:
    final = out / "raw"
    tables = _tables(db)
    if not final.exists() and not verify:
        with TemporaryDirectory(dir=out, prefix=".raw-") as tmp:
            stage = Path(tmp) / "raw"
            stage.mkdir()
            info = {
                "source_sha256": fingerprint,
                "duckdb": duckdb.__version__,
                "tables": {t: _reconcile(db, stage, t, create=True) for t in tables},
            }
            (stage / "manifest.json").write_bytes(_json(info))
            _publish_path(stage, final)
            return info
    info = _read(final / "manifest.json")
    _require(
        info["source_sha256"] == fingerprint and sorted(info["tables"]) == tables,
        "归档来源或表清单已变化，拒绝覆盖既有快照",
    )
    for name in tables:
        expected = info["tables"][name]
        _require(_sha(final / f"{name}.parquet") == expected["sha256"], f"{name} 哈希不符")
        _require(expected == _reconcile(db, final, name, create=False), f"{name} 对账清单不符")
    return info


@contextmanager
def open_archive(
    root: Path = ROOT, *, manifest_sha256: str | None = None
) -> Iterator[duckdb.DuckDBPyConnection]:
    """默认逐行核对备份。提供可信的原表清单摘要后也能仅从 Parquet 恢复到内存。"""
    raw = root / "legacy" / "raw"
    if manifest_sha256 is None:
        source, fingerprint = _backup(root)
        with duckdb.connect(str(source), read_only=True) as db:
            info = _archive(db, raw.parent, fingerprint, True)
    else:
        _require(_sha(raw / "manifest.json") == manifest_sha256, "原表清单与指定哈希不符")
        info = _read(raw / "manifest.json")
    with duckdb.connect(":memory:") as db:
        for name, meta in info["tables"].items():
            _require(re.fullmatch("[a-zA-Z_][a-zA-Z_0-9]*", name), "原表清单含非法表名")
            file = raw / f"{name}.parquet"
            _require(not file.is_symlink() and _sha(file) == meta["sha256"], f"{name} 恢复哈希不符")
            read = _select(db, _relation(file), name, meta["columns"], seal=False)
            db.execute(f'CREATE TABLE "{name}" AS {read}')
            count = db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            _require(count == meta["rows"], f"{name} 恢复行数不符")
        yield db


def _rows(db, table: str, order: str = "id") -> list[dict]:
    result = db.execute(f'SELECT * FROM "{table}" ORDER BY "{order}"')
    names = [c[0] for c in result.description]

    # timeutil.py、pm_fetch.py 约定旧 TIMESTAMP 是 UTC+8 北京墙钟。只在此边界转换。
    def convert(x):
        if isinstance(x, datetime):
            return _utc(x if x.tzinfo is not None else x.replace(tzinfo=_CN))
        return x

    return [dict(zip(names, map(convert, row), strict=True)) for row in result.fetchall()]


def _market_id(spec: dict) -> str | None:
    mid = str(spec.get("market_id"))
    return mid if spec.get("source") == "polymarket" and _MARKET.fullmatch(mid) else None


def _batches(values: set[str], n: int = 25):
    return itertools.batched(sorted(values), n)


def _request(client, endpoint: str, keys: tuple, stage: Path, entries: list) -> list:
    _require(endpoint in (GAMMA, RESOLUTIONS, CLOB), "仅允许访问官方市场端点")
    pattern = _MARKET if endpoint == GAMMA else _HEX
    _require(keys and all(pattern.fullmatch(k) for k in keys), "拒绝提交无效市场编号")
    params = (
        {"id": list(keys), "closed": "any", "limit": len(keys)}
        if endpoint == GAMMA
        else {"condition": ",".join(keys), "limit": 100}
    )
    url = CLOB + keys[0] if endpoint == CLOB else str(httpx.URL(endpoint, params=params))
    entry = {"url": url, "attempts": 0}
    entries.append(entry)
    for attempt in range(3):
        entry.update(attempts=attempt + 1)
        try:
            response = client.get(url, follow_redirects=False)
            entry["status"] = response.status_code
            response.raise_for_status()
            data = response.json()
            records = _records(endpoint, data)
            _require(
                isinstance(records, list) and all(isinstance(r, dict) for r in records),
                "官方响应结构不符",
            )
            _require(not _GUARD.search(response.content.decode("utf-8")), "官方响应包含敏感字段")
            digest = _digest(response.content)
            (stage / (digest + ".json")).write_bytes(response.content)
            entry.update(
                sha256=digest,
                received_at=_iso(datetime.now(UTC)),
                server_date=response.headers.get("date"),
                rows=len(records),
            )
            return records
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            if attempt == 2 or entry.get("status") in (400, 401, 403, 404):
                entry.update(error=type(exc).__name__, received_at=_iso(datetime.now(UTC)))
                return []
            time.sleep(0.5 * 2**attempt)
    return []


def _records(endpoint, data):
    if endpoint == CLOB:
        return [data]
    return data if endpoint == GAMMA else data.get("data")


def _capture(out: Path, ids: set[str], client: httpx.Client) -> str:
    """只向三个白名单端点提交公开市场/合约 ID，不使用库内 URL、题面或本机密钥。"""
    snapshots = out / "official"
    snapshots.mkdir(exist_ok=True)
    entries = []
    with TemporaryDirectory(dir=snapshots, prefix=".capture-") as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir()
        markets = []
        for batch in _batches(ids):
            markets.extend(_request(client, GAMMA, batch, stage, entries))
        conditions = {
            m["conditionId"].lower()
            for m in markets
            if str(m.get("id")) in ids and _HEX.fullmatch(str(m.get("conditionId")))
        }
        data_ids = set()
        for batch in _batches(conditions, 20):
            rows = _request(client, RESOLUTIONS, batch, stage, entries)
            data_ids.update(str(r.get("condition_id")).lower() for r in rows)
        direct = {
            str(m.get("conditionId")).lower()
            for m in markets
            if not m.get("questionID") and m.get("closed") is True
        }
        for cid in sorted(direct & conditions & data_ids):
            _request(client, CLOB, (cid,), stage, entries)
        manifest = _json({"market_ids": sorted(ids), "requests": entries})
        (stage / "manifest.json").write_bytes(manifest)
        key = _digest(manifest)
        if not (snapshots / key).exists():
            _publish_path(stage, snapshots / key)
        return key


def _proofs(out: Path, snapshot: str | None, ids: set[str]) -> tuple[dict, int]:
    """从已固定的原始响应重放。按 ID 关联，重复记录拒判，禁止靠返回数组位置关联。"""
    indexed = {endpoint: {} for endpoint in (GAMMA, RESOLUTIONS, CLOB)}
    if snapshot is None:
        return indexed, 0
    _require(_SHA.fullmatch(snapshot), "无效的市场快照编号")
    folder = out / "official" / snapshot
    manifest = folder / "manifest.json"
    _require(_sha(manifest) == snapshot, "官方请求清单哈希不符")
    info = _read(manifest)
    _require(info["market_ids"] == sorted(ids), "市场集合与原始备份不匹配")
    failures = 0
    for entry in info["requests"]:
        if "error" in entry:
            failures += 1
            continue
        key = entry["sha256"]
        _require(_SHA.fullmatch(key), "官方响应摘要格式有误")
        path = folder / (key + ".json")
        _require(_sha(path) == key and _parse(entry["received_at"]), "官方响应哈希或采集时间不符")
        url = httpx.URL(entry["url"])
        base = str(url).split("?")[0]
        endpoint = CLOB if base.startswith(CLOB) else base
        _require(endpoint in indexed and entry["status"] == 200, "官方响应来源或状态异常")
        records = _records(endpoint, _read(path))
        _require(len(records) == entry["rows"], "官方记录数量不符")
        if endpoint == GAMMA:
            wanted = set(url.params.get_list("id"))
            _require(wanted <= ids, "市场编号不在原始备份中")
        elif endpoint == RESOLUTIONS:
            wanted = set(url.params["condition"].split(","))
        else:
            wanted = {base.removeprefix(CLOB)}
        field = "id" if endpoint == GAMMA else "condition_id"
        returned = set()
        for row in records:
            identity = str(row.get(field)).lower()
            _require(identity in wanted, "官方接口返回非请求编号")
            returned.add(identity)
            index = indexed[endpoint]
            index[identity] = None if identity in index else (row, key, entry["received_at"])
        if returned != wanted or len(records) != len(wanted):
            failures += 1
    return indexed, failures


def _winner(labels, prices, unit: int = 1) -> bool | None:
    labels, prices = _decode(labels, list), _decode(prices, list)
    if not labels or not prices or len(labels) != 2 or len(prices) != 2:
        return None
    names = [str(s).casefold().strip() for s in labels]
    if sorted(names) != ["no", "yes"]:
        return None
    # 只接收精确端点。避免 bool、NaN、赔率近似值和 50/50 作废被当成二值真值。
    bits = []
    for price in prices:
        if isinstance(price, bool) or str(price) not in {"0", "0.0", str(unit), f"{unit}.0"}:
            return None
        bits.append(str(price) in {str(unit), f"{unit}.0"})
    return bits[names.index("yes")] if sum(bits) == 1 else None


def _data_winner(m: dict, row: dict) -> bool | None:
    if row.get("status") != "resolved" or row.get("extended_review") is True:
        return None
    # 负风险市场的适配器请求 ID 与子市场问题 ID 不同。
    request = m.get("negRiskRequestID") if m.get("negRisk") is True else m.get("questionID")
    if (
        row.get("question_id")
        and request
        and str(row["question_id"]).lower() != str(request).lower()
    ):
        return None
    paying = row.get("payouts")
    price = row.get("price")
    outcome = {"0": False, "1000000000000000000": True}.get(str(price))
    if paying is not None:
        vector = _winner(m.get("outcomes"), paying, 1_000_000)
        if price is not None and vector is not outcome:
            return None
        return vector
    return outcome if request and row.get("question_id") else None


def _clob_winner(row: dict) -> bool | None:
    tokens = row.get("tokens")
    if (
        row.get("closed") is not True
        or not isinstance(tokens, list)
        or len(tokens) != 2
        or not all(isinstance(t, dict) and type(t.get("winner")) is bool for t in tokens)
    ):
        return None
    return _winner([t.get("outcome") for t in tokens], [int(t["winner"]) for t in tokens])


def _settled_at(row: dict) -> datetime | None:
    value = row.get("resolved_at") or row.get("last_update_timestamp")
    if str(value).isdigit():
        try:
            return datetime.fromtimestamp(int(value), UTC)
        except (ValueError, OSError, OverflowError):
            return None
    return _parse(value)


def _compare(q: dict, proofs: dict) -> dict:
    spec = q["spec"]
    mid = _market_id(spec)
    result = {
        "question_id": q["id"],
        "market_id": mid,
        "legacy_outcome": q["outcome"],
        "market_outcome": None,
        "comparison": "unverified",
        "eligible_v2": False,
    }
    gamma = proofs[GAMMA].get(mid)
    if not gamma:
        return result | {"status": "invalid_id" if not mid else "missing_or_duplicate"}
    market, sha, received = gamma
    _require(str(market.get("id")) == mid, "市场编号不匹配")
    cid = str(market.get("conditionId", "")).lower()
    if not _HEX.fullmatch(cid):
        return result | {"status": "invalid_condition", "gamma_sha256": sha}
    end, closed = _parse(market.get("endDate")), _parse(market.get("closedTime"))
    winner = _winner(market.get("outcomes"), market.get("outcomePrices"))
    criteria = str(spec.get("resolution_criteria") or "")
    result.update(
        condition_id=cid,
        gamma_sha256=sha,
        gamma_received_at=received,
        gamma_closed=market.get("closed") is True,
        closed_at=_iso(closed),
        end_at=_iso(end),
        gamma_outcome=winner,
        prices_were_string=isinstance(market.get("outcomePrices"), str),
        slug_changed=bool(spec.get("slug") and spec["slug"] != market.get("slug")),
        criteria_changed=bool(criteria and str(market.get("description") or "")[:2000] != criteria),
        end_changed=bool(end and end != q["closes_at"]),
    )
    data = proofs[RESOLUTIONS].get(cid)
    if not data:
        return result | {"status": "missing_or_duplicate_resolution"}
    row, rsha, rtime = data
    _require(str(row.get("condition_id")).lower() == cid, "官方结算合约编号不匹配")
    resolved = _settled_at(row) if row.get("status") == "resolved" else None
    tx = str(row.get("transaction_hash") or "")
    outcome = _data_winner(market, row)
    result.update(
        data_sha256=rsha,
        data_received_at=rtime,
        data_outcome=outcome,
        data_resolved_at=_iso(resolved),
        transaction_hash=tx if _HEX.fullmatch(tx) else None,
        resolved_block=row.get("resolved_block")
        if type(row.get("resolved_block")) is int
        else None,
        status="pending",
    )
    if market.get("closed") is not True or row.get("status") != "resolved":
        if market.get("closed") is True or row.get("status") == "resolved":
            result["status"] = "state_disagreement"
        return result
    if (
        market.get("umaResolutionStatus") not in (None, "resolved")
        or market.get("acceptingOrders") is not False
        or closed is None
        or resolved is None
        or closed > _parse(received)
        or resolved > _parse(rtime)
        or not (result["transaction_hash"] or (result["resolved_block"] or 0) > 0)
    ):
        return result | {"status": "incomplete_finality"}
    if winner is None or outcome is None:
        return result | {"status": "ambiguous_payout"}
    if outcome != winner:
        return result | {"status": "payout_disagreement"}
    clob = proofs[CLOB].get(cid)
    if clob or not market.get("questionID"):
        if not clob:
            return result | {"status": "clob_missing"}
        c, csha, ctime = clob
        _require(str(c.get("condition_id")).lower() == cid, "CLOB 合约编号不匹配")
        result.update(clob_sha256=csha, clob_received_at=ctime, clob_outcome=_clob_winner(c))
        if result["clob_outcome"] is not winner:
            return result | {"status": "clob_disagreement"}
    comparison = (
        "previously_unresolved"
        if q["outcome"] is None
        else ("match" if q["outcome"] is winner else "mismatch")
    )
    return result | {"status": "corroborated", "market_outcome": winner, "comparison": comparison}


def _number(x) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def _prob(x) -> bool:
    return _number(x) and 0 <= x <= 1


def _basis(q: dict) -> str:
    src = str(q.get("resolution_source") or "").strip().casefold()
    if q.get("outcome") is None:
        return "pending"
    if not src:
        return "missing"
    if "llm" in src:
        return "llm_fallback" if "fallback" in src else "llm"
    if src.startswith("polymarket gamma"):
        return "legacy_gamma"
    if src in {"yahoo", "tencent", "sina", "coinbase", "coingecko"}:
        return "quote"
    return "manual_or_other"


def _logic(questions: dict, proofs: dict) -> list[dict]:
    """保守地标出需要复核的题对。只比较可对齐的规则，不从题目相似度反推出真值。"""
    groups = defaultdict(dict)
    for qid, q in questions.items():
        spec, close = q["spec"], q["closes_at"]
        title = re.sub(r"\s+", "", q["title"].casefold())
        mid = _market_id(spec)
        if title:
            groups["same_title_window", title, close][qid] = None
        if spec.get("event_key"):
            groups["same_event", str(spec["event_key"]), close][qid] = None
        if mid:
            groups["same_market", mid][qid] = None
            gamma = proofs[GAMMA].get(mid)
            if gamma:
                market = gamma[0]
                for event in market.get("events") or []:
                    if isinstance(event, dict) and market.get("negRisk") is True:
                        key = str(event.get("negRiskMarketID"))
                        if _HEX.fullmatch(key) and not market.get("negRiskOther"):
                            groups["mutually_exclusive", key][qid] = mid
            slug = str(spec.get("slug") or "")
            criteria = str(spec.get("resolution_criteria") or "")
            # 同指标、同窗口和同判据的上下界。英文 slug 明确保留了方向和数值。
            bound = re.fullmatch(r"(.+)-be-(at-least|less-than)-(\d+)m(?:-higher-brackets)?", slug)
            if bound and criteria:
                groups["scalar_bounds", bound[1], criteria, close][qid] = (
                    bound[2] == "at-least",
                    int(bound[3]),
                )
            side = re.fullmatch(
                r"will-the-(democratic|republican)-party-control-the-"
                r"(senate|house)-after-the-(\d{4})-midterm-elections",
                slug,
            )
            if side and criteria:
                groups["party_control", side[2], side[3], criteria][qid] = side[1]
        cond, value = spec.get("condition"), spec.get("value")
        if cond in ("gt_threshold", "lt_threshold") and _number(value) and spec.get("instrument"):
            key = tuple(
                str(spec.get(k))
                for k in (
                    "instrument",
                    "compare_symbol",
                    "source_primary",
                    "close_timezone",
                    "condition",
                )
            )
            # 旧 MarketResolver 使用 opens_at 和 closes_at 的北京时间日界。
            start = q["opens_at"].astimezone(_CN).date()
            end = close.astimezone(_CN).date()
            groups["nested_threshold", key][qid] = (
                start,
                end,
                value if cond == "gt_threshold" else -value,
            )
    pairs = []
    for (rule, *_), members in groups.items():
        for a, b in itertools.combinations(sorted(members), 2):
            x, y = questions[a]["outcome"], questions[b]["outcome"]
            av, bv = members[a], members[b]
            known = x is not None and y is not None
            if rule == "mutually_exclusive":
                if av == bv:
                    continue
                conflict = x and y
            elif rule == "party_control":
                if av == bv:
                    continue
                conflict = x == y
            elif rule == "scalar_bounds":
                # 当前标签蕴含一个半区间；两个半区间交集为空才冲突。
                conflict = (x == av[0] and y != bv[0] and av[1] >= bv[1]) or (
                    y == bv[0] and x != av[0] and bv[1] >= av[1]
                )
            elif rule == "nested_threshold":
                a_implies_b = av[0] >= bv[0] and av[1] <= bv[1] and av[2] >= bv[2]
                b_implies_a = bv[0] >= av[0] and bv[1] <= av[1] and bv[2] >= av[2]
                if not (a_implies_b or b_implies_a):
                    continue
                conflict = (a_implies_b and x and not y) or (b_implies_a and y and not x)
            else:
                conflict = x != y
            pairs.append(
                {
                    "question_ids": [a, b],
                    "rule": rule,
                    "both_labeled": known,
                    "conflict": bool(known and conflict),
                }
            )
    return sorted(pairs, key=lambda x: (x["question_ids"], x["rule"]))


def _is_market_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    return any(
        host == domain or host.endswith("." + domain)
        for domain in ("polymarket.com", "kalshi.com", "manifold.markets", "metaculus.com")
    )


def _evidence(docs: list, questions: dict) -> dict:
    result = {}
    for doc in docs:
        url, content = doc.get("url") or "", doc.get("content") or ""
        published, fetched = doc.get("published_at"), doc.get("fetched_at")
        qid = doc.get("question_id")
        flags = []
        if qid not in questions:
            flags.append("unknown_question")
        if not url.strip():
            flags.append("missing_url")
        if not content.strip():
            flags.append("missing_content")
        if published is None:
            flags.append("missing_publication")
        if fetched is None:
            flags.append("missing_fetch_time")
        if published and fetched and published > fetched:
            flags.append("published_after_fetch")
        if _is_market_url(url):
            flags.append("market_url")
        if _GUARD.search(url):
            flags.append("sensitive_url")
        result[doc["id"]] = {
            "document_id": doc["id"],
            "question_id": qid,
            "eligible_v2": False,
            "source": doc["source"]
            if doc.get("source") in ("llm_websearch", "gdelt", "crawler")
            else "other",
            "content_bytes": len(content.encode()),
            "url_sha256": _digest(url) if url else None,
            "content_sha256": _digest(content) if content.strip() else None,
            "published_at": _iso(published),
            "fetched_at": _iso(fetched),
            "grade": "incomplete" if flags else "metadata_only_review",
            "flags": flags,
            "references": 0,
        }
    return result


def _logs(db, has_log: bool) -> dict:
    events = defaultdict(list)
    if has_log:
        for lid, detail in db.execute(
            "SELECT id, detail FROM evolution_log WHERE event_type='resolution_ok' ORDER BY id"
        ).fetchall():
            event = _decode(detail, dict) or {}
            cites = event.get("citations")
            urls = (
                [s for s in cites if isinstance(s, str) and s.startswith(("https://", "http://"))]
                if isinstance(cites, list)
                else []
            )
            if type(event.get("qid")) is int:
                events[event["qid"]].append(
                    {
                        "log_id": lid,
                        "citation_count": len(urls),
                        "market_citation": any(map(_is_market_url, urls)),
                    }
                )
    return events


def _audit_question(q: dict, pm: dict, logs: list, links: list, as_of: datetime) -> dict:
    spec, basis = q["spec"], _basis(q)
    resolved, close, opened = q["resolved_at"], q["closes_at"], q["opens_at"]
    source = spec.get("source")
    origin = source if source in ("polymarket", "autopick") else "other"
    klass = q.get("resolution_class")
    flags = {"legacy_rule_not_frozen"}
    if not q["title"].strip() or q.get("outcome_type", "binary") != "binary":
        flags.add("invalid_question")
    if not spec:
        flags.add("missing_or_invalid_spec")
    if spec.get("class") and spec["class"] != klass:
        flags.add("class_mismatch")
    if not spec.get("resolution_criteria") and not (
        spec.get("condition") and spec.get("source_primary")
    ):
        flags.add("missing_criteria")
    if opened >= close or q["created_at"] >= close:
        flags.add("invalid_window")
    relative = re.search(r"未来\s*(\d{1,3})\s*天", q["title"])
    if relative and abs((close - opened).total_seconds() / 86400 - int(relative[1])) > 1:
        flags.add("title_horizon_drift")
    if q["created_at"] > as_of or (resolved and resolved > as_of):
        flags.add("after_audit_time")
    if (resolved is None) != (q["outcome"] is None) or (
        basis == "pending" and q.get("resolution_source")
    ):
        flags.add("inconsistent_resolution")
    if resolved and resolved < close:
        flags.add("resolved_before_close")
    if resolved and resolved > close + timedelta(days=7):
        flags.add("resolved_over_7d_late")
    if basis == "missing":
        flags.add("missing_resolution_source")
    if basis != "pending":
        flags.add("no_frozen_resolution_evidence")
    if basis in ("llm", "llm_fallback"):
        flags.add("llm_label")
        if not any(log["citation_count"] for log in logs):
            flags.add("no_logged_citations")
    if len(logs) > 1:
        flags.add("multiple_resolution_logs")
    if any(log["market_citation"] for log in logs):
        flags.add("market_cited_for_resolution")
    if origin == "autopick":
        news = _parse(str(spec.get("news_published_at") or "").replace(" UTC", "+00:00"))
        if not news:
            flags.add("unparsed_seed_time")
        elif news > q["created_at"]:
            flags.add("seed_after_creation")
    if spec.get("condition") in ("gt_threshold", "lt_threshold"):
        flags.add("touch_vs_daily_close")
    if origin == "polymarket":
        if not _market_id(spec):
            flags.add("invalid_market_id")
        if len(str(spec.get("resolution_criteria") or "")) >= 2000:
            flags.add("possibly_truncated_criteria")
        if pm.get("prices_were_string"):
            flags.add("legacy_price_parser_risk")
            if pm.get("market_outcome") is not None:
                flags.add("parser_misses_current_settlement")
        for key in ("slug_changed", "criteria_changed", "end_changed"):
            if pm.get(key):
                flags.add("pm_" + key)
        if pm["comparison"] == "mismatch":
            flags.add("pm_mismatch")
        if pm["status"] != "corroborated":
            flags.add("pm_unverified")
        if pm.get("status") == "pending" and q["outcome"] is not None:
            flags.add("labeled_while_market_pending")
        settlement = _parse(pm.get("data_resolved_at"))
        if resolved and settlement and resolved < settlement:
            flags.add("labeled_before_settlement")
    if any(link["conflict"] for link in links):
        flags.add("logic_conflict")
    if any(link["rule"].startswith("same_") for link in links):
        flags.add("possible_duplicate")
    conflict = flags & {
        "pm_mismatch",
        "logic_conflict",
        "inconsistent_resolution",
        "labeled_while_market_pending",
        "multiple_resolution_logs",
    }
    malformed = flags & {
        "invalid_window",
        "invalid_question",
        "after_audit_time",
        "invalid_market_id",
    }
    if conflict:
        grade = "conflict"
    elif malformed:
        grade = "quarantine"
    elif basis == "pending":
        if pm.get("market_outcome") is not None:
            grade = "externally_resolved"
        elif pm.get("gamma_closed") or pm.get("data_resolved_at"):
            grade = "quarantine"
        elif close <= as_of or (_parse(pm.get("end_at")) or close) <= as_of:
            grade = "overdue"
        else:
            grade = "follow_up"
    elif "llm_label" in flags:
        grade = "quarantine"
    elif pm.get("comparison") == "match":
        grade = "corroborated_legacy"
    else:
        grade = "unverified_legacy"
    return {
        "question_id": q["id"],
        "title": q["title"] if not _GUARD.search(q["title"]) else "[受保护题面]",
        "origin": origin,
        "resolution_class": klass if klass in ("A", "B", "C") else None,
        "legacy_outcome": q["outcome"],
        "is_public": q["is_public"],
        "basis": basis,
        "resolution_logs": logs,
        "market_id": _market_id(spec),
        "resolution_source_sha256": _digest(q["resolution_source"])
        if q.get("resolution_source")
        else None,
        "resolution_spec_sha256": _digest(q["resolution_spec"])
        if q.get("resolution_spec")
        else None,
        "created_at": _iso(q["created_at"]),
        "opens_at": _iso(opened),
        "closes_at": _iso(close),
        "resolved_at": _iso(resolved),
        "pm_comparison": pm.get("comparison"),
        "grade": grade,
        "flags": sorted(flags),
        "eligible_v2": False,
        "prediction_count": 0,
        "stored_score_count": 0,
    }


_PRODUCTION = ("baseline", "websearch")
_BAD_SCORE = {
    "invalid_score",
    "score_mismatch",
    "multiple_scores",
    "unexpected_arm_scored",
    "not_last_production",
    "score_without_outcome",
    "late_archive_scored",
}
_BAD_TIMING = {
    "created_after_audit",
    "before_question",
    "at_or_after_close",
    "after_resolution",
    "after_pm_settlement",
    "after_pm_close",
    "fetched_after_prediction",
    "published_after_prediction",
    "published_after_fetch",
}


def _references(pred: dict, docs: dict, flags: set) -> tuple[list, list]:
    raw = _decode(pred.get("evidence_ids"), list)
    if raw is None or any(type(i) is not int or i <= 0 for i in raw):
        flags.add("invalid_references")
    ids = [i for i in raw or [] if type(i) is int and i > 0]
    if not ids:
        flags.add("no_evidence")
    if len(ids) != len(set(ids)):
        flags.add("duplicate_references")
    issues = []
    for doc_id in ids:
        doc = docs.get(doc_id)
        if doc is None:
            problems = ["dangling"]
        else:
            doc["references"] += 1
            problems = list(doc["flags"])
            if doc["question_id"] != pred["question_id"]:
                problems.append("cross_question")
            for field, issue in (
                ("published_at", "published_after_prediction"),
                ("fetched_at", "fetched_after_prediction"),
            ):
                when = _parse(doc[field])
                if when and when > pred["created_at"]:
                    problems.append(issue)
        if problems:
            flags.update(problems)
            issues.append({"document_id": doc_id, "flags": problems})
    return ids, issues


def _prediction(
    p: dict, q: dict, audit: dict, pm: dict, docs: dict, last: dict, as_of: datetime
) -> dict:
    probability, at, score = p["probability"], p["created_at"], p.get("brier_score")
    arm, raw = p.get("arm"), p.get("raw_probability")
    flags = {"no_cutoff_snapshot", "model_version_unproven", "market_blinding_unproven"}
    if not _prob(probability):
        flags.add("invalid_probability")
    if not _prob(raw):
        flags.add("missing_or_invalid_raw")
    runs = _decode(p.get("model_runs"), dict)
    if not runs:
        flags.add("missing_model_runs")
    elif not all(
        isinstance(values, list) and values and all(_prob(v) for v in values)
        for values in runs.values()
    ):
        flags.add("malformed_model_samples")
    if arm not in _PRODUCTION:
        flags.add("non_production")
    if not q:
        flags.add("orphan_prediction")
    elif at < max(q["opens_at"], q["created_at"]):
        flags.add("before_question")
    if at > as_of:
        flags.add("created_after_audit")
    for boundary, name in (
        (q.get("closes_at"), "at_or_after_close"),
        (q.get("resolved_at"), "after_resolution"),
        (_parse(pm.get("closed_at")), "after_pm_close"),
        (_parse(pm.get("data_resolved_at")), "after_pm_settlement"),
    ):
        if boundary and at >= boundary:
            flags.add(name)
    ids, issues = _references(p, docs, flags)
    if "llm_label" in audit.get("flags", ()):
        flags.add("llm_label")
    if audit.get("grade") == "conflict":
        flags.add("question_conflict")
    outcome = q.get("outcome")
    if score is not None:
        if not _prob(score):
            flags.add("invalid_score")
        if outcome is None:
            flags.add("score_without_outcome")
        elif (
            _prob(probability)
            and _prob(score)
            and abs((probability - int(outcome)) ** 2 - score) > 1e-12
        ):
            flags.add("score_mismatch")
        if audit.get("stored_score_count", 0) > 1:
            flags.add("multiple_scores")
        if arm not in _PRODUCTION:
            flags.add("unexpected_arm_scored")
        if p["id"] != last.get("production"):
            flags.add("not_last_production")
        if "resolved_over_7d_late" in audit.get("flags", ()):
            flags.add("late_archive_scored")
    if flags & (_BAD_SCORE | {"invalid_probability", "orphan_prediction", "question_conflict"}):
        grade = "conflict"
    elif flags & _BAD_TIMING:
        grade = "timing_risk"
    elif flags & {
        "no_evidence",
        "invalid_references",
        "dangling",
        "cross_question",
        "missing_content",
        "missing_publication",
        "missing_fetch_time",
        "missing_url",
    }:
        grade = "incomplete_evidence"
    else:
        grade = "legacy_only"
    return {
        "prediction_id": p["id"],
        "question_id": p["question_id"],
        "arm": arm if arm in (*_PRODUCTION, "experiment") else "unknown",
        "created_at": _iso(at),
        "legacy_probability": probability if _prob(probability) else None,
        "legacy_raw_probability": raw if _prob(raw) else None,
        "model_runs_sha256": _digest(p["model_runs"]) if p.get("model_runs") else None,
        "legacy_brier": score if _prob(score) else None,
        "has_stored_score": score is not None,
        "legacy_calibration_pair": outcome is not None and p["id"] == last.get("all"),
        "evidence_ids": ids,
        "evidence_issues": issues,
        "grade": grade,
        "flags": sorted(flags),
        "question_grade": audit.get("grade"),
        "eligible_v2": False,
    }


def _predictions(
    rows: list, questions: dict, audits: dict, markets: dict, docs: dict, as_of: datetime
) -> list:
    latest = defaultdict(dict)
    for p in sorted(rows, key=lambda r: (r["created_at"], r["id"])):
        qid = p["question_id"]
        if qid in audits:
            audits[qid]["prediction_count"] += 1
            audits[qid]["stored_score_count"] += int(p.get("brier_score") is not None)
        latest[qid]["all"] = p["id"]
        if p.get("arm") in _PRODUCTION:
            latest[qid]["production"] = p["id"]
    result = []
    for p in rows:
        qid = p["question_id"]
        audit = audits.get(qid, {})
        row = _prediction(
            p, questions.get(qid, {}), audit, markets.get(qid, {}), docs, latest[qid], as_of
        )
        result.append(row)
        if audit and set(row["flags"]) & _BAD_SCORE:
            audit["flags"] = sorted(set(audit["flags"]) | {"stored_score_issue"})
    for audit in audits.values():
        if not audit["prediction_count"]:
            audit["flags"] = sorted(set(audit["flags"]) | {"no_prediction"})
        if "stored_score_issue" in audit["flags"]:
            audit["grade"] = "conflict"
    for row in result:
        audit = audits.get(row["question_id"])
        if audit and "stored_score_issue" in audit["flags"]:
            row["question_grade"] = "conflict"
            row["flags"] = sorted(set(row["flags"]) | {"question_conflict"})
            row["grade"] = "conflict"
    return result


def _score_summary(audits: dict, predictions: list) -> dict:
    # 冻结旧分数，既不替旧库补算也不把重新核验的市场结果代入 Brier。
    rows = [r for r in predictions if r["legacy_brier"] is not None]

    def cohort(keep):
        subset = [r for r in rows if keep(r, audits.get(r["question_id"], {}))]
        return {
            "n": len(subset),
            "questions": len({r["question_id"] for r in subset}),
            "brier_mean": math.fsum(r["legacy_brier"] for r in subset) / len(subset)
            if subset
            else None,
        }

    return {
        "scope": "仅旧库存量分数，含污染与时点风险，按预测行计；不可合并到新协议",
        "stored": cohort(lambda r, q: True),
        "public": cohort(
            lambda r, q: q.get("is_public") is True and q.get("legacy_outcome") is not None
        ),
        "private": cohort(
            lambda r, q: q.get("is_public") is False and q.get("legacy_outcome") is not None
        ),
        "llm_labeled": cohort(lambda r, q: "llm_label" in r["flags"]),
        "pm_labeled": cohort(lambda r, q: q.get("origin") == "polymarket"),
        "pm_mismatch": cohort(lambda r, q: q.get("pm_comparison") == "mismatch"),
        "timing_risk": cohort(lambda r, q: bool(set(r["flags"]) & _BAD_TIMING)),
        "score_issue": cohort(lambda r, q: bool(set(r["flags"]) & _BAD_SCORE)),
        "invalid_stored_rows": sum(
            r["has_stored_score"] and r["legacy_brier"] is None for r in predictions
        ),
    }


def _stats(records: list[dict]) -> dict:
    return {
        "grades": dict(Counter(r["grade"] for r in records)),
        "flags": dict(Counter(f for r in records for f in r["flags"])),
    }


def _report(
    db, info: dict, questions: dict, proofs: dict, failed: int, as_of: datetime
) -> tuple[dict, dict]:
    comparisons = {
        i: _compare(q, proofs)
        for i, q in questions.items()
        if q["spec"].get("source") == "polymarket"
    }
    logs = _logs(db, "evolution_log" in info["tables"])
    logic = _logic(questions, proofs)
    links = defaultdict(list)
    for pair in logic:
        for qid in pair["question_ids"]:
            links[qid].append(pair)
    audits = {
        i: _audit_question(q, comparisons.get(i, {}), logs[i], links[i], as_of)
        for i, q in questions.items()
    }
    docs = _evidence(_rows(db, "source_documents"), questions)
    predictions = _predictions(
        _rows(db, "predictions"), questions, audits, comparisons, docs, as_of
    )
    queue = []
    for q in audits.values():
        if q["grade"] == "follow_up":
            task = {
                k: q[k]
                for k in (
                    "question_id",
                    "title",
                    "closes_at",
                    "origin",
                    "market_id",
                    "is_public",
                    "eligible_v2",
                    "flags",
                )
            }
            market_end = comparisons.get(q["question_id"], {}).get("end_at")
            task.update(
                action="review_and_refreeze",
                market_end_at=market_end,
                review_by=_iso(
                    min(_parse(q["closes_at"]), _parse(market_end) or _parse(q["closes_at"]))
                ),
            )
            queue.append(task)
    queue.sort(key=lambda r: (_parse(r["review_by"]), r["question_id"]))
    qrows, documents = list(audits.values()), list(docs.values())
    pm = list(comparisons.values())
    tables = {t: r["rows"] for t, r in info["tables"].items()}
    for table, rows in (
        ("questions", qrows),
        ("predictions", predictions),
        ("source_documents", documents),
    ):
        _require(len(rows) == tables[table], f"{table} 分级结果未逐行对齐")
    blobs = {
        "questions": qrows,
        "predictions": predictions,
        "evidence": documents,
        "pm_comparison": pm,
        "logic": logic,
        "follow_up": queue,
    }
    scores = _score_summary(audits, predictions)
    summary = {
        "protocol": PROTOCOL,
        "as_of": _iso(as_of),
        "source_sha256": info["source_sha256"],
        "eligible_v2": False,
        "v2_scored": 0,
        "v2_training_rows": 0,
        "counts": {
            "questions": len(qrows),
            "predictions": len(predictions),
            "documents": len(documents),
            "resolved": sum(q["outcome"] is not None for q in questions.values()),
            "follow_up": len(queue),
            "legacy_calibration_pairs": sum(p["legacy_calibration_pair"] for p in predictions),
            "llm_calibration_pairs": sum(
                p["legacy_calibration_pair"] and "llm_label" in p["flags"] for p in predictions
            ),
            "dangling_references": sum(
                "dangling" in ref["flags"] for p in predictions for ref in p["evidence_issues"]
            ),
            "unreferenced_documents": sum(d["references"] == 0 for d in documents),
            "logic_pairs": len(logic),
            "logic_conflicts": sum(p["conflict"] for p in logic),
        },
        "archive": {
            "tables": tables,
            "rows": sum(tables.values()),
            "missing": sum(t["missing"] for t in info["tables"].values()),
            "extra": sum(t["extra"] for t in info["tables"].values()),
            "protected_rows": sum(t["protected_rows"] for t in info["tables"].values()),
        },
        "questions": _stats(qrows) | {"basis": dict(Counter(q["basis"] for q in qrows))},
        "predictions": _stats(predictions),
        "evidence": _stats(documents) | {"source": dict(Counter(d["source"] for d in documents))},
        "polymarket": {
            "total": len(pm),
            "failed_requests": failed,
            "status": dict(Counter(m["status"] for m in pm)),
            "comparison": dict(Counter(m["comparison"] for m in pm)),
            "llm_fallback": dict(
                Counter(
                    m["comparison"]
                    for m in pm
                    if audits[m["question_id"]]["basis"] == "llm_fallback"
                )
            ),
        },
        "legacy_scores": scores,
    }
    files = {f"{name}.jsonl": b"".join(map(_json, rows)) for name, rows in blobs.items()}
    files["legacy_scores.json"] = _json(scores)
    return summary, files


def _verify_files(path: Path, files: dict, summary: dict) -> None:
    _require(_read(path / "summary.json") == summary, "摘要与离线重放结果不一致")
    for name, contents in files.items():
        _require(_sha(path / name) == _digest(contents), f"{name} 与离线重放结果不一致")


def read_summary(root: Path = ROOT) -> dict:
    """轻量读取聚合数据并检查内容摘要。需要完整证据校验时使用 audit(verify=True)。"""
    path = root / "legacy" / "summary.json"
    _require(path.stat().st_size <= 64 * 1024, "归档摘要超出上限")
    summary = _read(path)
    _require(
        isinstance(summary, dict)
        and summary.get("protocol") == PROTOCOL
        and summary.get("eligible_v2") is False,
        "不支持的历史数据协议",
    )
    run_id = summary.pop("run_id", None)
    _require(_digest(_json(summary)) == run_id, "历史归档摘要哈希不符")
    return summary | {"run_id": run_id}


def _publish(out: Path, summary: dict, files: dict, verify: bool) -> None:
    summary["files"] = {name: _digest(contents) for name, contents in files.items()}
    summary["run_id"] = _digest(_json(summary))
    run = out / "runs" / summary["run_id"]
    if verify:
        _verify_files(run, files, summary)
        _verify_files(out, files, summary)
        return
    if not run.exists():
        run.parent.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=out, prefix=".build-") as tmp:
            stage = Path(tmp) / "run"
            stage.mkdir()
            for name, contents in files.items():
                (stage / name).write_bytes(contents)
            (stage / "summary.json").write_bytes(_json(summary))
            _verify_files(stage, files, summary)
            _publish_path(stage, run)
    _verify_files(run, files, summary)
    # 已发布的批次只读保留。根目录给旧调用方提供便捷镜像，最后原子切换摘要。
    with TemporaryDirectory(dir=out, prefix=".publish-") as tmp:
        for name, contents in (files | {"summary.json": _json(summary)}).items():
            target = out / name
            if target.is_file() and _sha(target) == _digest(contents):
                continue
            stage_file = Path(tmp) / name
            stage_file.write_bytes(contents)
            _publish_path(stage_file, target, mirror=True)
    _verify_files(out, files, summary)


def audit(
    root: Path = ROOT,
    *,
    as_of: datetime | None = None,
    fetch_pm: bool = False,
    snapshot: str | None = None,
    verify: bool = False,
) -> dict:
    """重建、刷新或离线验证。root 必须含 preflight/foresight.db 与其备份清单。"""
    _require(not (verify and (fetch_pm or as_of or snapshot)), "校验模式禁止刷新或改变重放参数")
    _require(not (fetch_pm and snapshot), "联网与指定历史快照不能同时使用")
    source, fingerprint = _backup(root)
    out = root / "legacy"
    _require(not out.is_symlink() and out.resolve().parent == root.resolve(), "归档目录不能为链接")
    if not verify:
        out.mkdir(exist_ok=True)
    existing = out / "summary.json"
    previous = read_summary(root) if existing.exists() else {}
    if verify:
        _require(previous, "尚未生成审计报告")
    if previous:
        _require(
            previous.get("protocol") == PROTOCOL and previous.get("source_sha256") == fingerprint,
            "原有目录属于其他协议或源，请保留原归档",
        )
    if not fetch_pm and snapshot is None:
        snapshot = previous.get("pm_snapshot")
        if as_of is None and previous:
            as_of = _parse(previous["as_of"])
            _require(as_of, "旧报告缺少可重放的截止时间")
    if as_of is not None:
        as_of = _utc(as_of)
    with duckdb.connect(str(source), read_only=True) as db:
        info = _archive(db, out, fingerprint, verify)
        questions = {q["id"]: q for q in _rows(db, "questions")}
        for q in questions.values():
            q["spec"] = _decode(q.get("resolution_spec"), dict) or {}
        ids = {i for q in questions.values() if (i := _market_id(q["spec"]))}
        if fetch_pm:
            with httpx.Client(timeout=12, trust_env=False) as client:
                snapshot = _capture(out, ids, client)
        proofs, failed = _proofs(out, snapshot, ids)
        now = datetime.now(UTC)
        as_of = as_of or now
        _require(as_of <= now, "不能以未来时间出具审计报告")
        _require(
            all(
                _parse(row[2]) <= as_of
                for index in proofs.values()
                for row in index.values()
                if row
            ),
            "指定截止时间早于官方对照快照，禁止倒填",
        )
        summary, files = _report(db, info, questions, proofs, failed, as_of)
    _require(_sha(source) == fingerprint, "只读审计期间备份发生变化，停止发布")
    summary.update(
        pm_snapshot=snapshot, archive_manifest_sha256=_sha(out / "raw" / "manifest.json")
    )
    if fetch_pm and previous.get("pm_snapshot") and failed:
        raise ValueError(f"官方请求失败 {failed} 批，已保留原报告，新证据快照 {snapshot}")
    _publish(out, summary, files, verify)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--fetch-pm", action="store_true", help="从 Polymarket 官方匿名只读接口获取新快照"
    )
    mode.add_argument("--snapshot", help="按指定快照 SHA-256 重建")
    mode.add_argument("--verify", action="store_true", help="全量离线重放与校验，禁止写文件")
    parser.add_argument("--as-of", help="本次审计截止时点（含时区），不改变旧记录")
    args = parser.parse_args(argv)
    try:
        at = _parse(args.as_of)
        _require(args.as_of is None or at is not None, "截止时间需 ISO 8601 且包含时区")
        report = audit(as_of=at, fetch_pm=args.fetch_pm, snapshot=args.snapshot, verify=args.verify)
    except (ValueError, OSError, KeyError, TypeError, duckdb.Error, httpx.HTTPError) as exc:
        # 原始数据库/网络异常可能包含 URL 或证据片段，不回显外部输入。
        reason = (
            str(exc)
            if type(exc) is ValueError and not _GUARD.search(str(exc))
            else type(exc).__name__
        )
        print(f"历史审计失败：{reason}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return int(report["polymarket"]["failed_requests"] != 0)


if __name__ == "__main__":
    raise SystemExit(main())
