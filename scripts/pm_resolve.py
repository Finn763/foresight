"""仅处理旧协议市场题。只认 Gamma 与 V2 已结算支付一致的结果。"""

import argparse
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx

from predictor.config import Settings
from predictor.data.polymarket_source import (
    GAMMA_BASE,
    SettlementFeed,
    binary_payout,
    parse_market_resolution,
)
from predictor.data.storage import Storage
from predictor.llm.client import LLMClient as LLMClient  # 兼容旧脚本的导入，不实例化
from predictor.timeutil import CN_TZ


def market_outcome(http: SettlementFeed | httpx.Client, market_id: str) -> bool | None:
    """写入轮必须使用 SettlementFeed。直接传 HTTP 客户端仅供旧版快照离线解码。"""
    if isinstance(http, SettlementFeed):
        # 读取失败抛给调度层，和真正的“尚未结算”区分。
        return http.outcome(market_id)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", market_id):
        return None
    try:
        r = http.get(f"{GAMMA_BASE}/markets/{market_id}", timeout=30.0)
        r.raise_for_status()
        m = json.loads(r.content, parse_float=Decimal)
        # 历史脱敏样本仅有价格数组、可选标签和非市场编号的别名。
        # 真正的 Gamma 市场（数字 ID）不接受这种缺失终局元数据的格式。
        if (
            not market_id.isdecimal()
            and isinstance(m, dict)
            and set(m) <= {"outcomePrices", "outcomes"}
        ):
            return binary_payout(m.get("outcomePrices"), m.get("outcomes", ["Yes", "No"]))
        return parse_market_resolution(m, market_id)
    except (httpx.HTTPError, ValueError, RecursionError):
        return None


def should_fallback(now: datetime, closes_at: datetime, *, window_days: int = 3) -> bool:
    """兼容原有三天边界。现在仅决定何时提示人工复核。"""
    return now - closes_at >= timedelta(days=window_days)


def _run(st: Storage, *, dry_run: bool, now: datetime, feed: SettlementFeed) -> int:
    resolved = failed = 0
    for qid in st.source_question_ids("polymarket"):
        try:
            q = st.get_question(qid)
            # 旧库 TIMESTAMP 是北京墙钟。仅在读库边界转换。
            closes = q.closes_at
            if closes.tzinfo is None:
                closes = closes.replace(tzinfo=CN_TZ)
            closes = closes.astimezone(UTC)
            if q.outcome is not None or now < closes:
                continue
            spec = st.question_resolution(qid) or {}
            mid = str(spec.get("market_id") or "")
            outcome = market_outcome(feed, mid)
            if type(outcome) is not bool:
                action = "待人工复核" if should_fallback(now, closes) else "等待终局"
                print(f"#{qid} 市场未确认或来源不一致，{action}，LLM 兜底跳过")
                continue
            if not dry_run:
                # 联网期间可能已有其他流程处理或修改了该题，不能覆盖已有结果。
                current = st.get_question(qid)
                if current.outcome is not None:
                    continue
                if current.closes_at != q.closes_at or st.question_resolution(qid) != spec:
                    raise ValueError("联网期间题目定义已变化")
                st.resolve_question(qid, outcome, f"polymarket gamma + v2 tokens market={mid}")
            print(f"{'[dry] ' if dry_run else ''}#{qid} 市场决议 {outcome}（market={mid}）")
            resolved += 1
        except Exception as exc:
            failed += 1
            print(f"#{qid} 读取或回填失败，保留重试（{type(exc).__name__}）")
    # 旧训练集仍可能含未经核验的标签，市场题不得触发重新训练。
    print(f"本轮揭晓 {resolved} 题，失败 {failed} 题")
    return int(failed > 0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db")
    ap.add_argument("--dry-run", action="store_true", help="只读检查，不迁移、不回填")

    def _error(msg: str) -> None:
        print(msg, file=sys.stderr)
        sys.exit(1)

    ap.error = _error  # type: ignore[method-assign]
    args = ap.parse_args()
    try:
        st = Storage(args.db or Settings().db_path, read_only=args.dry_run)
    except Exception as exc:
        print(f"DB 初始化失败（可能被其他轮持锁，下一轮自动重试）：{type(exc).__name__}")
        return 1
    try:
        with httpx.Client() as http:
            return _run(st, dry_run=args.dry_run, now=datetime.now(UTC), feed=SettlementFeed(http))
    except Exception as exc:
        print(f"市场揭晓轮失败（{type(exc).__name__}），请检查旧库及数据源")
        return 1
    finally:
        st.close()


if __name__ == "__main__":
    sys.exit(main())
