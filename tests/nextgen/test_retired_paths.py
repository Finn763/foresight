"""旧协议切换边界。只使用临时目录、合成题目、内存数据库和模拟进程。"""

import ast
import json
import re
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import duckdb
import httpx
import pytest

from predictor import cli, websearch_predictor
from predictor.calibration import calibrate
from predictor.data import forecastbench_official
from predictor.data.sources import Document
from predictor.data.storage import Storage
from predictor.llm.client import LLMClient, LLMError
from predictor.nextgen import PROTOCOL
from predictor.nextgen import cli as lab
from predictor.nextgen.db import Ledger
from predictor.nextgen.operations import schedule
from predictor.ops.legacy import run_legacy
from predictor.pipeline import run_prediction
from predictor.resolution import auto_resolve
from predictor.resolution.llm_resolver import LLMAdvice
from scripts import autopick, fb_submit, resolve, run_silent, schedule_questions

NOW = datetime(2026, 1, 2, 12)
CLOSE = NOW + timedelta(days=1)
URL = "https://evidence.invalid/bulletin"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """切换 cwd 后才调用任何入口。禁止直接 HTTP、启动进程及加载项目配置。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FORESIGHT_HOME", str(tmp_path / "data/nextgen"))
    monkeypatch.setenv("FORESIGHT_OFFLINE", "1")
    monkeypatch.setenv("FORESIGHT_PROVIDER", "none")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://model.invalid")
    monkeypatch.setattr(cli, "_project_root", lambda: tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("不允许旧路径发出未计费 HTTP 请求")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("禁止启动进程"))
    monkeypatch.setattr(
        cli, "_load_project_env", lambda: pytest.fail("调用了旧配置加载器"), raising=False
    )
    monkeypatch.setattr(lab, "main", lambda argv: pytest.fail(f"误转发至新队列 {argv}"))
    settings = SimpleNamespace(db_path="data/foresight.db", llm_client_kwargs={})
    for module in (cli, fb_submit, resolve, schedule_questions):
        monkeypatch.setattr(module, "Settings", lambda **kw: settings)


@pytest.fixture
def active(tmp_path):
    marker = tmp_path / "data/nextgen/active-protocol"
    marker.parent.mkdir(parents=True)
    marker.write_text(PROTOCOL + "\n", encoding="ascii")
    return marker


@pytest.fixture
def legacy():
    with closing(Storage(":memory:")) as st:
        st.create_schema()
        yield st


def invoke(monkeypatch, module, *args):
    monkeypatch.setattr(sys, "argv", [module.__name__, *map(str, args)])
    try:
        return module.main()
    except SystemExit as exc:
        return exc.code


def test_archive_tool_bodies_only_open_read_only_storage():
    """只解析已公开的内联 Python，不执行扩展、脚本或配置读取。"""
    src = Path(__file__).resolve().parents[2] / ".foresight/extensions/foresight-tools.ts"
    code = src.read_text(encoding="utf-8")
    names = re.search(r"const ARCHIVE_READS\s*=\s*new Set\((\[.*?\])\)", code, re.S)
    assert names
    archive = set(ast.literal_eval(names[1]))
    assert archive == {
        "questions",
        "question",
        "leaderboard",
        "scoreboard",
        "calibration",
        "events",
    }
    bodies = dict(re.findall(r'readBody\("(\w+)",\s*(\[.*?\n\])\);', code, re.S))
    for name in archive:
        tree = ast.parse("\n".join(ast.literal_eval(bodies[name])))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
        stores = [
            call for call in calls if isinstance(call.func, ast.Name) and call.func.id == "Storage"
        ]
        assert len(stores) == 1, name
        assert any(
            kw.arg == "read_only" and isinstance(kw.value, ast.Constant) and kw.value.value is True
            for kw in stores[0].keywords
        ), name
        assert not {"LLMClient", "refresh_probes"} & {
            call.func.id for call in calls if isinstance(call.func, ast.Name)
        }, name


@pytest.mark.parametrize("relative", ["foresight.db", "nextgen/preflight/foresight.db"])
def test_cutover_keeps_original_and_preflight_read_only(active, relative):
    path = active.parent.parent / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(path)) as conn:
        conn.execute("CREATE TABLE sentinel AS SELECT 7 AS id")
    with closing(Storage(str(path), read_only=True)) as st:
        assert st._conn.execute("SELECT id FROM sentinel").fetchone() == (7,)
    with pytest.raises(PermissionError):
        Storage(str(path)).close()


def test_switch_during_round_fences_late_resolution(tmp_path):
    path = tmp_path / "data/foresight.db"
    with closing(Storage(str(path))) as st:
        st.create_schema()
        qid = st.add_question("切换前已建", CLOSE, opens_at=NOW)
        marker = path.parent / "nextgen/active-protocol"
        marker.parent.mkdir()
        marker.write_text(PROTOCOL, encoding="ascii")
        try:
            st.resolve_question(qid, True, "manual")
        except PermissionError:
            pass
        assert st.get_question(qid).outcome is None


def test_cutover_stops_default_legacy_round_before_callbacks(active):
    path = active.parent.parent / "foresight.db"

    def forbidden(*args, **kwargs):
        pytest.fail("切换后仍进入旧轮次")

    settings = SimpleNamespace(llm_client_kwargs={})
    try:
        run_legacy(str(path), settings, caller="evolve", predict=forbidden, resolve=forbidden)
    except PermissionError:
        pass
    assert not path.exists()


@pytest.mark.parametrize("equals", [False, True], ids=["separate", "equals"])
def test_explicit_scratch_publish_stays_local(active, tmp_path, monkeypatch, capsys, equals):
    path = tmp_path / "isolated/legacy.db"
    with closing(Storage(str(path))) as st:
        st.create_schema()
        qid = st.add_question("仅本地发布", CLOSE, opens_at=NOW, is_public=False)
    db_args = [f"--db={path}"] if equals else ["--db", path]
    assert invoke(monkeypatch, cli, *db_args, "--publish", qid) in (0, None)
    assert json.loads(capsys.readouterr().out) == {"ok": True, "published": qid, "reason": None}
    with closing(Storage(str(path), read_only=True)) as st:
        assert st.get_question(qid).is_public


@pytest.mark.parametrize("mode", ["classic", "websearch", "qid"])
def test_active_cli_db_does_not_opt_into_paid_forecast(active, tmp_path, monkeypatch, mode):
    path = tmp_path / "scratch.db"
    if mode == "qid":
        with closing(Storage(str(path))) as st:
            st.create_schema()
            qid = st.add_question("存量题", datetime(2099, 1, 1), opens_at=NOW)
        args = ["--qid", qid]
    else:
        args = ["旧问题", "--engine", mode]
    monkeypatch.setattr(cli, "_load_project_env", lambda: None, raising=False)
    monkeypatch.setattr(cli, "LLMClient", lambda **kw: pytest.fail("显式库路径不授权旧预测"))
    try:
        invoke(monkeypatch, cli, *args, "--db", path)
    except PermissionError:
        pass
    if path.exists():
        with closing(Storage(str(path), read_only=True)) as st:
            assert len(st.list_unresolved()) == (1 if mode == "qid" else 0)
            assert st._conn.execute("SELECT count(*) FROM predictions").fetchone() == (0,)


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """完整的虚拟环境占位，避免因文件缺失误判为已拦截。"""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    python = tmp_path / ".venv/Scripts/python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    (tmp_path / ".venv/pyvenv.cfg").touch()
    for name in ("resident.py", "watchdog.py"):
        (scripts / name).touch()
    monkeypatch.setattr(run_silent, "ROOT", tmp_path)
    monkeypatch.setattr(run_silent, "PYTHON", python)
    calls = []

    def record(command, **kwargs):
        calls.append([str(arg) for arg in command])
        return subprocess.CompletedProcess(command, 17)

    monkeypatch.setattr(run_silent.subprocess, "run", record)

    def run(name, *args):
        (scripts / name).touch()
        rc = run_silent.main([f"scripts/{name}", *args])
        return rc, calls

    return run


@pytest.mark.parametrize(
    ("name", "args"),
    [
        pytest.param("daily.py", ["job.log"], id="daily"),
        pytest.param("evolve.py", ["job.log", "predict"], id="evolve-predict"),
        pytest.param("evolve.py", ["job.log", "resolve"], id="evolve-resolve"),
        pytest.param(
            "evolve.py", ["job.log", "all", "--db", "data/foresight.db"], id="evolve-all-db"
        ),
        pytest.param("autopick.py", [], id="autopick-no-log"),
        pytest.param("autopick.py", ["job.log", "--dry-run"], id="autopick-dry-run"),
        pytest.param("health_check.py", ["job.log", "--no-notify"], id="health-no-notify"),
        pytest.param("pm_fetch.py", ["job.log", "--per-tier", "2"], id="pm-per-tier"),
        pytest.param("fb_submit.py", ["job.log", "--dry-run"], id="fb-dry-run"),
    ],
)
def test_retired_triggers_never_launch_old_jobs(active, launch, name, args):
    _, calls = launch(name, *args)
    assert len(calls) <= 1
    for command in calls:
        targets = [Path(arg).name for arg in command if arg.endswith(".py")]
        assert targets in (["watchdog.py"], ["resident.py"])
        if targets == ["resident.py"]:
            assert command[-1] in ("host", "ensure")
            assert "--dry-run" not in args, "试跑不能改成唤醒生产任务"


def test_invalid_marker_does_not_reactivate_legacy(active, launch):
    active.write_text("unknown", encoding="ascii")
    _, calls = launch("daily.py", "job.log")
    assert all(str(active.parents[2] / "scripts/daily.py") not in cmd for cmd in calls)


def test_explicit_isolated_resolution_keeps_arguments_and_exit_code(active, launch, tmp_path):
    args = ["resolve", "--db", str(tmp_path / "临时目录/legacy.db")]
    rc, calls = launch("evolve.py", "job.log", *args)
    assert rc == 17 and len(calls) == 1
    assert calls[0][-4:] == [str(tmp_path / "scripts/evolve.py"), *args]


def test_isolated_no_probe_health_check_stays_available(active, launch, tmp_path):
    args = ["--db", str(tmp_path / "isolated.db"), "--no-probe", "--no-notify"]
    rc, calls = launch("health_check.py", "job.log", *args)
    assert rc == 17 and len(calls) == 1
    assert calls[0][-5:] == [str(tmp_path / "scripts/health_check.py"), *args]


def test_repeated_wakeups_share_one_queue_slot(active):
    config = SimpleNamespace(home=active.parent, dsn=lambda: None, offline=True)
    db = Ledger(config, clock=lambda: NOW.replace(tzinfo=UTC))
    db.init()
    schedule(db, new=False)
    with db.tx() as tx:
        before = tx.all("SELECT id,kind,status FROM jobs ORDER BY id")
    assert before
    schedule(db, new=False)
    with db.tx() as tx:
        assert tx.all("SELECT id,kind,status FROM jobs ORDER BY id") == before
        assert tx.scalar("SELECT COUNT(*) FROM job_log WHERE status='queued'") == len(before)


def test_weekly_replay_reuses_same_window_but_keeps_next_week(tmp_path, monkeypatch):
    db = tmp_path / "isolated.db"

    def run(week):
        assert invoke(monkeypatch, schedule_questions, "--week", week, "--db", db) in (0, None)
        with closing(Storage(str(db), read_only=True)) as st:
            return sorted((q.id, q.title, q.closes_at) for q in st.list_unresolved())

    first = run("2030-01-07")
    assert first
    assert run("2030-01-07") == first
    assert len(run("2030-01-14")) > len(first)


@pytest.mark.parametrize("operation", ["chat", "search", "fetch", "responses_create"])
def test_legacy_network_client_stops_before_unmetered_http(active, monkeypatch, operation):
    # 不注入 _transport。旧单测显式注入的离线 transport 仍应工作。
    # 模拟常规联网配置，发送函数已替换为必失败的断言。
    monkeypatch.setenv("FORESIGHT_OFFLINE", "0")
    monkeypatch.setenv("FORESIGHT_PROVIDER", "auto")
    with pytest.raises((PermissionError, LLMError)):
        client = LLMClient(
            base_url="https://model.invalid", model="test", api_key="test-only", max_retries=0
        )
        if operation == "chat":
            client.chat(None, [{"role": "user", "content": "test"}])
        elif operation == "responses_create":
            client.responses_create(input="test", instructions="", tools=[], tool_choice="none")
        elif operation == "fetch":
            client.fetch(URL)
        else:
            client.search("test")


def test_mocked_legacy_client_stays_usable_after_cutover(active, monkeypatch):
    monkeypatch.setattr("predictor.llm.client._DAILY_USAGE", {})
    response = {"results": [{"url": URL, "summary": "只读样本"}]}
    client = LLMClient(
        base_url="https://model.invalid",
        model="test",
        api_key="test-only",
        _transport=httpx.MockTransport(lambda req: httpx.Response(200, json=response)),
    )
    assert client.search("sample") == response["results"]


def test_autopick_dry_run_never_reads_project_credentials_or_fetches_news(active, monkeypatch):
    monkeypatch.setattr(autopick, "_PROJECT_ROOT", active.parents[2])
    monkeypatch.setattr(autopick, "DEFAULT_ENV_FILE", str(active.parents[2] / ".env"))
    monkeypatch.setattr(autopick, "DEFAULT_OUT_DIR", str(active.parent.parent))
    monkeypatch.setattr(autopick, "parse_env_file", lambda p: pytest.fail("读取了旧配置"))
    monkeypatch.setattr(autopick, "fetch_news", lambda *a: pytest.fail("触发了旧采集"))
    try:
        invoke(monkeypatch, autopick, "--dry-run")
    except PermissionError:
        pass


def test_autopick_standalone_client_cannot_bypass_metering(active, monkeypatch):
    monkeypatch.setattr(autopick, "_PROJECT_ROOT", active.parents[2])
    with pytest.raises((PermissionError, RuntimeError, LLMError)):
        client = autopick.LLM("test-only", "https://model.invalid", "test")
        client.chat_json("test", temperature=0)


def test_forecastbench_dry_run_cannot_write_or_infer(active, tmp_path, monkeypatch):
    db = tmp_path / "scratch.db"
    question = SimpleNamespace(id="sample", title="测试", closes_at=CLOSE)
    monkeypatch.setattr(fb_submit, "fetch_open_questions", lambda **kw: [question])
    monkeypatch.setattr(fb_submit, "load_ledger", lambda *a: [])
    monkeypatch.setattr(fb_submit, "LLMClient", lambda **kw: object())
    monkeypatch.setattr(fb_submit, "NewsAPISource", lambda: object())
    monkeypatch.setattr(fb_submit, "run_prediction", lambda *a, **kw: pytest.fail("触发旧预测"))
    monkeypatch.setattr(fb_submit, "resolve_api_token", lambda: pytest.fail("读取提交凭据"))
    monkeypatch.setattr(fb_submit, "submit_predictions", lambda *a, **kw: pytest.fail("触发提交"))
    try:
        invoke(monkeypatch, fb_submit, "--dry-run", "--db", db)
    except PermissionError:
        pass
    assert not db.exists()


def test_local_forecast_set_does_not_implicitly_upload(active, tmp_path, monkeypatch):
    monkeypatch.setenv("FORECASTBENCH_GCS_BUCKET", "synthetic-bucket")
    monkeypatch.setattr(forecastbench_official.shutil, "which", lambda exe: "fake-gcloud")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("本地草稿触发了外部上传"))
    out = tmp_path / "scratch"
    count = forecastbench_official.submit_predictions(
        [{"id": "example", "probability": 0.4}],
        api_token="",
        forecast_due_date="2026-01-02",
        out_dir=out,
    )
    assert count == 1
    assert json.loads((out / "2026-01-02_forecast_set.json").read_bytes())["forecasts"] == [
        {"id": "example", "probability": 0.4}
    ]


def _predict(st, summary, *, stale=False):
    qid = st.add_question("示例", CLOSE, opens_at=NOW)
    if stale:
        # 沿用历史数据原貌。不要让补写时的校验替代对旧行的复核。
        st._conn.execute(
            "INSERT INTO source_documents(question_id, source, url, content) VALUES (?, ?, ?, '')",
            [qid, "llm_websearch", URL],
        )

    async def search(*a, **kw):
        return [{"url": URL, "title": "公报", "summary": summary, "date": "2026-01-01"}]

    async def respond(**kw):
        if not summary.strip() or summary not in kw["instructions"]:
            pytest.fail("模型采样缺少可读证据")
        verdict = json.dumps({"probability": 0.65, "citations": [URL]})
        return {"output": [{"type": "output_text", "content": verdict}]}

    client = SimpleNamespace(asearch=search, aresponses_create=respond)
    return websearch_predictor.websearch_predict(
        qid, "示例", CLOSE, NOW, client, st, n_samples=1, calibrator=None
    )


def test_url_with_blank_body_cannot_support_prediction(legacy):
    assert _predict(legacy, " \t ") is None
    assert legacy._conn.execute("SELECT count(*) FROM predictions").fetchone() == (0,)


@pytest.mark.parametrize("stale", [False, True], ids=["fresh", "existing-empty-url-row"])
def test_search_preserves_the_text_seen_by_the_model(legacy, stale):
    text = "本期实际发货 123 件。"
    pred = _predict(legacy, text, stale=stale)
    if stale and pred is None:
        assert legacy._conn.execute("SELECT count(*) FROM predictions").fetchone() == (0,)
        return
    assert pred is not None and len(pred.evidence_ids) == 1
    row = legacy._conn.execute(
        "SELECT url, content FROM source_documents WHERE id=? AND question_id=?",
        [pred.evidence_ids[0], pred.question_id],
    ).fetchone()
    assert row and row[0] == URL and text in row[1]


def test_classic_cannot_predict_from_empty_article(legacy):
    qid = legacy.add_question("示例", CLOSE, opens_at=NOW)
    doc = Document("gdelt", URL, "标题", "  ", NOW - timedelta(days=1), NOW)
    source = SimpleNamespace(fetch=lambda term: [doc])
    client = SimpleNamespace(
        chat_json=lambda *a, **kw: {"terms": ["term"], "relevant": [0], "probability": 0.8},
        chat=lambda *a, **kw: '{"summary":"没有原文"}',
    )
    pred = run_prediction(qid, legacy, client, [source], now=NOW, calibrator=None, n_samples=1)
    assert pred is None
    assert legacy._conn.execute("SELECT count(*) FROM predictions").fetchone() == (0,)


def test_advisory_judgement_has_no_official_side_effects(legacy, monkeypatch):
    qid = legacy.add_question("建议", CLOSE, opens_at=NOW, resolution_spec={"class": "B"})
    doc = legacy.add_document(qid, "wire", URL, "快报", "正文", published_at=NOW)
    legacy.add_prediction(qid, 0.7, evidence_ids=[doc], model_runs={"m": [0.7]})
    advice = LLMAdvice(True, "llm_websearch", {"confidence": 1.0, "citations": [URL]})
    helper = SimpleNamespace(resolve=lambda *args: advice)
    monkeypatch.setattr(auto_resolve, "get_resolver", lambda *args: helper)
    auto_resolve.auto_resolve(legacy, now=CLOSE)
    assert legacy.get_question(qid).outcome is None
    assert legacy.calibration_pairs() == []
    assert not legacy.list_events(types=["resolution_ok"])


def test_manual_import_cannot_promote_llm_advice(tmp_path, monkeypatch):
    db = tmp_path / "isolated.db"
    with closing(Storage(str(db))) as st:
        st.create_schema()
        model = st.add_question("建议", CLOSE, opens_at=NOW, resolution_class="B")
        official = st.add_question("公报", CLOSE, opens_at=NOW, resolution_class="C")
    csv = tmp_path / "review.csv"
    csv.write_text(
        f"id,outcome,source\n{model},1, LLm_websearch \n{official},0,统计局公报\n",
        encoding="utf-8",
    )
    invoke(monkeypatch, resolve, "--db", db, "--outcomes", csv)
    with closing(Storage(str(db), read_only=True)) as st:
        assert st.get_question(official).outcome is False
        assert st.get_question(model).outcome is None


def test_manual_import_cannot_retrain_shared_calibrator_from_historical_labels(
    tmp_path, monkeypatch
):
    db = tmp_path / "audit/legacy.db"
    with closing(Storage(str(db))) as st:
        st.create_schema()
        for i in range(calibrate.MIN_SAMPLES):
            qid = st.add_question(f"历史 {i}", CLOSE, opens_at=NOW, resolution_class="C")
            doc = st.add_document(qid, "wire", URL, "快报", "正文", published_at=NOW)
            st.add_prediction(qid, 0.4, evidence_ids=[doc], model_runs={"m": [0.4]})
            if i < calibrate.MIN_SAMPLES - 1:
                st._conn.execute(
                    "UPDATE questions SET outcome=?, resolution_source='llm_websearch' WHERE id=?",
                    [bool(i % 2), qid],
                )
    shared = tmp_path / "data/calibrator.json"
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_bytes(b'{"steps":[]}')
    csv = tmp_path / "official.csv"
    csv.write_text(f"id,outcome,source\n{qid},1,统计局公报\n", encoding="utf-8")
    invoke(monkeypatch, resolve, "--db", db, "--outcomes", csv)
    with closing(Storage(str(db), read_only=True)) as st:
        assert st.get_question(qid).outcome is True
    assert shared.read_bytes() == b'{"steps":[]}'


def test_second_resolution_cannot_overwrite_or_rescore(legacy):
    qid = legacy.add_question("重放", CLOSE, opens_at=NOW)
    doc = legacy.add_document(qid, "wire", URL, "快报", "正文", published_at=NOW)
    for p in (0.3, 0.7):
        legacy.add_prediction(qid, p, evidence_ids=[doc], model_runs={"m": [p]})
    # 固定历史日期，豁免七天延迟归档。force_score 不应授权修改已揭晓结果。
    legacy.resolve_question(qid, True, "official", force_score=True)
    try:
        legacy.resolve_question(qid, False, "stale", force_score=True)
    except (PermissionError, ValueError):
        pass
    scored = legacy._conn.execute("SELECT count(brier_score) FROM predictions").fetchone()[0]
    stats = legacy._conn.execute("SELECT predictions FROM model_stats").fetchone()[0]
    assert (legacy.get_question(qid).outcome, scored, stats) == (True, 1, 1)
