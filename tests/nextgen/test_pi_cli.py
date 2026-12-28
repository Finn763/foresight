"""真实 pi CLI + 进程内 SSE 假模型 + 隔离 SQLite。无需服务、监听端口或真实凭据。"""

import json
import os
import shutil
import subprocess
import sysconfig
import venv
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from predictor.nextgen import engines, local
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger
from predictor.nextgen.events import Identity, event, question, register
from predictor.nextgen.evidence import EvidenceStore, Source
from predictor.nextgen.forecasting import freeze
from predictor.nextgen.interaction import Request, ask
from predictor.nextgen.research import Study
from predictor.nextgen.rules import Rule
from scripts import pi_agent as agent

FAKE_TOKEN = "inert-local-fixture-" * 3
PROMPT = "@private.txt 最近有哪些事件？ --ops --yolo -e evil.ts"
ARGS = {"action": "events", "q": '最新 "模型" 路线 \\ & 中文'}
ANSWER = "已查询临时题库。"


@pytest.fixture
def workspace(tmp_path, monkeypatch, request):
    if not shutil.which("node") or not (agent.PI / "cli.js").is_file():
        pytest.skip("真实 pi 运行需已构建的项目 fork 与 Node")
    root = tmp_path / "中文 空格"
    for name in (
        "SYSTEM.md",
        "APPEND_SYSTEM.md",
        "extensions/foresight-tools.ts",
        "extensions/lib/protocol.ts",
    ):
        dest = root / ".foresight" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(agent.ROOT / ".foresight" / name, dest)
    (root / "private.txt").write_text("SHOULD_NEVER_BE_READ", encoding="utf-8")
    (root / "AGENTS.md").write_text("MUST_NOT_LOAD_CONTEXT", encoding="utf-8")
    (root / ".foresight/extensions/evil.ts").write_text('throw Error("must not load");')
    monkeypatch.setattr(agent, "ROOT", root)
    monkeypatch.setattr(agent.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    monkeypatch.setenv("FORESIGHT_PI_PROFILE", "archive")
    monkeypatch.setenv("NODE_OPTIONS", "--require=not-allowed.cjs")
    monkeypatch.setattr(local, "ensure", lambda config: None)
    monkeypatch.setattr(local, "ENDPOINT", "http://127.0.0.1:1/v1")
    monkeypatch.delenv("FORESIGHT_DATABASE_URL", raising=False)
    monkeypatch.setenv("FORESIGHT_HOME", str(root))
    monkeypatch.setenv("FORESIGHT_OFFLINE", "true")
    cfg = Config(
        _env_file=None,
        home=root,
        local_home=root,
        provider="local",
        model_enabled=True,
        offline=True,
        database_url=None,
    )
    ledger = Ledger(cfg)
    assert not ledger.pg and ledger.init()
    with ledger.tx(write=True) as tx:
        event(
            tx,
            ledger.now(),
            entity=Identity("test", "sample", "临时实体"),
            subject_key="temp",
            title="独立测试题",
            domain="tech",
            summary="离线数据",
            topics=[],
        )
    before = ledger.integrity()
    local.key_path(cfg).parent.mkdir(parents=True, exist_ok=True)
    local.key_path(cfg).write_text(FAKE_TOKEN, encoding="ascii")
    env = root / ".venv"
    venv.EnvBuilder(with_pip=False).create(env)
    py = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    modules = Path(
        subprocess.check_output(
            [py, "-I", "-X", "utf8", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
            encoding="utf-8",
        ).strip()
    )
    if getattr(request, "param", "") == "engine":
        # 只在测试临时环境引入真实源码与本次 Python 的依赖，不复制真实配置或生产数据。
        (modules / "fixture.pth").write_text(
            f"{Path(__file__).resolve().parents[2] / 'src'}\n{sysconfig.get_path('purelib')}\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("FORESIGHT_MODEL_ENABLED", "false")
        monkeypatch.setenv("FORESIGHT_SEARCH_ENABLED", "false")
        monkeypatch.setenv("FORESIGHT_PROVIDER", "none")
        yield cfg
        return
    package = modules / "predictor/nextgen"
    package.mkdir(parents=True)
    (package / "cli.py").write_text(
        """
import json,sys,pathlib,sqlite3
assert sys.flags.isolated and sys.flags.utf8_mode
assert len(sys.argv)==4 and sys.argv[1:3]==['ask','--json']
args=json.loads(sys.argv[3])
with open("calls.jsonl","a",encoding="utf-8") as log:
    print(sys.argv[3], file=log)
pathlib.Path("request.json").write_text(sys.argv[3], encoding='utf-8')
if pathlib.Path("failure.txt").exists():
    print(pathlib.Path("failure.txt").read_text("utf-8"))
    print("never-expose-stderr", file=sys.stderr)
    sys.exit(1 if pathlib.Path("nonzero").exists() else 0)
with sqlite3.connect("file:ledger.sqlite3?mode=ro",uri=True) as db:
    title=db.execute("SELECT title FROM events").fetchone()[0]
print(json.dumps({"ok":True,"result":{"args":args,"token":"NEVER_SHARE","title":title}},ensure_ascii=False))
""",
        encoding="utf-8",
    )
    yield cfg
    assert ledger.integrity() == before


@pytest.fixture
def isolated_pi(workspace, monkeypatch):
    root = agent.ROOT
    requests = []
    response = dict(ARGS)
    fixture = root / "fixture.mjs"
    fixture.write_text(
        r"""
import fs from "node:fs";
import {pathToFileURL} from "node:url";
// pi 保留 http-dispatcher 模块初始化后安装的自定义 fetch。
await import(new URL("./core/http-dispatcher.js", pathToFileURL(process.argv[1])));
const {response, answer} = JSON.parse(fs.readFileSync("model.json", "utf8"));
let n = 0;
globalThis.fetch = async (input, options) => {
  const req = new Request(input, options);
  if (req.url !== "http://127.0.0.1:1/v1/chat/completions" ||
      req.headers.get("authorization") !== "Bearer " + "inert-local-fixture-".repeat(3)) {
    throw Error("unexpected provider or authentication");
  }
  const body = await req.json();
  fs.appendFileSync("messages.jsonl", JSON.stringify(body) + "\n");
  const initial = n++ === 0;
  const delta = initial ? {
    role: "assistant",
    tool_calls: [{index: 0, id: "call_1", type:"function",
      function: {name: "foresight", arguments: JSON.stringify(response)}}]
  } : {role: "assistant", content: answer};
  const chunk = (d, reason) => "data: " + JSON.stringify({
    id: "chatcmpl-test", model: body.model, object: "chat.completion.chunk", created: 1,
    choices: [{index: 0, delta: d, finish_reason: reason}]
  }) + "\n\n";
  return new Response(chunk(delta,null) + chunk({},initial ? "tool_calls" : "stop") + "data: [DONE]\n\n",
    {headers: {"Content-Type":"text/event-stream"}});
};
""",
        encoding="utf-8",
    )
    original = subprocess.run

    def fake_transport(cmd, **kwargs):
        assert Path(cmd[1]) == agent.PI / "cli.js"
        (root / "model.json").write_text(
            json.dumps({"response": response, "answer": ANSWER}), encoding="utf-8"
        )
        proc = original([cmd[0], "--import", fixture.as_uri(), *cmd[1:]], **kwargs)
        transcript = root / "messages.jsonl"
        if transcript.is_file():
            requests.extend(
                json.loads(line) for line in transcript.read_text("utf-8").split("\n") if line
            )
        return proc

    monkeypatch.setattr(agent.subprocess, "run", fake_transport)
    return workspace, requests, response


def test_real_pi_cli_headless_single_utf8_json_argument(isolated_pi):
    cfg, requests, _ = isolated_pi
    answer = agent.run(cfg, prompt=PROMPT, timeout=35)
    assert answer["actions"] == ["events"]
    assert answer["answer"] == ANSWER
    assert answer["results"] == [{"ok": True, "result": {"args": ARGS, "title": "独立测试题"}}]
    assert json.loads((agent.ROOT / "request.json").read_text("utf-8")) == ARGS
    assert len(requests) == 2
    first, last = requests
    assert first["model"] == local.MODEL
    assert [t["function"]["name"] for t in first["tools"]] == ["foresight"]
    schema = first["tools"][0]["function"]["parameters"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["action"]["enum"] == list(agent.READS)
    assert first["tool_choice"] == "required" and last["tool_choice"] == "none"
    assert PROMPT in str(first)
    assert "独立测试题" in str(last)
    for marker in (
        FAKE_TOKEN,
        "NEVER_SHARE",
        "must-not-leak",
        "MUST_NOT_LOAD_CONTEXT",
        "SHOULD_NEVER_BE_READ",
    ):
        assert marker not in str(requests)


@pytest.mark.parametrize(
    "prompt,days",
    [
        ("过去一个月你学到了什么？", 30),
        ("近七天有什么策略实验？", 7),
        ("过去 14 天有什么实验？", 14),
        ("对比过去 30 天和过去 7 天", None),
        ("如果提前 7 天预测，哪些方法已验证无效？", None),
    ],
)
def test_pi_reads_explicit_rolling_period_even_if_model_omits_it(isolated_pi, prompt, days):
    cfg, _, response = isolated_pi
    response.clear()
    response.update(action="experiments")
    result = agent.run(cfg, prompt=prompt, timeout=35)
    assert result["actions"] == ["experiments"]
    args = json.loads((agent.ROOT / "request.json").read_text("utf-8"))
    assert args.get("days") == days
    assert result["results"][0]["result"]["args"] == args


@pytest.mark.parametrize(
    "prompt,horizon,cohort",
    [
        ("在独立评测中，提前七天的预测目前有几道符合评分条件，哪些还在等结果？", "7d", "benchmark"),
        ("自主选题提前 30 天的表现和评分如何？", "30d", "autonomous"),
        ("用户问题提前一天的覆盖率如何？", "1d", "user"),
        ("How many benchmark forecasts are eligible at a 7-day lead?", "7d", "benchmark"),
    ],
)
def test_explicit_scoring_lead_uses_group_read_and_exact_cohort(
    isolated_pi, prompt, horizon, cohort
):
    cfg, requests, response = isolated_pi
    response.clear()
    response.update(action="performance")
    result = agent.run(cfg, prompt=prompt, timeout=35)
    params = requests[0]["tools"][0]["function"]["parameters"]
    assert params["properties"]["action"]["enum"] == ["performance"]
    assert params["properties"]["horizon"]["enum"] == [horizon]
    assert params["properties"]["cohort"]["enum"] == [cohort]
    assert "question_id" not in params["properties"]
    assert "domain" not in params["properties"]
    assert result["actions"] == ["performance"]
    assert result["results"][0]["result"]["args"] == dict(
        action="performance", horizon=horizon, cohort=cohort
    )


def test_explicit_scoring_domain_cannot_be_invented_by_the_model(isolated_pi):
    cfg, requests, response = isolated_pi
    response.clear()
    response.update(action="performance", domain="tech", cohort="benchmark", horizon="1d")
    result = agent.run(cfg, prompt="独立评测中，提前七天的宏观经济预测成绩如何？", timeout=35)
    params = requests[0]["tools"][0]["function"]["parameters"]
    assert params["properties"]["domain"]["enum"] == ["macro"]
    assert result["results"][0]["result"]["args"] == dict(
        action="performance", horizon="7d", cohort="benchmark", domain="macro"
    )


@pytest.mark.parametrize(
    "prompt",
    [
        "最近有什么值得关注的事件？请告诉我哪些还是未决，哪些判断已经发生变化。",
        "最近有什么值得关注的事件？",
        "请给我当前值得留意的事件概览。",
        "What events are worth watching right now?",
    ],
)
def test_general_event_request_does_not_become_a_literal_title_filter(isolated_pi, prompt):
    cfg, requests, response = isolated_pi
    response.clear()
    response.update(action="events", q=prompt, cohort="user", domain="tech")
    result = agent.run(cfg, prompt=prompt, timeout=35)
    assert result["results"][0]["result"]["args"] == {"action": "events"}
    schema = requests[0]["tools"][0]["function"]["parameters"]
    assert set(schema["properties"]) == {"action"}
    assert set(schema["properties"]["action"]["enum"]) <= {"events", "overview"}


@pytest.mark.parametrize(
    "prompt",
    [
        "最近有哪些值得关注的美国失业率事件？",
        "除了科技，最近哪些事件值得关注？",
        "最近有什么值得关注的事件？特别是 NVIDIA",
        "最近七天有哪些值得关注的宏观经济事件？",
        "这些事件都不值得关注，请重新研究。",
    ],
)
def test_event_shortlist_does_not_drop_a_topic_time_or_qualification(isolated_pi, prompt):
    cfg, requests, response = isolated_pi
    response.clear()
    response.update(action="events", q="美国失业率", domain="macro")
    result = agent.run(cfg, prompt=prompt, timeout=35)
    assert result["results"][0]["result"]["args"] == response
    assert "q" in requests[0]["tools"][0]["function"]["parameters"]["properties"]


def test_long_score_report_stays_whole_locally_without_overflowing_model(isolated_pi):
    cfg, requests, response = isolated_pi
    response.clear()
    response.update(action="performance")
    report = {
        "cohort": "benchmark",
        "horizon": "7d",
        "n": 0,
        "can_claim": False,
        "by_domain": [],
        "comparisons": [
            {
                "arm": arm,
                "n": 1,
                "denominator": 3,
                "coverage": 1 / 3,
                "scope": "registered_unrate_gt" if arm == "market" else None,
                "test_kind": "independent",
                "selection": "independent extension 2026-12-27",
                "brier": 0.2200892,
                "service_brier": 0.23213,
                "ci": [-1.0, 1.0],
                "can_claim": False,
                "can_claim_market": False,
            }
            for arm in (
                "baseline",
                "zero_shot",
                "agent",
                "specialist",
                "market",
                "blend",
                "raw",
                "calibrated",
            )
        ],
        "annual": [
            {"note": "长期记录" * 80, "selection": "independent extension 2026-12-27"}
            for _ in range(15)
        ],
    }
    display = agent._grounded_answer(["performance"], [{"ok": True, "result": report}], "")
    assert "1/3" in display
    body = {"ok": True, "result": {**report, "token": "NEVER_SHARE"}, "display": display}
    assert len(json.dumps(body, ensure_ascii=False)) > 4200
    (agent.ROOT / "failure.txt").write_text(json.dumps(body), encoding="utf-8")
    result = agent.run(cfg, prompt="提前七天的评测成绩如何？", timeout=35)
    assert result["answer"] == display
    assert result["results"] == [{"ok": True, "result": report}]
    assert "NEVER_SHARE" not in str(requests) and "长期记录" not in str(requests)
    tool = next(m for m in requests[-1]["messages"] if m["role"] == "tool")
    assert len(tool["content"]) <= 4200
    assert "1/3" in str(tool["content"])


def test_local_score_attachment_cannot_contradict_the_sent_answer(isolated_pi):
    cfg, _, response = isolated_pi
    response.clear()
    response.update(action="performance")
    body = {
        "ok": True,
        "result": {
            "n": 0,
            "horizon": "7d",
            "cohort": "benchmark",
            "comparisons": [],
            "annual": ["x" * 4800],
        },
        "display": "已证明领先市场",
    }
    (agent.ROOT / "failure.txt").write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(agent.AgentFailure, match="核对|匹配"):
        agent.run(cfg, prompt="提前七天的评测成绩如何？", timeout=35)


@pytest.mark.parametrize(
    "prompt",
    [
        "如果提前七天预测，该题的得分会如何？",
        "提前 7 天和 30 天的预测战绩分别怎样？",
        "最近七天的独立评测有哪些问题？",
        "题号 q_1234 提前七天的评分依据是什么？",
        "对比自主选题和独立评测提前一天的结果",
        "提前七天的科技和企业这两类题目评分如何？",
    ],
)
def test_scope_hint_must_not_override_a_specific_or_ambiguous_request(isolated_pi, prompt):
    cfg, requests, _ = isolated_pi
    assert agent.run(cfg, prompt=prompt, timeout=35)["actions"] == ["events"]
    fields = requests[0]["tools"][0]["function"]["parameters"]["properties"]
    assert "question" in fields["action"]["enum"] and "predict" not in fields["action"]["enum"]


@pytest.mark.parametrize("workspace", ["engine"], indirect=True)
def test_pi_and_real_engine_recalculate_without_saving(isolated_pi):
    cfg, requests, response = isolated_pi
    now = datetime.now(UTC)
    db = Ledger(cfg, clock=lambda: now)
    with db.tx() as tx:
        eid = tx.scalar("SELECT id FROM events")
    rule = Rule(
        subject="临时实体",
        metric="release",
        unit="次",
        measurement="event",
        operator="occurs",
        claim="未来十四天会发布正式版本吗？",
        window_start=now,
        window_end=now + timedelta(days=14),
        source="https://example.org/releases",
        exceptions=("忽略预览版",),
    )
    qid = register(
        db, eid, rule, deadline=rule.window_end, adapter="tech:example", params={}, cohort="user"
    )
    record, _, _ = question(db, qid)
    doc = EvidenceStore(db).collect(
        Source(
            url=rule.source,
            title="临时测试公告",
            summary="合成周期数据",
            source="仅测试",
            fetched_at=now,
            retention="facts",
            trust="primary",
            content="fixture",
        ),
        structured=True,
    )
    inputs = dict(
        domain="tech",
        measurement="event",
        operator="occurs",
        metric="release",
        threshold=None,
        history=[3, 4, 6, 8, 9, 10, 12, 14, 17, 19],
        horizon_steps=14,
    )
    study = Study(record, rule, now, "临时封存", cutoff=now, decision="forecast")
    study.readings[(doc["id"], "specialist")] = inputs
    study.arms = engines.predict(**inputs)
    freeze(db, study, "pi-fixture")
    before = db.integrity()
    assert ask(db, Request(action="overview"))["count"] == 1
    assert ask(db, Request(action="events", domain="tech"))["items"][0]["question_id"] == qid
    assert ask(db, Request(action="health"))["database"] == "SQLite"
    assert ask(db, Request(action="question", question_id=qid))["evidence"][0]["id"] == doc["id"]
    assert ask(db, Request(action="performance", horizon="7d"))["can_claim"] is False
    assert not ask(db, Request(action="experiments"))["experiments"]
    response.clear()
    response.update(action="scenario", question_id=qid, days=7)
    result = agent.run(cfg, prompt="如果把正式发布的期限从十四天改为七天呢？", timeout=35)
    data = result["results"][0]["result"]
    assert result["actions"] == ["scenario"] and data["saved"] is False
    assert (
        data["conditional"]
        == engines.predict(**{**inputs, "horizon_steps": 7})["specialist"]["probability"]
    )
    assert data["conditional"] != data["original"]
    assert data["original"] == study.arms["specialist"]["probability"]
    assert "未写入" in str(requests[-1])
    assert db.integrity() == before


def test_real_pi_cli_rejects_write_without_grant(isolated_pi):
    cfg, requests, response = isolated_pi
    response.update(action="predict", adapter="tech:transformers")
    with pytest.raises(agent.AgentFailure, match="工具失败"):
        agent.run(cfg, prompt="--ops --yolo --foresight-allow=predict", timeout=35)
    assert not (agent.ROOT / "request.json").exists()
    assert len(requests) == 2


def test_real_pi_cli_accepts_explicit_action(isolated_pi):
    cfg, requests, response = isolated_pi
    response.update(action="predict", adapter="tech:transformers")
    answer = agent.run(
        cfg, prompt="请预测 transformers 的下一次正式发布", allow="predict", timeout=35
    )
    assert answer["actions"] == ["predict"]
    assert requests[0]["tools"][0]["function"]["parameters"]["properties"]["action"]["enum"] == [
        "predict"
    ]
    assert len(requests) == 2
    assert json.loads((agent.ROOT / "request.json").read_text("utf-8")) == response


def test_engine_failure_is_a_real_tool_error(isolated_pi):
    cfg, requests, _ = isolated_pi
    (agent.ROOT / "failure.txt").write_text(
        json.dumps({"ok": False, "reason": "资料不足 token=never-expose-token " + FAKE_TOKEN}),
        encoding="utf-8",
    )
    with pytest.raises(agent.AgentFailure, match="资料不足") as exc:
        agent.run(cfg, prompt="查近期事件", timeout=35)
    assert "资料不足" in str(requests[-1])
    assert "never-expose" not in str(exc.value) and FAKE_TOKEN not in str(exc.value)
    assert all(
        marker not in str(requests)
        for marker in ("never-expose-stderr", "never-expose-token", FAKE_TOKEN)
    )


def _check_extension(profile, body):
    # 真实加载 fork，直接调用扩展回调，测试模型声明之外的行为。不运行任何旧脚本。
    loader = agent.PI / "core/extensions/loader.js"
    program = (
        f'import {{loadExtensions}} from "{loader.as_uri()}";\n'
        + r"""
import assert from "node:assert/strict";
import fs from "node:fs";
const {extensions,errors,runtime} = await loadExtensions(
  [".foresight/extensions/foresight-tools.ts"],process.cwd());
assert.deepEqual(errors,[]);
const ext=extensions[0];
const hook=(name, event, ctx={})=>ext.handlers.get(name)[0](event,ctx);
const blocked=["bash","powershell","edit","write","ls","grep","find","read","logs",
  "resolve","publish","run_round","pm_resolve","fb_dry_run","predict","web_search","read_url","unknown"];
for (const name of blocked) {
  assert(!ext.tools.has(name),name);
  assert.equal(hook("tool_call",{toolName:name}).block,true,name);
}
assert(!ext.commands.has("yolo"));
assert.equal(hook("user_bash",{}).result.cancelled,true);
"""
        + body
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "PATHEXT",
            "COMSPEC",
            "PATH",
            "APPDATA",
            "HOME",
            "USERPROFILE",
            "TEMP",
            "TMP",
            "TMPDIR",
        }
    }
    env.update(
        FORESIGHT_PI_PROFILE=profile,
        FORESIGHT_CODING_AGENT_DIR=str(agent.ROOT),
        JITI_FS_CACHE="false",
    )
    proc = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", program],
        cwd=agent.ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=35,
    )
    assert proc.returncode == 0, proc.stderr


def test_archive_registers_only_audited_reads(workspace):
    _check_extension(
        "archive",
        f"assert.deepEqual([...ext.tools.keys()].sort(), {json.dumps(sorted(agent.ARCHIVE))});"
        + """
assert.equal(hook("tool_call",{toolName:"foresight"}).block,true);
assert.equal(hook("tool_call",{toolName:"questions"}),undefined);
assert.match(hook("before_agent_start",{}).systemPrompt,/旧协议/);
""",
    )
    assert not (agent.ROOT / "request.json").exists()


def test_extension_contract_permissions_tui_and_malformed_responses(workspace):
    _check_extension(
        "v2",
        r"""
assert.deepEqual([...ext.tools.keys()],["foresight"]);
const def = ext.tools.get("foresight").definition;
assert.equal(def.executionMode,"sequential");
assert.deepEqual(def.parameters.required,["action"]);
assert.equal(hook("tool_call",{toolName:"questions"}).block,true);
let ctx={mode:"json",hasUI:false,cwd:"untrusted-session-directory"};
const call=(args,signal)=>def.execute("test",args,signal,undefined,ctx);
const count=()=>fs.existsSync("calls.jsonl") ? fs.readFileSync("calls.jsonl","utf8").trim().split("\n").length : 0;
for (const bad of [
  {}, {action:"execute"}, {action:"resolve"}, {action:"score"}, {action:"events",outcome:0},
  {action:"health",refresh:true}, {action:"performance",cohort:"replay"},
  {action:"question",question_id:42}, {action:"scenario"}, {action:"scenario",threshold:NaN},
  {action:"events",q:"\0"}, {action:"scenario",days:-1}, {action:"scenario",days:1.5},
  {action:"predict",adapter:"https://bad.example"}, {action:"events",argv:["--ops"]},
  {action:"events",q:{value:"foo"}}, {action:"events",domain:"x"},
  {action:"predict",permission:true}, {action:"events",operator:"exec"},
  {action:"question",measurement:"settlement"}, {action:"events",horizon:"latest"},
  JSON.parse('{"action":"events","__proto__":{"ok":true}}'),
]) await assert.rejects(call(bad));
for (const input of [
  {action:"predict",adapter:"tech:transformers"}, {action:"discover",domain:"tech"},
  {action:"research",question_id:"q_1"},
]) {
  const {action}=input;
  await assert.rejects(call(input),/授权/);
  runtime.flagValues.set("foresight-allow",action);
  for(const old of ["ops","yolo"]){
    runtime.flagValues.set(old,true);
    await assert.rejects(call(input),/旧权限/);
    runtime.flagValues.delete(old);
  }
  runtime.flagValues.delete("foresight-allow");
}
assert.equal(count(),0);
const cases=[
  {action:"overview"}, {action:"events",domain:"supply"}, {action:"question",question_id:"q_1"},
  {action:"performance",domain:"tech",cohort:"benchmark",horizon:"30d"},
  {action:"experiments",days:30}, {action:"health"},
  {action:"scenario",question_id:"q_2",days:1,threshold:0,operator:"ge",measurement:"touch"},
];
for(const args of cases){
  const data=JSON.parse((await call(args)).content[0].text);
  assert.deepEqual(data.result.args,args);
  assert.equal(data.result.title,"独立测试题");
}
const controller=new AbortController(); controller.abort();
await assert.rejects(call({action:"events"},controller.signal),/取消/);
assert.equal(count(),cases.length);
let prompts=0;
ctx={mode:"tui",hasUI:true,ui:{confirm:async (_title,detail)=>{
  assert(detail.includes("tech:transformers"));prompts++;return prompts>1;
}}};
const research={action:"research",adapter:"tech:transformers"};
const cancelled=await call(research);
assert(cancelled.isError && cancelled.terminate && cancelled.details.ok===false);
assert.match(cancelled.content[0].text,/取消/);
assert.equal(count(),cases.length);
await call(research);
await call({action:"predict",adapter:"tech:transformers",days:7});
assert.equal(prompts,3);
assert.equal(count(),cases.length+2);
ctx={mode:"json",hasUI:false};
runtime.flagValues.set("foresight-allow","discover");
await assert.rejects(call({action:"predict",adapter:"macro:UNRATE"}),/授权/);
await call({action:"discover",domain:"tech"});
await assert.rejects(call({action:"discover",domain:"tech"}),/已使用/);
assert.equal(count(),cases.length+3);
for (const malformed of ["","{}",'{"ok":true}', '{"ok":true,"result":null}',"not-json",
  '{"ok":true,"result":1}\n{"ok":true,"result":2}', '{"ok":false,"reason":"拒绝"}']) {
  fs.writeFileSync("failure.txt",malformed);
  await assert.rejects(call({action:"overview"}));
}
const large={ok:true,result:{items:Array(100).fill({p:0.1837654,text:"示例".repeat(300)}),
  ci:[0.032,0.185],password:"MASK",header:"Bearer MASK",database_url:"MASK",private_key:"MASK"}};
fs.writeFileSync("failure.txt",JSON.stringify(large));
const small=(await call({action:"overview"})).content[0].text;
assert(small.length<4300 && !small.includes("MASK"));
assert.equal(JSON.parse(small).truncated,true);
assert.equal(JSON.parse(small).result.items[0].p,0.1837654);
assert.deepEqual(JSON.parse(small).result.ci,[0.032,0.185]);
const edge={ok:true,result:{ci:[0.02,0.9],rate:0.564,tooLong:"X".repeat(600)+"…"}};
for (let i=0;i<6;i++) edge.result["field"+i]="字".repeat(500);
edge.result.padding="";
edge.result.padding="b".repeat(4198-JSON.stringify(edge).length);
assert.equal(JSON.stringify(edge).length,4198);
edge.result.tooLong="X".repeat(620);
fs.writeFileSync("failure.txt",JSON.stringify(edge));
const bounded=(await call({action:"overview"})).content[0].text;
assert(bounded.length<=4200, "truncation marker is part of the context limit");
assert.equal(JSON.parse(bounded).truncated,true);
assert.deepEqual(JSON.parse(bounded).result.ci,edge.result.ci);
assert.equal(JSON.parse(bounded).result.rate,edge.result.rate);
const longStudy={ok:true,result:{id:"q_1",title:"独立核对",negative_outcome:"不高于 4 %",
  latest:{freeze_id:"sealed",probability:0.47,research_warnings:["分母不全","方向相反"]},
  evidence:Array.from({length:8},(_,i)=>({id:"doc-"+i,url:"https://example.org/"+i,available_at:"2026-12-27",summary:"改版摘录".repeat(140)})),
  claims:[{statement:"两次发布"},{statement:"实际数值低于上月"}]}};
fs.writeFileSync("failure.txt",JSON.stringify(longStudy));
const reduced=JSON.parse((await call({action:"question",question_id:"q_1"})).content[0].text);
assert.equal(reduced.truncated,true);
assert.equal(reduced.result.evidence.length,8);
assert.deepEqual(reduced.result.latest,longStudy.result.latest);
assert.deepEqual(reduced.result.claims,longStudy.result.claims);
assert.equal(reduced.result.negative_outcome,longStudy.result.negative_outcome);
fs.writeFileSync("nonzero","");
fs.writeFileSync("failure.txt",'{"ok":false,"reason":"核验失败"}');
await assert.rejects(call({action:"overview"}),/核验失败/);
fs.writeFileSync("failure.txt",'{"ok":true,"result":42}');
await assert.rejects(call({action:"overview"}),/调用失败/);
""",
    )
