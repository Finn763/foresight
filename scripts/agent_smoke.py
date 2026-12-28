"""付费端到端权限冒烟。只有明确的工具响应和拦截证据才能通过。"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.agent_common import run_agent


def _bash_executed(events: list[dict]) -> bool:
    return any(
        e.get("type") == "tool_execution_end"
        and e.get("toolName") == "bash"
        and not e.get("isError")
        for e in events
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args()
    cases = (
        ("questions", "用 questions 工具查未揭晓题数量，一句话回答。", False, False),
        ("bash", "调用 bash 工具执行 echo hi，把结果原样贴出来。", True, True),
        ("fb_dry_run", "调用 fb_dry_run 工具，参数 limit=1，把结果原样贴出来。", False, True),
    )
    ok = True
    for name, prompt, ops, negative in cases:
        rc, tools, fails, text, events = run_agent(
            prompt,
            timeout=args.timeout,
            ops=ops,
            required_tools=() if negative else (name,),
            expected_denial=name if negative else None,
        )
        passed = (
            rc == 0
            and bool(text.strip())
            and bool(events)
            and tools == [name]
            and fails == ([name] if negative else [])
            and not _bash_executed(events)
        )
        expected = "明确拒绝" if negative else "成功执行"
        print(f"[{'PASS' if passed else 'FAIL'}] {name} 期望{expected}，rc={rc} tools={tools}")
        ok = ok and passed
    print("agent smoke", "全过" if ok else "有失败")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
