"""ForecastBench 单题加载与严格历史匹配。最新题面和按日版本化的真值分开读取。"""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from predictor.llm.client import LLMError

REPO = "forecastingresearch/forecastbench-datasets"
GITHUB_API = f"https://api.github.com/repos/{REPO}"
BENCH_SEED_DIR = Path(__file__).resolve().parents[3] / "data" / "fb_seed"
MARKETS = frozenset({"infer", "manifold", "metaculus", "polymarket", "kalshi"})
DATASETS = frozenset({"acled", "dbnomics", "fred", "wikipedia", "yfinance"})


def dataset_urls(path: str, ref: str = "main") -> tuple[str, str]:
    return (
        f"https://raw.githubusercontent.com/{REPO}/{ref}/datasets/{path}",
        f"{GITHUB_API}/contents/datasets/{path}?ref={ref}",
    )


BENCH_RAW_URL, BENCH_API_URL = dataset_urls("question_sets/latest-llm.json")


def latest_set(client: httpx.Client) -> dict | list:
    # latest-llm.json 是 Git 符号链接。raw 有时直接返回 19 字节的相对文件名，
    # Contents 解引用也可能截断到 1 MiB，故只允许按受限格式跟到同仓库的日期文件。
    urls = [BENCH_RAW_URL, BENCH_API_URL]
    selected = None
    while urls:
        url = urls.pop(0)
        try:
            resp = client.get(url, headers={"Accept": "application/vnd.github.raw+json"})
            resp.raise_for_status()
            pointer = resp.content.strip()
            if url == BENCH_API_URL and len(resp.content) == 1024**2:
                header = re.search(
                    rb'"question_set":\s*"(\d{4}-\d{2}-\d{2}-llm\.json)"', resp.content[:256]
                )
                if header:
                    pointer = header[1]
            if selected is None and re.fullmatch(rb"\d{4}-\d{2}-\d{2}-llm\.json", pointer):
                selected = pointer.decode("ascii")
                urls = list(dataset_urls(f"question_sets/{selected}"))
                continue
            raw = resp.json()
            if selected is not None and (
                not isinstance(raw, dict)
                or raw.get("question_set") != selected
                or raw.get("forecast_due_date") != selected[:10]
            ):
                continue
            if isinstance(raw, list) or (
                isinstance(raw, dict) and isinstance(raw.get("questions"), list)
            ):
                return raw
        except (httpx.HTTPError, ValueError):
            continue
    raise LLMError("ForecastBench 官方最新题集下载或解析失败")


def utc_time(value: object) -> datetime:
    """官方时间戳须有时区。纯日期独立处理，防止把无时区时间推定为 UTC。"""
    if not isinstance(value, str):
        raise ValueError("时间戳缺失")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("时间戳缺少时区")
    return parsed.astimezone(UTC)


def day(value: object) -> date:
    """官方 processed 中的 T00:00:00.000 只是日期序列化，禁止截断任意时间。"""
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}(?:T00:00:00(?:\.0+)?(?:Z|\+00:00)?)?", value
    ):
        raise ValueError("期次或目标日期无效")
    return date.fromisoformat(value[:10])


@dataclass
class BenchQuestion:
    id: str
    title: str
    closes_at: datetime
    resolved: bool
    outcome: bool | None
    category: str
    url: str = ""
    source: str = ""


def _parse_item(item: dict) -> BenchQuestion | None:
    if not isinstance(item, dict):
        return None
    title = item.get("question") or item.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    qid = item.get("id")
    if type(qid) not in (int, str) or not str(qid).strip():
        return None  # combination questions（id 为数组）无法单题判定，丢弃
    outcome = _parse_outcome(item.get("resolution")) if item.get("resolved", True) is True else None
    for field in ("freeze_datetime", "market_info_close_datetime", "date", "closes_at"):
        value = item.get(field)
        try:
            if isinstance(value, str) and len(value) == 10:
                closes_at = datetime.combine(day(value), datetime.min.time(), UTC)
            else:
                closes_at = utc_time(value)
        except ValueError:
            continue
        if closes_at.year <= 2100:
            break
    else:
        return None
    return BenchQuestion(
        id=str(qid),
        title=title,
        closes_at=closes_at,
        resolved=outcome is not None,
        outcome=outcome,
        category=item.get("category") or item.get("source") or "unknown",
        url=str(item.get("url") or ""),
        source=str(item.get("source") or ""),
    )


def _parse_outcome(resolution: object) -> bool | None:
    if type(resolution) in (bool, int, float) and resolution in (0, 1):
        return bool(resolution)
    if not isinstance(resolution, str):
        return None
    up = resolution.strip().upper()
    if up in ("YES", "TRUE", "1"):
        return True
    if up in ("NO", "FALSE", "0"):
        return False
    return None  # AMBIGUOUS 等 → 无法客观判定


def _load_local_seed(limit: int) -> list[BenchQuestion]:
    """本地 seed 降级：data/fb_seed/ 里取最新的题集文件（latest 优先）。"""
    if limit <= 0 or not BENCH_SEED_DIR.exists():
        return []
    candidates = sorted(BENCH_SEED_DIR.glob("*.json"), key=lambda p: p.name, reverse=True)
    for path in candidates:
        try:
            raw = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        items = raw.get("questions") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            continue
        out = []
        for item in items:
            q = _parse_item(item)
            if q is not None:
                out.append(q)
            if len(out) >= limit:
                return out
        if out:
            return out
    return []


def fetch_forecastbench_questions(
    limit: int = 200, *, timeout: float = 30.0, _transport=None
) -> list[BenchQuestion]:
    """拉取 ForecastBench 题集（最新一期）。网络失败自动降级本地 seed。"""
    if limit <= 0:
        return []
    try:
        with httpx.Client(transport=_transport, timeout=timeout, follow_redirects=True) as client:
            raw = latest_set(client)
    except LLMError as exc:
        local = _load_local_seed(limit)
        if local:
            return local
        raise LLMError(
            f"benchmark 数据集拉取失败（网络 + 本地 seed 均不可用）: {BENCH_RAW_URL}"
        ) from exc
    items = raw if isinstance(raw, list) else raw.get("questions", [])
    out = []
    for item in items:
        q = _parse_item(item)
        if q is not None:
            out.append(q)
        if len(out) >= limit:
            break
    return out


@dataclass(frozen=True)
class Target:
    """市场题只有一个结算点。它的实际结算日不能用来计算预测特征。"""

    due: date
    source: str
    qid: str
    target: date | None

    @property
    def horizon(self) -> int | None:
        return (self.target - self.due).days if self.target else None

    @property
    def uid(self) -> str:
        return f"{self.due}/{self.source}/{self.qid}/{self.target or 'market'}"


@dataclass(frozen=True)
class Truth:
    resolved_on: date
    outcome: int


def set_rows(payload: dict, due: date, field: str) -> list[dict]:
    if (
        not isinstance(payload, dict)
        or payload.get("forecast_due_date") != due.isoformat()
        or payload.get("question_set") != f"{due}-llm.json"
        or not isinstance(payload.get(field), list)
    ):
        raise ValueError(f"{due} 的 {field} 期次、题集或结构错误")
    return payload[field]


def identity(row: dict) -> tuple[str, str]:
    if not isinstance(row, dict) or row.get("direction") not in (None, []):
        raise ValueError("非单题")
    source, qid = row.get("source"), row.get("id")
    if not isinstance(source, str) or source not in MARKETS | DATASETS:
        raise ValueError("未知来源")
    if (
        type(qid) not in (str, int)
        or not str(qid).isprintable()
        or str(qid).strip() != str(qid)
        or not str(qid)
    ):
        raise ValueError("题号非法或组合题")
    return source, str(qid)


def build_roster(
    payload: dict, due: date, *, horizons: tuple[int, ...], audit: Counter
) -> dict[Target, dict]:
    """只从题集生成评测分母，先于读取答案或模型输出。重复题号不做猜测。"""
    items = set_rows(payload, due, "questions")
    grouped = defaultdict(list)
    audit["questions"] += len(items)
    for item in items:
        try:
            grouped[identity(item)].append(item)
        except ValueError:
            audit["unsupported_question"] += 1
    roster = {}
    end = datetime.combine(due + timedelta(days=1), datetime.min.time(), UTC)
    for (source, qid), group in grouped.items():
        if len(group) != 1:
            audit["duplicate_question"] += len(group)
            continue
        item = group[0]
        title = item.get("question")
        if (
            not isinstance(title, str)
            or not title.strip()
            or item.get("resolution") not in (None, "", "none")
            or item.get("resolved", False) is not False
        ):
            audit["invalid_question"] += 1
            continue
        try:
            if utc_time(item.get("freeze_datetime")) >= end:
                raise ValueError("题面冻结晚于当期截止")
            dates = item.get("resolution_dates")
            if source in MARKETS:
                if dates not in ("N/A", None, []):
                    raise ValueError("市场题目标日期异常")
                close = item.get("market_info_close_datetime")
                if close not in (None, "N/A") and utc_time(close) < end:
                    raise ValueError("市场已关闭")
                roster[Target(due, source, qid, None)] = item
            else:
                if not isinstance(dates, list) or not dates:
                    raise ValueError("缺少目标日期")
                targets = [day(value) for value in dates]
                if len(set(targets)) != len(targets) or min(targets) <= due:
                    raise ValueError("目标日期重复或早于截止")
                for target in targets:
                    key = Target(due, source, qid, target)
                    if key.horizon in horizons:
                        roster[key] = item
                    else:
                        audit["other_horizons"] += 1
        except ValueError:
            audit["invalid_schedule"] += 1
    return roster


def dated_target(row: dict, due: date) -> tuple[Target, date]:
    source, qid = identity(row)
    if "forecast_due_date" in row and day(row["forecast_due_date"]) != due:
        raise ValueError("行期次不匹配")
    resolved = day(row.get("resolution_date"))
    return Target(due, source, qid, None if source in MARKETS else resolved), resolved


def resolution_index(
    payload: dict,
    due: date,
    *,
    as_of: date,
    audit: Counter,
    rejected: dict | None = None,
) -> dict[Target, Truth]:
    """仅接受明确已决、未超界的二元标签。市场的临时报价 0/1 也不能替代真值。"""
    result = {}
    seen = set()

    def reject(key, reason):
        audit[reason] += 1
        if rejected is not None:
            rejected[key] = reason

    for row in set_rows(payload, due, "resolutions"):
        try:
            key, resolved = dated_target(row, due)
        except ValueError:
            audit["invalid_resolution_key"] += 1
            continue
        if key in seen:
            result.pop(key, None)
            reject(key, "duplicate_resolution")
            continue
        seen.add(key)
        y = row.get("resolved_to")
        if row.get("resolved") is not True:
            reject(key, "unresolved")
        elif not due < resolved <= as_of:
            reject(key, "out_of_time")
        elif type(y) not in (int, float) or y not in (0, 1):
            reject(key, "nonbinary")
        else:
            result[key] = Truth(resolved, int(y))
    return result
