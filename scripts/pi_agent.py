"""Foresight 预测终端。默认 TUI，-p 单次提问；不把用户文本当 pi 启动参数。"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from predictor.config import Settings
from predictor.nextgen import local
from predictor.nextgen.common import Config, write_json
from predictor.nextgen.presentation import grounded_answer as _grounded_answer

if not __package__:  # 同时支持 python -I scripts/pi_agent.py 和模块导入
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.agent_common import _inspect, _text

ROOT = Path(__file__).resolve().parents[1]
PI = ROOT / "shell/pi/packages/coding-agent/dist"
ARCHIVE = ("questions", "question", "leaderboard", "scoreboard", "calibration", "events")
READS = ("overview", "events", "question", "performance", "experiments", "health", "scenario")
WRITES = ("predict", "discover", "research")


class AgentFailure(Exception):
    """仅携带可安全显示的中文错误，不透传子进程日志、密钥或连接串。"""


def _valid_reader(value: str) -> bool:
    match = isinstance(value, str) and re.fullmatch(r"([1-9][0-9]{3,4})/[0-9a-f]{32}", value)
    return bool(match and 1024 <= int(match[1]) <= 65535)


def _environment(config: Config, session: Path) -> tuple[dict[str, str], list[str]]:
    if not config.model_enabled or config.provider == "none":
        raise AgentFailure("配置已禁用模型，无法启动预测对话。")
    models = []
    if local.selected(config):
        try:
            env = local.pi_env(config)
            profile = Path(env["FORESIGHT_CODING_AGENT_DIR"])
            spec = json.loads((profile / "models.json").read_text(encoding="utf-8"))
            provider = spec["providers"]["foresight-local"]
            if (
                provider["baseUrl"] != local.ENDPOINT
                or provider["apiKey"] != "$FORESIGHT_LOCAL_KEY"
                or not env.get("FORESIGHT_LOCAL_KEY")
                or [item["id"] for item in provider["models"]] != [local.MODEL]
            ):
                raise AgentFailure("本机模型配置与认证要求不符。")
            # pi 默认压缩预留 16384 tokens，超过本机模型总窗口。临时配置不覆盖用户资料。
            write_json(session / "models.json", {"providers": {"foresight-local": provider}})
            write_json(
                session / "settings.json",
                {
                    "compaction": {"reserveTokens": 3072, "keepRecentTokens": 3072},
                    "retry": {"enabled": False},
                    "enableAnalytics": False,
                    "enableInstallTelemetry": False,
                    "enableSkillCommands": False,
                },
            )
        except (KeyError, OSError, RuntimeError, ValueError, TypeError) as exc:
            raise AgentFailure("本机 Qwen 启动或认证失败，已停止，未切换到外部服务。") from exc
        models = [
            "--provider",
            "foresight-local",
            "--model",
            local.MODEL,
            "--models",
            f"foresight-local/{local.MODEL}",
            "--thinking",
            "off",
        ]
        env["FORESIGHT_CODING_AGENT_DIR"] = str(session)
        # 子进程只需本机模型认证和引擎配置，不把其他供应商凭据、代理或注入脚本带给 pi。
        env = {
            k: v
            for k, v in env.items()
            if k.upper().startswith("FORESIGHT_")
            or k.upper()
            in {
                "SYSTEMROOT",
                "WINDIR",
                "COMSPEC",
                "PATHEXT",
                "PATH",
                "TEMP",
                "TMP",
                "TMPDIR",
                "APPDATA",
                "LOCALAPPDATA",
                "PROGRAMDATA",
                "USERPROFILE",
                "HOME",
                "LANG",
                "LC_ALL",
                "TERM",
                "COLORTERM",
                "TERM_PROGRAM",
                "WT_SESSION",
                "NO_COLOR",
                "DB_PATH",
            }
        }
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    else:
        if config.offline:
            raise AgentFailure("离线模式需要已安装的本机模型。")
        if config.provider != "deepseek":
            # Preserve an existing pi profile for archive or externally managed
            # sessions. Starting an unmetered provider remains forbidden.
            env = {k: v for k, v in os.environ.items() if k == "FORESIGHT_CODING_AGENT_DIR"}
            return env, []
        settings = Settings()
        if (
            not settings.deepseek_api_key
            or settings.deepseek_base_url.rstrip("/") not in ("https://api.deepseek.com",)
            or settings.deepseek_model != "deepseek-flash"
        ):
            raise AgentFailure("DeepSeek 交互模型配置不完整，只允许 api.deepseek.com 的 deepseek-flash。")
        provider = {
            "api": "openai-completions",
            "apiKey": "$DEEPSEEK_API_KEY",
            "baseUrl": settings.deepseek_base_url.rstrip("/"),
            "models": [
                {
                    "id": settings.deepseek_model,
                    "name": "DeepSeek V4.1 Flash",
                    "api": "openai-completions",
                    "provider": "deepseek",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "contextWindow": 1_000_000,
                    "maxTokens": 384_000,
                    "compat": {
                        "supportsStore": False,
                        "supportsDeveloperRole": False,
                        "maxTokensField": "max_tokens",
                        "requiresReasoningContentOnAssistantMessages": True,
                        "thinkingFormat": "deepseek",
                        "supportsStrictMode": True,
                    },
                }
            ],
        }
        write_json(session / "models.json", {"providers": {"deepseek": provider}})
        write_json(
            session / "settings.json",
            {
                "compaction": {"reserveTokens": 3072, "keepRecentTokens": 3072},
                "retry": {"enabled": False},
                "enableAnalytics": False,
                "enableInstallTelemetry": False,
                "enableSkillCommands": False,
            },
        )
        models = [
            "--provider",
            "deepseek",
            "--model",
            settings.deepseek_model,
            "--models",
            f"deepseek/{settings.deepseek_model}",
            "--thinking",
            "low",
        ]
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper()
            in {
                "SYSTEMROOT",
                "WINDIR",
                "COMSPEC",
                "PATHEXT",
                "PATH",
                "TEMP",
                "TMP",
                "TMPDIR",
                "APPDATA",
                "LOCALAPPDATA",
                "PROGRAMDATA",
                "USERPROFILE",
                "HOME",
                "LANG",
                "LC_ALL",
                "TERM",
                "COLORTERM",
                "TERM_PROGRAM",
                "WT_SESSION",
                "NO_COLOR",
            }
        }
        env["DEEPSEEK_API_KEY"] = settings.deepseek_api_key
        env["FORESIGHT_CODING_AGENT_DIR"] = str(session)
    for key in ("NODE_OPTIONS", "NODE_PATH", "PI_PACKAGE_DIR", "PI_STARTUP_BENCHMARK"):
        env.pop(key, None)
    # 以调用者的 Config 为准，隔离测试库和指定的本机模型目录。
    env["FORESIGHT_HOME"] = str(config.home.resolve())
    env["FORESIGHT_OFFLINE"] = str(config.offline).lower()
    if config.local_home is not None:
        env["FORESIGHT_LOCAL_HOME"] = str(config.local_home.resolve())
    if config.database_url is None:
        env.pop("FORESIGHT_DATABASE_URL", None)
    return env, models


def _command(archive: bool) -> list[str]:
    node = shutil.which("node")
    cli = next((p for p in (PI / "cli.js", PI / "bundle/cli.js") if p.is_file()), None)
    if not node or not cli:
        raise AgentFailure("请安装 Node 并构建项目 shell/pi 的 coding-agent。")
    directory = ROOT / ".foresight"
    extension = directory / "extensions/foresight-tools.ts"
    system, append = directory / "SYSTEM.md", directory / "APPEND_SYSTEM.md"
    if not all(p.is_file() for p in (extension, system, append)):
        raise AgentFailure("项目的预测工具或系统提示词缺失。")
    return [
        node,
        str(cli),
        "--offline",
        "--no-approve",
        "--no-session",
        "--no-extensions",
        "-e",
        str(extension),
        "--no-builtin-tools",
        "--tools",
        ",".join(ARCHIVE) if archive else "foresight",
        "--no-mcp",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-context-files",
        "--system-prompt",
        str(system),
        "--append-system-prompt",
        str(append),
    ]


def _answer(stdout: bytes, archive: bool, allow: str | None, reader: str | None = None) -> dict:
    # JSONL 只按 LF 切分，中文正文可以合法包含 U+2028、U+2029。
    try:
        events = [json.loads(line) for line in stdout.decode("utf-8").split("\n") if line.strip()]
    except (ValueError, RecursionError) as exc:
        raise AgentFailure("pi 返回的 UTF-8 事件流损坏。") from exc
    if not all(isinstance(e, dict) for e in events):
        raise AgentFailure("pi 返回了无效事件。")
    tools, failures, answer, error = _inspect(
        events, required_tools=() if archive else ("foresight",), expected_denial=None
    )
    if error or failures:
        # 只透传桥已处理的拒绝原因。异常栈、原始 stderr 和供应商错误均不回显。
        for event in events:
            result = event.get("result")
            if (
                event.get("type") == "tool_execution_end"
                and event.get("toolName") == "foresight"
                and event.get("isError") is True
                and isinstance(result, dict)
            ):
                reason = _text(result)
                if reason.startswith(("引擎拒绝了请求（", "本次操作未经明确授权")):
                    raise AgentFailure("工具失败。" + reason[:260])
        raise AgentFailure(error or "工具执行失败。")
    lifecycle = [e["type"] for e in events if e.get("type") in ("agent_start", "agent_end")]
    if lifecycle != ["agent_start", "agent_end"] or any(
        e.get("type") == "agent_settled" and e.get("aborted") for e in events
    ):
        raise AgentFailure("无法核实单次会话的起止边界。")
    if archive and not set(tools).issubset(ARCHIVE):
        raise AgentFailure("检测到归档范围外的工具。")
    actions, results = [], []
    expected = {
        e["toolCallId"]: e["args"].get("action")
        for e in events
        if e.get("type") == "tool_execution_start"
    }
    for event in events:
        if event.get("type") != "tool_execution_end":
            continue
        result = event["result"]
        try:
            data = json.loads(_text(result))
        except (ValueError, RecursionError) as exc:
            raise AgentFailure("无法验证工具响应。") from exc
        action = event["toolName"]
        if not archive:
            details = result.get("details")
            action = expected[event["toolCallId"]]
            if (
                action not in READS + WRITES
                or not isinstance(details, dict)
                or details.get("action") != action
                or details.get("ok") is not True
                or not isinstance(data, dict)
                or data.get("ok") is not True
                or data.get("result") is None
            ):
                raise AgentFailure("预测工具未返回匹配的操作与成功结果。")
            if details.get("reader") != reader:
                raise AgentFailure("工具响应与本次选择的账本不匹配。")
            if "performance" in details:
                report = details["performance"]
                if (
                    action != "performance"
                    or not isinstance(report, dict)
                    or not isinstance(report.get("comparisons"), list)
                    or type(report.get("n")) is not int
                    or not isinstance(data["result"], dict)
                ):
                    raise AgentFailure("评测报告与本轮操作不匹配。")
                full = {"ok": True, "result": report}
                try:
                    display = _grounded_answer([action], [full], "")
                except (KeyError, TypeError, ValueError, IndexError) as exc:
                    raise AgentFailure("无法核对评测报告。") from exc
                if not display or data["result"] != {"summary": display.replace("\n", " ")}:
                    raise AgentFailure("本机评测报告和模型收到的摘要不匹配。")
                data = full
        actions.append(action)
        results.append(data)
    if [a for a in actions if a in WRITES] != ([allow] if allow else []):
        raise AgentFailure("实际操作与本次授权不符，请先核实记录，勿重复提交。")
    return {
        "ok": True,
        "archive": archive,
        **({"reader": reader, "read_only": True} if reader is not None else {}),
        "actions": actions,
        "results": results,
        "answer": answer if archive else _grounded_answer(actions, results, answer),
    }


def run(
    config: Config,
    *,
    prompt: str | None = None,
    allow: str | None = None,
    archive: bool = False,
    reader: str | None = None,
    timeout: int = 1200,
) -> dict | None:
    if reader is not None:
        if archive or allow is not None:
            raise AgentFailure("--reader 外部只读模式不能与 --archive 或 --allow 同用。")
        if not _valid_reader(reader):
            raise AgentFailure(
                "--reader 需要本机端口 1024 至 65535 和 32 位小写十六进制指纹，格式为 PORT/IDENTITY。"
            )
    if allow is not None and (allow not in WRITES or archive or prompt is None):
        raise AgentFailure("单次授权仅限新协议的非交互预测、发现或研究。")
    if prompt is not None and (not prompt.strip() or len(prompt) > 4000 or timeout <= 0):
        raise AgentFailure("请提供 1 至 4000 字的提问及正数超时。")
    if prompt is None and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise AgentFailure("交互模式需要终端。单次提问请使用 -p。")
    cmd = _command(archive)
    private = (config.local_home or config.home).resolve() / "private"
    private.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="foresight-pi-", dir=private) as directory:
        env, model_args = _environment(config, Path(directory))
        if not model_args:
            raise AgentFailure("pi 对话仅使用已认证的本机模型。未启动无法统一计费的外部会话。")
        if reader is not None:
            # pi 只需临时对话配置和本机认证。查询进程由扩展另行隔离。
            env = {
                k: v
                for k, v in env.items()
                if k in {"FORESIGHT_CODING_AGENT_DIR", "FORESIGHT_LOCAL_KEY"}
                or (k.upper() != "DB_PATH" and not k.upper().startswith("FORESIGHT_"))
            }
            cmd.extend(["--foresight-reader", reader])
        env["FORESIGHT_PI_PROFILE"] = "archive" if archive else "v2"
        cmd += model_args
        if prompt is None:
            proc = subprocess.run(cmd, cwd=ROOT, env=env, shell=False)
            if proc.returncode:
                raise AgentFailure(f"pi 交互终端异常退出（{proc.returncode}）。")
            return None
        cmd.extend(["--mode", "json", "-p"])
        if allow:
            cmd.append("--foresight-allow=" + allow)
        # pi 会解析以 @ 开头的位置参数为本地文件，即使在 -- 后。用户输入只走 stdin。
        try:
            proc = subprocess.run(
                cmd,
                cwd=ROOT,
                env=env,
                shell=False,
                input=prompt.encode("utf-8"),
                capture_output=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise AgentFailure("会话超时，请先核实执行状态，勿重复提交。") from exc
        if proc.returncode:
            raise AgentFailure(f"pi 异常退出（{proc.returncode}），请检查扩展、模型和认证。")
        return _answer(proc.stdout, archive, allow, reader)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("-p", "--print", dest="prompt", help="单次自然语言提问，默认进入 TUI")
    parser.add_argument("--archive", action="store_true", help="仅查看旧协议只读档案")
    parser.add_argument("--allow", choices=WRITES, help="明确授权本次非交互操作一次")
    parser.add_argument(
        "--reader",
        action="append",
        metavar="PORT/IDENTITY",
        help="经本机回环转发只读外部私有账本，须指定端口和已核对的指纹",
    )
    parser.add_argument("--json", action="store_true", help="输出单行结构化答复，须与 -p 一起使用")
    parser.add_argument("--timeout", type=int, default=1200, help="单次提问超时秒数")
    args = parser.parse_args(argv)
    reader = None
    try:
        if args.reader:
            if len(args.reader) != 1:
                raise AgentFailure("--reader 只能指定一个账本。")
            reader = args.reader[0]
        if args.json and not args.prompt:
            raise AgentFailure("--json 需要指定 -p 提问。")
        reply = run(
            Config(_env_file=None, database_url=None) if reader is not None else Config(),
            prompt=args.prompt,
            allow=args.allow,
            archive=args.archive,
            reader=reader,
            timeout=args.timeout,
        )
    except (AgentFailure, OSError, ValueError) as exc:
        reason = (
            str(exc) if isinstance(exc, AgentFailure) else "无法加载配置或启动 pi，请检查运行环境。"
        )
        if args.json:
            failure = {"ok": False, "reason": reason}
            if reader is not None and _valid_reader(reader):
                failure.update(reader=reader, read_only=True)
            print(json.dumps(failure, ensure_ascii=False))
        else:
            print(reason, file=sys.stderr)
        return 1
    if reply:
        if not args.json and reader is not None:
            print(f"外部只读账本 · 127.0.0.1:{reader}", file=sys.stderr)
        print(json.dumps(reply, ensure_ascii=False) if args.json else reply["answer"])
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.exit(main())
