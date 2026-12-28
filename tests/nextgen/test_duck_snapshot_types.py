"""The column types are set by SQLite migrations, never inferred from untrusted strings."""

import json
import math
import random
import sqlite3
import struct
import sys

import duckdb
import pytest
from test_backup import ledger, seed

from predictor.nextgen import backup
from predictor.nextgen.db import Tx


def test_batches_limit_serialized_bytes_and_rows_separately():
    rows = [{"id": n, "description": "题目 🗞" * (n % 4)} for n in range(23)]
    groups = list(backup._duck_batches(iter(rows), bytes_limit=100, rows_limit=3))
    assert [r for raw in groups for r in json.loads(raw)] == rows
    assert all(len(raw.encode()) <= 100 or len(json.loads(raw)) == 1 for raw in groups)
    assert all(len(json.loads(raw)) <= 3 for raw in groups)
    big = [rows[0], {"description": "汉" * 100}, rows[-1]]
    assert [json.loads(g) for g in backup._duck_batches(big, bytes_limit=100)] == [[r] for r in big]
    assert list(backup._duck_batches([])) == []


def test_batch_preserves_sqlite_types_across_numeric_and_text_boundaries(tmp_path):
    rng = random.Random(23)
    numbers = [sys.float_info.max, sys.float_info.min, 5e-324, 0.0, -0.0, math.nextafter(0.5, 1.0)]
    numbers.extend(rng.random() for _ in range(1050))
    numbers.extend(struct.unpack(">d", rng.randbytes(8))[0] for _ in range(1050))
    texts = [
        None,
        '{"as":"string","size":1}',
        "true",
        "null",
        '"引号"\n大于 > 0.00001',
        "语料😁",
        "[]",
        "001",
    ]
    destination = tmp_path / "audit.duckdb"
    src = sqlite3.connect(":memory:")
    src.row_factory = sqlite3.Row
    try:
        t = Tx(src, False)
        t.execute(
            "CREATE TABLE sample(zzz TEXT, id TEXT, n BIGINT, p DOUBLE PRECISION, flag INTEGER)"
        )
        for i, x in enumerate(numbers):
            if math.isfinite(x):
                t.execute(
                    "INSERT INTO sample VALUES (?,?,?,?,?)",
                    [texts[i % len(texts)], str(i), -(2**63) if i % 2 else 2**63 - 1, x, i % 2],
                )
        config = {"enable_external_access": "false"}
        with duckdb.connect(str(destination), config=config) as out:
            out.execute("CREATE SCHEMA audit")
            backup._duck_copy(out, t, "sample")
        with duckdb.connect(str(destination), read_only=True, config=config) as result:
            original = list(backup._rows(t, "sample"))
            readback = list(backup._duck_rows(result, "sample"))
            assert len(original) > 2048 and readback == original
            assert backup._summary(original) == backup._summary(readback)
    finally:
        src.close()


def test_type_error_rejects_the_whole_batch_instead_of_introducing_nulls(monkeypatch):
    monkeypatch.setattr(backup, "_columns", lambda *_: {"id": "TEXT", "amount": "BIGINT"})
    monkeypatch.setattr(
        backup, "_rows", lambda *_: iter([dict(id="a", amount=3), dict(id="b", amount="invalid")])
    )
    with duckdb.connect(":memory:", config={"enable_external_access": "false"}) as con:
        con.execute("CREATE SCHEMA audit")
        with pytest.raises(duckdb.InvalidInputException):
            backup._duck_copy(con, None, "contract")
        assert con.execute("SELECT COUNT(*) FROM audit.contract").fetchone()[0] == 0


@pytest.mark.parametrize("filename", ["audit", "official", "Comparison", "experiment", "分析 快照"])
def test_manual_analytics_names_still_open_after_publication(tmp_path, filename):
    db = ledger(tmp_path / "ledger")
    db.init()
    seed(db)
    dest = tmp_path / (filename + ".duckdb")
    snapshot = backup.analytics(db, dest)
    with duckdb.connect(
        str(dest), read_only=True, config={"enable_external_access": "false"}
    ) as con:
        name = con.execute("SELECT current_database()").fetchone()[0]
        assert name == filename
        for view, expected in snapshot["views"].items():
            prefix = f'"{name}".' if name.lower() == view.split(".")[0] else ""
            assert con.execute(f"SELECT count(*) FROM {prefix}{view}").fetchone()[0] == expected
        assert (
            con.execute(f'SELECT count(*) FROM "{name}".audit.forecasts').fetchone()[0]
            == snapshot["counts"]["forecasts"]
        )
