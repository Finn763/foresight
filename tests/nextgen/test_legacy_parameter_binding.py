"""Preserve the exact legacy archive row types in isolated, writable DuckDB copies."""

import json
import random
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import pytest

from predictor.data.storage import Storage


def test_document_identity_and_native_local_clock_round_trip():
    remote = datetime(2026, 12, 27, 23, 59, 51, 777, tzinfo=timezone(timedelta(hours=-3)))
    seen = datetime(2026, 12, 28, 11, 35, 41, 987654)
    with closing(Storage(":memory:")) as db:
        db.create_schema()
        qid = db.add_question("数字与引用不应损失", seen + timedelta(days=1))
        clock = db._conn.execute("SELECT CAST(? AS TIMESTAMP)", [remote]).fetchone()[0]
        data = ("原文", "https://example.org/sample?x=1&y=2", '标题"\n', "1.0\t\\ 发行 🧪")
        first = db.add_document(qid, *data, published_at=remote, fetched_at=seen)
        assert db.add_document(qid, *data, published_at=remote, fetched_at=seen) == first
        assert db._conn.execute(
            "SELECT question_id,source,url,title,content,published_at,fetched_at FROM source_documents"
        ).fetchall() == [(qid, *data, clock, seen)]
        for _ in range(2):
            db.add_document(qid, "测试", "", "", "空链接", published_at=None)
        assert db._conn.execute(
            "SELECT count(*) FROM source_documents WHERE url IS NULL"
        ).fetchone() == (2,)


@pytest.mark.parametrize("raw", [None, 0.0, 0.998, 1e-15, 1.0])
def test_precise_legacy_raw_and_calibrated_probabilities(raw):
    rng = random.Random(4027)
    with closing(Storage(":memory:")) as db:
        db.create_schema()
        qid = db.add_question("隔离旧题", datetime(2027, 1, 31, tzinfo=UTC))
        expected = []
        for p in [0.01, 0.99, rng.random(), rng.random()]:
            runs = {"模型": [p, 0.9999999999999999]}
            pid = db.add_prediction(
                qid,
                p,
                arm="websearch",
                raw_probability=raw,
                model_runs=runs,
                evidence_ids=[4, 7],
            )
            expected.append((pid, qid, p, raw, "[4, 7]", json.dumps(runs), "websearch", None))
        assert (
            db._conn.execute(
                """SELECT id, question_id, probability, raw_probability, evidence_ids, model_runs,
                      arm, arm_group FROM predictions ORDER BY id"""
            ).fetchall()
            == expected
        )
