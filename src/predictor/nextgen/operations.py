"""One scheduling policy for the interactive app, Windows runner and private Linux deployment."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal

from . import market, polls
from .common import atomic, dumps, instant, iso, key, safe_error, write_json
from .db import InvalidLedger, Ledger
from .discovery import UNIVERSE, considered, discover, due_panel, panel_one
from .discovery import committed as enrollment_result
from .events import calendar_change, question, signal, timeline
from .evidence import same_observation
from .forecasting import OBSERVED, issue, pause_on_observation, reconcile_observations
from .jobs import drain, enqueue, export_slot, guard, heartbeat, verification_due
from .models import budget
from .sources import Feeds


def _slot(now: datetime, minutes: int) -> int:
    return int(now.timestamp() // (minutes * 60))


def quarantine(db: Ledger, freeze_id: str, reason: str) -> dict:
    """Owner maintenance only. Preserve the seal and timestamp, never change past outcomes.

    No Pi or HTTP tool exposes this operation. Corrections are fresh studies while the
    contract is open. A previously missed evaluation horizon stays missed.
    """
    if not reason.strip():
        raise ValueError("隔离必须说明理由")
    with db.tx(write=True) as t:
        q = t.one(
            """SELECT q.* FROM questions q JOIN freezes b ON b.question_id=q.id WHERE b.id=?""",
            [freeze_id],
        )
        if not q:
            raise KeyError("unknown forecast")
        stamp = db.now()
        xid = key("exclude", freeze_id)
        detail = dumps({"freeze_id": freeze_id, "reason": reason})
        if not t.insert(
            "artifacts",
            id=xid,
            kind="forecast_exclusion",
            created_at=stamp,
            detail=detail,
            ignore=True,
        ):
            if t.scalar("SELECT detail FROM artifacts WHERE id=?", [xid]) != detail:
                raise ValueError("隔离原因已登记，不得改写")
            return {"freeze_id": freeze_id, "reused": True}
        timeline(t, q["event_id"], stamp, "excluded", f"{freeze_id} 已隔离。{reason}", unique=xid)
        t.insert(
            "alerts",
            id=key("notice", xid),
            level="important",
            question_id=q["id"],
            title="预测已隔离 · " + q["title"],
            detail=reason,
            created_at=stamp,
        )
        jid = None
        if (
            q["deadline"] > stamp
            and not json.loads(q["params"]).get("operational_validation")
            and not t.scalar("SELECT 1 FROM resolutions WHERE question_id=?", [q["id"]])
        ):
            jid = enqueue(
                t,
                kind="refresh",
                payload={"qid": q["id"], "reason": reason, "manual": True},
                token=xid,
                now=stamp,
                priority=4,
            )
        return {"freeze_id": freeze_id, "question_id": q["id"], "refresh": jid}


def annotate_duration_units(db: Ledger) -> int:
    """Append a display correction for early releases that printed a microsecond upper bound."""
    import re
    from decimal import Decimal

    from .engines import duration_ticks

    count = 0
    with db.tx(write=True) as t:
        affected = t.all(
            """SELECT f.freeze_id,f.rationale,p.parameters,q.event_id FROM forecasts f
            JOIN forecasts p ON p.freeze_id=f.freeze_id AND p.arm='specialist'
            JOIN questions q ON q.id=f.question_id
            WHERE f.arm='official' AND f.rationale LIKE ?
            AND NOT EXISTS(SELECT 1 FROM artifacts a WHERE a.id='unit_note_'||f.freeze_id)""",
            ["已等待%"],
        )
        for row in affected:
            params = json.loads(row["parameters"])
            if params.get("time_unit") != "days":
                continue
            start = Decimal(str(params["age_steps"]))
            horizon = Decimal(str(params["horizon_steps"]))
            ticks = duration_ticks(start) + duration_ticks(horizon)
            if not re.search(r", " + str(ticks) + r"\)", row["rationale"]):
                continue
            formatted = re.sub(r"已等待 .*? 步，", f"已等待 {start:.5f} 天，", row["rationale"])
            formatted = re.sub(
                r"\[[^\]]+?, " + str(ticks) + r"\)",
                f"[{start:.5f}, {start + horizon:.5f}) 天",
                formatted,
            )
            message = "上界已从微秒转为天。冻结概率、区间和原始文字均保留。"
            stamp = db.now()
            t.insert(
                "artifacts",
                id="unit_note_" + row["freeze_id"],
                kind="display_correction",
                detail=dumps(dict(freeze_id=row["freeze_id"], text=formatted, reason=message)),
                created_at=stamp,
            )
            timeline(t, row["event_id"], stamp, "correction", message, unique=row["freeze_id"])
            count += 1
    return count


def _recent(q, now: datetime, as_of: datetime) -> str | None:
    if q["operational"] or not q["last"]:
        return None
    left = instant(q["deadline"]) - now
    if left < timedelta(minutes=10):
        return None
    for days in (30, 7, 1):
        horizon = instant(q["deadline"]) - timedelta(days=days)
        # Run before the boundary, never stamp an earlier timestamp after a missed run.
        if horizon - timedelta(hours=2) <= now < horizon and as_of < horizon - timedelta(hours=2):
            return f"临近提前 {days} 天评测截面"
    interval = timedelta(
        hours=8 if left < timedelta(days=2) else 72 if left > timedelta(days=14) else 36
    )
    if now - as_of >= interval:
        return "例行更新，检查剩余期限与新增证据"
    return None


def schedule(db: Ledger, *, new=True, urgent=False) -> dict:
    """Reconcile overdue work on every wake-up, with no reproduction of missed issue times."""
    from .jobs import plan_panels, reconcile_polls, recover_first

    created = []
    with db.tx(write=True) as t:
        now = db.clock()
        stamp = iso(now)
        day = stamp[:10]
        reconcile_polls(t, stamp)
        # A change of UTC day or slot does not end an active lease or Retry-After.
        busy = {
            (row["kind"], row["payload"])
            for row in t.all(
                """SELECT kind,payload FROM jobs
                   WHERE kind IN ('resolve','watch','research','refresh','panel','discover')
                   AND (status IN ('queued','running','retry') OR (status='failed' AND due_at>?))""",
                [stamp],
            )
        }
        if not urgent:
            pending_studies = {
                json.loads(data).get("qid")
                for kind, data in busy
                if kind in ("research", "refresh")
            }
            # A delayed watch counts in the slot when it actually checked the source.
            watched = {
                row["payload"]: instant(row["last"])
                for row in t.all(
                    """SELECT payload,MAX(updated_at) AS last FROM jobs WHERE kind='watch'
                       AND status='done' AND updated_at BETWEEN ? AND ? GROUP BY payload""",
                    [iso(now - timedelta(hours=6)), stamp],
                )
            }

        def plan(kind, params, token, priority=None):
            jid = enqueue(
                t, kind=kind, payload=params, token=str(token), now=stamp, priority=priority
            )
            created.append(jid)
            return jid

        recent = polls.recent(t, iso(now - timedelta(days=1)), stamp)
        rows = t.all(
            """SELECT q.*, (SELECT max(s.finished_at) FROM research s
              WHERE s.question_id=q.id AND s.decision IN ('forecast','refuse')) AS last,
              (SELECT max(s.finished_at) FROM research s LEFT JOIN freezes b ON b.research_id=s.id
                WHERE s.question_id=q.id AND s.decision IN ('forecast','refuse') AND s.strict_blind=1
                AND """
            + t.eligible("b.id", strict=True)
            + """) AS blind_at,
              (SELECT max(a.created_at) FROM adjudications a WHERE a.question_id=q.id) AS last_check,
              (SELECT a.status FROM adjudications a WHERE a.question_id=q.id
               AND a.status='review' LIMIT 1) AS judge_status
              FROM questions q WHERE NOT EXISTS (SELECT 1 FROM resolutions r WHERE r.question_id=q.id)
              ORDER BY deadline"""
        )
        if rows and not urgent:
            reconcile_observations(db, t, rows, stamp)
        for q in rows:
            qid = q["id"]
            payload = {"qid": qid}
            q["operational"] = bool(json.loads(q["params"]).get("operational_validation"))
            deadline = instant(q["deadline"])
            if deadline <= now:
                if q["judge_status"] == "review":
                    continue
                if ("resolve", dumps(payload)) in busy:
                    continue
                rule = json.loads(q["rule_json"])
                eligible = verification_due(rule)
                if now < eligible:
                    continue
                age = now - eligible
                q["last_check"] = recent.get(qid, {}).get("last", q["last_check"])
                minutes = (
                    15 if age < timedelta(hours=6) else 180 if age < timedelta(days=7) else 720
                )
                if (
                    not q["last_check"]
                    or instant(q["last_check"]) < eligible
                    or now - instant(q["last_check"]) >= timedelta(minutes=minutes)
                ):
                    plan("resolve", payload, f"{qid}:{_slot(now, minutes)}")
                continue
            if urgent or q["operational"] or calendar_change(t, q, stamp):
                continue
            if t.scalar(
                "SELECT id FROM artifacts WHERE id=? AND kind='observed_window'",
                [key("observed", qid)],
            ):
                continue
            if qid in pending_studies:
                continue
            if not q["last"]:
                jid = plan(
                    "research", {**payload, "reason": "首次研究"}, "first:" + qid, priority=7
                )
                recover_first(t, jid, stamp)
                continue
            signals = [
                s["id"]
                for s in t.all(
                    """SELECT s.id FROM signals s LEFT JOIN signal_receipts c
                   ON s.id=c.signal_id WHERE s.question_id=? AND s.created_at<=? AND c.id IS NULL
                   ORDER BY s.created_at,s.id""",
                    [qid, stamp],
                )
            ]
            clock = q["blind_at"] or q["created_at"] if q["cohort"] == "benchmark" else q["last"]
            cause = _recent(q, now, instant(clock))
            # A withdrawn first attempt leaves no blind round. Reconcile all such
            # missing series on the same UTC grid without consulting a quote or human input.
            if (
                q["cohort"] == "benchmark"
                and not q["blind_at"]
                and _slot(now, 360) > _slot(instant(q["last"]), 360)
            ):
                cause = "固定 UTC 六小时截面复核无有效盲测的评测题"
            if q["cohort"] == "benchmark" and cause:
                # Never merge a quote-triggered change into a scheduled blind round.
                signals = [
                    sid
                    for sid in signals
                    if t.scalar(
                        """SELECT COUNT(*) FROM signals s
                    JOIN evidence e ON e.id=s.evidence_id WHERE s.id=? AND e.isolation='structured'""",
                        [sid],
                    )
                ]
            if (signals or cause) and deadline - now > timedelta(minutes=5):
                plan(
                    "refresh",
                    {
                        **payload,
                        "reason": "关键证据或关联事件更新" if signals else cause,
                        "signals": signals,
                    },
                    key("event", qid, q["last"], signals, cause),
                )
            else:
                span = (
                    60
                    if q["adapter"].startswith("price:") or deadline - now < timedelta(days=2)
                    else 360
                )
                data = dumps(payload)
                if ("watch", data) in busy:
                    continue
                slot = _slot(now, span)
                if data not in watched or _slot(watched[data], span) < slot:
                    plan("watch", payload, f"{qid}:{slot}")
        if urgent:
            return {"slots": len(created), "as_of": stamp}
        if not db.config.offline and (new or any(q["adapter"].startswith("macro:") for q in rows)):
            plan("calendar", {}, _slot(now, 360))
            if any(
                q["adapter"]
                in (
                    "macro:UNRATE",
                    "macro:CPIAUCSL",
                    "macro:PAYEMS",
                    "macro:CPI_MOM",
                    "macro:PAYEMS_CHANGE",
                )
                for q in rows
            ):
                plan("calendar_check", {}, _slot(now, 360))
        plan("evolve", {}, _slot(now, 60))
        if not db.config.offline:
            plan("hypotheses", {}, _slot(now, 360))
        from . import ablations, delivery_cohort

        with ablations.isolated(t, "schedule", day, stamp, protocol=delivery_cohort.ID):
            delivery_cohort.schedule(t, stamp, new=new, online=not db.config.offline)
        plan("carry", {}, _slot(now, 360))
        for kind in ("backup", "analytics"):
            if slot := export_slot(t, db, kind, day):
                plan(kind, {}, slot)
        plan("digest", {}, _slot(now, 360))
        if new and not db.config.offline:
            from . import ablations, shadow
            from .governance import register
            from .series import INTAKE

            register(t, stamp)
            with ablations.isolated(t, "register", day, stamp):
                ablations.register(t, stamp)
            with ablations.isolated(t, "register", day, stamp, protocol=shadow.ID):
                shadow.register(t, stamp)
            available = (
                name
                for name in due_panel(t, stamp)
                if ("panel", dumps({"adapter": name})) not in busy
            )
            created.extend(plan_panels(t, stamp, available, rows))
            for domain in UNIVERSE:
                payload = {"domain": domain}
                if ("discover", dumps(payload)) not in busy and not considered(t, domain, day):
                    plan("discover", payload, domain + ":" + day)
            if (
                not db.config.offline
                and db.config.model_enabled
                and db.config.provider != "none"
                and db.config.max_new_per_day
                > t.scalar(
                    "SELECT COUNT(*) FROM questions WHERE cohort='autonomous' AND created_at>=?",
                    [day],
                )
            ):
                # A later terminal outcome supersedes the initial capacity deferral.
                # Load all intake histories once, without scanning jobs once per adapter.
                latest = {
                    row["payload"]: row
                    for row in t.all(
                        """SELECT payload,status,result,updated_at FROM jobs
                           WHERE kind='discover' AND payload LIKE ? ORDER BY created_at,id""",
                        ['%"new_source":%'],
                    )
                }
                for name in INTAKE:
                    domain = name.split(":")[0]
                    payload = {"domain": domain, "new_source": name}
                    data = dumps(payload)
                    if ("discover", data) in busy:
                        continue
                    token = key("new_source", name)
                    if previous := latest.get(data):
                        if previous["status"] != "skipped":
                            continue
                        result = json.loads(previous["result"] or "{}")
                        deferred_on = result.get("capacity_day", previous["updated_at"][:10])
                        if result.get("deferred") != "capacity" or deferred_on >= day:
                            continue
                        token = key("new_source", name, day)
                    if not considered(t, domain, day, name):
                        plan("discover", payload, token)
    return {"slots": len(created), "as_of": stamp}


def _price_changed(rule, feed, previous: list[dict]) -> bool:
    if not previous:
        return True
    current = Decimal(str(feed.last["value"]))
    prior = Decimal(str(json.loads(previous[0]["payload"])["history"][-1]))
    # A revision of a completed bar warrants review even if its close is unchanged.
    if feed.granularity and any(
        row["published_at"] == feed.evidence[0]["published_at"]
        and row["digest"] != feed.evidence[0]["digest"]
        for row in previous
    ):
        return True
    return abs(current - prior) >= Decimal("0.015") * abs(prior) or (
        rule.meets_threshold(current) != rule.meets_threshold(prior)
    )


def watch(db: Ledger, qid: str, *, lease=None) -> dict:
    from .research import validate_feed
    from .sources import DataError

    q, rule, params = question(db, qid)
    if q["deadline"] <= db.now() or params.get("operational_validation"):
        return {"skipped": True, "reason": "已到期或仅在初次出报时预测"}
    with db.tx() as t:
        if t.scalar(
            "SELECT 1 FROM artifacts WHERE id=? AND kind='observed_window'",
            [key("observed", qid)],
        ):
            return {"skipped": True, "reason": OBSERVED, "question_id": qid}
    feeds = Feeds(db)
    feed = feeds.fetch(q["adapter"])
    if (feed.adapter, feed.domain, feed.entity.name, feed.source, feed.metric, feed.unit) != (
        q["adapter"],
        q["domain"],
        rule.subject,
        rule.source,
        rule.metric,
        rule.unit,
    ) or not timedelta() <= db.clock() - feed.fetched_at <= timedelta(minutes=20):
        raise DataError("复查资料的来源、口径或获取时间与冻结问题不符")
    if observed := pause_on_observation(db, q, rule, feed, lease=lease, feeds=feeds):
        return observed
    validate_feed(db, feed, strict=True)
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        stamp = db.now()
        # A statistical abstention can be final without a scoreable arm or a
        # freeze. Its evidence must still be watched for changes or early results.
        z = t.one(
            """SELECT z.id,s.id AS research_id,s.decision
                 FROM research s LEFT JOIN freezes z ON z.research_id=s.id
                WHERE s.question_id=? AND s.decision IN ('forecast','refuse')
             ORDER BY s.finished_at DESC,s.id DESC LIMIT 1""",
            [qid],
        )
        if not z:
            return {"skipped": True, "reason": "尚未完成首次研究"}
        # Compare all primary inputs, not a peer's evidence from the research arm.
        # The third EIA document contains history that can change on its own.
        previous = t.all(
            """SELECT e.*,r.payload FROM readings r JOIN evidence e ON e.id=r.evidence_id
               WHERE r.research_id=? AND r.consumer='specialist' ORDER BY e.id""",
            [z["research_id"]],
        )
        collected = False
        receipts, material, changed = [], [], []
        for doc in feed.evidence:
            collected |= timeline(t, q["event_id"], stamp, "evidence", doc["summary"], doc["id"])
            if any(old["id"] == doc["id"] for old in previous):
                continue
            if same_observation(previous, doc):
                receipts.append(doc["id"])
            else:
                material.append(doc["id"])
        important = feed.domain != "price" or (material and _price_changed(rule, feed, previous))
        for eid in material if important else ():
            targets = signal(
                t,
                stamp,
                q["event_id"],
                "官方资料的观测、发布时点或发行文件发生变化",
                eid,
                unique=key("refresh", q["event_id"], eid),
            )
            changed.extend(targets)
    result = dict(
        new=collected,
        affected=list(dict.fromkeys(changed)),
        checked_at=stamp,
        changed_evidence=material,
        receipt_only=receipts,
    )
    if market.contract(rule) and z["decision"] == "forecast":
        try:
            result["market"] = market.observe(db, z["id"], monitor=True, lease=lease)
        except (ValueError, ConnectionError, OSError) as e:
            result["market"] = {"status": "unavailable", "reason": safe_error(e)}
    return result


def digest(db: Ledger, *, lease=None) -> dict:
    from .briefing import render

    now = db.clock()
    with db.tx() as t:
        lines, stats = render(t, now)
    costs = budget(db)
    lines.extend(
        (
            "",
            "## 费用占用",
            "",
            f"当日已用与预留 {costs['spent_micro'] / 1e6:.6f} / {costs['cap']:g} 元。"
            f"当月已用与预留 {costs['month_spent_micro'] / 1e6:.6f} / {costs['month_cap']:g} 元。",
            f"无确认回执的预留金额 {costs['uncertain_micro'] / 1e6:.6f} 元，不代表已扣款。",
        )
    )
    data = ("\n".join(lines) + "\n").encode()
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        atomic(db.home / "reports" / f"{iso(now)[:10]}.md", data)
        if lease:
            lease(t)
        atomic(db.home / "daily-brief.md", data)
    return stats


def dispatch(db: Ledger, task: dict) -> dict:
    k = task["kind"]
    args = json.loads(task["payload"])
    leased = guard(db, task)
    if k == "resolve":
        from .settlement import settle

        return settle(db, args["qid"], lease=leased, job_id=task["id"])
    if k == "evolve":
        from .science import evolve

        annotate_duration_units(db)
        return evolve(db)
    if k == "calendar":
        from .calendars import refresh

        result = refresh(db)
        if result["retryable_errors"] and not any(
            r.get("http_status") in (403, 429) for r in result["sources"].values()
        ):
            raise ConnectionError(f"有 {result['errors']} 个官方日历尚未取得有效快照")
        return result
    if k == "calendar_check":
        from .calendar_crosscheck import reconcile

        return reconcile(db, feeds=Feeds(db), lease=leased)
    if k == "backup":
        from .backup import scheduled_backup

        return scheduled_backup(db, lease=leased)
    if k == "analytics":
        from .backup import analytics

        return analytics(db, lease=leased)
    if k == "digest":
        return digest(db, lease=leased)
    if k == "carry":
        from .carry import follow

        return follow(db)
    if k in ("panel", "discover"):
        # Restores can requeue a task whose enrollment committed before acknowledgement.
        with db.tx() as t:
            leased(t)
            if prior := enrollment_result(t, task):
                return prior
    if k == "panel":
        return panel_one(db, args["adapter"], lease=leased, job_id=task["id"])
    if k == "discover":
        new_source = args.get("new_source")
        return discover(
            db,
            args["domain"],
            token=task["id"],
            lease=leased,
            widen=new_source is None,
            new_source=new_source,
        )
    if k == "hypotheses":
        from .connections import refresh as refresh_links
        from .hypothesis_review import review

        result = review(db, feeds=Feeds(db), limit=24, lease=leased)
        return {**result, "connections": refresh_links(db, lease=leased)}
    if k == "ablation":
        from .ablations import execute

        return execute(db, args["assignment"], lease=leased)
    if k == "method_check":
        from .shadow import execute

        return execute(db, args["entry"], lease=leased)
    if k in ("delivery_issue", "delivery_verify", "delivery_assess"):
        from .delivery_weeks import execute

        return execute(db, k, args["slot"], lease=leased)
    if k == "watch":
        return watch(db, args["qid"], lease=leased)
    if k == "quote":
        try:
            return market.observe(db, args["freeze_id"], lease=leased)
        except market.NoComparison as exc:
            # Keep absence explicit. Retrying until an attractive price appears is not a pair.
            return {
                "skipped": True,
                "status": "unmatched",
                "reason": str(exc),
                "freeze_id": args["freeze_id"],
            }
    if k in ("refresh", "research"):
        from .forecasting import _committed

        qid = args["qid"]
        with db.tx() as t:
            leased(t)
            prior = _committed(t, task["id"], qid)
        if prior:
            return prior
        q, rule, _ = question(db, qid)
        if db.now() >= q["deadline"]:
            return {"skipped": True, "reason": "任务恢复时已过期，禁止补造历史预测"}
        with db.tx() as t:
            if t.scalar(
                "SELECT 1 FROM artifacts WHERE id=? AND kind='observed_window'",
                [key("observed", qid)],
            ):
                return {"skipped": True, "reason": "目标已在该题窗口内出现，等待独立判定"}
        result = issue(
            db,
            qid,
            reason=args["reason"],
            token=task["id"],
            signals=tuple(args.get("signals", ())),
            manual=bool(args.get("manual")),
            lease=leased,
        )
        return result
    raise ValueError("unsupported job type")


def urgent_cycle(db: Ledger, *, limit=8, seconds=40) -> dict:
    """A long local inference must never postpone a disclosure or post-freeze quote.

    Do not renew the primary heartbeat. A working verifier cannot vouch for the main agent.
    """
    info = schedule(db, new=False, urgent=True)
    jobs = drain(db, limit=limit, seconds=seconds, kinds=("resolve", "quote"))
    result = dict(info=info, jobs=jobs, finished_at=db.now())
    write_json(db.home / "verifier-cycle.json", result)
    return result


def cycle(db: Ledger, *, new=True, limit=32, seconds=900) -> dict:
    if (db.home / "paused").exists():
        return {"paused": True, "jobs": []}
    if (db.home / "active-protocol").exists():
        if not db.pg and not db.path.is_file():
            raise InvalidLedger("已启用的账本缺失，必须从已验证备份恢复")
        with db.tx() as t:
            db.check_version(t)
    db.init()
    info = schedule(db, new=new)
    heartbeat(db)
    jobs = drain(db, limit=limit, seconds=seconds)
    result = dict(info=info, jobs=jobs, heartbeat=heartbeat(db))
    write_json(db.home / "last-cycle.json", result)
    return result
