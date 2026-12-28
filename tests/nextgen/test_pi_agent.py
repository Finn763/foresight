"""不启动模型，验证 pi 启动器对权限、环境、进程和 JSONL 事件的处理。"""

import json
import subprocess
from pathlib import Path

import pytest

from predictor.nextgen import local
from predictor.nextgen.common import Config
from scripts import pi_agent as agent


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    # 仅允许测试临时目录中的 profile，不继承机器上的本地服务/生产库地址。
    monkeypatch.setenv("FORESIGHT_CODING_AGENT_DIR", str(tmp_path / "old"))
    monkeypatch.setenv("FORESIGHT_DATABASE_URL", "postgresql://invalid")
    monkeypatch.setattr(local, "pi_env", lambda cfg: pytest.fail("不应启动真实服务"))
    return Config(
        _env_file=None,
        home=tmp_path,
        local_home=tmp_path,
        database_url=None,
        provider="auto",
        offline=False,
        model_enabled=True,
    )


def _events(action="events"):
    call = {"toolName": "foresight", "toolCallId": "call_1"}
    return [
        {"type": "agent_start"},
        {"type": "tool_execution_start", **call, "args": {"action": action}},
        {
            "type": "tool_execution_end",
            **call,
            "isError": False,
            "result": {
                "details": {"action": action, "ok": True},
                "content": [{"type": "text", "text": '{"ok":true,"result":[]}'}],
            },
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "stopReason": "stop",
                "content": [{"type": "text", "text": "暂无\u2028数据"}],
            },
        },
        {"type": "agent_end", "willRetry": False},
    ]


def _jsonl(events):
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in events).encode()


@pytest.mark.parametrize(
    "case",
    [
        "zero",
        "empty",
        "truncated",
        "aborted",
        "incomplete",
        "duplicate",
        "failed",
        "missing_data",
        "wrong_action",
        "missing_start",
        "retry",
        "wrong_tool",
        "missing_trailer",
    ],
)
def test_print_requires_matching_tool_and_complete_answer(case):
    events = _events()
    if case == "zero":
        del events[1:3]
    elif case == "empty":
        events[3]["message"]["content"] = []
    elif case == "truncated":
        events[3]["message"]["stopReason"] = "length"
    elif case == "aborted":
        events.append({"type": "agent_settled", "aborted": True})
    elif case == "incomplete":
        del events[2]
    elif case == "duplicate":
        events.append(events[-1])
    elif case == "failed":
        events[2]["isError"] = True
    elif case == "missing_data":
        events[2]["result"]["content"][0]["text"] = '{"ok":true}'
    elif case == "wrong_action":
        events[2]["result"]["details"]["action"] = "predict"
    elif case == "missing_start":
        events.pop(0)
    elif case == "retry":
        events[-1]["willRetry"] = True
    elif case == "wrong_tool":
        events[1]["toolName"] = events[2]["toolName"] = "read"
    elif case == "missing_trailer":
        events.pop()
    with pytest.raises(agent.AgentFailure):
        agent._answer(_jsonl(events), False, None)


def test_one_shot_authorization_is_bound_to_the_action():
    assert agent._answer(_jsonl(_events()), False, None)["answer"] == "暂无\u2028数据"
    for action in agent.WRITES:
        assert agent._answer(_jsonl(_events(action)), False, action)["actions"] == [action]
        with pytest.raises(agent.AgentFailure, match="授权不符"):
            agent._answer(_jsonl(_events(action)), False, None)
        with pytest.raises(agent.AgentFailure, match="授权不符"):
            agent._answer(_jsonl(_events()), False, action)
    for raw in (b"private-log\n", b"\xff", b"[]", b"123"):
        with pytest.raises(agent.AgentFailure, match="事件"):
            agent._answer(raw, False, None)


def test_fallback_uses_existing_provider_without_changing_profile(cfg, tmp_path, monkeypatch):
    profile = tmp_path / "old"
    profile.mkdir()
    settings = profile / "settings.json"
    settings.write_text('{"fixture":true}')
    monkeypatch.setenv("NODE_OPTIONS", "--require=ignore.js")
    env, args = agent._environment(cfg, tmp_path / "session")
    assert not args and env["FORESIGHT_CODING_AGENT_DIR"] == str(profile)
    assert "NODE_OPTIONS" not in env and "FORESIGHT_DATABASE_URL" not in env
    assert settings.read_text() == '{"fixture":true}'
    cfg.offline = True
    with pytest.raises(agent.AgentFailure, match="离线"):
        agent._environment(cfg, tmp_path)


def test_installed_broken_local_never_falls_back(cfg, monkeypatch):
    def failure(config):
        raise RuntimeError("unknown private diagnostic")

    monkeypatch.setattr(local, "pi_env", failure)
    cfg.provider = "local"
    with pytest.raises(agent.AgentFailure, match="未切换") as exc:
        agent._environment(cfg, Path(cfg.home))
    assert "diagnostic" not in str(exc.value)


@pytest.mark.parametrize(
    "args", [["--ops"], ["--yolo"], ["--model", "x"], ["-e", "extra.ts"], ["--allow", "resolve"]]
)
def test_rejects_broad_or_provider_flags(args, cfg):
    with pytest.raises(SystemExit) as exc:
        agent.main(args)
    assert exc.value.code == 2


def test_tui_print_and_failures_are_separate(cfg, monkeypatch):
    monkeypatch.setattr(agent, "_command", lambda archive: ["node", "cli.js"])
    monkeypatch.setattr(
        agent, "_environment", lambda config, session: ({}, ["--provider", "foresight-local"])
    )
    monkeypatch.setattr(agent.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(agent.sys.stdout, "isatty", lambda: True)
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if kwargs.get("timeout") == 1:
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(
            cmd, 2 if kwargs.get("timeout") == 2 else 0, _jsonl(_events()), b"private diagnostics"
        )

    monkeypatch.setattr(agent.subprocess, "run", run)
    with pytest.raises(agent.AgentFailure):
        agent.run(cfg, archive=True, prompt="预测", allow="predict")
    with pytest.raises(agent.AgentFailure):
        agent.run(cfg, allow="research")
    assert not calls
    assert agent.run(cfg, archive=True) is None
    cmd, kwargs = calls[-1]
    assert "-p" not in cmd and "input" not in kwargs and "capture_output" not in kwargs
    assert kwargs["env"]["FORESIGHT_PI_PROFILE"] == "archive"
    assert agent.run(cfg, prompt="@a.txt")["ok"]
    cmd, kwargs = calls[-1]
    assert "@a.txt" not in cmd and kwargs["input"] == b"@a.txt" and kwargs["shell"] is False
    for seconds in (1, 2):
        with pytest.raises(agent.AgentFailure, match="超时|退出") as exc:
            agent.run(cfg, prompt="事件", timeout=seconds)
        assert "private" not in str(exc.value)


def test_unmetered_conversation_never_starts(cfg, monkeypatch):
    monkeypatch.setattr(agent, "_command", lambda archive: ["node", "cli.js"])
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **kw: pytest.fail("unmetered provider"))
    with pytest.raises(agent.AgentFailure, match="统一计费"):
        agent.run(cfg, prompt="查看事件")


def test_cli_json_output_has_no_internal_event_stream(monkeypatch, capsys, cfg):
    monkeypatch.setattr(agent, "Config", lambda: cfg)
    monkeypatch.setattr(
        agent, "run", lambda *a, **kw: agent._answer(_jsonl(_events()), False, None)
    )
    assert agent.main(["-p", "关注哪些事件", "--json"]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["actions"] == ["events"] and "toolCallId" not in str(reply)
    assert agent.main(["--json"]) != 0
    assert json.loads(capsys.readouterr().out)["ok"] is False
