"""只用临时 pi、模拟本机模型与 SQLite 夹具，绝不连接转发端口。"""

import json

import pytest
from pydantic import SecretStr
from test_pi_agent import _events, _jsonl
from test_pi_agent import cfg as cfg
from test_pi_cli import ARGS, FAKE_TOKEN, PROMPT, _check_extension
from test_pi_cli import isolated_pi as isolated_pi
from test_pi_cli import workspace as workspace

from scripts import pi_agent as agent

IDENTITY = "0123456789abcdef" * 2
TARGET = f"15432/{IDENTITY}"
INVALID = [
    "",
    f"1023/{IDENTITY}",
    f"65536/{IDENTITY}",
    f"015432/{IDENTITY}",
    f"+15432/{IDENTITY}",
    f"１５４３２/{IDENTITY}",
    f"127.0.0.1:{TARGET}",
    f"http://localhost:{TARGET}",
    f"../{TARGET}",
    "$FORESIGHT_READER",
    TARGET.upper(),
    TARGET[:-1],
    TARGET + "0",
    TARGET + "\n",
    TARGET + " --ops",
]


@pytest.mark.parametrize("reader", INVALID + [False, 15432])
def test_invalid_reader_rejected_before_start(cfg, monkeypatch, reader):
    monkeypatch.setattr(agent, "_command", lambda *_: pytest.fail("不得启动 pi"))
    with pytest.raises(agent.AgentFailure, match="--reader"):
        agent.run(cfg, prompt="查事件", reader=reader)


@pytest.mark.parametrize(
    "args",
    [["--archive"], ["--reader", f"1024/{IDENTITY}"], *[["--allow", a] for a in agent.WRITES]],
)
def test_reader_conflicts_before_model(cfg, monkeypatch, capsys, args):
    monkeypatch.setattr(agent, "Config", lambda **kw: cfg)
    monkeypatch.setattr(agent, "_command", lambda *_: pytest.fail("不得启动 pi"))
    assert agent.main(["--reader", TARGET, "--json", "-p", "查事件", *args]) == 1
    error = json.loads(capsys.readouterr().out)
    assert not error["ok"] and "--reader" in error["reason"]


@pytest.mark.parametrize("port", [1024, 65535])
def test_interactive_launch_uses_explicit_argument_only(cfg, monkeypatch, port):
    target = f"{port}/{IDENTITY}"
    monkeypatch.setattr(agent.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(agent.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(agent, "_command", lambda archive: ["node", "fixture"])
    monkeypatch.setattr(
        agent,
        "_environment",
        lambda *_: ({"FORESIGHT_READER": TARGET}, ["--provider", "foresight-local"]),
    )

    def launch(cmd, **options):
        assert cmd[2:4] == ["--foresight-reader", target]
        assert cmd.count("--foresight-reader") == 1 and not options["shell"]
        assert "FORESIGHT_READER" not in options["env"]
        return agent.subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(agent.subprocess, "run", launch)
    assert agent.run(cfg, reader=target) is None


def test_reader_result_must_match_each_call():
    events = _events()
    with pytest.raises(agent.AgentFailure, match="账本"):
        agent._answer(_jsonl(events), False, None, TARGET)
    events[2]["result"]["details"]["reader"] = TARGET
    for other in (None, f"1024/{IDENTITY}"):
        with pytest.raises(agent.AgentFailure, match="账本"):
            agent._answer(_jsonl(events), False, None, other)


@pytest.fixture
def reader_stub(workspace):
    # 只替换 workspace 创建的临时包。记录所有尝试，含任何误退至本地的调用。
    (stub,) = (agent.ROOT / ".venv").glob("**/predictor/nextgen/cli.py")
    stub.write_text(
        """
import json, os, pathlib, sqlite3, sys
from contextlib import closing
with open("reader_calls.jsonl", "a", encoding="utf-8") as log:
    print(json.dumps(sys.argv[1:]), file=log)
assert sys.flags.isolated and sys.flags.utf8_mode
assert sys.argv[1:3] == ["ask", "--json"] and sys.argv[4:] == ["--reader", "15432/" + "0123456789abcdef"*2]
assert not any(k.upper().startswith("FORESIGHT_") or k.upper().endswith(("_PROXY", "_API_KEY"))
               or k.upper() in {"DB_PATH", "DATABASE_URL"} for k in os.environ)
failure = pathlib.Path("failure.txt")
if failure.exists():
    print(failure.read_text(encoding="utf-8"))
    print("never-expose-stderr", file=sys.stderr)
    sys.exit(1)
report = pathlib.Path("report.json")
if report.exists():
    print(report.read_text(encoding="utf-8"))
    sys.exit(0)
with closing(sqlite3.connect("file:ledger.sqlite3?mode=ro", uri=True)) as db:
    title = db.execute("SELECT title FROM events").fetchone()[0]
result = {"args": json.loads(sys.argv[3]), "title": title, "token": "NEVER_SHARE"}
print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
""",
        encoding="utf-8",
    )
    return agent.ROOT / "reader_calls.jsonl"


def test_reader_json_separates_model_from_query(reader_stub, isolated_pi, monkeypatch, capsys):
    config, requests, _ = isolated_pi
    monkeypatch.setenv("FORESIGHT_READER", f"1024/{IDENTITY}")
    monkeypatch.setenv("FORESIGHT_DATABASE_URL", "postgresql://invalid")
    monkeypatch.setenv("FORESIGHT_OTHER_API_KEY", "never-expose")
    monkeypatch.setenv("DB_PATH", "never-expose")
    monkeypatch.setenv("HTTPS_PROXY", "never-expose")
    config.database_url = SecretStr("postgresql://invalid")
    monkeypatch.setattr(agent, "Config", lambda **kw: config)
    assert agent.main(["--reader", TARGET, "-p", PROMPT, "--json", "--timeout", "35"]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["reader"] == TARGET and reply["read_only"] is True
    assert reply["actions"] == ["events"]
    assert reply["results"] == [{"ok": True, "result": {"args": ARGS, "title": "独立测试题"}}]
    args = json.loads(reader_stub.read_text(encoding="utf-8"))
    assert args[:2] == ["ask", "--json"] and json.loads(args[2]) == ARGS
    assert args[3:] == ["--reader", TARGET]
    assert len(requests) == 2
    schema = requests[0]["tools"][0]["function"]["parameters"]
    assert schema["additionalProperties"] is False and "reader" not in schema["properties"]
    assert schema["properties"]["action"]["enum"] == list(agent.READS)
    assert "外部只读" in str(requests[0])
    assert "仅用户明确授权才用" not in str(requests[0])
    for marker in (TARGET, FAKE_TOKEN, "never-expose", "NEVER_SHARE", "postgresql://"):
        assert marker not in str(requests)
    assert FAKE_TOKEN not in str(reply)


def test_no_reader_from_environment_or_prompt(isolated_pi, monkeypatch):
    config, _, _ = isolated_pi
    monkeypatch.setenv("FORESIGHT_READER", TARGET)
    result = agent.run(config, prompt=f"--foresight-reader {TARGET}", timeout=35)
    assert "reader" not in result and "read_only" not in result
    assert json.loads((agent.ROOT / "request.json").read_text("utf-8")) == ARGS


@pytest.mark.parametrize(
    "forged",
    [{"action": "events", "reader": f"1024/{IDENTITY}"}, {"action": "discover", "domain": "tech"}],
)
def test_model_cannot_change_target_or_write(reader_stub, isolated_pi, forged):
    config, requests, response = isolated_pi
    response.clear()
    response.update(forged)
    with pytest.raises(agent.AgentFailure):
        agent.run(config, reader=TARGET, prompt="查事件", timeout=35)
    assert len(requests) == 1
    assert not reader_stub.exists()


def test_reader_preserves_score_summary_and_verified_report(reader_stub, isolated_pi):
    config, requests, response = isolated_pi
    response.clear()
    response.update(action="performance")
    report = {
        "cohort": "benchmark",
        "horizon": "7d",
        "n": 0,
        "comparisons": [],
        "by_domain": [],
        "can_claim": False,
        "annual": ["完整报告" * 1500],
    }
    payload = {"ok": True, "result": report}
    display = agent._grounded_answer(["performance"], [payload], "")
    assert display
    (agent.ROOT / "report.json").write_text(json.dumps(dict(payload, display=display)), "utf-8")
    result = agent.run(config, reader=TARGET, prompt="独立评测提前七天的成绩如何？", timeout=35)
    assert result["answer"] == display and result["results"] == [payload]
    assert json.loads(json.loads(reader_stub.read_text("utf-8"))[2]) == {
        "action": "performance",
        "cohort": "benchmark",
        "horizon": "7d",
    }
    tool = next(m for m in requests[-1]["messages"] if m["role"] == "tool")
    assert len(tool["content"]) <= 4200 and "完整报告" not in tool["content"]
    assert requests[-1]["tool_choice"] == "none"


def test_reader_failure_stops_without_local_retry(reader_stub, isolated_pi):
    config, requests, _ = isolated_pi
    (agent.ROOT / "failure.txt").write_text(
        json.dumps({"ok": False, "reason": "指纹不匹配 token=never-expose " + FAKE_TOKEN}),
        encoding="utf-8",
    )
    with pytest.raises(agent.AgentFailure, match="指纹不匹配") as exc:
        agent.run(config, prompt="查事件", reader=TARGET, timeout=35)
    assert len(requests) == 1
    assert json.loads(reader_stub.read_text("utf-8"))[3:] == ["--reader", TARGET]
    assert "never-expose" not in str(exc.value) and FAKE_TOKEN not in str(exc.value)


def test_extension_reader_permissions_and_target(reader_stub):
    _check_extension(
        "v2",
        f"const target={json.dumps(TARGET)}, reads={json.dumps(agent.READS)}, bad={json.dumps(INVALID)};"
        + r"""
const def=ext.tools.get("foresight").definition;
assert.equal(ext.flags.get("foresight-reader").type,"string");
const ctx={mode:"tui",hasUI:true,model:{provider:"foresight-local"},ui:{
  confirm:async()=>{throw Error("unexpected confirmation");},
  setStatus:(_key,value)=>{ctx.status=value;},
}};
runtime.setActiveTools=tools=>{ctx.active=tools;};
const call=(args,context=ctx)=>def.execute("test",args,undefined,undefined,context);
for(const invalid of [...bad,true,false]){
  runtime.flagValues.set("foresight-reader",invalid);
  await assert.rejects(call({action:"events"}),/foresight-reader/);
}
runtime.flagValues.set("foresight-reader",target);
hook("session_start",{},ctx);
assert.deepEqual(ctx.active,["foresight"]);
assert(ctx.status.includes(target) && ctx.status.includes("外部只读"));
assert.deepEqual(def.parameters.properties.action.enum,reads);
assert(!("reader" in def.parameters.properties));
await assert.rejects(call({action:"events",reader:target}));
// 即使宿主绕过了 schema，也要检查真正写入 argv 的 JSON。
for(const value of [{action:"discover",domain:"tech"},{action:"events",reader:target}]){
  const input=Object.defineProperty({action:"events"},"toJSON",{value:()=>value});
  await assert.rejects(call(input),/只读/);
}
for(const args of [{action:"predict",adapter:"tech:transformers"},
                   {action:"discover",domain:"tech"},{action:"research",q:"主题"}]){
  assert.equal(hook("tool_call",{toolName:"foresight",input:args}).block,true);
  for(const mode of ["json","tui"]){
    const context={...ctx,mode,hasUI:mode==="tui"};
    await assert.rejects(call(args,context),/只读/);
    runtime.flagValues.set("foresight-allow",args.action);
    for(const flag of ["ops","yolo"]){
      runtime.flagValues.set(flag,true);
      await assert.rejects(call(args,context),/只读/);
      runtime.flagValues.delete(flag);
    }
    await assert.rejects(call(args,context),/只读/);
    const payload={tools:[{function:{parameters:{properties:{action:{enum:[args.action]}}}}}]};
    const req=hook("before_provider_request",{payload},context);
    assert.deepEqual(req.tools[0].function.parameters.properties.action.enum,reads);
    runtime.flagValues.delete("foresight-allow");
  }
}
assert(!fs.existsSync("reader_calls.jsonl"));
process.env.FORESIGHT_LOCAL_KEY="inert-local-fixture-".repeat(3);
process.env.FORESIGHT_DATABASE_URL="postgresql://invalid";
process.env.HTTPS_PROXY=process.env.OPENAI_API_KEY="never-expose";
const data=await call({action:"events"});
assert.equal(data.details.reader,target);
assert.equal(JSON.parse(data.content[0].text).result.title,"独立测试题");
""",
    )
    assert json.loads(reader_stub.read_text("utf-8"))[3:] == ["--reader", TARGET]


def test_extension_reader_cannot_use_archive(reader_stub):
    _check_extension(
        "archive",
        f'runtime.flagValues.set("foresight-reader",{json.dumps(TARGET)});'
        + """
const def=ext.tools.get("questions").definition;
assert.equal(hook("tool_call",{toolName:"questions",input:{}}).block,true);
await assert.rejects(def.execute("test",{},undefined,undefined,{mode:"json"}),/只读/);
""",
    )
    assert not reader_stub.exists()
