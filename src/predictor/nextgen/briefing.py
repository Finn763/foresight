"""Read-only selection of current questions and a private report from one ledger snapshot."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import timedelta

from .common import instant, iso, key
from .db import Tx
from .events import calendar_change

DOMAINS = {
    "tech": "科技与 AI",
    "macro": "宏观经济",
    "corporate": "企业与监管",
    "supply": "供应链与国际事件",
    "price": "价格与行情",
}


def _attention(q, now):
    remaining = instant(q["deadline"]) - now
    p, old = q["probability"], q["previous"]
    if q["status"] == "review":
        return 0, "来源或判据需要复核"
    if q["status"] in ("verified", "void"):
        return 6, "已独立核验" if q["status"] == "verified" else "已作废"
    if q["status"] == "pending" or remaining <= timedelta():
        return 2, "已停止出报，等待完整证据"
    if p is not None and old is not None and abs(p - old) >= 0.1:
        return 1, f"正式概率变化 {(p - old) * 100:+.2f} 个百分点"
    if remaining <= timedelta(days=2):
        return 3, "将在两天内停止出报"
    if q["decision"] == "refuse":
        return 5, "最近一轮拒答，继续跟踪"
    return 4, "跟踪中"


def shortlist(items: list[dict], now, limit: int = 7) -> list[dict]:
    """Represent every available domain before filling additional positions from the same one."""
    ranked = []
    for i, item in enumerate(items):
        tier, note = _attention(item, now)
        ranked.append(
            (tier, item["deadline"] if tier in (2, 3) else "", i, dict(item, attention=note))
        )
    chosen, overflow, seen = [], [], set()
    for tier, _, _, row in sorted(ranked):
        if row["domain"] in seen or tier == 6:
            overflow.append(row)
        else:
            chosen.append(row)
            seen.add(row["domain"])
    return (chosen + overflow)[:limit]


def event_summary(rows: list[dict]) -> str:
    """Give the whole filtered denominator before limiting the visible examples."""
    states = Counter(r["status"] for r in rows)
    pending = states["open"] + states["pending"]
    text = (
        f"全部匹配项中有 {pending} 道未决，已核验 {states['verified']} 道，"
        f"待复核 {states['review']} 道，已作废 {states['void']} 道。"
    )
    changed = [
        row
        for row in rows
        if row["status"] in ("open", "pending")
        and row["previous"] is not None
        and row["probability"] is not None
        and f"{row['probability']:.2%}" != f"{row['previous']:.2%}"
    ]
    if not changed:
        return text + "未决题中没有可显示的前后两次正式概率变化。"
    changed.sort(key=lambda row: -abs(row["probability"] - row["previous"]))
    examples = []
    for row in changed[:3]:
        name = " ".join(row["event_title"].split())
        if len(name) > 30:
            name = name[:29] + "…"
        examples.append(
            f"{name} {row['previous']:.2%} → {row['probability']:.2%}（{row['question_id']}）"
        )
    return (
        text
        + f"比较最近两次有效签发，{len(changed)} 道未决题的正式概率有变化。"
        + f"按变动幅度列出前 {len(examples)} 项，"
        + "、".join(examples)
        + "。"
    )


def _safe(text):
    """Incoming metadata can contain links, markup or newlines. Keep it plain in a local note."""
    value = " ".join(str(text or "").split())
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", value)


def render(t: Tx, now):
    from .science import _exclusions
    from .views import adjudication_checks

    stamp, since = iso(now), iso(now - timedelta(days=1))
    excluded, revoked = _exclusions(t, now)
    changes = t.all(
        """SELECT u.*,q.title,q.id AS qid,q.adapter,q.rule_json,q.deadline,e.domain,f.freeze_id,f.strict_blind,
               prev.freeze_id AS previous_group,r.id AS resolved
           FROM updates u JOIN forecasts f ON u.forecast_id=f.id
           JOIN questions q ON q.id=f.question_id JOIN events e ON q.event_id=e.id
           LEFT JOIN forecasts prev ON prev.id=u.previous_id
           LEFT JOIN resolutions r ON r.question_id=q.id AND r.verified_at<=?
           WHERE u.created_at BETWEEN ? AND ? AND q.cohort<>'replay'
           ORDER BY u.created_at DESC,u.id DESC""",
        [stamp, since, stamp],
    )
    accepted = [c for c in changes if c["freeze_id"] not in excluded]
    held = [c for c in changes if c["freeze_id"] in excluded]
    current = {}
    for item in accepted:
        current.setdefault(item["qid"], item)
    observations = {
        row["id"]
        for row in t.all(
            "SELECT id FROM artifacts WHERE kind='observed_window' AND created_at<=?", [stamp]
        )
    }
    announcements = t.all(
        f"""WITH checks AS ({adjudication_checks(t)})
           SELECT a.status,a.reason,q.id AS qid,q.title,x.reason AS withdrawn,r.outcome,
                  COALESCE(x.created_at,r.verified_at,a.checked) AS reported_at FROM checks a
           JOIN questions q ON a.question_id=q.id
           LEFT JOIN resolutions r ON r.adjudication_id=a.id AND r.verified_at<=?
           LEFT JOIN exclusions x ON x.resolution_id=r.id AND x.created_at<=?
           WHERE (a.status IN ('pending','review') OR r.id IS NOT NULL)
             AND COALESCE(x.created_at,r.verified_at,a.checked) BETWEEN ? AND ? AND q.cohort<>'replay'
           ORDER BY reported_at DESC, CASE WHEN r.id IS NOT NULL THEN 0 WHEN a.status='review' THEN 1 ELSE 2 END,
                    a.receipt DESC,a.id DESC""",
        [stamp, stamp, stamp, stamp, since, stamp],
    )
    alerts = t.all(
        "SELECT * FROM alerts WHERE created_at BETWEEN ? AND ? ORDER BY created_at DESC",
        [since, stamp],
    )
    # The immutable alert text contains both percentages. Keep the notice and
    # its count, but don't repeat either value if the comparison was withdrawn.
    withdrawn_alerts = {
        key("alert", c["forecast_id"])
        for c in changes
        if c["freeze_id"] in excluded or c["previous_group"] in excluded
    }
    for alert in alerts:
        if alert["id"] in withdrawn_alerts:
            alert["detail"] = "本次变动涉及已隔离的签发，暂停展示概率对比。"
    trials = t.all(
        """SELECT d.status,d.reason,e.hypothesis FROM decisions d JOIN experiments e
           ON e.id=d.experiment_id WHERE d.created_at BETWEEN ? AND ?""",
        [since, stamp],
    )
    unanswered = t.all(
        """SELECT q.id AS qid,q.title,s.decision,s.reason,s.finished_at,s.record
           FROM research s JOIN questions q ON q.id=s.question_id
           WHERE s.finished_at BETWEEN ? AND ? AND s.decision<>'forecast' AND q.cohort<>'replay'
           ORDER BY s.finished_at DESC,s.id DESC""",
        [since, stamp],
    )
    recovered = t.all(
        """SELECT j.id,j.kind,
                  CASE WHEN j.updated_at<=? THEN j.status ELSE (
                      SELECT h.status FROM job_log h WHERE h.job_id=j.id AND h.at<=?
                      ORDER BY h.at DESC,
                          CASE WHEN h.status IN ('done','skipped','failed') THEN 0 ELSE 1 END,
                          h.id DESC LIMIT 1
                  ) END AS status,COUNT(*) AS incidents FROM jobs j JOIN job_log l ON j.id=l.job_id
           WHERE l.status='failed' AND l.at BETWEEN ? AND ? GROUP BY j.id,j.kind,j.status,j.updated_at
           ORDER BY j.kind,j.id""",
        [stamp, stamp, since, stamp],
    )
    labels = {
        "verified": "已核验",
        "pending": "待证据",
        "review": "待复核",
        "void": "已作废",
        "refuse": "拒答",
        "failed": "失败",
        "defer": "延后",
        "important": "重要",
        "critical": "关键",
        "error": "异常",
        "info": "提示",
        "testing": "验证中",
        "registered": "已登记",
        "retired": "已淘汰",
        "promoted": "已晋升",
        "rolled_back": "已回退",
        "done": "已补偿完成",
        "skipped": "已跳过",
        "retry": "等待重试",
        "running": "执行中",
        "queued": "已排队",
    }
    lines = [
        "# Foresight 私人日报",
        "",
        f"生成于 {stamp}，回顾最近 24 小时。按实际签发时刻统计。",
        "",
        f"共 {len(current)} 道题有有效更新，{len(accepted)} 次有效签发，{len(held)} 次签发已隔离。",
        "",
        "## 本期有效预测",
        "",
        "每题只显示本期最后一次有效签发。停止出报时间和完整历史见问题详情。",
    ]
    for row in current.values():
        current_p = row["new_probability"]
        old = row["old_probability"]
        if row["resolved"]:
            prefix = "已结束，历史概率 "
        elif key("observed", row["qid"]) in observations:
            prefix = "已见窗口内观测，暂停出报待核验。历史概率 "
        elif row["deadline"] <= stamp:
            prefix = "已停止出报待核验。历史概率 "
        elif calendar_change(t, {**row, "id": row["qid"]}, stamp):
            prefix = "日历变更，暂停签发。历史概率 "
        elif row["previous_group"] in excluded:
            prefix = "上一轮已隔离，当前 "
        elif old is None:
            prefix = "首次 "
        else:
            prefix = f"{old:.2%} → "
        blind = (
            "严格盲测" if row["strict_blind"] and row["freeze_id"] not in revoked else "非严格盲测"
        )
        lines.extend(
            (
                "",
                f"- **{DOMAINS[row['domain']]} · {prefix}{current_p:.2%}**　{_safe(row['title'])}",
                f"  - {row['created_at']} · {blind} · `{row['freeze_id']}`",
                f"  - {_safe(row['reason'])}。新增证据 {len(json.loads(row['evidence_ids']))} 份。",
            )
        )
    if not current:
        lines.append("本期没有有效更新。")
    if held:
        lines.extend(("", "## 已隔离的历史签发", "", "保留原始批次，以下记录不能作为当前判断。"))
        lines.extend(f"- `{x['freeze_id']}`　{_safe(x['title'])}" for x in held)
    recent = {}
    history = Counter()
    for row in announcements:
        recent.setdefault(row["qid"], row)
        history[row["qid"]] += 1
    lines.extend(("", "## 揭晓与复核", ""))
    if not recent:
        lines.append("本期无新增。")
    for qid, row in recent.items():
        label = labels[row["status"]]
        if row["withdrawn"]:
            label = "已隔离"
        elif row["status"] == "verified" and row["outcome"] in (0, 1):
            label += "为是" if row["outcome"] else "为否"
        note = f"。本期此前 {history[qid] - 1} 次检查" if history[qid] > 1 else ""
        lines.append(
            f"- **{label}**　{_safe(row['title'])}　{_safe(row['withdrawn'] or row['reason'])}{note}。"
        )
    lines.extend(("", "## 拒答与中断", ""))
    attempts = {}
    frequency = Counter()
    for row in unanswered:
        group = (row["qid"], row["decision"])
        attempts.setdefault(group, row)
        frequency[group] += 1
    if not attempts:
        lines.append("本期无新增。")
    for group, row in attempts.items():
        qid, state = group
        record = json.loads(row["record"])
        resolved = qid in current and current[qid]["created_at"] > row["finished_at"]
        note = "，此后已签发" if resolved else ""
        if state == "refuse" and any(c.get("purpose") == "plan" for c in record.get("calls", [])):
            reason = "模型的拒答说明，未经独立核实。" + row["reason"]
        elif state == "failed":
            reason = "未完成本轮研究，详见该题的研究记录。"
        else:
            reason = row["reason"]
        lines.append(
            f"- **{labels.get(state, '未签发')} {frequency[group]} 次{note}**　{_safe(row['title'])}　{_safe(reason)}"
        )
    notices = Counter((a["level"], a["title"], a["detail"], a["question_id"]) for a in alerts)
    for title, rows in (
        ("研究实验", trials),
        (
            "提醒与告警",
            [
                dict(
                    level=level,
                    title=title,
                    detail=message + (f"（同类提醒 {n} 次）" if n > 1 else ""),
                )
                for (level, title, message, _), n in notices.items()
            ],
        ),
    ):
        lines.extend(("", f"## {title}", ""))
        for row in rows:
            state = row.get("status") or row.get("level")
            label = labels.get(state, state)
            message = row.get("reason") or row.get("detail")
            lines.append(
                f"- **{_safe(label)}**　{_safe(row.get('title') or row.get('hypothesis'))}　{_safe(message)}"
            )
        if not rows:
            lines.append("本期无新增。")
    if recovered:
        lines.extend(("", "## 任务故障与补偿", ""))
        for row in recovered:
            lines.append(
                f"- `{row['id']}`（{_safe(row['kind'])}）曾耗尽重试 {row['incidents']} 次，当前{labels[row['status']]}。"
            )
    stats = dict(
        changes=len(accepted),
        updated_questions=len(current),
        excluded=len(held),
        reviews=len(announcements),
        review_questions=len(recent),
        alerts=len(alerts),
        experiments=len(trials),
        failures=sum(r["incidents"] for r in recovered),
    )
    return lines, stats
