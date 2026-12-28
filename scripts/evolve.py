"""兼容旧的 evolve.py [predict|resolve|all]，与 daily 共用预测轮和编排。"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from predictor.config import Settings
from predictor.ops.legacy import (
    atomic_text,
    db_time,
    run_legacy,
    utc_time,
    write_manual,
    write_scoreboard,
)
from predictor.ops.legacy import (
    data_dir as _data_dir,
)
from predictor.ops.lock import acquire_lock as acquire_lock
from predictor.ops.manual import manual_candidates
from predictor.resolution.auto_resolve import auto_resolve
from scripts.daily import (
    _CANONICAL_TITLE,
    _build_base_rates,
    _build_sources,
    _log_event,
    _predict_safely,
    _within_update_window,
    predict_round,
)

__all__ = [
    "_CANONICAL_TITLE",
    "_build_base_rates",
    "_build_sources",
    "_log_event",
    "_predict_safely",
    "_within_update_window",
    "acquire_lock",
    "predict_round",
    "resolve_round",
    "write_scoreboard",
    "write_weekly_review",
]


def resolve_round(st, *, now: datetime, data_dir: Path | None = None) -> dict:
    """旧协议揭晓。超宽限转人工，仍待确认的题保留在清单中。"""
    directory = data_dir or _data_dir(st)
    now = utc_time(now)
    stamp = db_time(now)
    timeouts = 0
    for q in st.list_open_questions(by=stamp):
        try:
            spec = st.question_resolution(q.id)
        except Exception as exc:
            st.log_evolution(
                "resolution_failed",
                json.dumps(
                    {"qid": q.id, "detail": f"spec broken in timeout check: {type(exc).__name__}"}
                ),
            )
            continue
        if not isinstance(spec, dict) or spec.get("class") not in ("A", "B"):
            continue
        try:
            grace = int(spec.get("grace_days", 3))
            if grace < 0:
                grace = 3
        except (TypeError, ValueError, OverflowError):
            grace = 3
        if (now - utc_time(q.closes_at)).total_seconds() > grace * 86400:
            degraded = dict(spec)
            degraded["class"] = spec.get("degrade_to") or "C"
            st.set_resolution(q.id, degraded["class"], degraded)
            st.log_evolution(
                "resolution_timeout",
                json.dumps(
                    {
                        "qid": q.id,
                        "detail": f"grace expired (>{grace}d), degraded to {degraded['class']}",
                    }
                ),
            )
            st.log_evolution(
                "resolution_archived", json.dumps({"qid": q.id, "reason": "timeout_manual_degrade"})
            )
            timeouts += 1
    stats = auto_resolve(st, stamp)
    stats["manual_c"] = len(write_manual(st, now, directory))
    stats["timeouts"] = timeouts
    write_scoreboard(st, now, data_dir=directory)
    return stats


def write_weekly_review(st, now, data_dir: Path | None = None) -> None:
    directory = data_dir or _data_dir(st)
    buckets = st.brier_by_horizon_bucket()
    iso = db_time(now).isocalendar()
    lines = [
        f"# 周报 {iso.year}-W{iso.week:02d}",
        f"生成时间 {utc_time(now).isoformat(timespec='minutes')}",
        "",
        "## 分桶战绩",
        "旧协议累计公开计分记录",
        "",
        "| 桶 | n | Brier |",
        "|---|---|---|",
    ]
    for b in buckets:
        label = " (样本不足)" if b["unreliable"] else ""
        lines.append(f"| {b['bucket']} | {b['n']} | {b['brier_mean']:.4f}{label} |")
    lines += ["", "## 基线矩阵"]
    n = sum(b["n"] for b in buckets)
    if n:
        avg = sum(b["brier_mean"] * b["n"] for b in buckets) / n
        lines += [f"同一批 {n} 条二元预测，旧协议平均 Brier {avg:.4f}，固定 50% 基线 0.2500。"]
    else:
        lines.append("暂无可比较的公开计分记录。")
    lines += ["", "## 待人工揭晓"]
    for q in manual_candidates(st, db_time(now)):
        lines.append(f"- #{q.id} {q.title}（截止 {q.closes_at.date()}）")
    path = directory / "weekly_review" / f"{iso.year}-W{iso.week:02d}.md"
    atomic_text(path, "\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("round", nargs="?", default="all", choices=["predict", "resolve", "all"])
    ap.add_argument("--db")
    ap.add_argument("--lock-wait", type=float, help="等锁上限秒数")
    args = ap.parse_args()
    settings = Settings()
    wait = 5 * 60 if args.round == "resolve" else 90 * 60
    return run_legacy(
        args.db or settings.db_path,
        settings,
        caller="evolve",
        predict=predict_round if args.round in ("predict", "all") else None,
        resolve=resolve_round if args.round in ("resolve", "all") else None,
        lock_wait=wait if args.lock_wait is None else args.lock_wait,
    )


if __name__ == "__main__":
    sys.exit(main())
