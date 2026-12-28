"""旧预测入口。daily 与 evolve predict 复用同一轮次、文件锁和记账逻辑。"""

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from predictor.config import Settings
from predictor.data.gdelt_source import GDELTSource
from predictor.data.newsapi_source import NewsAPISource
from predictor.data.storage import Storage
from predictor.ops.legacy import (
    data_dir,
    db_time,
    due_prediction_ids,
    run_legacy,
    utc_time,
    write_manual,
    write_scoreboard,
)
from predictor.ops.legacy import (
    within_update_window as _within_update_window,
)
from predictor.ops.lock import acquire_lock as acquire_lock
from predictor.ops.manual import manual_candidates as manual_candidates
from predictor.resolution.spec import validate_resolution_spec
from predictor.selection.families import generate_families
from predictor.websearch_predictor import predict_with_websearch

__all__ = ["_within_update_window", "acquire_lock", "manual_candidates", "predict_round"]


def _build_sources() -> list:
    """构造数据源列表。FORESIGHT_DISABLE_SOURCES=gdelt,newsapi 可禁用。"""
    disabled = {
        s.strip() for s in os.getenv("FORESIGHT_DISABLE_SOURCES", "").split(",") if s.strip()
    }
    sources = []
    if "gdelt" not in disabled:
        sources.append(GDELTSource())
    if "newsapi" not in disabled:
        sources.append(NewsAPISource())
    try:
        from predictor.data.crawler_source import CrawlerSource

        if "crawler" not in disabled:
            sources.append(CrawlerSource())
    except ImportError:
        print(
            "warning: CrawlerSource 未就绪（crawler_source.py 缺失），降级为 [GDELTSource, NewsAPISource]"
        )
    return sources


def _log_event(st, event_type: str, detail: str) -> None:
    try:
        st.log_evolution(event_type, detail)
    except Exception as exc:
        print(f"事件 {event_type} 记录失败（{type(exc).__name__}）", file=sys.stderr)


_CANONICAL_TITLE = "未来7天内标普500会创新高吗"


def _build_base_rates(now: datetime | None = None) -> dict:
    try:
        from predictor.stats.baselines import compute_baseline
        from predictor.stats.historical import fetch_series_map

        stamp = db_time(now) if now else None
        rates = compute_baseline(_CANONICAL_TITLE, fetch_series_map(now=stamp), now=stamp)
        if rates and rates.get("base_rate") is not None:
            return {"标普": rates["base_rate"]}
    except Exception as exc:
        print(f"无法计算题族基准率（{type(exc).__name__}）", file=sys.stderr)
    return {}


def _ensure_question_families(
    st: Storage,
    now: datetime,
    *,
    base_rates: dict | None = None,
) -> list[int]:
    """按题族配额补题，返回本轮需立即预测的新题。"""
    added_ids = []
    for spec in generate_families(st, db_time(now), base_rates=base_rates):
        if validate_resolution_spec(spec.resolution_spec):
            print(f"跳过非法判定规则 {spec.title}")
            continue
        qid = st.add_question(
            spec.title,
            spec.closes_at,
            is_public=spec.is_public,
            resolution_class=spec.resolution_class,
            resolution_spec=spec.resolution_spec,
        )
        added_ids.append(qid)
        _log_event(
            st,
            "question_added",
            json.dumps(
                {"qid": qid, "title": spec.title, "closes": utc_time(spec.closes_at).isoformat()},
                ensure_ascii=False,
            ),
        )
    return added_ids


def _predict_safely(qid: int, st: Storage, client, *args, label: str = ""):
    """兼容 (now) 和 (sources, now)。单题失败不打断整轮。"""
    if len(args) not in (1, 2) or not isinstance(args[-1], datetime):
        raise TypeError("预测参数需要时间，旧签名可在时间前传入 sources")
    try:
        pred = predict_with_websearch(qid, st, client, db_time(args[-1]))
        if pred is not None:
            _log_event(
                st, "prediction_added", json.dumps({"qid": qid, "prob": round(pred.probability, 4)})
            )
        return pred
    except Exception as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None)
        reason = type(exc).__name__ + (f" HTTP {code}" if isinstance(code, int) else "")
        if code is None and re.search(
            r"\b(?:401|403)\b|unauthori[sz]ed|authentication|api[_ ]key", str(exc), re.I
        ):
            reason += " auth"
        _log_event(st, "prediction_skipped", json.dumps({"qid": qid, "detail": reason}))
        print(f"跳过 #{qid}{label}（{reason}）")
        return None


def predict_round(st, *, now: datetime, client, sources, base_rates: dict | None = None) -> dict:
    """旧 API 保留 sources。主预测器已内置检索，不再在入口初始化无用的数据源。"""
    stats = {"predicted": 0, "skipped": 0, "families_added": 0, "families_skipped": 0}
    for qid in due_prediction_ids(st, now):
        pred = _predict_safely(qid, st, client, now)
        stats["predicted" if pred is not None else "skipped"] += 1
    if base_rates is None:
        base_rates = _build_base_rates(now)
    added = _ensure_question_families(st, now, base_rates=base_rates)
    stats["families_added"] = len(added)
    if client is not None:
        for qid in added:
            pred = _predict_safely(qid, st, client, now, label="（题族新题）")
            # 旧 predict_round 的 skipped 只统计存量题。新增题的失败单列，汇总时合并。
            stats["predicted" if pred is not None else "families_skipped"] += 1
    directory = data_dir(st)
    manual = write_manual(st, now, directory)
    if manual:
        print(f"需人工检查 {len(manual)} 题，见 {directory / 'resolutions.template.csv'}")
    write_scoreboard(st, now, directory, skipped=stats["skipped"] + stats["families_skipped"])
    return stats


def _run(args, settings: Settings) -> int:
    return run_legacy(
        args.db,
        settings,
        caller="daily",
        predict=predict_round,
        lock_wait=getattr(args, "lock_wait", 0),
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db")
    ap.add_argument("--lock-wait", type=float, default=0, help="等锁上限秒数")
    args = ap.parse_args()
    settings = Settings()
    args.db = args.db or settings.db_path
    return _run(args, settings)


if __name__ == "__main__":
    sys.exit(main())
