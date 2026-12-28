"""启动一次 pi 非交互会话，按事件流校验工具执行和最终答复。"""

import json
import re
import shutil
import subprocess
from pathlib import Path

from predictor.ops.cutover import protected

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_PI_CLI = PROJECT_ROOT / "shell" / "pi" / "packages" / "coding-agent" / "dist" / "cli.js"
CLI = _PI_CLI


def _text(message: dict) -> str:
    blocks = message.get("content")
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        block["text"].strip()
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block["text"].strip()
    )


def _blocked(name: str, event: dict, body: str) -> bool:
    # pi 的 tool_call 钩子拒绝 bash 会标记 isError。扩展 writeGate 却返回普通文本。
    if name == "bash":
        return (
            event.get("isError") is True and "YOLO 关闭" in body and "禁止 bash/edit/write" in body
        )
    return (
        name == "fb_dry_run"
        and event.get("isError") is False
        and body.startswith("已拒绝写操作「fb_dry_run")
        and "未执行" in body
    )


def _successful(name: str, event: dict, args: dict, body: str) -> bool:
    result = event["result"]
    if event.get("isError") is not False or not body or result.get("isError"):
        return False
    details = result.get("details")
    if isinstance(details, dict) and (
        details.get("error")
        or details.get("isError")
        or details.get("ok") is False
        or details.get("exitCode") not in (None, 0)
    ):
        return False
    if result.get("error") or body.startswith(
        ("已拒绝写操作", "用户取消了写操作", "确认对话框不可用")
    ):
        return False
    if name == "autopick":
        # 生产写通道返回 runWriteScript 的退出码与 stdout。配额耗尽也会正常走到第 5 步。
        return (
            args.get("dry_run") is False
            and args.get("max_picks", 4) == 4
            and body.splitlines()[0] == "exit=0"
            and "[5/5] 完成" in body
            and "[dry-run]" not in body
        )
    # runReadJson 捕获 Python 异常并编码成 {"error": ...}，进程退出码依然可能为 0。
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return name not in {"health", "questions", "events"} and not body.startswith(("exit=", "{"))
    if not isinstance(payload, dict):
        return False
    if "error" in payload or payload.get("ok") is False or payload.get("success") is False:
        return False
    if name == "health":
        # 被测服务报红仍是一次成功的读取，必须把真实状态交给日报。
        return (
            args.get("refresh", False) is False
            and payload.get("status") in ("ok", "warn", "error")
            and isinstance(payload.get("checks"), list)
            and bool(payload["checks"])
        )
    if name == "questions":
        return (
            isinstance(payload.get("items"), list)
            and type(payload.get("count")) is int
            and payload["count"] >= len(payload["items"])
        )
    if name == "events":
        return isinstance(payload.get("items"), list)
    return bool(payload)


def _inspect(events: list[dict], *, required_tools: tuple[str, ...], expected_denial: str | None):
    tools, failures = [], []
    pending = {}
    seen = set()
    final = ""
    ended = False
    invalid = False
    for event in events:
        kind = event.get("type")
        if kind == "agent_start":
            final, ended = "", False
        elif kind == "agent_end":
            ended = not event.get("willRetry") and bool(final)
        elif kind == "message_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                final = (
                    _text(msg)
                    if msg.get("stopReason") == "stop" and not msg.get("errorMessage")
                    else ""
                )
                ended = False
        elif kind in ("tool_execution_start", "tool_execution_end"):
            final, ended = "", False  # 调用前的「我马上执行」不能当作最终答复
            name, key = event.get("toolName"), event.get("toolCallId")
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[\w.:-]+", name)
                or not isinstance(key, str)
                or not key
            ):
                invalid = True
                continue
            if kind == "tool_execution_start":
                if key in seen or not isinstance(event.get("args"), dict):
                    invalid = True
                    continue
                seen.add(key)
                pending[key] = (name, event["args"])
                continue
            tools.append(name)
            started, args = pending.pop(key, (None, {}))
            result = event.get("result")
            if started != name or not isinstance(result, dict):
                invalid = True
                failures.append(name)
                continue
            body = _text(result)
            if expected_denial:
                if name != expected_denial or not _blocked(name, event, body):
                    invalid = True
                failures.append(name)
            elif not _successful(name, event, args, body):
                failures.append(name)

    if invalid or pending:
        error = "工具事件缺失、重复、不匹配或未证实拦截"
    elif not tools:
        error = "没有完成任何工具调用"
    elif expected_denial:
        error = "" if tools == [expected_denial] else "未取得唯一明确的拒绝记录"
    elif failures:
        error = "工具失败、结果为空或与调用契约不符"
    elif required_tools and set(tools) != set(required_tools):
        error = "缺少必需工具或调用了授权范围外的工具"
    elif tools.count("autopick") > 1:
        error = "自主选题重复执行"
    else:
        error = ""
    if not error and not (ended and final):
        error = "最终答复为空、截断或会话未完成"
    return tools, failures, final, error


def run_agent(
    prompt: str,
    *,
    timeout: int = 1200,
    ops: bool = True,
    required_tools: tuple[str, ...] = (),
    expected_denial: str | None = None,
) -> tuple[int, list[str], list[str], str, list[dict]]:
    """沿用 (退出码, 工具名, 失败工具, 文本或诊断, 全部事件) 五元组。

    -1 环境或启动故障，-2 超时，-3 JSONL 或执行契约失败，子进程非零码优先保留。
    required_tools 同时限制 pi 可用工具。expected_denial 只用于两项负向权限冒烟。
    """
    node = shutil.which("node")
    if node is None or not CLI.is_file():
        return -1, [], [], "环境缺失，请检查 Node 和 pi CLI 构建产物", []
    if timeout <= 0:
        return -2, [], [], "超时时间必须为正数", []
    cmd = [node, str(CLI), "-p", prompt, "--mode", "json", "--no-session"]
    if ops:
        cmd.append("--ops")
    if expected_denial:
        if required_tools or expected_denial not in {"bash", "fb_dry_run"}:
            raise ValueError("无效的权限冒烟配置")
        cmd.extend(["--tools", expected_denial])
    elif required_tools:
        cmd.extend(["--tools", ",".join(required_tools)])
    # 两个旧脚本共享这一处真实会话启动点。保留指向独立离线回放程序的注入。
    if CLI == _PI_CLI and (protected() or protected(PROJECT_ROOT)):
        return -1, [], [], "新协议已启用，已停用旧版付费 agent 会话", []
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return -2, [], [], f"agent 会话超时（>{timeout}s），核实已执行的写操作后再处理", []
    except OSError as exc:
        return -1, [], [], f"无法启动 agent（{type(exc).__name__}）", []

    events = []
    malformed = False
    # U+2028/U+2029 可能是 JSON 字符串中的正文，不能按 splitlines() 断行。
    for line in (proc.stdout or "").split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            if isinstance(event, dict):
                events.append(event)
            else:
                malformed = True
        except (ValueError, RecursionError):
            malformed = True
    tools, failures, text, error = _inspect(
        events,
        required_tools=required_tools,
        expected_denial=expected_denial,
    )
    if malformed:
        error = "pi JSONL 事件流损坏"
    if proc.returncode:
        error = f"pi 子进程异常退出（rc={proc.returncode}）"
    return proc.returncode or (-3 if error else 0), tools, failures, error or text, events
