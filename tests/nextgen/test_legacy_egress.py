"""切换时的旧版发送和搜索证据。只使用合成目录、替身及临时 DuckDB。"""

import asyncio
import json
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from predictor.config import Settings
from predictor.data import forecastbench_official as fb
from predictor.data.storage import Storage
from predictor.llm import client
from predictor.llm.evidence import evidence_block
from predictor.ops import probes
from predictor.websearch_predictor import websearch_predict
from scripts import (
    agent_common,
    autopick,
    backlog_b_review,
    fb_submit,
    pilot_b_resolve,
    pm_fetch,
    truthset_replay,
)

NOW = datetime(2026, 1, 2, 12)
CLOSE = NOW + timedelta(days=1)
URL = "https://evidence.invalid/release"


def forbidden(*args, **kwargs):
    pytest.fail("禁止真实网络、进程、项目配置或未授权操作")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FORESIGHT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "unused.db"))
    monkeypatch.setattr(client, "_PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(autopick, "_PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(autopick, "DEFAULT_OUT_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(autopick, "parse_env_file", forbidden)
    monkeypatch.setattr(Settings, "__init__", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def activate(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "active-protocol").touch()  # 空标记也必须停止旧业务


def model(transport=None):
    return client.LLMClient(
        base_url="https://model.invalid", model="test", api_key="test", _transport=transport
    )


@pytest.mark.parametrize("directory", ["home", "data/nextgen", "project/data/nextgen"])
def test_explicit_http_transport_is_still_network(tmp_path, directory):
    llm = model(httpx.AsyncHTTPTransport(trust_env=False))
    activate(tmp_path / directory)
    with pytest.raises(PermissionError):
        llm.search("sample")


@pytest.mark.parametrize("operation", ["search", "fetch", "autopick"])
def test_marker_arriving_between_attempts_stops_retry(tmp_path, monkeypatch, operation):
    calls = []
    llm = model()

    def first_attempt(self, url, **kwargs):
        calls.append(url)
        activate(tmp_path / "home")
        return httpx.Response(503)

    async def async_attempt(*args, **kwargs):
        # 改动外层选项不会改变已打开的真实 HTTP 会话。
        llm._transport = httpx.MockTransport(forbidden)
        return first_attempt(*args, **kwargs)

    async def no_wait(seconds):
        pass

    monkeypatch.setattr(httpx.AsyncClient, "post", async_attempt)
    monkeypatch.setattr(httpx.Client, "post", first_attempt)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    monkeypatch.setattr(autopick.time, "sleep", lambda seconds: None)
    with pytest.raises(PermissionError):
        if operation == "autopick":
            autopick.LLM("test", "https://model.invalid", "test").chat_json("x", temperature=0)
        else:
            getattr(llm, operation)(URL)
    assert len(calls) == 1


def test_full_autopick_quota_skips_credentials_and_news(tmp_path, monkeypatch):
    registry = tmp_path / "data/autopick/registry.jsonl"
    registry.parent.mkdir(parents=True)
    row = {"date": datetime.now(UTC).date().isoformat(), "event_key": "one"}
    registry.write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setattr(autopick, "fetch_news", forbidden)
    monkeypatch.setattr(sys, "argv", ["autopick", "--max-picks", "1"])
    assert autopick.main() == 0


@pytest.mark.parametrize(
    "module,args",
    [
        (autopick, []),
        (truthset_replay, []),
        (pilot_b_resolve, ["--qid", "1"]),
        (backlog_b_review, []),
        (pm_fetch, []),
        (fb_submit, ["--db", "scratch.db"]),
    ],
)
def test_retired_entry_stops_before_settings_or_storage(module, args, tmp_path, monkeypatch):
    activate(tmp_path / "home")
    monkeypatch.setattr(module, "Storage", forbidden, raising=False)
    monkeypatch.setattr(sys, "argv", [module.__name__, *args])
    with pytest.raises(PermissionError):
        module.main()


def test_isolated_market_input_cannot_opt_into_translation(tmp_path, monkeypatch):
    activate(tmp_path / "home")
    monkeypatch.setattr(sys, "argv", ["pm_fetch", "--db", ":memory:"])
    monkeypatch.setattr(pm_fetch, "fetch_markets", lambda *a, **kw: [])
    monkeypatch.setattr(
        pm_fetch, "select_candidates", lambda *a, **kw: [SimpleNamespace(market_id="fixture")]
    )
    monkeypatch.setattr(pm_fetch, "LLMClient", forbidden)
    with pytest.raises(PermissionError):
        pm_fetch.main()


def test_paid_probe_and_agent_do_not_start(tmp_path, monkeypatch):
    activate(tmp_path / "home")
    assert probes._probe_llm()["ok"] is False
    cli = tmp_path / "cli.js"
    cli.touch()
    monkeypatch.setattr(agent_common, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(agent_common, "_PI_CLI", cli)
    monkeypatch.setattr(agent_common, "CLI", cli)
    monkeypatch.setattr(agent_common.shutil, "which", lambda name: "fake-node")
    assert agent_common.run_agent("sample")[0] != 0


def test_forecastbench_dry_run_only_writes_temporary_draft(tmp_path, monkeypatch, capsys):
    sample = tmp_path / "sample.json"
    sample.write_text('[{"id":"q","probability":0.3}]', encoding="utf-8")
    monkeypatch.setattr(fb_submit, "fetch_open_questions", forbidden)
    monkeypatch.setattr(fb_submit, "Storage", forbidden)
    monkeypatch.setattr(fb_submit, "load_ledger", forbidden)
    monkeypatch.setattr(sys, "argv", ["fb_submit", "--dry-run", "--sample", str(sample)])
    fb_submit.main()
    assert "已验证 1 条" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == [sample]


def test_legacy_question_download_stops_before_http(tmp_path):
    activate(tmp_path / "home")
    with pytest.raises(PermissionError):
        fb.fetch_open_questions(seed_dir=tmp_path)


def test_draft_does_not_claim_submission_or_use_shared_ledger(tmp_path, monkeypatch):
    db = tmp_path / "scratch/legacy.db"
    db.parent.mkdir()
    monkeypatch.setenv("FORECASTBENCH_GCS_BUCKET", "fixture")
    monkeypatch.setattr(fb.shutil, "which", lambda name: "fake-gcloud")
    monkeypatch.setattr(sys, "argv", ["fb_submit", "--db", str(db)])
    monkeypatch.setattr(fb_submit, "Settings", lambda: SimpleNamespace(llm_client_kwargs={}))
    monkeypatch.setattr(fb_submit, "LLMClient", object)
    for name in ("GDELTSource", "NewsAPISource", "CrawlerSource"):
        monkeypatch.setattr(fb_submit, name, object)
    question = SimpleNamespace(id="q", title="sample", closes_at=CLOSE)
    monkeypatch.setattr(fb_submit, "fetch_open_questions", lambda **kw: [question])
    monkeypatch.setattr(
        fb_submit, "run_prediction", lambda *a, **kw: SimpleNamespace(probability=0.3)
    )
    fb_submit.main()
    (entry,) = fb.load_ledger(db.parent / "forecastbench_ledger.json")
    assert entry["status"] == "generated" and "submitted_at" not in entry
    assert not (tmp_path / "data").exists()
    (path,) = (db.parent / "forecast_sets").glob("*.json")
    assert fb._try_upload_gcs(path) is False
    activate(tmp_path / "home")
    with pytest.raises(PermissionError):
        fb._try_upload_gcs(path, authorized=True)


def test_only_urls_with_readable_text_are_allowed():
    block, urls = evidence_block(
        [
            {"url": "https://bad.invalid", "summary": 123, "content": ["not text"]},
            {"url": " ", "content": "no URL"},
            {"url": URL, "summary": " \n", "snippet": " \t", "content": "article"},
            {"url": URL, "content": "different version"},
        ]
    )
    assert urls == [URL] and "article" in block and "different version" not in block


def predict(st, qid, batches):
    responses = iter(batches)
    instructions = []

    async def search(*a, **kw):
        return next(responses)

    async def answer(**kw):
        instructions.append(kw["instructions"])
        result = json.dumps({"probability": 0.7, "citations": [URL, URL + "/other"]})
        return {"output": [{"type": "output_text", "content": result}]}

    fake = SimpleNamespace(asearch=search, aresponses_create=answer)
    pred = websearch_predict(
        qid, "sample", CLOSE, NOW, fake, st, n_samples=len(batches), calibrator=None
    )
    return pred, instructions


@pytest.mark.parametrize(
    "date,expected",
    [
        ("2026-01-01", datetime(2026, 1, 1)),
        ("2026-01-01T22:30:00Z", datetime(2026, 1, 2, 6, 30)),
        ("invalid", None),
        (None, None),
    ],
)
def test_exact_visible_excerpt_and_source_time(date, expected):
    body = "证" * 900
    hit = dict(url=URL, title="公报", site_name="发布机构", snippet=body + "尾部", date=date)
    with closing(Storage(":memory:")) as st:
        st.create_schema()
        qid = st.add_question("sample", CLOSE, opens_at=NOW)
        pred, instructions = predict(st, qid, [[hit], [hit]])
        assert all(body in text and "尾部" not in text for text in instructions)
        assert pred is not None and len(pred.evidence_ids) == 1
        row = st._conn.execute(
            "SELECT source,title,content,published_at FROM source_documents WHERE id=?",
            pred.evidence_ids,
        ).fetchone()
        assert row == ("发布机构", "公报", body, expected)


@pytest.mark.parametrize("conflict", ["old", "concurrent", "wrong-question"])
def test_evidence_conflict_rejects_entire_prediction(conflict, monkeypatch):
    hit = dict(url=URL, title="公报", summary="新内容")
    batches = [[hit, dict(url=URL + "/other", summary="另一份证据")]]
    with closing(Storage(":memory:")) as st:
        st.create_schema()
        qid = st.add_question("sample", CLOSE, opens_at=NOW)
        if conflict == "concurrent":
            batches.append([dict(hit, summary="不同采样")])
        elif conflict == "old":
            st.add_document(qid, "llm_websearch", URL, "公报", "旧内容", published_at=None)
        else:
            other = st.add_question("other", CLOSE, opens_at=NOW)
            doc = st.add_document(other, "llm_websearch", URL, "公报", "新内容", published_at=None)
            monkeypatch.setattr(st, "add_document", lambda *a, **kw: doc)
        assert predict(st, qid, batches)[0] is None
        assert st._conn.execute("SELECT count(*) FROM predictions").fetchone() == (0,)
        if conflict == "old":
            assert st._conn.execute(
                "SELECT content FROM source_documents WHERE url=?", [URL]
            ).fetchone() == ("旧内容",)
