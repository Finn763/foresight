"""旧 DuckDB 轮次的兼容边界。只在这里适配无时区的北京时间和旧文件格式。"""

import csv
import io
import json
import tempfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from predictor.ops.lock import LockWaitTimeout, wait_acquire
from predictor.timeutil import CN_TZ


def utc_time(value: datetime) -> datetime:
    """旧 DuckDB TIMESTAMP 与旧测试传入的无时区值均表示北京时间。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=CN_TZ)
    return value.astimezone(UTC)


def db_time(value: datetime) -> datetime:
    """仅供旧存储、题族生成、旧预测器和揭晓器的 TIMESTAMP 边界使用。"""
    return utc_time(value).astimezone(CN_TZ).replace(tzinfo=None)


def within_update_window(now: datetime, last: datetime) -> bool:
    return utc_time(now) - utc_time(last) < timedelta(hours=168)


def due_prediction_ids(st, now: datetime):
    """旧协议下待补预测的题，巡检与两个兼容入口共用。"""
    now = utc_time(now)
    for q in st.list_unresolved():
        if utc_time(q.closes_at) <= now:
            continue
        last = st.last_prediction_at(q.id)
        if last is None or not within_update_window(now, last):
            yield q.id


def data_dir(st) -> Path:
    path = getattr(st, "path", None)
    return Path(path).parent if path else Path("data")


def atomic_text(path: Path, body: str) -> None:
    """在目标所在卷写完再替换，防止观察者读到半份清单或 JSON。"""
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=path.parent, delete=False
    )
    temp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(body)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def write_manual(st, now: datetime, directory: Path) -> list:
    # resolution 包导入时加载 httpx。延迟到写清单时，依赖缺失也能使用独立告警写入。
    from predictor.ops.manual import manual_candidates

    manual = manual_candidates(st, db_time(now))
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["id", "outcome", "source"])
    writer.writerows([q.id, "", "官方来源待填"] for q in manual)
    atomic_text(directory / "resolutions.template.csv", buffer.getvalue())
    return manual


def prediction_count(st, now: datetime) -> int:
    start = db_time(now).replace(hour=0, minute=0, second=0, microsecond=0)
    return st._conn.execute(
        "SELECT COUNT(*) FROM predictions WHERE created_at >= ? AND created_at < ?",
        [start, start + timedelta(days=1)],
    ).fetchone()[0]


def write_scoreboard(st, now, data_dir: Path | None = None, *, skipped: int | None = None) -> None:
    directory = data_dir or Path(st.path).parent
    snapshot = {
        "date": db_time(now).date().isoformat(),
        "buckets": st.brier_by_horizon_bucket(),
        "predicted_today": prediction_count(st, now),
    }
    if skipped is not None:
        snapshot["skipped"] = skipped
    atomic_text(
        directory / "latest_scoreboard.json", json.dumps(snapshot, indent=2, ensure_ascii=False)
    )


def run_legacy(
    db_path: str,
    settings,
    *,
    caller: str,
    predict=None,
    resolve=None,
    lock_wait: float = 0,
) -> int:
    """两个旧 CLI 的唯一编排。每个子轮独立记账，前一子轮失败不取消后一子轮。"""
    from predictor.data.storage import Storage
    from predictor.llm.client import LLMClient, dump_daily_usage
    from predictor.ops.cutover import require_scratch

    require_scratch(db_path)
    directory = Path(db_path).parent
    rc = 0
    try:
        with wait_acquire(directory / "evolve.lock", timeout_seconds=lock_wait, caller=caller):
            with closing(Storage(db_path)) as st:
                st.create_schema()
                for kind, fn in (("predict", predict), ("resolve", resolve)):
                    if fn is None:
                        continue
                    name = f"{caller}_{kind}"
                    now = datetime.now(UTC)
                    st.log_evolution(
                        "round_started", json.dumps({"round": name, "started_at": now.isoformat()})
                    )
                    detail = {"round": name}
                    try:
                        if kind == "predict":
                            client = LLMClient(**settings.llm_client_kwargs)
                            stats = fn(
                                st,
                                now=now,
                                client=client,
                                sources=[],
                                base_rates={} if caller == "daily" else None,
                            )
                            detail["stats"] = stats
                            dump_daily_usage(directory / "daily.log")
                            if not stats["predicted"] and (
                                stats["skipped"] or stats.get("families_skipped")
                            ):
                                detail["error"] = "本轮所有待预测题均未成功"
                        else:
                            detail["stats"] = fn(st, now=now)
                    except Exception as exc:
                        detail["error"] = type(exc).__name__
                    failed = "error" in detail
                    detail["finished_at"] = datetime.now(UTC).isoformat()
                    st.log_evolution(
                        "round_failed" if failed else "round_completed",
                        json.dumps(detail, ensure_ascii=False),
                    )
                    if failed:
                        rc = 1
                        print(f"{name} 失败，{detail['error']}", flush=True)
                    else:
                        print(f"{name} 完成，{detail['stats']}", flush=True)
    except LockWaitTimeout as exc:
        print(str(exc), flush=True)
        return 1
    return rc
