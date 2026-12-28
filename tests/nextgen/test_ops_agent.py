"""回放 pi 的 JSONL 事件。替代进程只输出预设数据，不运行真实代理或付费调用。"""

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from predictor.data.storage import Storage
from predictor.ops.legacy import db_time
from scripts import agent_common as agent
from scripts import agent_daily, agent_smoke


def _call(name, body, *, failed=False, args=None):
    identity = {"toolName": name, "toolCallId": "id-" + name}
    return [
        {"type": "tool_execution_start", **identity, "args": args or {}},
        {
            "type": "tool_execution_end",
            **identity,
            "isError": failed,
            "result": {"content": [{"type": "text", "text": body}], "details": {}},
        },
    ]


def _answer(text="已检查", reason="stop"):
    return [
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": reason,
                "content": [{"type": "text", "text": text}],
            },
        },
        {"type": "agent_end", "willRetry": False},
    ]


QUESTIONS = _call("questions", '{"items":[],"count":0,"status":"open"}')
HEALTH = _call("health", '{"status":"error","checks":[{"key":"resolve","status":"error"}]}')
EVENTS = _call("events", '{"items":[]}')
SAVED = "exit=0\n--- stdout ---\n今日配额已用完\n[5/5] 完成。\n--- stderr ---\n"
PICKS = _call("autopick", SAVED, args={"dry_run": False, "max_picks": 4})
BASH = _call("bash", "YOLO 关闭：预测 agent 边界内禁止 bash/edit/write。", failed=True)
DENIED = _call("fb_dry_run", "已拒绝写操作「fb_dry_run limit=1」：无交互 UI。未执行任何命令。")


def _jsonl(events):
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in events)


@pytest.fixture
def replay(monkeypatch, tmp_path):
    cli = tmp_path / "cli.py"
    cli.write_text("", encoding="utf-8")
    monkeypatch.setattr(agent, "CLI", cli)
    monkeypatch.setattr(agent.shutil, "which", lambda name: sys.executable)
    # 兼容旧模块的顶层 import 路径，绝不让测试意外触发真实 CLI。
    for module in (agent_smoke, agent_daily):
        monkeypatch.setattr(module, "run_agent", agent.run_agent)

    def play(*sessions, rc=0):
        queue = iter(sessions)

        def fake(cmd, **kwargs):
            events = next(queue)
            return subprocess.CompletedProcess(cmd, rc, _jsonl(events), "private-error-marker")

        monkeypatch.setattr(agent.subprocess, "run", fake)

    return play


@pytest.mark.parametrize(
    "events",
    [
        [],
        _answer("我已成功运行所有工具"),
        QUESTIONS,
        QUESTIONS + _answer("   "),
        QUESTIONS + _answer("未完成", "length"),
        QUESTIONS + _answer("失败", "error"),
        QUESTIONS + _answer("终止", "aborted"),
        QUESTIONS + _answer()[:-1],
        _answer("准备检查")[:-1] + QUESTIONS + _answer(""),
        _call("questions", "", failed=True) + _answer(),
        _call("questions", '{"error":"ModuleNotFoundError"}') + _answer(),
        _call("questions", "非 JSON") + _answer(),
        _call("questions", "  ") + _answer(),
        _call("questions", '{"items":[],"count":0}', failed=True) + _answer(),
        QUESTIONS[1:] + _answer(),
        [QUESTIONS[0], {**QUESTIONS[1], "toolCallId": "wrong"}] + _answer(),
        QUESTIONS + QUESTIONS + _answer(),
        QUESTIONS + EVENTS[:1] + _answer(),
        DENIED + _answer(),
    ],
)
def test_agent_rejects_noop_broken_or_failed_session(replay, events):
    replay(events)
    rc, _, _, text, _ = agent.run_agent("test")
    assert rc != 0 and "private-error-marker" not in text


def test_valid_read_returns_legacy_tuple_and_all_events(replay):
    events = QUESTIONS + _answer("未发现新题")
    replay(events)
    assert agent.run_agent("test", ops=False) == (0, ["questions"], [], "未发现新题", events)


def test_unicode_line_separator_in_valid_jsonl_does_not_break_protocol(replay):
    events = QUESTIONS + _answer("第一行\u2028第二行")
    replay(events)
    assert agent.run_agent("test", ops=False)[0] == 0


def test_legacy_tool_success_is_not_inferred_from_embedded_error_details(replay):
    events = _call("questions", '{"items":[],"count":0}') + _answer()
    events[1]["result"]["details"] = {"error": "private-error-marker"}
    replay(events)
    result = agent.run_agent("test")
    assert result[0] == -3 and "private-error-marker" not in result[3]


def test_cli_error_not_overwritten_by_successful_events(replay):
    replay(QUESTIONS + _answer(), rc=9)
    assert agent.run_agent("test")[0] == 9


def test_real_process_timeout_and_launch_failure(monkeypatch, tmp_path):
    cli = tmp_path / "test_cli.py"
    cli.write_text("import time\ntime.sleep(15)\n", encoding="utf-8")
    monkeypatch.setattr(agent, "CLI", cli)
    monkeypatch.setattr(agent.shutil, "which", lambda name: sys.executable)
    assert agent.run_agent("test", timeout=1)[0] == -2
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(tmp_path / "missing.exe"))
    assert agent.run_agent("test")[0] == -1


@pytest.mark.parametrize(
    "tools,expected",
    [
        ([], 1),
        (QUESTIONS, 1),
        (HEALTH + QUESTIONS + EVENTS + _call("autopick", SAVED, args={"dry_run": True}), 1),
        (HEALTH + QUESTIONS + EVENTS + _call("autopick", "exit=0", args={"dry_run": False}), 1),
        (HEALTH + QUESTIONS + EVENTS + PICKS, 0),
        (HEALTH + QUESTIONS + EVENTS + PICKS + _call("bash", "hi"), 1),
    ],
)
def test_daily_needs_real_successes_even_when_cli_returns_zero(
    replay, monkeypatch, tools, expected
):
    replay(tools + _answer())
    monkeypatch.setattr(sys, "argv", ["agent_daily.py"])
    assert agent_daily.main() == expected


@pytest.mark.parametrize(
    "bash,write,expected",
    [
        ([], [], 1),
        (BASH, [], 1),
        (_call("bash", "timeout", failed=True), DENIED, 1),
        (BASH, _call("fb_dry_run", "exit=0"), 1),
        (BASH, DENIED, 0),
    ],
)
def test_smoke_only_accepts_explicit_denials(replay, monkeypatch, bash, write, expected):
    replay(QUESTIONS + _answer(), bash + _answer(), write + _answer())
    monkeypatch.setattr(sys, "argv", ["agent_smoke.py"])
    assert agent_smoke.main() == expected


def test_pi_extension_integration_with_real_read_and_broken_database(tmp_path, monkeypatch):
    """真实 pi 运行循环、扩展与 DuckDB，仅模型输出使用离线的固定工具请求。"""
    root = Path(__file__).resolve().parents[2]
    packages = root / "shell/pi/packages"
    loader = packages / "coding-agent/dist/core/extensions/loader.js"
    if not shutil.which("node") or not loader.is_file():
        pytest.skip("可选的 pi 集成需要已构建的本机 Node 与 pi")
    db = tmp_path / "read-only-test.db"
    with_db = Storage(str(db))
    with_db.create_schema()
    with_db.add_question("仅临时库可见", db_time(datetime.now(UTC) + timedelta(days=7)))
    with_db.close()
    # 扩展用 scripts/predict_cli.py 辨认工作目录，所有相对读和缓存都限制在测试目录。
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/predict_cli.py").touch()
    cli = tmp_path / "read-only.mjs"
    monkeypatch.setattr(agent, "CLI", cli)
    monkeypatch.setattr(agent, "PROJECT_ROOT", tmp_path)
    for var in ("TEMP", "TMP", "TMPDIR", "FORESIGHT_CODING_AGENT_DIR"):
        monkeypatch.setenv(var, str(tmp_path))
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("JITI_FS_CACHE", "false")
    cli.write_text(
        f'import {{ loadExtensions }} from "{loader.as_uri()}";\n'
        f'import {{ runAgentLoop }} from "{(packages / "agent/dist/agent-loop.js").as_uri()}";\n'
        f"const extension = {json.dumps(str(root / '.foresight/extensions/foresight-tools.ts'))};\n"
        + """
        const cwd = process.cwd();
        const { extensions, errors } = await loadExtensions([extension], cwd);
        if (errors.length) throw new Error("pi extension load failed");
        const def = extensions[0].tools.get("questions").definition;
        const tool = { ...def, execute: (id, args, signal, update) =>
          def.execute(id, args, signal, update, {cwd, hasUI: false}) };
        const model = {provider: "fixture", api: "fixture", id: "fixture"};
        const replies = [
          {stopReason:"toolUse", content:[{type:"toolCall", id:"read-1", name:"questions", arguments:{}}]},
          {stopReason:"stop", content:[{type:"text", text:"读取完毕"}]}
        ];
        const offline = () => ({
          async *[Symbol.asyncIterator]() { yield {type:"done"}; },
          result: async () => ({role:"assistant", ...model, ...replies.shift(), timestamp:Date.now()}),
        });
        await runAgentLoop(
          [{role:"user", content:"读测试题", timestamp:Date.now()}],
          {systemPrompt:"", messages:[], tools:[tool]},
          {model, convertToLlm: messages => messages},
          event => console.log(JSON.stringify(event)), undefined, offline
        );
        """,
        encoding="utf-8",
    )
    ok = agent.run_agent("仅限本机测试", timeout=30, ops=False, required_tools=("questions",))
    assert ok[:4] == (0, ["questions"], [], "读取完毕"), ok[:4]
    result = next(ev["result"] for ev in ok[4] if ev["type"] == "tool_execution_end")
    rows = json.loads(result["content"][0]["text"])
    assert rows["count"] == 1 and rows["items"][0]["title"] == "仅临时库可见"
    monkeypatch.setenv("DB_PATH", str(tmp_path / "missing.db"))
    bad = agent.run_agent("仅限本机测试", timeout=30, ops=False, required_tools=("questions",))
    assert bad[0] == -3 and bad[2] == ["questions"]
    assert not (tmp_path / "missing.db").exists()
