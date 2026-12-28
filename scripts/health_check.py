"""旧 DuckDB 健康自检，持有轮次锁时只读数据库，告警按日去重。

正常返回 0，异常落盘返回 1，告警写入失败返回 2。--no-probe 不触发外部服务和计划任务查询。
独立探测主环境和系统停摆请直接执行 scripts/watchdog.py。
"""

import argparse
import json
import re
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from html import escape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from predictor.ops.legacy import atomic_text, due_prediction_ids, prediction_count, utc_time
from predictor.ops.lock import LockWaitTimeout, wait_acquire

ROOT = Path(__file__).resolve().parents[1]
_ALERT_TYPES = (
    "llm_resolve_failed",
    "prediction_skipped",
    "resolution_failed",
    "resolution_brier_failed",
)
_SKIP_WARN_THRESHOLD = 5  # 24h 内 prediction_skipped ≥ 5 → 告警（疑似 key/网络系统性故障）
_ALERT_RETENTION_DAYS = 30  # 告警文件保留窗口（评审 §3.5）
_ACK_SUFFIX = ".ack"  # 已确认告警的后缀：alert-*.ack.md 不参与合并、不进 dashboard 横幅


def _normalize_alert_line(line: str) -> str:
    """同类归一：数字序列折叠为 #——「LLM 揭晓失败 2 次」与「…5 次」视为同类。"""
    return re.sub(r"\d+", "#", line)


def _alert_signature(lines: list[str], *, is_error: bool) -> str:
    """告警签名：error 类取首行标题；普通告警取「## 告警」小节要点（归一+排序）。"""
    if is_error:
        heading = next((ln.strip() for ln in lines if ln.startswith("# ")), "")
        return f"err|{heading}"
    bullets = []
    in_alerts = False
    for ln in lines:
        if ln == "## 告警":
            in_alerts = True
            continue
        if in_alerts:
            if ln == "## 全量检查":
                break
            if ln.startswith("- "):
                bullets.append(_normalize_alert_line(ln))
    return "alert|" + "\n".join(sorted(bullets))


def _signature_of_file(f: Path) -> str | None:
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    return _alert_signature(lines, is_error=f.name.endswith("-health-error.md"))


def find_same_day_duplicate(
    out_dir: Path, now: datetime, lines: list[str], *, is_error: bool
) -> Path | None:
    """同日同签名且未确认的既有告警文件 → 返回之；否则 None。

    已确认（.ack.md）的文件跳过：确认后同类复发按新告警落盘，横幅重现。
    """
    sig = _alert_signature(lines, is_error=is_error)
    for f in sorted(out_dir.glob(f"alert-{now:%Y%m%d}-*.md")):
        if f.name.endswith(f"{_ACK_SUFFIX}.md"):
            continue
        if f.name.endswith("-health-error.md") != is_error:
            continue
        if _signature_of_file(f) == sig:
            return f
    return None


def cleanup_stale_alerts(
    out_dir: Path, now: datetime, *, retention_days: int = _ALERT_RETENTION_DAYS
) -> list[Path]:
    """删除早于保留窗口的告警文件（文件名日期判定，解析失败按 mtime 兜底）。"""
    if not out_dir.is_dir():
        return []
    cutoff = now.date() - timedelta(days=retention_days)
    removed = []
    for f in out_dir.glob("alert-*.md"):
        try:
            day = date.fromisoformat(f.name[6:14])
        except ValueError:
            try:
                day = datetime.fromtimestamp(f.stat().st_mtime, UTC).date()
            except OSError:
                continue
        if day < cutoff:
            try:
                f.unlink()
                removed.append(f)
            except OSError:
                pass
    return removed


def write_alert_file(
    out_dir: Path, now: datetime, lines: list[str], *, is_error: bool
) -> tuple[Path, bool]:
    """告警落盘统一入口：同日同类合并去重 + 30 天清理。返回 (文件, 是否合并)。

    合并 = 把本次（更新的）内容写回既有文件（保留原文件名），不再新建文件。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    cleanup_stale_alerts(out_dir, now)
    dup = find_same_day_duplicate(out_dir, now, lines, is_error=is_error)
    if dup is not None:
        atomic_text(dup, "\n".join(lines) + "\n")
        return dup, True
    suffix = "-health-error" if is_error else ""
    base = f"alert-{now:%Y%m%d-%H%M%S}"
    name = f"{base}{suffix}.md"
    i = 2
    while (out_dir / name).exists():
        # 同一秒内不同类别告警落盘：-N 消歧，绝不互相覆盖
        name = f"{base}-{i}{suffix}.md"
        i += 1
    f = out_dir / name
    atomic_text(f, "\n".join(lines) + "\n")
    return f, False


def _toast(title: str, body: str) -> None:
    """Windows 原生 toast（WinRT，无需额外组件）。失败静默——不因通知失败误报。"""
    ps = (
        "$null = [Windows.UI.Notifications.ToastNotificationManager,"
        " Windows.UI.Notifications, ContentType = WindowsRuntime];"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        f'$xml.LoadXml(\'<toast><visual><binding template="ToastGeneric">'
        f"<text>{escape(title)}</text><text>{escape(body)}</text>"
        f"</binding></visual></toast>');"
        "$t = [Windows.UI.Notifications.ToastNotification]::new($xml);"
        "[Windows.UI.Notifications.ToastNotificationManager]"
        "::CreateToastNotifier('Foresight').Show($t)"
    )
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps], timeout=40, capture_output=True
        )
    except Exception:
        pass


def _open_storage_with_retry(db_path: str, *, attempts: int = 6, delay: float = 10.0):
    """只对其他进程持库产生的临时锁争用重试。缺库、依赖错误、损坏直接告警。"""
    if not Path(db_path).is_file():
        raise FileNotFoundError(db_path)
    from duckdb import IOException

    from predictor.data.storage import Storage

    for attempt in range(attempts):
        try:
            return Storage(db_path, read_only=True)
        except IOException as exc:
            if attempt + 1 == attempts or not any(
                marker in str(exc).lower() for marker in ("lock", "another process", "另一个程序")
            ):
                raise
            time.sleep(delay)
    raise ValueError("至少需要尝试打开数据库一次")


def _recent_events(st, now: datetime):
    """按旧库 id 倒序翻页，防止事件风暴把前面的认证失败挤出默认的 200 条。"""
    cutoff = utc_time(now) - timedelta(hours=24)
    cursor = None
    while True:
        page = st.list_events(types=list(_ALERT_TYPES), limit=200, before_id=cursor)
        for event in page:
            if utc_time(event["ts"]) < cutoff:
                return
            yield event
        if len(page) < 200:
            return
        cursor = page[-1]["id"]


def _event_alerts(st, now: datetime) -> list[str]:
    api_failures = resolution_failures = skipped = 0
    auth_failed = False
    for event in _recent_events(st, now):
        kind = event["event_type"]
        raw = event.get("detail") or ""
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = {}
        detail = str(parsed.get("detail", raw) if isinstance(parsed, dict) else raw).lower()
        if kind == "llm_resolve_failed" and "api_error" in detail:
            api_failures += 1
        elif kind == "prediction_skipped":
            skipped += 1
            if re.search(
                r"\b(?:401|403)\b|unauthori[sz]ed|auth(?:entication)?\b|api[_ ]key", detail
            ):
                auth_failed = True
        elif kind == "resolution_brier_failed" or (
            kind == "resolution_failed"
            and not detail.startswith(
                ("waiting data window", "data window passed", "resolver none")
            )
        ):
            # 允许数据尚未到窗口、证据不足、双源不一致等按设计保留未决。
            resolution_failures += 1
    alerts = []
    if api_failures:
        alerts.append(f"LLM 揭晓调用失败 {api_failures} 次（24h，api_error）")
    if resolution_failures:
        alerts.append(f"揭晓执行失败 {resolution_failures} 次（24h，请核查规则、写入和计分）")
    if auth_failed:
        alerts.append("检测到认证失败（401/403/auth），请检查 LLM 凭证")
    elif skipped >= _SKIP_WARN_THRESHOLD:
        alerts.append(f"预测跳过 {skipped} 题（24h，请检查检索、网络与预测流程）")
    return alerts


def collect(
    st, now: datetime, *, lock_state: str | None = None, refresh: bool = True
) -> tuple[list[str], dict]:
    """汇总轮次与积压、关键探针、最近 24 小时业务异常。读失败不能降为零异常。"""
    from predictor.ops.facts import build_facts
    from predictor.ops.health import assess
    from predictor.ops.probes import get_probes, refresh_probes

    if refresh:
        refresh_probes()
    facts = build_facts(st, now, lock_state=lock_state)
    probes = get_probes()
    report = assess({**facts, "probes": probes}, now)
    alerts = [
        check["summary"]
        for check in report["checks"]
        if check["status"] == "error" and not check["key"].startswith("probe_")
    ]
    for key, label in (("scheduler", "任务计划器"), ("llm", "LLM 服务")):
        probe = probes.get(key)
        if isinstance(probe, dict) and probe.get("ok") is False:
            alerts.append(f"{label}异常（{probe.get('detail') or '无诊断'}）")
        elif refresh and not isinstance(probe, dict):
            alerts.append(f"{label}未返回探测结果")
    alerts.extend(_event_alerts(st, now))
    return alerts, report


def _prediction_gap(st, now: datetime) -> list[str]:
    if prediction_count(st, now):
        return []
    due = sum(1 for _ in due_prediction_ids(st, now))
    return (
        [f"今日 predictions 新增 0 行，应预测 {due} 题（未到期且未预测或已满 7 天）"] if due else []
    )


def _prediction_gap_assertion(db_path: str, now: datetime) -> list[str]:
    """保留旧接口，不再吞掉业务断言的读取错误。"""
    with closing(_open_storage_with_retry(db_path)) as st:
        return _prediction_gap(st, now)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", help="旧库路径，默认 Settings().db_path")
    ap.add_argument("--now", help="测试时钟 ISO UTC，兼容旧的北京时间输入")
    ap.add_argument("--no-notify", action="store_true", help="只写文件，不发 Windows 通知")
    ap.add_argument("--no-probe", action="store_true", help="不调用外部服务或任务计划器")
    ap.add_argument("--lock-wait", type=int, default=2700, help="排队等锁上限秒数")
    ap.add_argument("--lock-poll", type=float, default=20.0, help="等锁轮询间隔秒数")
    args = ap.parse_args(argv)
    now = datetime.now(UTC)
    directory = Path(args.db).parent if args.db else ROOT / "data"
    try:
        if args.now:
            now = utc_time(datetime.fromisoformat(args.now))
        if args.db:
            db_path = args.db
        else:
            from predictor.config import Settings

            db_path = Settings().db_path
            directory = Path(db_path).parent
        cleanup_stale_alerts(directory / "alerts", now)
        with wait_acquire(
            directory / "evolve.lock",
            timeout_seconds=args.lock_wait,
            poll_seconds=args.lock_poll,
            caller="health_check",
        ):
            with closing(_open_storage_with_retry(db_path)) as st:
                if not args.now:
                    now = datetime.now(UTC)
                alerts, report = collect(st, now, lock_state="none", refresh=not args.no_probe)
                alerts.extend(_prediction_gap(st, now))
    except Exception as exc:
        if not args.now:
            now = datetime.now(UTC)
        if isinstance(exc, LockWaitTimeout):
            heading = "等待轮次锁超时"
            summary = f"{exc}，请核查轮次是否仍在运行。"
        elif isinstance(exc, ImportError):
            heading = "运行依赖缺失或损坏"
            summary = f"{type(exc).__name__}，请检查项目环境和模块 {exc.name or '未知'}。"
        else:
            heading = "未完成检测"
            summary = f"巡检失败（{type(exc).__name__}），请检查配置、数据库、锁和探针。"
        lines = [
            f"# Foresight 健康自检异常（{heading}）",
            "",
            f"检出时间：{now.isoformat()}",
            "",
            summary,
        ]
        alerts = [summary]
        is_error = True
    else:
        if not alerts:
            return 0
        is_error = False
        lines = ["# Foresight 健康告警", "", f"检出时间：{now.isoformat()}", "", "## 告警", ""]
        lines.extend(f"- {alert}" for alert in alerts)
        lines.extend(["", "## 全量检查", ""])
        lines.extend(f"- [{c['status']}] {c['summary']}" for c in report["checks"])
    try:
        path, merged = write_alert_file(directory / "alerts", now, lines, is_error=is_error)
    except OSError as exc:
        print(f"无法写入健康告警（{type(exc).__name__}），请检查本机空间与权限", file=sys.stderr)
        return 2
    label = "（同日同类已合并）" if merged else ""
    print(f"ALERT {len(alerts)} 项异常{label} → {path}")
    for alert in alerts:
        print(f"  - {alert}")
    if not args.no_notify:
        _toast("Foresight 健康告警", "；".join(alerts[:3]))
    return 1


if __name__ == "__main__":
    sys.exit(main())
