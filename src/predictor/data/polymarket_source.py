"""Polymarket 活跃市场筛选，以及旧协议的市场终局核验。

候选池只拉 closed=false。独立的 SettlementFeed 才查询市场结算。
网络降级：单事件/单市场失败由调用方跳过，本模块只做纯拉取与纯筛选。
时区：endDate 为 UTC ISO（Z），closes_at 统一转北京时间入库（与题池一致）。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

GAMMA_BASE = "https://gamma-api.polymarket.com"
TOKENS_URL = "https://data-api.polymarket.com/v2/tokens"
TZ_CN = timezone(timedelta(hours=8))

# 分档（天数闭区间）：短/中/长三档都铺题（用户拍板：各时段都要有）
HORIZON_TIERS: list[tuple[int, int, str]] = [(0, 14, "short"), (15, 45, "mid"), (46, 90, "long")]

# 去重归一化只通配「日期语境」数字（月+日 / 日,月年 / 纯年份），保留阈值类数字
# （$100k vs $150k、25bps vs 50bps 是不同市场，不得误杀）
_DATE_MONTHS = (
    r"(january|february|march|april|may|june|july|august|september|october"
    r"|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)"
)


def _norm_question(q: str) -> str:
    s = q.lower()
    s = re.sub(rf"{_DATE_MONTHS}[.]?\s+\d{{1,2}}(st|nd|rd|th)?", "#", s)  # "august 21"
    s = re.sub(r"\b\d{1,2},?\s+\d{4}\b", "#", s)  # "21, 2026"
    s = re.sub(r"(?<![$€£])\b(?:19|20)\d{2}\b", "#", s)  # 保留 $2026、5000 等阈值
    return s


@dataclass
class PMCandidate:
    market_id: str
    slug: str
    question: str  # 原文
    title: str  # 译文（翻译失败时=原文）
    closes_at: datetime  # 北京时间
    volume: float
    description: str
    url: str


def _parse_utc(s: str | None) -> datetime | None:
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _is_closed_false(m: dict) -> bool:
    closed = m.get("closed")
    if isinstance(closed, str):
        return closed.strip().lower() in ("false", "0", "no")
    return closed is False


def _pair(raw: Any) -> list | None:
    """Gamma 的 outcomes、outcomePrices 常是包含 JSON 数组的字符串。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw, parse_float=Decimal)
        except (ValueError, RecursionError):
            return None
    return raw if isinstance(raw, list) and len(raw) == 2 else None


def _yes_index(raw: Any) -> int | None:
    labels = _pair(raw)
    if not labels or not all(isinstance(s, str) for s in labels):
        return None
    labels = [s.strip().lower() for s in labels]
    return labels.index("yes") if set(labels) == {"yes", "no"} else None


def binary_payout(prices: Any, outcomes: Any) -> bool | None:
    """只解码 Yes/No 支付方向，不证明市场已经决议。拒绝舍入至端点的近似值。"""
    yes = _yes_index(outcomes)
    pair = _pair(prices)
    if yes is None or not pair:
        return None
    if not all(re.fullmatch(r"(?:0|1)(?:\.0+)?", str(p)) for p in pair):
        return None
    values = [Decimal(str(p)) for p in pair]
    return values[yes] == 1 if set(values) == {0, 1} else None


def _token_ids(market: dict) -> list[str] | None:
    ids = _pair(market.get("clobTokenIds"))
    if not ids or not all(isinstance(i, str) and re.fullmatch(r"[0-9]{1,80}", i) for i in ids):
        return None
    return ids if ids[0] != ids[1] else None


def parse_market_resolution(
    market: dict, market_id: str, tokens: list[dict] | None = None,
) -> bool | None:
    """检查 Gamma 终态。提供结算数据时必须与同一条件下的两份支付逐项相符。"""
    if (
        not isinstance(market, dict)
        or not market_id
        or str(market.get("id", "")) != market_id
        or market.get("closed") is not True
        or market.get("umaResolutionStatus") not in (None, "", "resolved")
        or market.get("acceptingOrders", False) is not False
        or any(market.get(flag) for flag in ("invalid", "cancelled", "canceled", "disputed"))
    ):
        return None
    gamma = binary_payout(market.get("outcomePrices"), market.get("outcomes"))
    if tokens is None:
        # 仅供旧快照初筛。新版合约经常缺少 UMA 字段，这时必须等 V2 的支付确认。
        return gamma if market.get("umaResolutionStatus") == "resolved" else None
    ids = _token_ids(market)
    if gamma is None or not ids or not isinstance(tokens, list) or len(tokens) != 2:
        return None
    condition = market.get("conditionId")
    if not isinstance(condition, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", condition):
        return None
    by_index = {}
    for row in tokens:
        if (
            not isinstance(row, dict)
            or row.get("condition_id") != condition
            or row.get("closed") is not True
            or row.get("resolved") is not True
            or type(row.get("outcome_index")) is not int
            or row["outcome_index"] not in (0, 1)
            or row.get("token_id") != ids[row["outcome_index"]]
        ):
            return None
        by_index[row["outcome_index"]] = row
    if set(by_index) != {0, 1}:
        return None
    labels = [by_index[i].get("outcome") for i in (0, 1)]
    if _yes_index(labels) != _yes_index(market.get("outcomes")):
        return None
    settled = binary_payout([by_index[i].get("final_price") for i in (0, 1)], labels)
    return gamma if settled is gamma else None


class SettlementFeed:
    """旧市场题只允许由同一市场的 Gamma 明细和 V2 已结算支付共同确认。"""

    def __init__(self, http: httpx.Client):
        self.http = http

    def outcome(self, market_id: str) -> bool | None:
        if not re.fullmatch(r"[1-9][0-9]{0,15}", market_id):
            return None
        r = self.http.get(f"{GAMMA_BASE}/markets/{market_id}", timeout=30.0)
        r.raise_for_status()
        market = json.loads(r.content, parse_float=Decimal)
        if not isinstance(market, dict) or market.get("closed") is not True:
            return None
        ids = _token_ids(market)
        if not ids or str(market.get("id")) != market_id:
            return None
        # 同一 condition 可能同时返回原代币和迁移后的另一对代币。
        # 直接按冻结市场的 token ID 查询，防止跨合约拼接结果。
        r = self.http.get(TOKENS_URL, params={"token_id": ",".join(ids)}, timeout=30.0)
        r.raise_for_status()
        body = json.loads(r.content, parse_float=Decimal)
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            return None
        return parse_market_resolution(market, market_id, body["data"])


# 体育/电竞/娱乐类市场标题硬过滤（与 autopick 的天气硬过滤同款纪律）：
# 短期赛事市场成交量碾压真事件题，不拦会占满 short 档且 B 端价值低
EXCLUDE_TITLE_KEYWORDS = (
    # 电竞
    "counter-strike", "cs2", "cs:go", "dota", "league of legends", "lol:", "valorant",
    "esports", "game 1 winner", "map 1 winner", "(bo3)", "(bo5)",
    # 体育赛事（对阵/联赛/每日赛果）
    " vs. ", " vs ", "spread:", "win on 20", "t20", "nfl", "nba", "mlb", "nhl",
    "premier league", "la liga", "serie a", "bundesliga", "ligue 1", "uefa",
    "champions league", "world cup", "super bowl", "world series", "stanley cup",
    "playoffs", "grand slam", "wimbledon", "men's us open", "women's us open",
    "atp ", "wta ", "formula 1", "f1 ", "ufc", "boxing", "olympic",
)

# /markets 分页 offset 上限（实测 offset=2100 起 422）：按成交量降序取头部足够选材
MAX_MARKET_OFFSET = 2000


def fetch_markets(
    client: httpx.Client,
    *,
    limit: int = 100,
    offset: int = 0,
    end_date_min: datetime | None = None,
    end_date_max: datetime | None = None,
) -> list[dict]:
    """活跃市场候选池（服务端按结束窗口过滤 + 成交量降序）。非 2xx 抛 httpx 异常，调用方降级。

    旧路径 `/events?order=endDate&ascending=true` 实测只会扫到 2025-11 起的**过期**事件
    （窗口内事件在 offset 2100 之外且翻页 422），导致 pm_fetch 连续多轮 0 候选——已废弃。
    """
    params: dict[str, Any] = {
        "closed": "false",
        "active": "true",
        "limit": limit,
        "offset": offset,
        "order": "volumeNum",
        "ascending": "false",
    }
    if end_date_min is not None:
        params["end_date_min"] = end_date_min.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if end_date_max is not None:
        params["end_date_max"] = end_date_max.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = client.get(f"{GAMMA_BASE}/markets", params=params, timeout=30.0)
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, list) else []


def select_candidates(
    markets: list[dict],
    *,
    now: datetime,
    per_tier: int = 6,
    min_volume: float = 5000.0,
    tiers: list[tuple[int, int, str]] | None = None,
) -> list[PMCandidate]:
    """筛选「有价值 + 快速可判」市场并按 horizon 分档：档内按 volume 降序取前 per_tier。"""
    now_utc = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    tiers = tiers or HORIZON_TIERS
    picked: dict[str, list[dict]] = {name: [] for _, _, name in tiers}
    for m in markets:
        if not isinstance(m, dict) or not _is_closed_false(m):
            continue
        if m.get("umaResolutionStatus") or m.get("active", True) is not True:
            continue
        title_l = str(m.get("question") or "").lower()
        if any(kw in title_l for kw in EXCLUDE_TITLE_KEYWORDS):
            continue
        # 仅两个标签不足以说明是 Yes/No 题，例如两方名称或 Up/Down。
        if _yes_index(m.get("outcomes")) is None:
            continue
        end = _parse_utc(m.get("endDate") or m.get("endDateIso"))
        if end is None or end <= now_utc:
            continue
        days = math.ceil((end - now_utc).total_seconds() / 86400.0)
        tier_name = None
        for lo, hi, name in tiers:
            if lo <= days <= hi:
                tier_name = name
                break
        if tier_name is None:
            continue
        try:
            volume = float(m.get("volume") or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(volume) or volume < min_volume:
            continue
        if not m.get("id") or not isinstance(m.get("question"), str) or not title_l.strip():
            continue
        picked[tier_name].append({**m, "volume": volume})
    out: list[PMCandidate] = []
    # 同事件多市场（F1 冠军 20 个车手、Fed 决议 5 个档位）只留成交量最大的一个：
    # 同事件题高度相关，全入池会互相挤占 per_tier 名额、污染 Brier
    event_best: dict[str, dict] = {}
    for m in (mm for row in picked.values() for mm in row):
        events = m.get("events")
        event = events[0] if isinstance(events, list) and events else None
        eid = str((event.get("id") if isinstance(event, dict) else None) or m.get("_event_id") or m["id"])
        if float(m.get("volume") or 0.0) > float(event_best.get(eid, {}).get("volume") or -1.0):
            event_best[eid] = m
    keep_ids = {id(m) for m in event_best.values()}
    for name in picked:
        picked[name] = [m for m in picked[name] if id(m) in keep_ids]
    # 全局去重（跨档）：归一化题面（只通配日期语境数字）相同只保留最早结束的——
    # 防 "GPT-6 by Aug 21"（短档）与 "GPT-6 by Aug 31"（中档）这类跨档同主题题互相污染 Brier
    dedup_global: dict[str, dict] = {}
    for m in sorted(
        (mm for row in picked.values() for mm in row),
        key=lambda m: _parse_utc(m.get("endDate") or m.get("endDateIso")) or datetime.max,
    ):
        key = _norm_question(m.get("question") or "")
        dedup_global.setdefault(key, m)
    keep_ids = {id(m) for m in dedup_global.values()}
    for _, _, name in tiers:
        # 档内按 volume 降序取前 per_tier（只取未在去重中被淘汰的）
        picked[name] = [m for m in picked[name] if id(m) in keep_ids]
        picked[name] = sorted(
            picked[name], key=lambda m: float(m.get("volume") or 0.0), reverse=True
        )[:per_tier]
        for m in picked[name]:
            qid = str(m.get("id") or "")
            slug = str(m.get("slug") or "")
            question = str(m.get("question") or "").strip()
            if not qid or not question:
                continue
            out.append(
                PMCandidate(
                    market_id=qid,
                    slug=slug,
                    question=question,
                    title=question,  # 译文由 translate 覆盖
                    # naive 北京时间：与题池口径一致（expand_question_pool "09:00 北京"），
                    # DuckDB TIMESTAMP 无 tz 转换，aware 值入库会被直接剥离 tzinfo
                    closes_at=_parse_utc(m.get("endDate") or m.get("endDateIso"))
                    .astimezone(TZ_CN)
                    .replace(tzinfo=None),
                    volume=float(m.get("volume") or 0.0),
                    description=str(m.get("description") or "")[:2000],
                    url=f"https://polymarket.com/market/{slug}" if slug else "",
                )
            )
    return out


def translate_title(llm_client: Any, question: str) -> str:
    """LLM 译中文；失败（异常/格式非法）返回原文，不阻塞拉题轮。"""
    try:
        out = llm_client.chat_json(
            [
                {
                    "role": "system",
                    "content": (
                        "把预测市场问题翻译成简洁中文，保留关键主体/数字/日期，"
                        '输出 JSON：{"title": "译文"}'
                    ),
                },
                {"role": "user", "content": question},
            ]
        )
        title = out.get("title")
        return title.strip() if isinstance(title, str) and title.strip() else question
    except Exception:
        return question
