"""合成库只在 pytest 独立目录创建，不连接本机预测库或外网。"""

import json
import sys
from datetime import UTC, datetime, timedelta

import duckdb
import httpx
import pytest

from predictor.nextgen import legacy as L

AS_OF = datetime(2025, 1, 4, tzinfo=UTC)
CID = "0x" + "1" * 64
QID = "0x" + "2" * 64
TX = "0x" + "3" * 64


def _manifest(source):
    rows = [{"file": source.name, "sha256": L._sha(source).upper(), "bytes": source.stat().st_size}]
    (source.parent / "manifest.json").write_text(json.dumps(rows), encoding="utf-8-sig")


@pytest.fixture
def root(tmp_path):
    preflight = tmp_path / "preflight"
    preflight.mkdir()
    source = preflight / "foresight.db"
    with duckdb.connect(str(source)) as db:
        db.execute("""
        CREATE TABLE questions(id INTEGER, title VARCHAR,
            opens_at TIMESTAMP DEFAULT '2025-01-01 08:00:00', closes_at TIMESTAMP,
            outcome BOOLEAN, resolved_at TIMESTAMP, resolution_source VARCHAR,
            is_public BOOLEAN DEFAULT false, created_at TIMESTAMP DEFAULT '2025-01-01 08:00:00',
            resolution_class VARCHAR DEFAULT 'B', resolution_spec JSON);
        INSERT INTO questions(id, title, closes_at, outcome, resolved_at, resolution_source, resolution_spec)
        VALUES (1, '旧题', '2025-01-03 08:00:00', true, '2025-01-03 09:00:00',
                'llm fallback (llm_websearch)', '{"source":"polymarket","market_id":"123"}'),
               (2, '新题候选', '2035-01-01 08:00:00', null, null, null, '{"class":"B"}'),
               (3, '旧时间仍未来', '2035-01-01 08:00:00', null, null, null,
                '{"source":"polymarket","market_id":"123"}'),
               (4, '已过期', '2025-01-04 08:00:00', null, null, null, null),
               (5, '旧标签', '2025-01-03 08:00:00', false, '2025-01-03 09:00:00',
                'llm_websearch', '{"class":"B"}');
        UPDATE questions SET is_public=true WHERE id=5;
        CREATE TABLE predictions(id INTEGER, question_id INTEGER, probability DOUBLE, raw_probability DOUBLE,
            arm VARCHAR, brier_score DOUBLE, created_at TIMESTAMP, model_runs JSON, evidence_ids JSON);
        INSERT INTO predictions VALUES
            (1, 1, 0.7, 0.8, 'websearch', 0.09, '2025-01-02 08:00:00', '{"a":[0.8]}', '[11,12,12,999]'),
            (2, 1, 0.5, null, 'experiment', null, '2025-01-02 08:10:00', null, '[true,"12",-7]'),
            (3, 2, 0.25, 0.3, 'websearch', null, '2025-01-03 10:00:00', '{"b":[0.3]}', '[12]'),
            (4, 4, 'nan', null, 'websearch', null, '2025-01-04 08:00:00', null, '{}'),
            (5, 5, 0.7, 0.7, 'baseline', 0.09, '2025-01-02 08:00:00', '{}', '[]'),
            (6, 99, 0, 0, 'experiment', 1, '2025-01-02 08:00:00', null, '[]');
        CREATE TABLE source_documents(id INTEGER,question_id INTEGER,url VARCHAR,
            content VARCHAR,published_at TIMESTAMP,fetched_at TIMESTAMP);
        INSERT INTO source_documents VALUES
            (11,1,'https://polymarket.com/event/old','',null,'2025-01-02 09:00:00'),
            (12,2,'https://example.org/12','内容','2025-01-02 12:00:00','2025-01-02 13:00:00'),
            (13,2,null,null,null,null);
        CREATE TABLE evolution_log(id INTEGER, event_type VARCHAR, detail VARCHAR);
        INSERT INTO evolution_log VALUES
            (1,'resolution_ok', '{"qid":5,"citations":["https://example.org/123"]}'),
            (2,'resolution_ok', 'damaged');
        CREATE TABLE other(n INTEGER, note VARCHAR);
        INSERT INTO other VALUES (1, '一样'), (1, '一样'), (2, null);
        CREATE TABLE empty_table(n INTEGER);
        """)
    _manifest(source)
    return tmp_path


def read_lines(root, name):
    path = root / "legacy" / (name + ".jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _market():
    return {
        "id": "123",
        "conditionId": CID,
        "questionID": QID,
        "closed": True,
        "acceptingOrders": False,
        "closedTime": "2025-01-01 23:59:00+00",
        "endDate": "2025-01-03T00:00:00Z",
        "umaResolutionStatus": "resolved",
        "outcomes": '["No","Yes"]',
        "outcomePrices": '["1","0"]',
    }


def _data():
    return {
        "condition_id": CID,
        "question_id": QID,
        "status": "resolved",
        "price": "0",
        "resolved_at": "2025-01-01T23:59:00Z",
        "transaction_hash": TX,
    }


def _capture(root, *, fail=False):
    urls = []

    def handle(request):
        urls.append(str(request.url))
        assert request.method == "GET"
        if request.url.host == "gamma-api.polymarket.com":
            assert request.url.params.get_list("id") == ["123"]
            if fail:
                return httpx.Response(400)
            return httpx.Response(200, json=[_market()])
        assert request.url.host == "data-api.polymarket.com"
        assert request.url.params["condition"] == CID
        return httpx.Response(200, json={"data": [_data()]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        out = root / "legacy"
        out.mkdir(exist_ok=True)
        key = L._capture(out, {"123"}, client)
    assert len(urls) == (1 if fail else 2)
    return key


def test_replay_exact_archive_utc_grading_and_idempotence(root, monkeypatch):
    source = root / "preflight" / "foresight.db"
    original = L._sha(source)
    connect = duckdb.connect

    def readonly(path, **kwargs):
        assert path == ":memory:" or (path == str(source) and kwargs == {"read_only": True})
        return connect(path, **kwargs)

    monkeypatch.setattr(duckdb, "connect", readonly)
    monkeypatch.setattr(httpx.Client, "get", lambda *a, **kw: pytest.fail("离线模式访问网络"))
    summary = L.audit(root, as_of=AS_OF)
    assert summary["archive"]["tables"] == {
        "other": 3,
        "empty_table": 0,
        "predictions": 6,
        "questions": 5,
        "source_documents": 3,
        "evolution_log": 2,
    }
    assert summary["archive"]["missing"] == summary["archive"]["extra"] == 0
    assert summary["counts"]["dangling_references"] == 1
    assert summary["v2_scored"] == summary["v2_training_rows"] == 0
    assert summary["legacy_scores"]["public"]["brier_mean"] == pytest.approx(0.09)
    assert summary["legacy_scores"]["public"]["n"] == 1
    assert summary["legacy_scores"]["stored"]["n"] == 3
    questions = read_lines(root, "questions")
    assert questions[0]["opens_at"] == "2025-01-01T00:00:00Z"
    assert "llm_label" in questions[0]["flags"] and "no_logged_citations" in questions[0]["flags"]
    assert questions[3]["grade"] == "overdue"
    assert questions[4]["resolution_logs"][0]["citation_count"] == 1
    rows = read_lines(root, "predictions")
    assert {
        "dangling",
        "cross_question",
        "fetched_after_prediction",
        "market_url",
        "duplicate_references",
        "published_after_prediction",
    } <= set(rows[0]["flags"])
    assert "invalid_references" in rows[1]["flags"]
    assert rows[1]["legacy_calibration_pair"] and not rows[0]["legacy_calibration_pair"]
    assert {"invalid_probability", "at_or_after_close"} <= set(rows[3]["flags"])
    assert rows[3]["legacy_probability"] is None
    assert "score_mismatch" in rows[4]["flags"]
    assert {"orphan_prediction", "score_without_outcome"} <= set(rows[5]["flags"])
    assert all(not r["eligible_v2"] for r in rows + questions + read_lines(root, "evidence"))
    with L.open_archive(root) as db:
        assert db.execute("SELECT count(*) FROM other WHERE note='一样'").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM empty_table").fetchone() == (0,)
    assert L.audit(root, verify=True) == L.audit(root) == summary
    assert original == L._sha(source)
    assert len(list((root / "legacy" / "runs").iterdir())) == 1


def test_pm_comparison_no_truth_import_no_score_rewrite_or_future_leak(root):
    key = _capture(root)
    report = L.audit(root, snapshot=key)
    assert report["polymarket"]["comparison"] == {"mismatch": 1, "previously_unresolved": 1}
    assert report["counts"]["follow_up"] == 1
    tasks = read_lines(root, "follow_up")
    assert tasks[0]["question_id"] == 2
    assert not any(k in tasks[0] for k in ("legacy_brier", "legacy_probability", "legacy_outcome"))
    old, _, future, *_ = read_lines(root, "questions")
    assert old["legacy_outcome"] is True and old["grade"] == "conflict"
    assert future["legacy_outcome"] is None and future["grade"] == "externally_resolved"
    assert "after_pm_settlement" in read_lines(root, "predictions")[0]["flags"]
    comparison = read_lines(root, "pm_comparison")[0]
    assert comparison["prices_were_string"] and comparison["market_outcome"] is False
    assert comparison["transaction_hash"] == TX
    assert report["legacy_scores"]["pm_mismatch"]["brier_mean"] == pytest.approx(0.09)
    assert L.audit(root, verify=True) == report
    with pytest.raises(ValueError, match="早于官方"):
        L.audit(root, snapshot=key, as_of=AS_OF)
    proof = root / "legacy" / "official" / key / (comparison["gamma_sha256"] + ".json")
    proof.write_bytes(b"[]")
    with pytest.raises(ValueError, match="响应哈希"):
        L.audit(root, verify=True)


def test_missing_official_evidence_is_not_truth(root):
    report = L.audit(root, snapshot=_capture(root, fail=True))
    assert report["polymarket"]["failed_requests"] == 1
    assert report["polymarket"]["comparison"] == {"unverified": 2}
    assert all(m["market_outcome"] is None for m in read_lines(root, "pm_comparison"))


def test_preflight_and_as_of_rejections(root):
    with pytest.raises(ValueError, match="时区"):
        L.audit(root, as_of=AS_OF.replace(tzinfo=None))
    with pytest.raises(ValueError, match="校验模式"):
        L.audit(root, verify=True, fetch_pm=True)
    (root / "preflight" / "manifest.json").write_text("[]")
    with pytest.raises(ValueError, match="清单"):
        L.audit(root)
    assert not (root / "legacy" / "raw").exists()


def test_detect_same_count_row_substitution_even_if_hash_changed(root):
    L.audit(root, as_of=AS_OF)
    raw = root / "legacy" / "raw"
    parquet = raw / "other.parquet"
    with duckdb.connect(":memory:") as db:
        db.execute(
            """COPY (SELECT * FROM (VALUES (1,'一样'),(2,NULL),(2,NULL)) v(n,note))
                      TO ? (FORMAT PARQUET)""",
            [str(parquet)],
        )
    with pytest.raises(ValueError, match="哈希"):
        L.audit(root, verify=True)
    manifest = L._read(raw / "manifest.json")
    manifest["tables"]["other"]["sha256"] = L._sha(parquet)
    (raw / "manifest.json").write_bytes(L._json(manifest))
    with pytest.raises(ValueError, match="完整行对账"):
        L.audit(root, verify=True)


def test_publish_verification_and_interrupted_mirror(root):
    before = L.audit(root, as_of=AS_OF)
    damaged = root / "legacy" / "predictions.jsonl"
    damaged.write_text("[]")
    with pytest.raises(ValueError, match="离线重放"):
        L.audit(root, verify=True)
    assert L.audit(root) == before
    after = L.audit(root, as_of=AS_OF + timedelta(hours=1))
    assert after["run_id"] != before["run_id"]
    assert L._read(root / "legacy" / "runs" / before["run_id"] / "summary.json") == before


@pytest.mark.parametrize("code", [5, 32, 33])
@pytest.mark.parametrize("mirror", [False, True])
def test_atomic_publication_retries_only_a_short_sharing_conflict(
    tmp_path, monkeypatch, code, mirror
):
    source, target = tmp_path / "staged", tmp_path / "target"
    source.write_bytes(b"new")
    if mirror:
        target.write_bytes(b"previous")
    name = "replace" if mirror else "rename"
    real = getattr(type(source), name)
    attempts = []
    delays = []

    def busy(path, destination):
        attempts.append(path)
        if len(attempts) < 3:
            assert path.read_bytes() == b"new"
            if mirror:
                assert destination.read_bytes() == b"previous"
            error = PermissionError("sharing conflict")
            error.winerror = code
            raise error
        real(path, destination)

    monkeypatch.setattr(type(source), name, busy)
    monkeypatch.setattr(L.time, "sleep", delays.append)
    L._publish_path(source, target, mirror=mirror)
    assert len(attempts) == 3 and delays == [0.025, 0.05]
    assert target.read_bytes() == b"new"


def test_publication_gives_up_without_mutating_an_existing_copy(tmp_path, monkeypatch):
    source, target = tmp_path / "staged", tmp_path / "committed"
    source.write_text("new")
    target.write_text("previous")
    delays = []

    def denied(*args):
        error = PermissionError("held")
        error.winerror = 5
        raise error

    monkeypatch.setattr(type(source), "replace", denied)
    monkeypatch.setattr(L.time, "sleep", delays.append)
    with pytest.raises(PermissionError):
        L._publish_path(source, target, mirror=True)
    assert len(delays) == 5 and sum(delays) < 1.0
    with pytest.raises(FileExistsError):
        L._publish_path(source, target)
    assert source.read_text() == "new" and target.read_text() == "previous"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 用户级 DPAPI")
def test_sensitive_fields_round_trip_without_plaintext(root):
    source = root / "preflight" / "foresight.db"
    sample = "https://example.invalid/?access-token=synthetic"
    with duckdb.connect(str(source)) as db:
        db.execute("UPDATE source_documents SET url=? WHERE id=11", [sample])
        db.execute(
            "UPDATE questions SET title=?, resolution_spec=? WHERE id=2",
            [sample, json.dumps({"url": sample})],
        )
    _manifest(source)
    summary = L.audit(root, as_of=AS_OF)
    assert summary["archive"]["protected_rows"] == 2
    assert read_lines(root, "questions")[1]["title"] == "[受保护题面]"
    with duckdb.connect(":memory:") as db:
        file = str(root / "legacy" / "raw" / "source_documents.parquet")
        stored = db.execute("SELECT url FROM read_parquet(?) WHERE id=11", [file]).fetchone()[0]
        assert stored.startswith(L._PREFIX) and sample not in stored
    with L.open_archive(root) as db:
        assert db.execute("SELECT url FROM source_documents WHERE id=11").fetchone()[0] == sample
        assert (
            db.execute("SELECT resolution_spec->>'url' FROM questions WHERE id=2").fetchone()[0]
            == sample
        )


@pytest.mark.parametrize(
    ("labels", "prices", "expected"),
    [
        ('["Yes","No"]', '["0","1"]', False),
        ('["No","Yes"]', '["0","1"]', True),
        (["yes", "NO"], [1.0, 0], True),
        (["No", "Yes"], [1.0, 0.0], False),
        (["Yes", "No"], ["0.5", "0.5"], None),
        (["Yes", "No"], [True, False], None),
        (["Yes", "No"], [0.9999, 0.0001], None),
        (["Yes", "No"], ["NaN", "Infinity"], None),
        (["Yes", "No"], [1, 1], None),
        (["Yes", "Yes"], [1, 0], None),
        (["Down", "Up"], [1, 0], None),
        (None, [1, 0], None),
        ('["Yes","No"]', "[0,", None),
        (["Yes", "No"], {"0": 0, "1": 1}, None),
    ],
)
def test_prices_require_two_named_exact_winners(labels, prices, expected):
    assert L._winner(labels, prices) is expected


def compare(gamma=None, data=None, clob=None):
    at = "2025-01-03T02:00:00Z"
    proofs = {
        L.GAMMA: {"123": (_market() | (gamma or {}), "a" * 64, at)},
        L.RESOLUTIONS: {CID: (_data() | (data or {}), "b" * 64, at)},
        L.CLOB: {CID: (clob, "c" * 64, at)} if clob else {},
    }
    q = {
        "id": 1,
        "spec": {"source": "polymarket", "market_id": "123"},
        "outcome": False,
        "closes_at": AS_OF,
    }
    return L._compare(q, proofs)


@pytest.mark.parametrize(
    ("gamma", "data", "status"),
    [
        ({"closed": False}, {"status": "posed"}, "pending"),
        ({"closed": "true"}, {}, "state_disagreement"),
        ({"umaResolutionStatus": "disputed"}, {}, "incomplete_finality"),
        ({"acceptingOrders": True}, {}, "incomplete_finality"),
        ({"closedTime": "2025-01-04 01:00:00"}, {}, "incomplete_finality"),
        ({"closedTime": "2025-01-04T00:00:00Z"}, {}, "incomplete_finality"),
        ({"outcomePrices": "[0.5,0.5]"}, {}, "ambiguous_payout"),
        ({}, {"price": "1000000000000000000"}, "payout_disagreement"),
        ({}, {"question_id": TX}, "ambiguous_payout"),
        ({}, {"extended_review": True}, "ambiguous_payout"),
        ({}, {"transaction_hash": None}, "incomplete_finality"),
        ({}, {"price": None, "payouts": [500000, 500000]}, "ambiguous_payout"),
        ({}, {"price": "0", "payouts": [0, 1000000]}, "ambiguous_payout"),
        ({"questionID": None}, {"price": None, "payouts": [1000000, 0]}, "clob_missing"),
    ],
)
def test_never_resolve_from_single_quote_or_ambiguous_state(gamma, data, status):
    row = compare(gamma, data)
    assert row["status"] == status
    assert row["market_outcome"] is None
    assert row["comparison"] == "unverified"


def test_neg_risk_request_and_new_payout_format_are_cross_checked():
    assert (
        compare({"negRisk": True, "questionID": CID, "negRiskRequestID": QID})["comparison"]
        == "match"
    )
    gamma = {"questionID": None, "umaResolutionStatus": None}
    data = {"price": None, "payouts": [1000000, 0], "transaction_hash": None, "resolved_block": 135}
    clob = {
        "closed": True,
        "condition_id": CID,
        "tokens": [{"outcome": "Yes", "winner": False}, {"outcome": "No", "winner": True}],
    }
    assert compare(gamma, data, clob)["comparison"] == "match"
    clob["tokens"][1]["winner"] = False
    assert compare(gamma, data, clob)["status"] == "clob_disagreement"


def test_logic_partitions_windows_and_unrelated_assets():
    def question(title, value, outcome, days, asset="gold"):
        return {
            "title": title,
            "outcome": outcome,
            "opens_at": AS_OF,
            "closes_at": AS_OF + timedelta(days=days),
            "spec": {"condition": "gt_threshold", "instrument": asset, "value": value},
        }

    q = {
        1: question("严格小窗", 100, True, 5),
        2: question("宽松大窗", 90, False, 7),
        3: question("同值不同标的", 90, False, 7, "btc"),
        4: question("未决", 80, None, 9),
    }
    pairs = L._logic(q, {L.GAMMA: {}})
    assert [row["question_ids"] for row in pairs if row["conflict"]] == [[1, 2]]
    assert all(3 not in row["question_ids"] for row in pairs)
    assert all(not row["both_labeled"] for row in pairs if 4 in row["question_ids"])


def test_logic_detects_non_overlapping_payout_bounds_and_exclusivity():
    markets = {}
    questions = {}
    for i, (suffix, outcome) in enumerate(
        [("at-least-400m", False), ("at-least-505m", True), ("less-than-400m", True)], 1
    ):
        spec = {
            "source": "polymarket",
            "market_id": str(i),
            "slug": "example-opening-be-" + suffix,
            "resolution_criteria": "same rule",
        }
        questions[i] = {"title": suffix, "spec": spec, "closes_at": AS_OF, "outcome": outcome}
        markets[str(i)] = ({"negRisk": True, "events": [{"negRiskMarketID": CID}]}, None, None)
    pairs = L._logic(questions, {L.GAMMA: markets})
    assert {(row["rule"], tuple(row["question_ids"])) for row in pairs if row["conflict"]} == {
        ("scalar_bounds", (1, 2)),
        ("scalar_bounds", (2, 3)),
        ("mutually_exclusive", (2, 3)),
    }


def test_official_retry_rate_limit_no_arbitrary_url(tmp_path, monkeypatch):
    tries = []

    def handle(request):
        tries.append(str(request.url))
        if len(tries) == 1:
            raise httpx.ConnectTimeout("test")
        if len(tries) == 2:
            return httpx.Response(429)
        return httpx.Response(200, json=[_market()])

    monkeypatch.setattr(L.time, "sleep", lambda _: None)
    entries = []
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert L._request(client, L.GAMMA, ("123",), tmp_path, entries) == [_market()]
    assert len(tries) == entries[0]["attempts"] == 3
    assert len(set(tries)) == 1
    assert (
        L._market_id({"source": "polymarket", "market_id": "123&url=https://example.org"}) is None
    )
    assert L._market_id({"source": "polymarket", "market_id": "１２３"}) is None
    assert all(len(chunk) <= 20 for chunk in L._batches({str(i) for i in range(73)}, 20))


def test_detached_restore_requires_pinned_manifest_and_preserves_duplicates(root):
    report = L.audit(root, as_of=AS_OF)
    assert report == L.read_summary(root)
    (root / "preflight").rename(root / "unavailable")
    with pytest.raises(ValueError, match="指定哈希"):
        with L.open_archive(root, manifest_sha256="0" * 64):
            pytest.fail("不应挂载错误清单")
    with L.open_archive(root, manifest_sha256=report["archive_manifest_sha256"]) as db:
        assert db.execute("SELECT n, count(*) FROM other GROUP BY n ORDER BY n").fetchall() == [
            (1, 2),
            (2, 1),
        ]
        db.execute("UPDATE other SET n=0")
    with L.open_archive(root, manifest_sha256=report["archive_manifest_sha256"]) as db:
        assert db.execute("SELECT count(*) FROM other WHERE n=0").fetchone() == (0,)


def test_api_rejects_tampered_summary(root):
    bad = L.audit(root, as_of=AS_OF)
    bad["counts"]["follow_up"] += 5
    (root / "legacy" / "summary.json").write_bytes(L._json(bad))
    with pytest.raises(ValueError, match="哈希不符"):
        L.read_summary(root)


def test_unverified_input_and_wal_never_export(root):
    source = root / "preflight" / "foresight.db"
    manifest = root / "preflight" / "manifest.json"
    altered = L._read(manifest)
    altered[0]["sha256"] = "0" * 64
    manifest.write_bytes(L._json(altered))
    with pytest.raises(ValueError, match="清单不符"):
        L.audit(root)
    _manifest(source)
    source.with_suffix(".db.wal").touch()
    with pytest.raises(ValueError, match="WAL"):
        L.audit(root)
    assert not (root / "legacy").exists()


def test_incomplete_refresh_keeps_last_good_report(root, monkeypatch):
    previous = L.audit(root, snapshot=_capture(root))

    def partial(request):
        return httpx.Response(200, json=[])

    client = httpx.Client(transport=httpx.MockTransport(partial))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client)
    with pytest.raises(ValueError, match="保留原报告"):
        L.audit(root, fetch_pm=True)
    assert L.audit(root, verify=True) == previous


def test_cli_replay_offline_and_invalid_timestamp(root, monkeypatch, capsys):
    monkeypatch.chdir(root)
    local = root / "data" / "nextgen"
    local.mkdir(parents=True)
    (root / "preflight").rename(local / "preflight")
    assert L.main(["--as-of", "2025-01-04"]) == 1
    assert "时区" in capsys.readouterr().err
    assert L.main(["--as-of", "2025-01-04T08:00:00+08:00"]) == 0
    assert json.loads(capsys.readouterr().out)["as_of"] == "2025-01-04T00:00:00Z"
    assert L.main(["--verify"]) == 0
