"""python scripts/agent_daily.py [--timeout 1200] [--dry-run]

每日 agent 运维轮（由计划任务触发）：
  以 foresight CLI（--mode json --ops）拉起 agent，让它自己看健康/事件/题池，
  并跑自主选题（autopick 工具，非 dry-run）。

边界：仅检查、选题和汇报。工具白名单限制为 health、events、questions 和 autopick。
      --ops 只放行注册写工具，内置 bash/edit/write 仍被扩展拦截。
stdout 由 run_silent 重定向到 data/agent-daily.log。
退出码：0=完成；1=失败/超时（当日 Python 任务不受影响）。
"""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.agent_common import run_agent

REQUIRED_TOOLS = ("health", "events", "questions", "autopick")

PROMPT = """你是 Foresight 的每日运维轮（无人值守，{date}）。按顺序执行，每步如实汇报，不要编造数字：

1) 用 health 工具（refresh=false）看系统健康；再用 events 工具查最近 24h 的
   prediction_skipped / llm_resolve_failed 事件。有异常就在汇报里点名。
2) 用 questions 工具看当前未揭晓题数，以及最近 3 天到期的题。
3) 用 autopick 工具跑自主选题（dry_run=false，max_picks=4）。
   若提示配额已用完或没有达标候选，如实说明，不要硬凑。
4) 最后输出一份简短日报，三段：
   ①健康与 24h 异常；②本轮新选题（标题 + 概率）或配额/供给说明；③需要人工处理的事项。
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=int, default=1200, help="agent 轮超时秒数")
    ap.add_argument("--dry-run", action="store_true", help="只打印 prompt，不执行")
    args = ap.parse_args()

    now = datetime.now(UTC)
    prompt = PROMPT.format(date=now.strftime("%Y-%m-%d UTC"))
    if args.dry_run:
        print(f"[dry-run] prompt {len(prompt)} 字，前 120 字：{prompt[:120]}")
        return 0

    print(f"agent 轮启动 {now.isoformat()}（timeout={args.timeout}s）", flush=True)
    rc, tools, failures, text, events = run_agent(
        prompt, timeout=args.timeout, ops=True, required_tools=REQUIRED_TOOLS
    )
    print(f"agent 工具调用：{tools or '无'}")
    if failures:
        print(f"工具报错：{', '.join(failures)}")
    if rc or failures or not text.strip() or not events or set(tools) != set(REQUIRED_TOOLS):
        print(f"agent 轮失败 rc={rc}，{text[:300] if rc else '未完成必要的工具调用或日报'}")
        return 1
    print("--- agent 日报 ---")
    print(text[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
