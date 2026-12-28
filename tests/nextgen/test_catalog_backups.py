"""Export a large, multi-version public index without external SQLite temp storage."""

import json
from datetime import timedelta

from test_backup import T, ledger

from predictor.nextgen import backup
from predictor.nextgen.common import dumps
from predictor.nextgen.evidence import EvidenceStore, Source


def test_large_versions_sort_keys_and_restore_identical_metadata_and_order(tmp_path):
    source = ledger(tmp_path / "src")
    source.init()
    expected = []
    store = EvidenceStore(source)
    for i in range(12):
        now = T + timedelta(minutes=i)
        source.clock = lambda now=now: now
        doc = store.collect(
            Source(
                url="https://example.org/edition/" + str(i % 3),
                title="版本公告",
                summary=f"目录编号 {i}",
                source="example.org",
                fetched_at=now,
                trust="official",
                retention="facts",
                content=dumps([i]),
                metadata={"verification": {"references": [f"{i}-{n}" for n in range(32000)]}},
            ),
            structured=True,
        )
        expected.append(doc)
    expected.sort(key=lambda d: (d["version"], d["id"]))
    assert sum(len(d["metadata"]) for d in expected) > 3 * 1024**2
    with source.tx() as t:
        assert t.scalar("PRAGMA temp_store") == 2
        assert t.scalar("PRAGMA query_only") == 1
        assert list(backup._rows(t, "evidence")) == expected
    captured = backup.backup(source, tmp_path / "fixture.zip")
    target = ledger(tmp_path / "restored", now=now)
    assert backup.restore(captured["path"], target, expected_sha256=captured["sha256"])["restored"]
    with target.tx() as t:
        result = list(backup._rows(t, "evidence"))
    assert result == expected
    assert all(
        len(json.loads(d["metadata"])["verification"]["references"]) == 32000 for d in result
    )
