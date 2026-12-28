"""只用 test_legacy 的临时旧库、模拟市场响应及其离线审计投影。"""

import json
from pathlib import Path

import pytest
import test_legacy as fixtures

from predictor.nextgen import carry, legacy, legacy_case
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger

home = fixtures.root


def _watch(home, report, qid):
    def row(name):
        return next((r for r in fixtures.read_lines(home, name) if r["question_id"] == qid), {})

    return carry._entry(
        row("questions"), row("pm_comparison"), row("follow_up"), report, iso(report["as_of"])
    )


@pytest.fixture
def archive(home):
    report = legacy.audit(home, snapshot=fixtures._capture(home))
    return home, report, _watch(home, report, 1)


def test_conflict_is_pinned_to_one_run_and_never_scored_against_market(archive, monkeypatch):
    home, report, watch = archive
    run = home / "legacy" / "runs" / report["run_id"]
    # 根目录镜像已更新，同一来源的后续报告不能覆盖导入时的证据。
    newer = legacy.audit(home, snapshot=fixtures._capture(home, fail=True))
    assert newer["run_id"] != report["run_id"]
    original = watch.copy()
    before = {p: (p.stat().st_mtime_ns, legacy._sha(p)) for p in run.iterdir()}
    real_open = Path.open

    def read_projection(path, mode="r", *args, **kwargs):
        assert path in before and mode in ("r", "rb")
        return real_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", read_projection)
        patch.setattr(legacy.duckdb, "connect", lambda *a, **kw: pytest.fail("连接数据库"))
        patch.setattr(legacy.httpx.Client, "send", lambda *a, **kw: pytest.fail("联网"))
        result = legacy_case.describe(home, watch)
    assert watch == original
    assert before == {p: (p.stat().st_mtime_ns, legacy._sha(p)) for p in run.iterdir()}
    assert result["available"] is True
    assert result["eligible_v2"] is result["v2_label_eligible"] is False
    assert result["v2_scored"] == result["v2_training_rows"] == 0
    assert result["question_id"] == 1 and result["run_id"] == report["run_id"]
    assert result["source_sha256"] == report["source_sha256"]
    assert result["basis"] == "llm_fallback" and result["legacy_outcome"] is True
    assert {"llm_label", "pm_mismatch", "legacy_price_parser_risk"} <= set(result["flags"])
    pm = result["polymarket"]
    assert pm["status"] == "corroborated" and pm["comparison"] == "mismatch"
    assert pm["market_id"] == "123" and pm["condition_id"] == fixtures.CID
    assert pm["market_outcome"] is False and pm["transaction_hash"] == fixtures.TX
    assert pm["gamma_sha256"] == json.loads(watch["metadata"])["gamma_sha256"]
    assert pm["data_sha256"] == json.loads(watch["metadata"])["data_sha256"]
    times = [event["at"] for event in result["timeline"]]
    assert times == sorted(times)
    events = {event["kind"]: event["at"] for event in result["timeline"]}
    assert events["pm_settled"] == "2025-01-01T23:59:00.000000Z"
    assert events["legacy_resolved"] == "2025-01-03T01:00:00.000000Z"
    assert events["audit"] == iso(report["as_of"])
    scores = result["scores"]
    assert scores["prediction_count"] == 2 and scores["stored_score_count"] == 1
    first, second = scores["samples"]
    assert first["prediction_id"] == 1 and first["legacy_probability"] == 0.7
    assert first["legacy_brier"] == 0.09 and first["recomputed_brier"] == pytest.approx(0.09)
    assert first["check"] == "match" and first["absolute_error"] < 1e-12
    assert "after_pm_settlement" in first["flags"]
    assert second["check"] == "no_stored_score" and second["recomputed_brier"] is None
    payload = dumps(result)
    for forbidden in (
        "旧题",
        "https:",
        "resolution_logs",
        "model_runs",
        "raw_probability",
        "evidence_ids",
        "reason=",
        '"reason"',
        "title",
        "metadata",
        "legacy/",
        "preflight",
    ):
        assert forbidden not in payload


def test_non_market_old_score_discrepancy_and_unverified_market(home):
    report = legacy.audit(home, as_of=fixtures.AS_OF)
    result = legacy_case.describe(home, _watch(home, report, 5))
    assert result["available"] is True and result["polymarket"] is None
    assert result["basis"] == "llm" and result["legacy_outcome"] is False
    assert "stored_score_issue" in result["flags"]
    scores = result["scores"]
    assert scores["mismatch_count"] == scores["stored_score_count"] == 1
    (sample,) = scores["samples"]
    assert sample["check"] == "mismatch" and "score_mismatch" in sample["flags"]
    assert sample["legacy_brier"] == 0.09
    assert sample["recomputed_brier"] == pytest.approx(0.49)
    assert sample["absolute_error"] == pytest.approx(0.40)
    other = legacy_case.describe(home, _watch(home, report, 1))
    assert other["polymarket"]["comparison"] == "unverified"
    assert other["polymarket"]["market_outcome"] is None
    assert "pm_settled" not in {event["kind"] for event in other["timeline"]}


def _unavailable(result):
    assert result["available"] is False
    assert result["reason"] in {"archive_missing", "archive_invalid", "watch_invalid"}
    assert result["eligible_v2"] is result["v2_label_eligible"] is False
    assert result["v2_scored"] == result["v2_training_rows"] == 0
    assert result["timeline"] == []
    assert set(result) <= {
        "available",
        "reason",
        "protocol",
        "eligibility",
        "eligible_v2",
        "v2_label_eligible",
        "v2_scored",
        "v2_training_rows",
        "timeline",
    }


def test_absent_run_and_mismatched_watch_never_fall_back_to_the_mirror(archive):
    home, report, watch = archive
    meta = json.loads(watch["metadata"])
    missing = legacy_case.describe(home / "absent", watch)
    _unavailable(missing)
    assert missing["reason"] == "archive_missing" and not (home / "absent").exists()
    for patch in (
        {"id": "legacy-3"},
        {"original_id": "3"},
        {"original_id": "01"},
        {"origin": "another"},
        {"eligibility": "eligible"},
        {"metadata": "{"},
        {"metadata": meta},
        {"metadata": "[]"},
        {"metadata": '{"run_id":"ambiguous",' + watch["metadata"][1:]},
    ):
        _unavailable(legacy_case.describe(home, watch | patch))
    for key, bad in (
        ("run_id", "../outside"),
        ("run_id", "f" * 64),
        ("source_sha256", "a" * 64),
        ("market_id", "124"),
        ("condition_id", fixtures.TX),
        ("gamma_sha256", "b" * 64),
        ("eligible_v2", 0),
        ("comparison", "match"),
        ("basis", "llm"),
        ("is_public", True),
        ("as_of", "2020-01-01T00:00:00Z"),
    ):
        _unavailable(legacy_case.describe(home, watch | {"metadata": dumps(meta | {key: bad})}))
    run = home / "legacy" / "runs" / report["run_id"]
    # 只在独立临时目录中模拟丢失摘要，根镜像完好。
    (run / "summary.json").rename(run / "absent.json")
    _unavailable(legacy_case.describe(home, watch))


def test_every_signed_file_is_checked_even_after_a_successful_read(archive):
    home, report, watch = archive
    run = home / "legacy" / "runs" / report["run_id"]
    for name in ("summary.json", *report["files"]):
        assert legacy_case.describe(home, watch)["available"] is True
        path = run / name
        data = path.read_bytes()
        path.write_bytes(
            legacy._json(report | {"v2_scored": 1}) if name == "summary.json" else data + b" "
        )
        _unavailable(legacy_case.describe(home, watch))
        path.write_bytes(data)


def test_summary_hash_and_directory_identity_are_independently_required(archive):
    home, report, watch = archive
    summary = home / "legacy" / "runs" / report["run_id"] / "summary.json"
    # 改一个本题不展示、也不影响隔离规则的字段，仍须发现批次摘要失效。
    altered = report | {"archive_manifest_sha256": "a" * 64}
    summary.write_bytes(legacy._json(altered))
    _unavailable(legacy_case.describe(home, watch))
    altered.pop("run_id")
    altered["run_id"] = legacy._digest(legacy._json(altered))
    summary.write_bytes(legacy._json(altered))
    assert altered["run_id"] != report["run_id"]
    _unavailable(legacy_case.describe(home, watch))


def test_unsafe_locations_are_rejected_before_opening_any_file(archive, monkeypatch):
    home, _, watch = archive
    monkeypatch.setattr(Path, "open", lambda *a, **kw: pytest.fail("不应读取跳转目录"))
    monkeypatch.setattr(Path, "is_junction", lambda path: path == home / "legacy" / "runs")
    _unavailable(legacy_case.describe(home, watch))
    _unavailable(legacy_case.describe(home, watch | {"metadata": dumps({"run_id": "../x"})}))


def test_no_backfill_and_bounded_samples_prioritize_bad_scores(home):
    source = home / "preflight" / "foresight.db"
    with legacy.duckdb.connect(str(source)) as db:
        db.execute("""
            UPDATE predictions SET brier_score=0.15 WHERE id IN (3,4);
            UPDATE predictions SET brier_score=1.2 WHERE id=2;
            INSERT INTO predictions
            SELECT n, 1, 0.75, 0.9, 'websearch', NULL, '2025-01-02 12:00:00', NULL, '[]'
            FROM range(10, 40) t(n);
        """)
    fixtures._manifest(source)
    report = legacy.audit(home, as_of=fixtures.AS_OF)
    scores = legacy_case.describe(home, _watch(home, report, 1))["scores"]
    assert scores["prediction_count"] == 32 and scores["stored_score_count"] == 2
    assert scores["uncheckable_count"] == 1 and scores["truncated"] is True
    assert len(scores["samples"]) <= 5
    samples = {r["prediction_id"]: r for r in scores["samples"]}
    assert {1, 2} <= samples.keys()
    assert samples[2]["check"] == "invalid_score" and samples[2]["legacy_brier"] is None
    assert samples[2]["absolute_error"] is None
    for qid, reason in ((2, "missing_outcome"), (4, "invalid_probability")):
        case = legacy_case.describe(home, _watch(home, report, qid))
        (row,) = case["scores"]["samples"]
        assert row["check"] == reason
        assert row["recomputed_brier"] is row["absolute_error"] is None
    empty = legacy_case.describe(home, _watch(home, report, 3))
    assert empty["scores"]["samples"] == [] and empty["legacy_outcome"] is None


def _republish(archive, patches):
    """仅重制合成投影及其文件摘要，让测试越过外层哈希检查。"""
    home, report, watch = archive
    path = home / "legacy" / "runs" / report["run_id"]
    files = {k: (path / k).read_bytes() for k in report["files"]}
    for table, patch in patches.items():
        name = table + ".jsonl"
        rows = [json.loads(line) for line in files[name].splitlines()]
        target = next(r for r in rows if r["question_id"] == int(watch["original_id"]))
        target.update(patch)
        files[name] = b"".join(map(legacy._json, rows))
    new = report.copy()
    new.pop("run_id")
    legacy._publish(home / "legacy", new, files, False)
    return watch | {"metadata": dumps(json.loads(watch["metadata"]) | {"run_id": new["run_id"]})}


def test_consistent_digests_do_not_override_cross_record_checks(archive):
    home, _, _ = archive
    outcomes = []
    for table, patch in (
        ("pm_comparison", {"market_id": "124"}),
        ("pm_comparison", {"question_id": 3}),
        ("pm_comparison", {"market_outcome": 0}),
        ("pm_comparison", {"data_outcome": True}),
        ("pm_comparison", {"legacy_outcome": False}),
        ("pm_comparison", {"data_received_at": "2024-01-01T00:00:00Z"}),
        ("pm_comparison", {"data_resolved_at": "2025-01-01T00:00:00"}),
        ("pm_comparison", {"transaction_hash": None, "resolved_block": 0}),
        ("pm_comparison", {"clob_outcome": True}),
        ("questions", {"eligible_v2": True}),
        ("questions", {"legacy_outcome": 1}),
        ("questions", {"stored_score_count": True}),
        ("predictions", {"prediction_id": 2}),
        ("predictions", {"question_id": 3}),
        ("predictions", {"eligible_v2": True}),
        ("predictions", {"legacy_probability": True}),
        ("predictions", {"created_at": "2025-01-01"}),
        ("predictions", {"arm": "not-an-arm"}),
    ):
        changed = _republish(archive, {table: patch})
        outcomes.append((table, tuple(patch), legacy_case.describe(home, changed)))
    assert not [(table, keys) for table, keys, result in outcomes if result["available"]]
    for _, _, result in outcomes:
        _unavailable(result)


def test_resealed_free_text_is_never_copied_from_any_input(archive):
    home, _, watch = archive
    marker = "合成题面 https://example.invalid/opaque"
    flags = [*json.loads(watch["metadata"])["flags"], marker]
    other = _republish(
        archive,
        {
            "questions": {"title": marker, "flags": flags, "resolution_logs": [{"detail": marker}]},
            "pm_comparison": {"url": marker, "description": marker},
            "predictions": {
                "model_runs": marker,
                "flags": [marker],
                "legacy_raw_probability": marker,
            },
        },
    )
    meta = json.loads(other["metadata"]) | {"flags": flags, "reason": marker}
    result = legacy_case.describe(home, other | {"title": marker, "metadata": dumps(meta)})
    assert result["available"] is True and "pm_mismatch" in result["flags"]
    assert "opaque" not in dumps(result) and "合成题面" not in dumps(result)


def test_unverified_or_non_market_flags_cannot_claim_a_confirmed_mismatch(home):
    report = legacy.audit(home, as_of=fixtures.AS_OF)
    for qid in (1, 5):
        watch = _watch(home, report, qid)
        meta = json.loads(watch["metadata"])
        flags = [*meta["flags"], "pm_mismatch"]
        changed = _republish((home, report, watch), {"questions": {"flags": flags}})
        meta = json.loads(changed["metadata"]) | {"flags": flags}
        _unavailable(legacy_case.describe(home, changed | {"metadata": dumps(meta)}))


def test_real_import_row_is_read_only_and_unresolved_label_stays_missing(archive, monkeypatch):
    home, report, _ = archive
    # 强制使用临时 SQLite，跳过配置文件和本机连接信息查找。
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    db = Ledger(Config.model_construct(home=home, offline=True))
    db.init()
    assert carry.import_watchlist(db)["run_id"] == report["run_id"]
    before = db.integrity()
    with db.tx() as tx:
        watch = tx.one("SELECT * FROM watchlist WHERE id='legacy-3'")
    result = legacy_case.describe(home, watch)
    assert result["available"] is True and result["legacy_outcome"] is None
    assert result["polymarket"]["comparison"] == "previously_unresolved"
    assert result["polymarket"]["market_outcome"] is False
    assert result["scores"]["stored_score_count"] == 0
    assert before == db.integrity()
    assert before["scores"] == before["resolutions"] == before["forecasts"] == 0
