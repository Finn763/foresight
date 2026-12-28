"""Private read models. No credentials, pending market inputs, raw prompts or private paths."""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path

from . import PROTOCOL, grounding, polls
from .common import dashboard_instance, dumps, instant, sha, utcnow
from .db import SCHEMA_NAME, InvalidLedger, Ledger, Tx
from .events import calendar_change
from .jobs import progress
from .models import budget
from .science import dashboard


def adjudication_checks(t: Tx) -> str:
    """Use each matching poll's actual clock, retaining legacy judgments without receipts."""
    ids = "CAST(a.evidence_ids AS jsonb)" if t.pg else "a.evidence_ids"
    # Only a receipt at the original instant replaces the original check. Later
    # attempts on the same deduplicated judgment are additional checks.
    return f"""WITH matched AS (
                   SELECT a.id,a.question_id,a.status,a.reason,a.evidence_ids,
                          p.id AS receipt,p.created_at AS checked
                   FROM ({polls.pending_checks(t)}) p JOIN adjudications a
                     ON a.status='pending' AND p.question_id=a.question_id AND p.rule_hash=a.rule_hash
                     AND p.reason=a.reason AND p.evidence_ids={ids} AND p.created_at>=a.created_at
               )
               SELECT * FROM matched
               UNION ALL
               SELECT a.id,a.question_id,a.status,a.reason,a.evidence_ids,NULL,a.created_at
               FROM adjudications a WHERE a.created_at<=? AND NOT EXISTS (
                   SELECT 1 FROM matched m WHERE m.id=a.id AND m.checked=a.created_at
               )"""


_OVERVIEW = """WITH ranked AS (
    SELECT f.question_id,f.probability,f.rationale,f.freeze_id,
      CASE WHEN {strict} THEN f.strict_blind ELSE 0 END AS strict_blind,f.created_at,
      CASE WHEN u.previous_id IS NULL OR EXISTS (
          SELECT 1 FROM forecasts prior WHERE prior.id=u.previous_id AND prior.created_at<=?
              AND {prior_eligible}
      ) THEN u.old_probability END AS old_probability,
      ROW_NUMBER() OVER(PARTITION BY f.question_id ORDER BY f.created_at DESC,f.id DESC) AS seq
    FROM forecasts f JOIN freezes b ON b.id=f.freeze_id AND b.frozen_at<=?
    LEFT JOIN updates u ON u.forecast_id=f.id AND u.created_at<=?
    WHERE f.arm='official' AND f.created_at<=? AND {eligible}
), checks AS ({checks}), judged AS (
    SELECT a.*,
       ROW_NUMBER() OVER(PARTITION BY a.question_id ORDER BY
           CASE WHEN a.status='review' THEN 0 ELSE 1 END,
           a.checked DESC,a.receipt DESC,a.id DESC) AS seq
    FROM checks a WHERE a.status IN ('pending','review')
), last_study AS (
    SELECT id,question_id,decision,reason,finished_at,
      ROW_NUMBER() OVER(PARTITION BY question_id ORDER BY finished_at DESC,id DESC) AS seq
    FROM research WHERE finished_at<=?
)
SELECT q.id,q.event_id,q.title,q.cohort,q.adapter,q.deadline,q.created_at,q.rule_json,
   f.probability,f.old_probability AS previous,f.strict_blind,f.rationale,f.created_at AS issued_at,
   sim.method AS sim_method,sim.parameters AS sim_parameters,sim.probability AS sim_probability,
   s.decision,s.reason AS research_reason,s.finished_at,
   CASE WHEN {last_eligible} THEN 0 ELSE 1 END AS study_excluded,
   COALESCE(cert.status,j.status) AS judge,COALESCE(cert.reason,j.reason) AS judge_reason,
   COALESCE(x.created_at,cert.created_at,j.checked) AS judged_at,obs.detail AS observation,
   obs.created_at AS pause_recorded_at,
   COALESCE(refs.detail,cert.evidence_ids,j.evidence_ids) AS judge_ids,
   r.status AS result,r.outcome,r.verified_at,x.reason AS excluded,notes.detail AS unit_note
FROM questions q JOIN registrations g ON g.question_id=q.id AND g.registered_at<=?
LEFT JOIN ranked f ON q.id=f.question_id AND f.seq=1
LEFT JOIN forecasts sim ON sim.freeze_id=f.freeze_id AND sim.question_id=q.id
   AND sim.arm='specialist' AND sim.created_at=f.created_at AND substr(q.adapter,1,6)='price:'
LEFT JOIN last_study s ON q.id=s.question_id AND s.seq=1
LEFT JOIN freezes last_batch ON last_batch.research_id=s.id AND last_batch.frozen_at<=?
LEFT JOIN artifacts obs ON obs.kind='observed_window' AND obs.created_at<=?
    AND ({observed} ->> 'question_id')=q.id
LEFT JOIN judged j ON q.id=j.question_id AND j.seq=1
LEFT JOIN (resolutions r JOIN adjudications cert ON cert.id=r.adjudication_id AND cert.created_at<=?)
    ON q.id=r.question_id AND r.verified_at<=?
LEFT JOIN exclusions x ON x.resolution_id=r.id AND x.created_at<=?
LEFT JOIN artifacts refs ON refs.id='evidence_'||x.id AND refs.kind='exclusion_evidence'
    AND refs.created_at<=?
LEFT JOIN artifacts notes ON notes.id='unit_note_'||f.freeze_id AND notes.kind='display_correction'
    AND notes.created_at<=?
WHERE q.created_at<=?
"""


def _overview_query(t: Tx, now: str) -> tuple[str, list[str]]:
    sql = _OVERVIEW.format(
        checks=adjudication_checks(t),
        eligible=t.eligible("f.freeze_id", as_of=now),
        strict=t.eligible("f.freeze_id", strict=True, as_of=now),
        prior_eligible=t.eligible("prior.freeze_id", as_of=now),
        last_eligible=t.eligible("last_batch.id", as_of=now),
        observed="CAST(obs.detail AS jsonb)" if t.pg else "obs.detail",
    )
    # Every cutoff in this projection must use the same snapshot, including nested queries.
    return sql, [now] * sql.count("?")


def _state(t: Tx, row: dict, now: str) -> dict:
    pause = None
    if not (row["result"] or row["judge"] or row["observation"]):
        pause = calendar_change(t, row, now)
    rule = json.loads(row.pop("rule_json"))
    if row["adapter"].startswith(("macro:", "price:")):
        row["target"] = {
            k: rule.get(k) for k in ("period", "measurement", "operator", "threshold", "unit")
        }
    note = row.pop("unit_note", None)
    price = grounding.price_note(
        row["rationale"],
        row.pop("sim_method", None),
        row.pop("sim_probability", None),
        row.pop("sim_parameters", None),
    )
    if note or price:
        row["rationale"] = (json.loads(note) if note else price)["text"]
    labels = {
        "CPI_MOM": "CPI 环比 (%)",
        "PAYEMS_CHANGE": "非农月增减（人）",
        "nvda_gaap_gross_margin_absolute_error": "NVIDIA 毛利率指引偏差（基点）",
        "shfe_ag2706_daily_settlement": "白银 ag2706 结算（元/千克）",
        "CPIAUCSL": "CPI",
        "UNRATE": "失业率",
        "PAYEMS": "非农",
        "DFEDTARU": "利率上限",
        "working_gas_lower48": "天然气",
        "WCESTUS1": "原油",
        "stb_ep787_bnsf_percentage_manifest_delivered_24_hours": "BNSF 交付率（%）",
    }
    symbol = {"gt": ">", "ge": "≥", "lt": "<", "le": "≤", "eq": "="}.get(rule.get("operator"))
    subject = labels.get(rule["metric"]) or (
        rule["subject"].split("·")[-1].strip() if row["adapter"].startswith("price:") else None
    )
    if subject and symbol:
        row["short_claim"] = f"{subject} {symbol} {rule['threshold']}"
    elif row["adapter"].startswith("tech:github:"):
        row["short_claim"] = row["adapter"].split("/")[-1] + " 正式发行"
    observed = row.pop("observation", None)
    if row["excluded"] is not None:
        # Historical labels and scores remain in the audit, never in the active disposition.
        row.update(judge="review", judge_reason=row["excluded"], result=None, verified_at=None)
    if observed and not row["result"] and not row["judge"]:
        from .forecasting import OBSERVED

        row["observed_evidence"] = json.loads(observed)["evidence_id"]
        row["judge_reason"] = OBSERVED
    if pause:
        from .forecasting import CALENDAR_PAUSE

        row["judge_reason"] = CALENDAR_PAUSE
        row["judge_ids"] = dumps([pause["evidence_id"]])
    status = (
        row["result"]
        or row["judge"]
        or ("open" if not (observed or pause) and row["deadline"] > now else "pending")
    )
    reason = row["judge_reason"] or row["rationale"] or row["research_reason"]
    return {
        **row,
        "status": status,
        "study_excluded": bool(row.get("study_excluded")),
        "reason": reason,
        "strict_blind": bool(row["strict_blind"]),
        "outcome": row["outcome"] if status == "verified" else None,
    }


def world(t: Tx, now: str) -> list[dict]:
    questions = defaultdict(list)
    sql, params = _overview_query(t, now)
    for row in t.all(sql + " ORDER BY q.deadline,q.id", params):
        state = _state(t, row, now)
        state.pop("judge_ids")
        questions[row["event_id"]].append(state)
    events = t.all(
        """SELECT e.*,x.name AS entity,COALESCE(l.recent,e.created_at) AS updated_at
           FROM events e JOIN entities x ON x.id=e.entity_id
           LEFT JOIN (SELECT event_id,MAX(at) AS recent FROM timeline WHERE at<=? GROUP BY event_id) l
               ON l.event_id=e.id
           WHERE e.created_at<=? AND x.created_at<=? ORDER BY updated_at DESC,e.id""",
        [now, now, now],
    )
    return [
        {**row, "topics": json.loads(row["topics"]), "questions": questions[row["id"]]}
        for row in events
    ]


def _docs(t: Tx, ids: list[str], stamp: str) -> list[dict]:
    if not ids:
        return []
    by_id = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i : i + 400]
        query = """SELECT id,title,url,source,summary,published_at,available_at,fetched_at,
              retention,trust,isolation,version,digest,prior_id FROM evidence WHERE fetched_at<=? AND id IN ("""
        for row in t.all(query + ",".join("?" for _ in chunk) + ")", [stamp, *chunk]):
            by_id[row["id"]] = row
    return [by_id[i] for i in dict.fromkeys(ids) if i in by_id]


def _legacy_question(t: Tx, qid: str, home: Path, stamp: str) -> dict:
    from .legacy_case import describe

    row = t.one("SELECT * FROM watchlist WHERE id=? AND created_at<=?", [qid, stamp])
    if not row:
        raise KeyError("未知旧题")
    meta = json.loads(row["metadata"])
    checks = t.all(
        "SELECT * FROM watch_checks WHERE watch_id=? AND checked_at<=? ORDER BY checked_at DESC",
        [qid, stamp],
    )
    docs = _docs(t, [c["evidence_id"] for c in checks if c["evidence_id"]], stamp)
    reason = checks[0]["reason"] if checks else meta["reason"]
    return dict(
        id=qid,
        event_id=None,
        title="旧协议 · " + row["title"],
        status="review",
        deadline=row["deadline"],
        domain=None,
        cohort="legacy",
        archive_case=describe(home, row),
        rule={"claim": "历史判据未按新协议冻结，禁止转入正式成绩"},
        forecasts=[],
        evidence=docs,
        hypotheses=[],
        relationships=[],
        timeline=[dict(at=x["checked_at"], kind=x["status"], detail=x["reason"]) for x in checks],
        resolution={
            "status": "review",
            "outcome": None,
            "reason": reason,
            "evidence_ids": [x["id"] for x in docs],
        },
    )


def detail(db: Ledger, qid: str) -> dict:
    from . import market
    from .rules import Rule

    with db.tx() as t:
        stamp = db.now()
        if qid.startswith("legacy-"):
            return _legacy_question(t, qid, db.home, stamp)
        sql, params = _overview_query(t, stamp)
        row = t.one(sql + " AND q.id=?", [*params, qid])
        if not row:
            raise KeyError("未找到问题")
        q = _state(t, row, stamp)
        judge_ids = q.pop("judge_ids")
        eid = q["event_id"]
        q["domain"] = t.scalar("SELECT domain FROM events WHERE id=?", [eid])
        q["rule"] = json.loads(t.scalar("SELECT rule_json FROM questions WHERE id=?", [qid]))
        has_contract = market.contract(Rule.model_validate(q["rule"])) is not None
        q["registration"] = t.one(
            "SELECT registered_at,protocol,plan FROM registrations WHERE question_id=?", [qid]
        )
        q["registration"]["plan"] = json.loads(q["registration"]["plan"])
        q["timeline"] = t.all(
            "SELECT at,kind,detail,evidence_id FROM timeline WHERE event_id=? AND at<=? ORDER BY at DESC,id DESC",
            [eid, stamp],
        )
        from .connections import links

        q["relationships"] = []
        references = []
        for edge in links(t, stamp, event_id=eid):
            downstream = edge["upstream"] == eid
            scope = edge.get("scope")
            if scope and qid not in scope["question_ids"]:
                continue
            ids = scope["evidence_ids"] if scope else [edge["evidence_id"]]
            references.extend(ids)
            q["relationships"].append(
                dict(
                    target=edge["downstream"] if downstream else edge["upstream"],
                    direction="downstream" if downstream else "upstream",
                    kind=edge["kind"],
                    basis=edge["basis"],
                    invalidation=edge["invalidation"],
                    evidence_id=edge["evidence_id"],
                    evidence_ids=ids,
                    scope=scope,
                )
            )
        q["hypotheses"] = t.all(
            """SELECT h.id,h.research_id,h.title,h.falsifier,h.scenario,h.created_at,COALESCE(
             (SELECT c.status FROM hypothesis_checks c WHERE c.hypothesis_id=h.id AND c.created_at<=?
              ORDER BY c.created_at DESC,c.id DESC LIMIT 1),'open') AS status FROM hypotheses h
             WHERE h.question_id=? AND h.created_at<=? ORDER BY h.created_at DESC,h.id""",
            [stamp, qid, stamp],
        )
        from .hypothesis_review import verified_status

        checks = []
        for h in q["hypotheses"]:
            h["scenario"] = json.loads(h["scenario"])
            if "driver" in h["scenario"]:
                h["scenario"]["unknown"] = h["title"]
            check = verified_status(t, h["id"], stamp)
            h["model_assessment"] = h["status"]
            h["status"] = check["status"] if check else "open"
            if check:
                h["verification"] = check
                checks.extend(check["evidence_ids"])
        from .review import evidence_ids

        reason = q["judge_reason"]
        q["resolution"] = dict(
            status=q["status"],
            outcome=q["outcome"],
            reason=reason,
            judged_at=q["judged_at"],
            evidence_ids=evidence_ids(judge_ids, reason)
            if judge_ids
            else ([q["observed_evidence"]] if q.get("observed_evidence") else []),
            verified_at=q["verified_at"],
        )
        q["research"] = t.all(
            """SELECT id,started_at,finished_at,decision,reason,plan,record
               FROM research WHERE question_id=? AND finished_at<=? ORDER BY finished_at DESC,id DESC""",
            [qid, stamp],
        )
        for s in q["research"]:
            s["plan"] = json.loads(s["plan"])
            s["record"] = json.loads(s["record"])
        # Historical freezes remain byte-for-byte available in replay. The
        # normal read model only shows claims tied to the exact study's inputs.
        projections = grounding.projections(t, q["research"], verify=True)
        drivers = {}
        for s in q["research"]:
            record = s["record"]
            record.pop("model_notes", None)
            if s["id"] in projections:
                projected = projections[s["id"]]
                sealed = record.get("grounding") or {}
                superseded = {
                    grounding.ISSUES[k]
                    for k in sealed.get("issues", [])
                    if k not in projected["issues"]
                }
                if superseded:
                    record["display_note"] = (
                        "引文已按原始读取口径重新核对，旧警告保留在冻结回放中。"
                    )
                record["grounding"] = projected
                context = [c for c in record.get("claims", []) if c["stance"] == "context"]
                record["claims"] = [*context, *projected["claims"]]
                record["warnings"] = list(
                    dict.fromkeys(
                        [
                            *(w for w in record.get("warnings", []) if w not in superseded),
                            *(grounding.ISSUES[i] for i in projected["issues"]),
                        ]
                    )
                )
            for h in record.get("hypotheses", []):
                if "driver" in h.get("scenario", {}):
                    drivers.setdefault(s["id"], h["title"])
                    h["scenario"]["unknown"] = h["title"]
        ids = [*q["resolution"]["evidence_ids"], *checks, *references]
        q["forecasts"] = []
        batches = t.all(
            """SELECT b.id,b.research_id,b.manifest,b.digest,b.frozen_at,s.decision,s.reason,s.strict_blind,s.cutoff
                       FROM freezes b JOIN research s ON s.id=b.research_id
                       WHERE b.question_id=? AND b.frozen_at<=? AND s.finished_at<=?
                       ORDER BY b.frozen_at DESC,b.id DESC""",
            [qid, stamp, stamp],
        )
        groups = defaultdict(dict)
        for f in t.all(
            """SELECT f.*,u.changes,u.evidence_ids AS added,prior.freeze_id AS prior_group,
                      CASE WHEN u.previous_id IS NULL OR prior.id IS NOT NULL THEN u.old_probability END AS old_probability,
                      s.brier,s.log_loss FROM forecasts f
               LEFT JOIN updates u ON f.id=u.forecast_id AND u.created_at<=?
               LEFT JOIN forecasts prior ON prior.id=u.previous_id AND prior.created_at<=?
               LEFT JOIN scores s ON f.id=s.forecast_id AND s.created_at<=?
               WHERE f.question_id=? AND f.created_at<=?""",
            [stamp, stamp, stamp, qid, stamp],
        ):
            groups[f["freeze_id"]][f["arm"]] = f
        quotes = {
            r["freeze_id"]: r
            for r in t.all(
                """SELECT m.* FROM quotes m JOIN freezes b ON m.freeze_id=b.id
                   WHERE b.question_id=? AND m.fetched_at<=? AND m.observed_at<=?""",
                [qid, stamp, stamp],
            )
        }
        excluded, nonblind, notes = {}, {}, {}
        for artifact in t.all(
            """SELECT kind,detail FROM artifacts WHERE created_at<=?
               AND kind IN ('forecast_exclusion','blind_exclusion','display_correction')
               ORDER BY created_at,id""",
            [stamp],
        ):
            entry = json.loads(artifact["detail"])
            if artifact["kind"] == "display_correction":
                notes[entry["freeze_id"]] = entry
            else:
                target = excluded if artifact["kind"] == "forecast_exclusion" else nonblind
                target[entry["freeze_id"]] = entry["reason"]
        for dependent in t.dependent_freezes(stamp):
            nonblind.setdefault(dependent, "本轮引用的先前假设已失去严格资格")
        clock_notes = defaultdict(dict)
        for finding in grounding.request_clocks(t, qid)["issues"]:
            clock_notes[finding["freeze_id"]][finding["issue"]] = grounding.CLOCK_NOTES[
                finding["issue"]
            ]
        for batch in batches:
            if sha(batch["manifest"].encode()) != batch["digest"]:
                raise InvalidLedger("预测封存摘要不符")
            b = batch["id"]
            items = groups[b]
            official = items.get("official", {})
            agent = items.get("agent", {})
            baseline = items.get("baseline", {})
            prior = official.get("prior_group")
            waiting = (
                grounding.duration_change(groups[prior], items)
                if prior in groups and prior not in excluded and b not in excluded
                else None
            )
            study_id = batch["research_id"]
            method = items.get("specialist", {}).get("method", "")
            specialist = items.get("specialist", {})
            if b not in notes and (
                correction := grounding.price_note(
                    official.get("rationale"),
                    method,
                    specialist.get("probability"),
                    specialist.get("parameters"),
                )
            ):
                notes[b] = correction
            quote = quotes.get(b) if "market" in items else None
            issue = market.unmatched(t, b, stamp) if has_contract and not quote else None
            if issue and issue["evidence_id"]:
                ids.append(issue["evidence_id"])
            refs = json.loads(batch["manifest"])["evidence_ids"]
            ids.extend(refs)
            if quote:
                ids.append(quote["evidence_id"])
                quote["basis"] = json.loads(items["market"]["parameters"]).get(
                    "comparison_basis", "first_release"
                )
            q["forecasts"].append(
                dict(
                    freeze_id=b,
                    research_id=study_id,
                    created_at=batch["frozen_at"],
                    cutoff=batch["cutoff"],
                    probability=official.get("probability") if b not in excluded else None,
                    previous=official.get("old_probability")
                    if official.get("prior_group") not in excluded
                    else None,
                    exclusion=excluded.get(b),
                    arms={
                        k: items[k]["probability"]
                        for k in (
                            "official",
                            "baseline",
                            "zero_shot",
                            "agent",
                            "specialist",
                            "market",
                            "blend",
                            "raw",
                            "calibrated",
                        )
                        if k in items
                    },
                    reason=notes[b]["text"]
                    if b in notes
                    else official.get("rationale", batch["reason"]),
                    **(
                        {"baseline_reason": baseline["rationale"]}
                        if q["domain"] == "macro"
                        and baseline.get("method", "").startswith("historical_change_replay@")
                        else {}
                    ),
                    display_note=notes[b]["reason"] if b in notes else None,
                    original_reason=official.get("rationale") if b in notes else None,
                    research_reason=grounding.explanation(
                        json.loads(agent["parameters"]),
                        agent["probability"],
                        drivers.get(study_id, ""),
                    )
                    if agent
                    else None,
                    research_warnings=[
                        grounding.ISSUES[i] for i in projections.get(study_id, {}).get("issues", [])
                    ]
                    + list(clock_notes[b].values()),
                    trigger=batch["reason"],
                    method=method,
                    strict_blind=bool(batch["strict_blind"])
                    and b not in excluded
                    and b not in nonblind,
                    blind_exclusion=nonblind.get(b),
                    evidence_ids=refs,
                    added_ids=json.loads(official.get("added") or "[]"),
                    changes=json.loads(official.get("changes") or "[]"),
                    market=quote,
                    **({"duration_change": waiting} if waiting else {}),
                    **({"quote_issue": issue} if issue else {}),
                    decision=batch["decision"],
                    brier=official.get("brier")
                    if q["status"] == "verified" and b not in excluded
                    else None,
                    log_loss=official.get("log_loss")
                    if q["status"] == "verified" and b not in excluded
                    else None,
                    versions={name: item["method"] for name, item in items.items()},
                )
            )
        ids.extend(item["evidence_id"] for item in q["timeline"] if item["evidence_id"])
        q["evidence"] = _docs(t, ids, stamp)
        return q


@lru_cache(maxsize=4)
def _verified_report(home: Path, mtime: int):
    from .benchmark import verify_report

    return verify_report(home)


def archives(db: Ledger) -> dict:
    from .legacy import read_summary

    old = {}
    benchmark = {}
    if (db.home / "legacy" / "summary.json").is_file():
        a = read_summary(db.home)
        old = {
            **a["counts"],
            "brier": a["legacy_scores"]["stored"]["brier_mean"],
            "scored": a["legacy_scores"]["stored"]["n"],
            "eligible_v2": False,
        }
    base = db.home.parent / "benchmark_v2"
    if (base / "summary.json").is_file():
        report = _verified_report(base, (base / "summary.json").stat().st_mtime_ns)
        arm = report["primary"]
        benchmark = {
            "n": report["n"],
            "events": report["n_events"],
            "brier": report["arms"][arm]["brier"],
            "reference": report["arms"]["base_rate"]["brier"],
            "label": "ForecastBench 经典集成回放",
            "run_id": report["run_id"],
            "production": False,
            "can_claim": False,
        }
    return {"legacy": old, "benchmark": benchmark}


def _host_receipts(db: Ledger, *, historical=False) -> list[dict]:
    """Present only activity recorded by the supervisor. A live HTTP response can be degraded."""
    home = db.home
    if not (home / "supervisor.json").is_file():
        return []
    now = db.clock()
    result = []
    for name, label, ttl in (
        ("supervisor", "宿主", 30),
        ("worker", "研究与跟踪", 420),
        ("verifier-cycle", "独立揭晓与报价", 300),
        ("web", "看板探测", 30),
        ("watchdog", "独立巡检", 420),
    ):
        try:
            path = home / (name + ".json")
            if path.is_symlink() or not path.is_file():
                raise ValueError
            with path.open("rb") as f:
                body = f.read(262145)
            if len(body) > 262144:
                raise ValueError
            record = json.loads(body)
            if not isinstance(record, dict):
                raise ValueError
            when = record["finished_at" if name == "verifier-cycle" else "at"]
            if not isinstance(when, str):
                raise ValueError
            age = (now - instant(when)).total_seconds()
            if historical and age < 0:
                # The host keeps only the latest file, not an archive of earlier runs.
                if name == "supervisor":
                    return []
                raise ValueError
            state = "invalid"
            if name == "supervisor":
                if record.get("running") is True:
                    state = "failed" if record.get("faults") else "running"
                else:
                    state = "stopped"
            elif name == "verifier-cycle":
                items = record.get("jobs")
                if isinstance(items, list):
                    state = (
                        "done"
                        if all(
                            isinstance(j, dict)
                            and j.get("kind") in ("resolve", "quote")
                            and j.get("status") in ("done", "skipped")
                            for j in items
                        )
                        else "failed"
                    )
            elif name == "web":
                if record.get("state") == "running" and record.get("health") in ("ok", "degraded"):
                    state = "responding" if record["health"] == "ok" else "responding_degraded"
                else:
                    state = "failed"
            elif record.get("state") == "checking":
                state = "checking"
                ttl = 3000 if name == "worker" else 60
            elif type(record.get("exit_code")) is int:
                if record.get("state") == "idle" and record["exit_code"] == 0:
                    state = "done"
                elif name == "watchdog" and record["exit_code"] == 1:
                    state = "alerted"
                else:
                    state = "failed"
            if age > ttl:
                state = "stale"
            if age < 0:
                state = "invalid"
        except (OSError, ValueError, OverflowError, KeyError, RecursionError, TypeError):
            when, state = None, "invalid"
        result.append(dict(name=name, label=label, at=when, state=state))
    return result


class _OverviewHistory(Tx):
    """Scope current-state review, queue and billing queries to a replayed page."""

    _CLOCKS = {
        "created_at": (
            "questions",
            "forecasts",
            "adjudications",
            "exclusions",
            "artifacts",
            "alerts",
            "watchlist",
            "expenses",
            "receipts",
            "model_calls",
            "local_calls",
        ),
        "checked_at": ("checks", "watch_checks"),
        "at": ("timeline", "job_log"),
        "fetched_at": ("evidence",),
        "finished_at": ("research",),
        "verified_at": ("resolutions",),
        "received_at": ("requests",),
    }

    # Only jobs are mutable. Fold the log for jobs modified after the page's
    # cutoff. Neither earlier leases nor rescheduled due times are journaled.
    _JOBS = """jobs AS (
        SELECT id,kind,payload,status,attempts,due_at,lease_until,error,result,created_at,updated_at
        FROM {schema}.jobs WHERE created_at<=(SELECT stamp FROM cutoff)
                             AND updated_at<=(SELECT stamp FROM cutoff)
        UNION ALL
        SELECT id,kind,payload,status,attempts,NULL,NULL,
               CASE WHEN status IN ('failed','retry') THEN detail END,NULL,created_at,at
        FROM (
            SELECT j.id,j.kind,j.payload,j.created_at,l.status,l.at,l.detail,
                   COUNT(CASE WHEN l.status='running' THEN 1 END) OVER (PARTITION BY j.id) AS attempts,
                   ROW_NUMBER() OVER (PARTITION BY j.id ORDER BY l.at DESC,
                       CASE WHEN l.status IN ('done','skipped','failed') THEN 0
                            WHEN l.status='running' THEN 1 ELSE 2 END,l.id DESC) AS seq
            FROM {schema}.jobs j JOIN {schema}.job_log l ON l.job_id=j.id
            WHERE j.created_at<=(SELECT stamp FROM cutoff) AND j.updated_at>(SELECT stamp FROM cutoff)
              AND l.at<=(SELECT stamp FROM cutoff)
        ) past WHERE seq=1
    )"""

    def __init__(self, t: Tx, stamp: str):
        super().__init__(t.connection, t.pg)
        self._source = t
        self._stamp = stamp
        schema = SCHEMA_NAME if t.pg else "main"
        # Statement-local relations preserve outer joins and filter before ranking.
        self._tables = {
            table: f"{table} AS (SELECT * FROM {schema}.{table} WHERE {column}<=(SELECT stamp FROM cutoff))"
            for column, tables in self._CLOCKS.items()
            for table in tables
        }
        # Preserve the queue's indexed lookups unless some state actually needs replay.
        if t.scalar(
            "SELECT 1 FROM jobs WHERE updated_at>? OR created_at>? LIMIT 1", [stamp, stamp]
        ):
            self._tables["jobs"] = self._JOBS.format(schema=schema)

    def _query(self, sql: str) -> str:
        names = sql.lower()
        relations = ["cutoff AS (SELECT CAST(? AS TEXT) AS stamp)"]
        relations.extend(query for name, query in self._tables.items() if name in names)
        prefix = "WITH " + ", ".join(relations)
        command, body = sql.split(None, 1)
        if command.upper() == "WITH":
            return prefix + ", " + body
        return prefix + " " + sql

    def execute(self, sql, params=()):
        return self._source.execute(self._query(sql), (self._stamp, *params))

    def stream(self, sql, params=()):
        return self._source.stream(self._query(sql), (self._stamp, *params))


class _PageRead:
    """Share the caller's read transaction and clock without changing the ledger."""

    def __init__(self, db: Ledger, t: Tx, stamp: str):
        self.config, self.home, self.pg = db.config, db.home, db.pg
        self._tx = t
        self._stamp = stamp

    def now(self) -> str:
        return self._stamp

    def clock(self):
        return instant(self._stamp)

    def tx(self):
        return nullcontext(self._tx)


def status(db: Ledger) -> dict:
    with db.tx() as t:
        return _status(_PageRead(db, t, db.now()))


def _status(db: _PageRead, *, historical=False) -> dict:
    stats = progress(db)
    path = db.home / "heartbeat.json"
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
        age = (db.clock() - instant(v["updated_at"])).total_seconds()
        if historical and age < 0:
            raise ValueError
        if not -60 <= age <= 4500 or v["status"] != "ok":
            stats["status"] = "degraded"
        stats.update(updated_at=v["updated_at"], age_seconds=age)
    except (ValueError, TypeError, KeyError, OSError):
        stats.update(status="degraded", updated_at=None, age_seconds=None)
    receipts = _host_receipts(db, historical=historical)
    if any(r["state"] not in ("running", "responding", "done", "checking") for r in receipts):
        stats["status"] = "degraded"
    return {
        **stats,
        **budget(db),
        "database": "PostgreSQL" if db.pg else "SQLite",
        "host_receipts": receipts,
    }


def _notifications(t: Tx, db: Ledger, stamp: str) -> dict:
    """A stable cursor and latest urgent notice. The reader never acknowledges alerts."""
    rows = t.all(
        """SELECT id,created_at,title,level,question_id,COUNT(*) OVER () AS total
           FROM alerts WHERE level IN ('important','error','critical','review') AND created_at<=?
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        [stamp],
    )
    latest = rows[0] if rows else None
    return dict(
        instance=dashboard_instance(db.home),
        count=latest.pop("total") if latest else 0,
        latest=latest,
    )


def notifications(db: Ledger) -> dict:
    with db.tx() as t:
        return _notifications(t, db, db.now())


def overview(db: Ledger, cohort="benchmark", horizon="first") -> dict:
    from . import review, triage
    from .carry import list_reviews

    with db.tx() as t:
        # Only a replay projects operational rows. A real clock, status() and
        # heartbeat() must see future receipts to diagnose clock faults.
        historical = db.clock is not utcnow
        now = db.now()
        events = world(t, now)
        metrics = dashboard(_PageRead(db, t, now), cohort, horizon)
        operational = _OverviewHistory(t, now) if historical else t
        priorities = triage.summary(operational, now)
        reviews = review.list_reviews(operational)
        legacy_reviews = list_reviews(operational, limit=priorities["counts"]["legacy_total"])
        reviews.extend(r for r in legacy_reviews if r["status"] not in ("watching", "archived"))
        alerts = t.all(
            """SELECT level,title,detail,created_at,question_id FROM alerts
               WHERE created_at<=? ORDER BY created_at DESC,id DESC LIMIT 24""",
            [now],
        )
        notices = _notifications(t, db, now)
        health = _status(_PageRead(db, operational, now), historical=historical)
    try:
        other = archives(db)
    except (OSError, ValueError, KeyError, TypeError, InvalidLedger) as exc:
        other = {"legacy": {}, "benchmark": {}}
        alerts.append(
            dict(
                level="error",
                title="历史报告无法核验",
                detail=type(exc).__name__,
                created_at=now,
                question_id=None,
            )
        )
    return dict(
        as_of=now,
        protocol=PROTOCOL,
        events=events,
        alerts=alerts,
        notifications=notices,
        triage=priorities,
        reviews=reviews,
        health=health,
        **other,
        **metrics,
    )
