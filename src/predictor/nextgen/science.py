"""不可变账本与前瞻评测、影子实验之间的事务边界。无网络、无外部模型。"""

from __future__ import annotations

import json
import math
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from . import PROTOCOL, costs, event_identity, governance
from . import evolution as ev
from .common import COHORTS, DOMAINS, dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .events import PANEL_PLAN, PLAN, calendar_change
from .metrics import (
    ARMS,
    HORIZONS,
    CostLookup,
    EvaluationPlan,
    Forecast,
    Question,
    check_number,
    check_utc,
    evaluate,
    select_answer,
    trial_alpha,
)
from .rules import Rule

# 必须逐项匹配旧登记，不能用当前 PLAN 覆盖已经签发的 policy-v1。
_PLAN_V1 = {
    "primary_metric": "brier",
    "horizon": "7d",
    "arm": "official",
    "reference": "baseline",
    "other_references": ["specialist", "zero_shot", "market"],
    "horizons": ["first", "30d", "7d", "1d", "final"],
    "min_gain": 0.015,
    "min_events": 300,
    "min_coverage": 0.95,
    "fallback": 0.5,
    "strict_blind": True,
    "test_days": 365,
    "cluster": "event_id",
    "alpha_family": 0.05,
    "protocol": "prospective-1",
    "policy": "policy-v1",
    "initial": "specialist",
    "initial_calibration": "identity",
    "log_epsilon": 1e-9,
    "pairing": "same_question_and_freeze",
    "selection": "independent rotating panel v1",
    "price_horizon_days": 8,
    "quote_max_skew_seconds": 300,
    "quote_max_age_seconds": 90,
    "quote_max_spread": 0.12,
    "learning": "prospective paired trials only",
}
_ATTEMPTS = ("forecast", "refuse", "failed", "defer")
_MARKET = ("market", "blend")
_SECONDARY = ("zero_shot", "market")
_ZERO_VERSIONS = frozenset({"research-1.1", "research-1.2", "research-1.3"})
_ZERO_SYSTEM = (
    "只依据冻结事件定义，估计未来窗口内条件会成立的主观概率，禁止检索。"
    "返回 JSON，字段 probability 为 0 到 1 的数，reason 为一句简短中文，不重复概率。"
)


def _allowed_plans() -> set[str]:
    return {dumps(PLAN), dumps(_PLAN_V1), dumps(PANEL_PLAN)}


@dataclass(slots=True)
class _Snapshot:
    now: datetime
    safeguards: bool = False
    windows: dict[str, dict] = field(default_factory=dict)
    questions: dict[str, Question] = field(default_factory=dict)
    memberships: dict[str, str] = field(default_factory=dict)
    forecasts: list[Forecast] = field(default_factory=list)
    cost_lookup: CostLookup | None = None
    research: dict[str, dict] = field(default_factory=dict)
    studies: dict[str, dict] = field(default_factory=dict)
    disputed: dict[str, str] = field(default_factory=dict)
    voided: set[str] = field(default_factory=set)
    prior_events: dict[str, datetime] = field(default_factory=dict)
    verified_events: dict[str, datetime] = field(default_factory=dict)
    exposed_at_registration: set[str] = field(default_factory=set)
    excluded_freezes: set[str] = field(default_factory=set)
    blind_exclusions: set[str] = field(default_factory=set)
    market_targets: dict[str, str] = field(default_factory=dict)
    market_windows: dict[str, str] = field(default_factory=dict)
    rule_hashes: dict[str, str] = field(default_factory=dict)
    zero_receipts: dict[str, str] = field(default_factory=dict)
    closed: dict[datetime, _Snapshot] = field(default_factory=dict)
    identities: event_identity.EventIndex = event_identity.EMPTY

    @property
    def experiment_exclusions(self) -> set[str]:
        return self.excluded_freezes | self.blind_exclusions

    def protocol(self, qid: str) -> dict:
        return self.windows[self.memberships[qid]]["plan"]

    def groups(self) -> dict[str, dict[str, Forecast]]:
        groups = defaultdict(dict)
        for forecast in self.forecasts:
            if forecast.probability is not None:
                groups[forecast.group_id][forecast.arm] = forecast
        return groups


def _exclusions(t: Tx, as_of: datetime | None = None) -> tuple[set[str], set[str]]:
    sql = "SELECT kind,detail FROM artifacts WHERE kind IN ('forecast_exclusion','blind_exclusion')"
    rows = t.all(sql + " AND created_at<=?", [iso(as_of)]) if as_of else t.all(sql)
    excluded, blind = set(), set()
    for row in rows:
        try:
            detail = json.loads(row["detail"])
            if not all(
                isinstance(detail[k], str) and detail[k].strip() for k in ("freeze_id", "reason")
            ):
                raise ValueError
            target = excluded if row["kind"] == "forecast_exclusion" else blind
            target.add(detail["freeze_id"])
        except (ValueError, TypeError, KeyError) as exc:
            raise InvalidLedger("预测资格排除记录无有效冻结组或原因") from exc
    blind.update(t.dependent_freezes(iso(as_of) if as_of else None))
    return excluded, blind


def _question(row: dict, now: datetime) -> tuple[Question, str | None, bool]:
    registered = instant(row["registered_at"])
    qid = row["qid"]
    reason = None
    voided = False
    label = {}
    if row["verified_at"] and instant(row["verified_at"]) <= now:
        known = instant(row["observed_at"])
        verified = instant(row["verified_at"])
        if row["excluded_at"] and instant(row["excluded_at"]) <= now:
            reason = "独立核验已被排除"
            if registered < known <= verified:
                label = dict(resolved_at=verified, known_at=known)
        elif row["resolution_status"] in ("verified", "void"):
            if (
                row["judge_status"] != row["resolution_status"]
                or row["judge_qid"] != qid
                or row["judge_hash"] != row["rule_hash"]
                or not registered < known <= verified
                or instant(row["judged_at"]) > verified
            ):
                reason = "核验时点、题号或冻结规则不一致"
            elif row["resolution_status"] == "void":
                # 作废终止待办，不能为评测或同事件时钟提供二元真值。
                voided = True
            else:
                label = dict(
                    outcome=row["outcome"], resolved_at=verified, known_at=known, verified=True
                )
    question = Question(
        qid,
        row["event_id"],
        row["domain"],
        row["cohort"],
        registered,
        instant(row["deadline"]),
        source_id=row["adapter"],
        **label,
    )
    return question, reason, voided


def _calendar_reviews(t: Tx, now: datetime | None) -> set[str]:
    """只读逐题日历变更，沿用核验层对历史变更的判定，不从发布时间文字重建时钟。"""
    sql = "SELECT detail FROM artifacts WHERE kind IN ('calendar_review','calendar_hold')"
    rows = t.all(sql + " AND created_at<=?", [iso(now)]) if now else t.all(sql)
    return {json.loads(row["detail"])["question_id"] for row in rows}


def _registration_mismatch(t: Tx, row: dict) -> bool:
    """题目创建前的官方收据不会触发逐题变更通知，另按登记时刻检查原日程。"""
    if not row["adapter"].startswith("macro:"):
        return False
    from .calendars import SOURCES, _head, for_enrollment
    from .sources import DataError

    rule = json.loads(row["rule_json"])
    if rule.get("measurement") != "first_release":
        return False
    try:
        (_, published, _), reference, manual = for_enrollment(
            t, rule["metric"], rule["period"], instant(row["registered_at"])
        )
        if manual:
            from .sources import NY, _day

            if instant(row["deadline"]) != _day(published.astimezone(NY).date().isoformat()):
                return True
            if not t.scalar(
                """SELECT 1 FROM timeline WHERE event_id=? AND kind='calendar'
                    AND evidence_id=? AND at<=?""",
                [row["event_id"], reference, row["registered_at"]],
            ):
                return True
    except DataError:
        # 旧库可能从未归档日历。已有归档却过期、待定、故障或已经公布时一律待复核。
        url = SOURCES.get(rule["metric"])
        return bool(url and _head(t, url, row["registered_at"]))
    return published != instant(
        rule["window_start" if rule["metric"] == "DFEDTARU" else "window_end"]
    )


_QUESTIONS = """
    SELECT q.id AS qid, q.event_id, q.deadline, q.cohort, q.rule_hash, q.adapter,
           q.rule_json, e.domain,
           g.registered_at, g.protocol, g.plan, g.fallback,
           r.status AS resolution_status, r.outcome, r.observed_at, r.verified_at,
           a.status AS judge_status, a.rule_hash AS judge_hash, a.question_id AS judge_qid,
           a.created_at AS judged_at, x.created_at AS excluded_at
    FROM questions q JOIN events e ON e.id=q.event_id
    JOIN registrations g ON g.question_id=q.id
    LEFT JOIN resolutions r ON r.question_id=q.id
    LEFT JOIN adjudications a ON a.id=r.adjudication_id
    LEFT JOIN exclusions x ON x.resolution_id=r.id
    WHERE q.cohort<>'replay' AND g.registered_at<=?
"""

_STUDIES = """
    SELECT r.id, r.question_id, r.started_at, r.cutoff, r.finished_at, r.decision, r.strict_blind,
           r.reason,r.record AS attempts,
           zero_arm.id AS zero_answer,agent_arm.id AS agent_answer,
           z.id AS freeze_id,z.frozen_at,z.question_id AS freeze_qid,
           m.observed_at AS quoted_at,m.fetched_at AS read_at,m.bid,m.ask,m.evidence_id AS quote_id,
           m.provider,m.contract,quote_doc.url AS quote_url,
           quote_doc.isolation AS quote_isolation,quote_doc.trust AS quote_trust,
           quote_doc.fetched_at AS quote_fetched,quote_doc.retention AS quote_retention,
           receipt.checked_at AS quote_checked,receipt.source_date AS quote_date,
           receipt.snapshot AS quote_snapshot,quote_doc.metadata AS quote_metadata,
           mid.probability AS midpoint,mid.method AS quote_method,mid.created_at AS quote_issued,
           mid.question_id AS quote_qid,mid.cutoff AS quote_cutoff,
           off.strict_blind AS independent,off.created_at AS independent_at,
           off.cost_micro AS independent_cost,
           off.method AS independent_method,off.question_id AS independent_qid,off.cutoff AS independent_cutoff,
           b.n,b.latest,b.blocked,b.not_structured
    FROM research r
    LEFT JOIN freezes z ON z.research_id=r.id
    LEFT JOIN forecasts zero_arm ON zero_arm.freeze_id=z.id AND zero_arm.arm='zero_shot'
    LEFT JOIN forecasts agent_arm ON agent_arm.freeze_id=z.id AND agent_arm.arm='agent'
    LEFT JOIN quotes m ON m.freeze_id=z.id
    LEFT JOIN evidence quote_doc ON quote_doc.id=m.evidence_id
    LEFT JOIN checks receipt ON receipt.evidence_id=m.evidence_id AND receipt.checked_at=m.fetched_at
    LEFT JOIN forecasts mid ON mid.freeze_id=m.freeze_id AND mid.arm='market'
    LEFT JOIN forecasts off ON off.freeze_id=m.freeze_id AND off.arm='official'
    LEFT JOIN (
        SELECT i.research_id, COUNT(*) AS n, MAX(e.fetched_at) AS latest,
          MAX(CASE WHEN e.isolation IN ('blocked','quote') OR e.retention='metadata'
              THEN 1 ELSE 0 END) AS blocked,
          MAX(CASE WHEN e.isolation<>'structured' THEN 1 ELSE 0 END) AS not_structured
        FROM readings i JOIN evidence e ON e.id=i.evidence_id GROUP BY i.research_id
    ) b ON b.research_id=r.id
    WHERE r.finished_at<=?
"""


def _valid_quote(study: dict, plan: dict, issued: datetime) -> bool:
    if not study["read_at"] or study["midpoint"] is None:
        return False
    read = instant(study["read_at"])
    frozen = instant(study["frozen_at"])
    bid, ask = Decimal(str(study["bid"])), Decimal(str(study["ask"]))
    return (
        study["independent"] == study["strict_blind"] == 1
        and not study["not_structured"]
        and study["independent_method"] == plan["policy"]
        and study["independent_at"] == study["frozen_at"]
        and study["independent_qid"] == study["question_id"] == study["quote_qid"]
        and study["independent_cutoff"] == study["cutoff"] == study["quote_cutoff"]
        and study["quote_method"] == "kalshi-mid@1"
        and instant(study["quote_issued"]) == issued
        and frozen < read <= issued
        and issued - frozen <= timedelta(seconds=plan["quote_max_skew_seconds"])
        and timedelta(0)
        <= read - instant(study["quoted_at"])
        <= timedelta(seconds=plan["quote_max_age_seconds"])
        and study["quote_isolation"] == "quote"
        and study["quote_trust"] == "market"
        and study["quote_retention"] != "metadata"
        and study["quote_fetched"] <= study["read_at"]
        and (
            study["quote_date"] == study["quoted_at"]
            if study["quote_checked"]
            else study["quote_fetched"] == study["read_at"]
        )
        and 0 < bid <= ask < 1
        and ask - bid <= Decimal(str(plan["quote_max_spread"]))
        and study["midpoint"] == float((bid + ask) / 2)
    )


def _read_forecast(row: dict, study: dict, plan: dict) -> Forecast:
    arm = row["arm"]
    qid = row["question_id"]
    cutoff, issued = instant(row["cutoff"]), instant(row["created_at"])
    frozen = instant(study["frozen_at"])
    valid = (
        not study["excluded"]
        and study["question_id"] == study["freeze_qid"] == qid
        and cutoff == instant(study["cutoff"])
        and cutoff <= frozen == instant(study["finished_at"])
        and (study["n"] or study["decision"] == "refuse")
        and not study["blocked"]
        and (not study["latest"] or instant(study["latest"]) <= cutoff)
    )
    blind = (
        row["strict_blind"] == 1
        and study["strict_blind"] == 1
        and not study["not_structured"]
        and arm not in _MARKET
    )
    if arm in _MARKET:
        valid = valid and _valid_quote(study, plan, issued)
    else:
        valid = valid and issued == frozen
        if study["read_at"] and issued >= instant(study["read_at"]):
            blind = False
    if arm == "official" and row["method"] != plan["policy"]:
        valid = False
    cost = row["cost_micro"] / 1_000_000
    if (
        arm == "blend"
        and study["independent_qid"] == qid
        and study["independent_at"] == study["frozen_at"]
        and frozen < issued
    ):
        cost = study["independent_cost"] / 1_000_000
    if arm in costs.SOURCE and "recorded_costs" in study:
        cost = study["recorded_costs"][costs.SOURCE[arm]]
    return Forecast(
        qid,
        row["freeze_id"],
        arm,
        issued,
        row["probability"],
        cost=cost,
        blind=blind and not study["blind_excluded"],
        blind_revoked=blind and study["blind_excluded"],
        cutoff_at=cutoff,
        method_version=row["method"] or None,
        eligible=bool(valid),
    )


def _attempts(study: dict) -> list[Forecast]:
    """只还原实际尝试。Agent 与正式服务共用研究费用，零样本调用另计。"""
    if not study["attempts"]:
        return []
    calls = json.loads(study["attempts"]).get("calls")
    reported = isinstance(calls, list) and all(isinstance(c, dict) for c in calls)
    research, zero = [], []
    recorded = {}
    if reported:
        for call in calls:
            purpose = call.get("purpose")
            if purpose == "zero_shot":
                zero.append(call)
            elif isinstance(purpose, str) and purpose in costs.RESEARCH:
                research.append(call)
        recorded = {
            "research": costs.recorded(research),
            "zero_shot": costs.recorded(zero),
        }
        if calls:
            study["recorded_costs"] = recorded
    attempts = []
    if study["decision"] != "forecast":
        attempts.append("official")
    if research and not study["agent_answer"]:
        attempts.append("agent")
    if zero and not study["zero_answer"]:
        attempts.append("zero_shot")
    rows = []
    for arm in attempts:
        rows.append(
            Forecast(
                study["question_id"],
                study["freeze_id"] or "study:" + study["id"],
                arm,
                instant(study["finished_at"]),
                None,
                cost=recorded.get(costs.SOURCE[arm]),
                cutoff_at=instant(study["cutoff"]),
                refused=study["decision"] == "refuse" and arm != "zero_shot",
                eligible=not study["excluded"],
            )
        )
    return rows


def _market_target(row: dict) -> str | None:
    """仅从登记合同确定适用性，不能用报价是否存在决定分母。"""
    if row["domain"] != "macro" or row["adapter"] != "macro:UNRATE":
        return None
    from .market import contract

    try:
        if sha(row["rule_json"].encode()) != row["rule_hash"]:
            raise InvalidLedger("失业率题的冻结规则摘要不符")
        rule = Rule.model_validate_json(row["rule_json"])
        if not rule.period or not rule.period.endswith("-01"):
            return None
        return contract(rule)
    except ValueError as exc:
        raise InvalidLedger("失业率题缺少有效冻结口径") from exc


def _panel_protocol(t: Tx, registered_at: str) -> dict:
    """只能使用开窗前已追加的协议。缺失时保留描述，禁止事后补登记。"""
    for r in t.all(
        """SELECT id,detail,created_at FROM artifacts WHERE kind='panel_protocol'
           AND created_at<=? ORDER BY created_at,id""",
        [registered_at],
    ):
        manifest = json.loads(r["detail"])
        if dumps(manifest.get("plan")) != dumps(PANEL_PLAN):
            continue
        series = manifest.get("series", {})
        original = manifest.get("original_series", {})
        if not series or not original or set(series).intersection(original):
            raise InvalidLedger("扩展主体和原面板的预登记题源缺失或重叠")
        return {**manifest, "id": r["id"], "created_at": r["created_at"]}
    return {}


def _zero_options(request: dict) -> bool:
    """只接受已知的无工具请求形状。响应约束同样不能夹带检索内容。"""
    from .research import NUM, STR, schema

    local = {
        "type": "json_schema",
        "json_schema": {
            "name": "assessment",
            "strict": True,
            "schema": schema(probability=NUM, reason=STR),
        },
    }
    defaults = {
        "temperature": 0,
        "max_tokens": 240,
        "thinking": {"type": "disabled"},
        "chat_template_kwargs": {"enable_thinking": False},
    }
    return (
        set(request) <= {"model", "messages", "response_format", *defaults}
        and all(request.get(k, v) == v for k, v in defaults.items())
        and request.get("response_format") in (None, {"type": "json_object"}, local)
    )


def _zero_receipts(t: Tx, view: _Snapshot, *, panel_only: bool = True) -> dict[str, str]:
    """核对同题实际调用、只含合同与时刻的输入、模型版本及原始输出。"""
    if not any(s["zero_answer"] for s in view.studies.values()):
        return {}
    stamp = iso(view.now)
    rows = t.all(
        """
        SELECT id,question_id,model,request_json,response_json,created_at FROM local_calls
        WHERE purpose='zero_shot' AND created_at<=?
        UNION ALL
        SELECT c.id,c.question_id,c.model,c.request_json,c.response_json,c.created_at
        FROM model_calls c JOIN receipts r ON c.expense_id=r.expense_id
        WHERE c.purpose='zero_shot' AND r.status='metered' AND c.created_at<=?
    """,
        [stamp, stamp],
    )
    calls = {r["id"]: r for r in rows}
    counts = Counter(r["id"] for r in rows)
    receipts = {}
    for f in view.forecasts:
        if f.arm != "zero_shot" or f.probability is None:
            continue
        if panel_only and (
            not f.eligible or not f.blind or view.protocol(f.question_id) != PANEL_PLAN
        ):
            continue
        s = view.studies[f.group_id]
        try:
            record = json.loads(s["attempts"])
            (call,) = [c for c in record["calls"] if c.get("purpose") == "zero_shot"]
            row = calls[call["id"]]
            request = json.loads(row["request_json"])
            system, user = request["messages"]
            context = json.loads(user["content"])
            response = json.loads(row["response_json"])
            if (
                counts[row["id"]] == 1
                and row["question_id"] == f.question_id
                and row["model"] == request["model"] == call["model"]
                and record["version"] in _ZERO_VERSIONS
                and f.method_version == f"zero-shot/{row['model']}@{record['version']}"
                and system == {"role": "system", "content": _ZERO_SYSTEM}
                and set(user) == {"role", "content"}
                and user["role"] == "user"
                and _zero_options(request)
                and set(context) == {"as_of", "contract"}
                and user["content"] == dumps(context)
                and sha(dumps(context["contract"]).encode()) == view.rule_hashes[f.question_id]
                and instant(s["started_at"])
                <= instant(context["as_of"])
                <= instant(row["created_at"])
                <= f.cutoff
                and type(response["probability"]) in (int, float)
                and response["probability"] == f.probability
            ):
                receipts[f.group_id] = row["id"]
                s["request_digest"] = sha(dumps(request).encode())
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    reuse = Counter(receipts.values())
    return {fid: cid for fid, cid in receipts.items() if reuse[cid] == 1}


def _load(t: Tx, now: datetime, cohort: str | None = None) -> _Snapshot:
    """在同一只读快照或已持写锁的事务内取数。真实登记表提供分母，禁止从 scores 反推。"""
    snapshot = _Snapshot(now)
    snapshot.identities = identities = event_identity.read(t, iso(now))
    snapshot.safeguards = governance.enabled(t, iso(now))
    snapshot.excluded_freezes, snapshot.blind_exclusions = _exclusions(t, now)
    stamp = iso(now)
    ordinal = 0
    allowed = _allowed_plans()
    block = 0
    occupied = set()
    for w in t.all(
        """SELECT * FROM cohorts WHERE registered_at<=?
           ORDER BY registered_at,CASE WHEN plan=? THEN 1 ELSE 0 END,id""",
        [stamp, dumps(PANEL_PLAN)],
    ):
        if w["cohort"] == "replay" or (cohort is not None and cohort != w["cohort"]):
            continue
        w["plan"] = json.loads(w["plan"])
        if dumps(w["plan"]) not in allowed or instant(w["test_at"]) - instant(
            w["registered_at"]
        ) != timedelta(days=w["plan"]["test_days"]):
            raise InvalidLedger("年度登记协议或检验时间与已冻结协议不符")
        if w["plan"] == PANEL_PLAN:
            if w["cohort"] != "benchmark":
                raise InvalidLedger("扩展评测面板只能登记到独立评测队列")
            if not block:
                occupied = {
                    json.loads(r["plan"])["trial_index"]
                    for r in t.all("SELECT plan FROM experiments")
                }
            # 原 PLAN 年度编号不受扩展窗口影响。每个扩展窗口固定占三个独立编号。
            while {8 * block + 4, 8 * block + 6, 8 * block + 8} & occupied:
                block += 1
            w["trial_index"] = 8 * block + 4
            w["secondary"] = {"zero_shot": 8 * block + 6, "market": 8 * block + 8}
            w["manifest"] = _panel_protocol(t, w["registered_at"])
            block += 1
        elif w["cohort"] == "benchmark":
            ordinal += 1
            w["trial_index"] = 2 * ordinal - 1
        snapshot.windows[w["id"]] = w
    extensions = [w for w in snapshot.windows.values() if w.get("secondary")]
    query = _QUESTIONS
    params = [stamp]
    if cohort is not None:
        # 另一队列只贡献可核实的事件时钟，不进入本队列的题单和服务分母。
        query += " AND (q.cohort=? OR (r.status='verified' AND r.verified_at<=?))"
        params.extend((cohort, stamp))
    reviews = _calendar_reviews(t, now)
    for row in t.all(query, params):
        q, reason, voided = _question(row, now)
        if q.question_id in identities.originals:
            q = replace(
                q, event_id=identities.event(q.event_id), source_id=identities.sources[q.source_id]
            )
        if q.verified and (
            _registration_mismatch(t, row)
            or (
                q.question_id in reviews
                and calendar_change(t, {**row, "id": q.question_id}, stamp, historical=True)
            )
        ):
            q = replace(q, verified=False, outcome=None)
            reason = "公告时间曾偏离登记日历，须先复核首发时刻"
        if q.verified:
            known = q.known_at or q.resolved_at
            snapshot.verified_events[q.event_id] = min(
                known, snapshot.verified_events.get(q.event_id, known)
            )
        if cohort is not None and q.cohort != cohort:
            continue
        plan = json.loads(row["plan"])
        cid = plan.pop("cohort_id", None)
        window = snapshot.windows.get(cid)
        if (
            not window
            or window["cohort"] != row["cohort"]
            or row["protocol"] != window["plan"]["protocol"]
            or row["registered_at"] < window["registered_at"]
            or row["registered_at"] >= window["test_at"]
            or dumps(plan) != dumps(window["plan"])
            or row["fallback"] != plan["fallback"]
        ):
            raise InvalidLedger("该题缺少有效的队列预登记或替代方法被改写")
        if window.get("manifest") and row["adapter"] not in window["manifest"]["series"]:
            raise InvalidLedger("扩展面板含未预登记的题源")
        snapshot.questions[q.question_id] = q
        snapshot.memberships[q.question_id] = cid
        snapshot.rule_hashes[q.question_id] = row["rule_hash"]
        if voided:
            snapshot.voided.add(q.question_id)
        if extensions and q.cohort == "benchmark" and plan == PLAN:
            # 长题提前滚动开窗时，较短的同一题可能同时落入两期。
            # 在建题时选择已开放且覆盖原截止的最早一期，禁止看报价或揭晓后再选。
            owner = next(
                (
                    w
                    for w in extensions
                    if w["registered_at"] < row["registered_at"] and row["deadline"] <= w["test_at"]
                ),
                None,
            )
            if owner and (ticker := _market_target(row)):
                snapshot.market_targets[q.question_id] = ticker
                snapshot.market_windows[q.question_id] = owner["id"]
        if reason:
            snapshot.disputed[q.question_id] = reason
    if not snapshot.questions:
        return snapshot
    for s in t.all(_STUDIES, [stamp]):
        qid = s["question_id"]
        if qid not in snapshot.questions:
            continue
        s["excluded"] = s["freeze_id"] in snapshot.excluded_freezes
        s["blind_excluded"] = s["freeze_id"] in snapshot.blind_exclusions
        snapshot.research[s["id"]] = s
        if s["freeze_id"]:
            snapshot.studies[s["freeze_id"]] = s
        snapshot.forecasts.extend(_attempts(s))
    # 事后核验的早期公开只否决资格，不能倒推建题时已核验、事后缩小登记分母。
    first_verified = {}
    for r in t.all(
        """
        SELECT q.event_id,MIN(r.observed_at) AS first_label,MIN(r.verified_at) AS first_verified
        FROM resolutions r
        JOIN questions q ON q.id=r.question_id
        WHERE r.status='verified' AND r.verified_at<=? AND q.cohort<>'replay' GROUP BY q.event_id
        """,
        [stamp],
    ):
        event = identities.event(r["event_id"])
        exposed, verified = instant(r["first_label"]), instant(r["first_verified"])
        snapshot.prior_events[event] = min(exposed, snapshot.prior_events.get(event, exposed))
        first_verified[event] = min(verified, first_verified.get(event, verified))
    snapshot.exposed_at_registration = {
        q.question_id
        for q in snapshot.questions.values()
        if q.cohort == "benchmark"
        and q.event_id in first_verified
        and first_verified[q.event_id] <= q.registered_at
    }
    for row in t.all(
        """SELECT freeze_id,question_id,arm,probability,method,cutoff,created_at,
                              cost_micro,strict_blind FROM forecasts WHERE created_at<=?""",
        [stamp],
    ):
        q = snapshot.questions.get(row["question_id"])
        s = snapshot.studies.get(row["freeze_id"])
        if not q or not s or row["arm"] not in ARMS:
            continue
        # 独立研究可以拒答，同一冻结事务仍可能提供真实专业基线。
        if s["decision"] != "forecast" and not (
            s["decision"] == "refuse" and row["arm"] in ("baseline", "specialist", "zero_shot")
        ):
            continue
        f = _read_forecast(row, s, snapshot.protocol(q.question_id))
        snapshot.forecasts.append(f)
    if any(w.get("secondary") for w in snapshot.windows.values()):
        snapshot.zero_receipts = _zero_receipts(t, snapshot)
    return snapshot


def _validate_selection(cohort: str, horizon: str, arm: str, reference: str, strict: bool) -> None:
    if cohort not in COHORTS or horizon not in HORIZONS or type(strict) is not bool:
        raise ValueError("未知队列、提前量或盲测标记")
    if arm not in ARMS or reference not in ARMS or arm == reference:
        raise ValueError("请选择两个不同的正式预测臂")


def _report_view(t: Tx, now: datetime, cohort: str) -> _Snapshot:
    """在同一事务内还原各检验日可见的核验、排除、盲测及对照收据。"""
    view = _load(t, now, cohort)
    for w in view.windows.values():
        end = instant(w["test_at"])
        if end < now and end not in view.closed:
            view.closed[end] = _load(t, end, cohort)
    for snapshot in (view, *view.closed.values()):
        snapshot.cost_lookup = costs.read(t, snapshot, cohort)
    return view


def _quote_audit(view: _Snapshot, result: dict) -> dict:
    """把可核查的响应收据和只有签发时间的旧快照分列，不能推断最后变价时点。"""
    receipts = 0
    for row in result["primary_rows"]:
        if not row["market_clock"]:
            continue
        study = view.studies[row["group_id"]]
        read = instant(study["read_at"])
        if study["quote_checked"]:
            receipts += 1
            row["market_clock"] = "receipt"
        row["quote"] = {
            "evidence_id": study["quote_id"],
            "read_at": study["read_at"],
            "observed_at": study["quoted_at"],
            "read_delay_seconds": (read - instant(study["frozen_at"])).total_seconds(),
            "age_seconds": (read - instant(study["quoted_at"])).total_seconds(),
            "spread": float(Decimal(str(study["ask"])) - Decimal(str(study["bid"]))),
        }
    n = result["primary"]["service"]["n"]
    paired = result["primary"]["paired"]["n"]
    return {
        "matched": paired,
        "receipts": receipts,
        "coverage": paired / n if n else None,
        "receipt_coverage": receipts / n if n else None,
    }


def _reference_eligible(view: _Snapshot, f: Forecast) -> bool:
    if f.arm == "zero_shot":
        return f.group_id in view.zero_receipts
    if f.arm == "market":
        from .market import KALSHI

        study = view.studies.get(f.group_id)
        ticker = view.market_targets.get(f.question_id)
        return bool(
            ticker
            and study
            and study["quote_checked"]
            and json.loads(study["quote_metadata"]).get("signature") == study["quote_snapshot"]
            and study["provider"] == "Kalshi"
            and study["contract"] == ticker
            and study["quote_url"] == KALSHI + ticker
        )
    return True


def _combined_questions(view: _Snapshot, questions: list[Question]) -> tuple[list[Question], int]:
    """合并视图没有共同检验日。按各题原窗口截断标签，保留当前撤销，再统一聚类。"""
    ends = {cid: instant(w["test_at"]) for cid, w in view.windows.items()}
    included = []
    outside = 0
    for q in questions:
        end = ends[view.memberships[q.question_id]]
        if q.closes_at > end:
            outside += int(q.registered_at < view.now)
            continue
        frozen = view.closed.get(end)
        if frozen is not None:
            original = frozen.questions[q.question_id]
            if not original.scorable(end):
                # 迟到标签仍按检验日的未决状态参加统计，不能进入滚动训练。
                q = original
        included.append(q)
    return included, outside


def _assess(
    view: _Snapshot, cohort: str, horizon: str, reference: str, strict: bool, arm: str
) -> dict:
    """按冻结窗口分别检验，扩展面板另做两项独立检验，跨窗口只描述。"""
    windows = [w for w in view.windows.values() if w["cohort"] == cohort]
    questions = [q for q in view.questions.values() if q.cohort == cohort]

    def run(w: dict | None, qs: list[Question], ref: str, snapshot: _Snapshot) -> dict:
        plan = w["plan"] if w else PLAN
        registered = (
            w is not None
            and cohort == "benchmark"
            and arm == plan["arm"]
            and horizon == plan["horizon"]
            and strict == plan["strict_blind"]
        )
        primary = registered and ref == plan["reference"]
        secondary = registered and ref in w.get("secondary", {})
        trial = w["trial_index"] if primary else w["secondary"][ref] if secondary else None
        plan_id = w["id"] if w else "descriptive-" + cohort
        if secondary:
            plan_id += "/" + ref
        start = (
            instant(w["registered_at"])
            if w
            else min((q.registered_at for q in qs), default=view.now)
        )
        end = (
            instant(w["test_at"])
            if w
            else max([view.now + timedelta(days=1), *(q.closes_at for q in qs)])
        )
        if secondary and ref == "market":
            # 时钟来自扩展登记，题单只来自原 PLAN 的新增可匹配题，不混入扩展主体。
            qs = [
                q
                for q in snapshot.questions.values()
                if snapshot.market_windows.get(q.question_id) == w["id"]
            ]
        # 扩展主体及两项辅助检验共用开窗时登记的排除条件。保留原登记供非盲描述。
        ids = {q.question_id for q in qs}
        excluded = set()
        if strict and w and w.get("secondary"):
            excluded = ids & snapshot.exposed_at_registration
            if excluded:
                ids -= excluded
                qs = [q for q in qs if q.question_id in ids]
        # 跨期计划保留完整登记范围，原定检验后到期者只计入结构性排除。
        outside = 0
        if w is None:
            qs, outside = _combined_questions(snapshot, qs)
        training = {
            q.event_id
            for q in qs
            if q.event_id in snapshot.prior_events
            and snapshot.prior_events[q.event_id] <= q.registered_at
        }
        protocol = EvaluationPlan(
            plan_id,
            start,
            end,
            cohort,
            arm=arm,
            reference=ref,
            horizon=horizon,
            question_ids=tuple(sorted(ids)),
            training_event_ids=tuple(sorted(training)),
            strict_blind=strict and arm not in _MARKET,
            trial_index=trial,
            min_events=plan["min_events"],
            min_gain=plan["min_gain"],
            min_coverage=plan["min_coverage"],
            fallback=plan["fallback"],
            arm_version=plan["policy"] if w and arm == "official" else None,
            reference_version=plan["policy"] if w and ref == "official" else None,
        )

        def rows():
            for f in snapshot.forecasts:
                if f.question_id not in ids or f.arm not in (arm, ref):
                    continue
                if strict and f.group_id in snapshot.blind_exclusions:
                    yield replace(f, eligible=False, blind=False)
                elif secondary and f.arm == ref and not _reference_eligible(snapshot, f):
                    yield replace(f, eligible=False)
                else:
                    yield f

        result = evaluate(
            protocol,
            qs,
            rows(),
            as_of=snapshot.now,
            prior_events=snapshot.prior_events,
            verified_events=snapshot.verified_events,
            cost_lookup=snapshot.cost_lookup,
        )
        if view.safeguards and trial:
            limitations = governance.veto(
                result["timing_sensitivity"], plan["min_gain"], single_source=ref == "market"
            )
            result["deployment_review"] = {"id": governance.REVIEW_ID, "vetoes": limitations}
            if limitations:
                result["can_claim"] = False
                result["reasons"].extend(limitations)
        result["alpha"] = trial_alpha(trial) if trial else None
        if excluded:
            result["excluded_at_registration"] = sorted(excluded)
        if outside:
            result["registered"] += outside
            for exclusions in result["exclusions"].values():
                exclusions["due_after_test"] += outside
        result["selection"] = plan["selection"] if w else None
        result["test_kind"] = (
            "primary" if primary else "independent" if secondary else "descriptive"
        )
        if w and w.get("secondary"):
            manifest = w["manifest"]
            result["protocol_id"] = manifest.get("id")
            if trial and (
                ref not in manifest.get("comparisons", ())
                or (
                    ref == "market"
                    and (
                        "macro:UNRATE" not in manifest.get("original_series", {})
                        or not manifest.get("market_scope")
                    )
                )
            ):
                result["can_claim"] = False
                result["reasons"].append("扩展窗口缺少开窗时已冻结的题源或对照登记")
        if not trial:
            result["can_claim"] = False
            result["reasons"].append("探索性分层或跨期合并，不能替代已登记的年度检验")
        if secondary:
            actual = result["primary"]["paired"]
            n = result["primary"]["service"]["n"]
            result["reference_audit"] = {
                "matched": actual["n"],
                "unmatched": n - actual["n"],
                "coverage": actual["n"] / n if n else None,
                "scope": "registered_unrate_gt" if ref == "market" else "registered_panel",
                "source_selection": PLAN["selection"] if ref == "market" else plan["selection"],
                "source_cohort_ids": sorted({snapshot.memberships[i] for i in ids}),
            }
            if actual["n"] != n or not n:
                result["can_claim"] = False
                result["reasons"].append("独立检验需要覆盖全部适用题的真实作答与合格对照")
            if ref == "zero_shot":
                for row in result["primary_rows"]:
                    if row["ref"] is not None:
                        row["model_call_id"] = snapshot.zero_receipts[row["group_id"]]
                        row["request_digest"] = snapshot.studies[row["group_id"]]["request_digest"]
        if arm in _MARKET or ref in _MARKET:
            audit = _quote_audit(snapshot, result)
            result["quote_audit"] = audit
            if audit["receipt_coverage"] != 1:
                result["can_claim"] = False
                result["reasons"].append("缺少覆盖完整登记分母的独立报价读取收据")
            result["can_claim_market"] = result["can_claim"] and ref == "market" and strict
        return result

    def summary(result: dict) -> dict:
        return {
            k: result[k]
            for k in (
                "plan",
                "selection",
                "test_kind",
                "alpha",
                "registered",
                "primary",
                "can_claim",
                "can_claim_market",
                "reasons",
                "as_of",
                "quote_audit",
                "reference_audit",
                "exclusions",
                "excluded_at_registration",
                "protocol_id",
                "timing_sensitivity",
                "deployment_review",
            )
            if k in result
        }

    def annual_test(w: dict, ref: str) -> tuple[dict, dict]:
        snapshot = view.closed.get(instant(w["test_at"]), view)
        ids = [qid for qid, cid in snapshot.memberships.items() if cid == w["id"]]
        result = run(w, [snapshot.questions[i] for i in ids], ref, snapshot)
        if snapshot is view:
            return result, result
        # 默认服务视图仍反映当前撤销。历史成绩按当时资料复算，声明须同时满足两次检查。
        live = run(w, [view.questions[i] for i in ids], ref, view)
        if result["can_claim"] != live["can_claim"]:
            approved, veto = (result, live) if result["can_claim"] else (live, result)
            approved["can_claim"] = approved["can_claim_market"] = False
            approved["reasons"].append("检验日或当前资格未通过。" + "。".join(veto["reasons"]))
        return result, live

    annual, originals, extensions = [], [], []
    for w in windows:
        historical, current = annual_test(w, reference)
        (extensions if w.get("secondary") else originals).append(current)
        item = summary(historical)
        item["cohort_id"] = w["id"]
        if current["test_kind"] == "primary" and w.get("secondary"):
            item["independent_tests"] = {ref: summary(annual_test(w, ref)[0]) for ref in _SECONDARY}
        annual.append(item)
    # 旧窗口的默认主视图不随扩展面板上线而改变。重叠期优先显示先到检验日的辅助窗口。
    if extensions and extensions[-1]["test_kind"] == "independent":
        result = next(
            (r for r in extensions if view.now < instant(r["plan"]["test_at"])), extensions[-1]
        )
    elif len(originals) == 1:
        result = originals[0]
    elif originals:
        legacy = [
            q
            for q in questions
            if not view.windows[view.memberships[q.question_id]].get("secondary")
        ]
        result = run(None, legacy, reference, view)
    elif extensions:
        result = extensions[-1]
    else:
        result = run(None, [], reference, view)
    selected_ids = set(result["plan"]["question_ids"])
    attempts = Counter(
        s["decision"] for s in view.research.values() if s["question_id"] in selected_ids
    )
    return {
        **result,
        "annual": annual,
        "exploratory": result["test_kind"] == "descriptive",
        "research": {name: attempts[name] for name in _ATTEMPTS},
        "refusals": [
            dict(
                question_id=s["question_id"],
                research_id=s["id"],
                reason=s["reason"],
                created_at=s["finished_at"],
            )
            for s in sorted(
                view.research.values(), key=lambda r: (r["finished_at"], r["id"]), reverse=True
            )
            if s["decision"] == "refuse" and s["question_id"] in selected_ids
        ],
        "disputed": len(selected_ids.intersection(view.disputed)),
        "excluded_freezes": sum(
            s["excluded"] and s["question_id"] in selected_ids for s in view.studies.values()
        ),
        "blind_exclusions": sum(
            s["blind_excluded"] and s["question_id"] in selected_ids for s in view.studies.values()
        ),
        "alpha_family": PLAN["alpha_family"],
    }


def report(
    db: Ledger,
    cohort: str = "autonomous",
    horizon: str = "first",
    reference: str = "baseline",
    *,
    strict: bool = True,
    arm: str = "official",
) -> dict:
    _validate_selection(cohort, horizon, arm, reference, strict)
    with db.tx() as t:
        view = _report_view(t, instant(db.now()), cohort)
    return _assess(view, cohort, horizon, reference, strict, arm)


def _states(t: Tx, as_of: datetime | None = None) -> list[ev.Experiment]:
    """最新决策是唯一活动指针。相同时刻用追加序号定序，永不依赖行物理顺序。"""
    decision_cutoff = "AND dd.created_at<=?" if as_of else ""
    registration_cutoff = "WHERE e.registered_at<=?" if as_of else ""
    rows = t.all(
        f"""
        SELECT e.id,e.plan,e.strategy,e.hypothesis,d.status,d.stats
        FROM experiments e LEFT JOIN decisions d ON d.id=(
            SELECT dd.id FROM decisions dd WHERE dd.experiment_id=e.id {decision_cutoff}
            ORDER BY dd.created_at DESC,dd.id DESC LIMIT 1)
        {registration_cutoff}
    """,
        [iso(as_of)] * 2 if as_of else [],
    )
    states = []
    for row in rows:
        try:
            initial = json.loads(row["plan"])
            latest = json.loads(row["stats"])["state"]
            ev._verify(initial)
            ev._verify(latest)
            if (
                initial["status"] != "registered"
                or latest["status"] != row["status"]
                or initial["plan_hash"] != latest["plan_hash"]
                or latest["experiment_id"] != row["id"]
                or latest["strategy"] != row["strategy"]
                or latest["hypothesis"] != row["hypothesis"]
                or latest["isolated"]
                or latest["cohort"] == "replay"
                or latest["trial_index"] % 2
            ):
                raise ValueError
            ev.predict_strategy(latest["active_strategy"], 0.5, domain=latest["domain"])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise InvalidLedger("实验计划、决策摘要或策略授权校验失败") from exc
        states.append(latest)
    if len({s["trial_index"] for s in states}) != len(states):
        raise InvalidLedger("实验检验序号重复")
    return sorted(states, key=lambda s: s["trial_index"])


def _scope(state: ev.Experiment) -> tuple[str, str]:
    return state["domain"], state["cohort"]


def _experiment_key(scope: tuple[str, str], index: int, candidate: ev.Candidate) -> str:
    return key("experiment", PROTOCOL, scope, index, candidate["candidate_id"])


@dataclass(slots=True)
class _SupportIssue:
    question_id: str
    group_id: str
    cohort: str
    cause: str
    recorded: datetime
    issued: datetime

    def belongs_to(self, state: ev.Experiment) -> bool:
        return (
            self.cohort == state["cohort"]
            and self.cause == state["candidate"]["cause"]
            and self.recorded <= instant(state["registered_at"])
        )


@dataclass(slots=True)
class _Revocations:
    labels: set[str]
    support: set[str]
    freezes: set[str]
    known: dict[str, datetime]
    support_issues: dict[str, list[_SupportIssue]] = field(default_factory=dict)
    broken: dict[str, set[str]] = field(default_factory=dict)
    identities: event_identity.EventIndex = event_identity.EMPTY

    def invalidated(self, state: ev.Experiment) -> list[str]:
        lead = ev._lead(state)
        invalid = set(self.labels.intersection(state["validation_labels"]))
        invalid.update(self.broken.get(state["experiment_id"], ()))
        for qid, row in state.get("evidence", {}).items():
            if (
                qid in self.labels
                or row["group_id"] in self.freezes
                or not ev._meets_lead(
                    instant(row["issued_at"]), lead, self.known.get(row["event_id"])
                )
            ):
                invalid.add(qid)
        for event in state["candidate"]["support_event_ids"]:
            for issue in self.support_issues.get(event, ()):
                if issue.belongs_to(state) and (
                    event in self.support
                    or not ev._meets_lead(issue.issued, lead, self.known.get(event))
                ):
                    invalid.add(issue.question_id)
        return sorted(invalid)

    def invalid(self, state: ev.Experiment) -> bool:
        evidence = state.get("evidence", {})
        # Sealed plans and decision digests cannot be silently re-keyed. A historical
        # physical ID in the training/monitoring sets would defeat the new exclusion.
        moved = self.identities.aliases
        if moved and state["domain"] == "tech":
            frozen_ids = (
                state["candidate"]["training_event_ids"],
                state["candidate"]["support_event_ids"],
                state["excluded_event_ids"],
                state.get("prior_events", {}),
                state["monitor_gains"],
                state.get("monitor_bounds", {}),
                (r["event_id"] for r in evidence.values()),
            )
            if any(event in moved for ids in frozen_ids for event in ids):
                return True
        return (
            bool(self.support.intersection(state["candidate"]["support_event_ids"]))
            or (
                state["status"] == "promoted"
                and (not evidence or not state["validation_labels"].keys() <= evidence.keys())
            )
            or bool(self.invalidated(state))
        )


def _revocations(
    t: Tx,
    now: datetime | None,
    excluded: set[str],
    states: list[ev.Experiment] | None = None,
    *,
    identities: event_identity.EventIndex | None = None,
) -> _Revocations:
    """即使 evolve 尚未运行，已撤销的训练、晋升与监测依据也不能授权签发。"""
    if identities is None:
        identities = event_identity.read(t, iso(now or datetime.max.replace(tzinfo=UTC)))
    labels, support, known = _calendar_reviews(t, now), set(), {}
    sql = """
        SELECT q.id,q.event_id,r.observed_at,x.created_at AS revoked_at
        FROM resolutions r JOIN questions q ON r.question_id=q.id
        LEFT JOIN exclusions x ON x.resolution_id=r.id
        WHERE q.cohort<>'replay' AND r.status='verified'
    """
    rows = t.all(sql + " AND r.verified_at<=?", [iso(now)]) if now else t.all(sql)
    for r in rows:
        event = identities.event(r["event_id"])
        when = instant(r["observed_at"])
        known[event] = min(when, known.get(event, when))
        if r["id"] in labels or (
            r["revoked_at"] and (now is None or instant(r["revoked_at"]) <= now)
        ):
            labels.add(r["id"])
            support.add(event)
    # 始终取原归因绑定的组。后来同事件的另一题或更新不能替换已登记的支持证据。
    issues = defaultdict(list)
    detail = "CAST(a.detail AS jsonb)" if getattr(t, "pg", False) else "a.detail"
    sql = f"""
        SELECT a.question_id,a.detail,a.created_at,q.event_id,q.cohort,z.id AS fid,z.frozen_at,
               f.created_at AS issued_at,f.strict_blind,f.probability,r.verified_at,r.outcome,r.status
        FROM attributions a JOIN questions q ON a.question_id=q.id
        LEFT JOIN freezes z ON z.id=({detail} ->> 'freeze_id') AND z.question_id=a.question_id
        LEFT JOIN forecasts f ON f.freeze_id=z.id AND f.question_id=q.id AND f.arm='official'
        LEFT JOIN resolutions r ON r.question_id=q.id
        WHERE q.cohort<>'replay'
    """
    # 登记后的新归因不是旧假说的支持证据。
    registered = max((instant(s["registered_at"]) for s in states or ()), default=now)
    through = min(now, registered) if now else registered
    rows = t.all(sql + " AND a.created_at<=?", [iso(through)]) if through else t.all(sql)
    for r in rows:
        attr = json.loads(r["detail"])
        if not attr.get("eligible"):
            continue
        qid, event, fid = r["question_id"], identities.event(r["event_id"]), r["fid"]
        if attr.get("event_id") not in (event, r["event_id"]):
            support.add(event)
            continue
        if not r["issued_at"] or r["issued_at"] != r["frozen_at"]:
            support.add(event)
            continue
        if (
            fid in excluded
            or not r["strict_blind"]
            or r["status"] != "verified"
            or not r["verified_at"]
            or r["verified_at"] > r["created_at"]
            or instant(attr["resolved_at"]) != instant(r["verified_at"])
            or r["outcome"] is None
            or (r["probability"] - r["outcome"]) ** 2 != attr["loss"]
        ):
            support.add(event)
        issues[event].append(
            _SupportIssue(
                qid,
                fid,
                r["cohort"],
                attr["cause"],
                instant(r["created_at"]),
                instant(r["issued_at"]),
            )
        )
    return _Revocations(labels, support, excluded, known, issues, identities=identities)


def _authorized(states: list[ev.Experiment], revoked: _Revocations) -> tuple[str, set[str]]:
    """只沿同领域、同队列连续有效的前任链授权签发和后台配对。"""
    active, enabled = "identity", set()
    for state in states:
        if state["status"] in ("retired", "rolled_back"):
            continue
        if state["incumbent"] != active or revoked.invalid(state):
            break
        enabled.add(state["experiment_id"])
        if state["status"] == "promoted":
            active = state["active_strategy"]
    return active, enabled


def _revoked_at(t: Tx, states: list[ev.Experiment], at: datetime) -> _Revocations:
    excluded, blind = _exclusions(t, at)
    return _revocations(t, at, excluded | blind, states)


def _check_cutoff(states: list[ev.Experiment], cutoff: datetime) -> None:
    check_utc(cutoff)
    for state in states:
        if state["promoted_at"] and (
            instant(state["promoted_at"]) > cutoff
            or (state["status"] == "rolled_back" and instant(state["last_at"]) > cutoff)
        ):
            raise ValueError("研究截止后策略已切换，请重新研究并冻结完整对照")


def active_strategy(
    t: Tx,
    domain: str,
    cohort: str,
    cutoff: datetime | None = None,
    *,
    as_of: datetime | None = None,
) -> str:
    """按依赖顺序检查真实前任，安全否决优先于登记时的策略。"""
    if domain not in DOMAINS or cohort not in COHORTS:
        raise ValueError("领域或队列无效")
    states = [s for s in _states(t) if _scope(s) == (domain, cohort)]
    if as_of is not None:
        _check_cutoff(states, as_of)
    if cutoff is not None:
        _check_cutoff(states, cutoff)
    live = [s for s in states if s["status"] == "promoted"]
    if not live:
        return "identity"
    # 默认读取本事务内全部已提交材料，不因研究截止较早而绕过后来的撤销。
    view = _load(t, as_of or datetime.max.replace(tzinfo=UTC), cohort)
    review = _review(t, view, states)
    return _authorized(live, review.revoked)[0]


def _monitor_suspensions(
    t: Tx, view: _Snapshot, states: list[ev.Experiment], revoked: _Revocations
) -> dict[str, datetime]:
    """找出每个失效后继首次影响本批正式签发的截面，不把补跑决策时间当成停用时间。"""

    def disabled(state: ev.Experiment, at: datetime) -> bool:
        # 补跑监测刚采纳的证据不能倒灌到先前已签发的授权链。
        recorded = [s for s in _states(t, at) if _scope(s) == _scope(state)]
        _, enabled = _authorized(recorded, _revoked_at(t, recorded, at))
        return state["experiment_id"] not in enabled

    suspended = {}
    for state in states:
        if (
            not state["promoted_at"]
            or state["incumbent"] == "identity"
            or not revoked.invalid(state)
        ):
            continue
        start = instant(state["promoted_at"])
        end = instant(state["last_at"]) if state["status"] == "rolled_back" else None
        checks = sorted(
            {
                at
                for f in view.forecasts
                if f.arm == "official" and f.probability is not None
                for at in (f.cutoff, f.issued_at)
                if start <= at and (end is None or at < end)
            }
        )
        # 只追加的撤销和更早暴露只能取消本次授权。二分避免逐签发扫描整份账本。
        index = bisect_left(checks, True, key=lambda at: disabled(state, at))
        if index < len(checks):
            suspended[state["experiment_id"]] = checks[index]
    return suspended


def _policy_at(
    states: list[ev.Experiment],
    scope: tuple[str, str],
    at: datetime,
    suspended: dict[str, datetime],
) -> str | None:
    """重放签发时有效的策略栈。之后的晋升和回退不能改变原对照。"""
    active = "identity"
    for state in states:
        if _scope(state) != scope or not state["promoted_at"] or instant(state["promoted_at"]) > at:
            continue
        if state["status"] == "rolled_back" and instant(state["last_at"]) <= at:
            continue
        if state["incumbent"] != active:
            return None
        if state["experiment_id"] in suspended and suspended[state["experiment_id"]] <= at:
            break
        active = state["strategy"]
    return active


def _matches_policy(
    state: ev.Experiment,
    pair: ev.ShadowPair,
    official: float,
    active: str | None,
    calibrated: tuple[str, float] | None,
    policy: str,
) -> bool:
    if active is None:
        return False
    expected = ev.predict_strategy(
        active,
        pair["probability"],
        domain=state["domain"],
        baseline=pair["baseline"],
        specialist=pair["specialist"],
    )
    if calibrated is not None and calibrated != (f"{active}@{policy}", expected):
        return False
    if pair["phase"] == "validation":
        return active == state["incumbent"] and official == expected == pair["incumbent_p"]
    if pair["phase"] != "monitor":
        return False
    if official == expected:
        return True
    # 无校准臂的旧影子监测可能保留原对照，或以十进制写入相邻浮点值。
    # 该兼容路径不适用于任何晋升、带校准收据的组或后继接管后的签发。
    return (
        active == state["strategy"]
        and calibrated is None
        and (official == pair["incumbent_p"] or math.nextafter(official, expected) == expected)
    )


def freeze_pairs(
    t: Tx,
    qid: str,
    freeze_id: str,
    issued_at: datetime,
    cutoff: datetime,
    raw: float,
    baseline: float,
    specialist: float,
) -> int:
    """必须复用正式冻结操作的同一 Tx，避免正式预测已提交而配对丢失。"""
    check_utc(issued_at)
    check_utc(cutoff)
    for p in (raw, baseline, specialist):
        check_number(p)
    row = t.one(
        """
        SELECT q.id,q.event_id,e.domain,q.cohort,q.deadline,q.adapter,q.rule_json,g.registered_at,g.protocol,g.plan,
               s.cutoff,s.decision,s.strict_blind,z.frozen_at,r.id AS resolved
        FROM freezes z JOIN questions q ON q.id=z.question_id
        JOIN registrations g ON g.question_id=q.id JOIN events e ON e.id=q.event_id
        JOIN research s ON s.id=z.research_id AND s.question_id=q.id
        LEFT JOIN resolutions r ON r.question_id=q.id
        WHERE q.id=? AND z.id=?
    """,
        [qid, freeze_id],
    )
    if (
        not row
        or row["decision"] != "forecast"
        or instant(row["cutoff"]) != cutoff
        or instant(row["frozen_at"]) != issued_at
        or cutoff > issued_at
        or issued_at >= instant(row["deadline"])
    ):
        raise ValueError("实验配对与题号、冻结组或真实冻结时刻不符")
    if not row["strict_blind"] or row["cohort"] == "replay":
        return 0
    if _registration_mismatch(t, row) or calendar_change(t, row, iso(issued_at)):
        raise ValueError("官方公告日历变化，暂停冻结严格对照")
    plan = json.loads(row["plan"])
    plan.pop("cohort_id", None)
    if dumps(plan) not in _allowed_plans() or row["protocol"] != plan["protocol"]:
        raise InvalidLedger("配对缺少已授权的冻结协议")
    excluded, blind = _exclusions(t)
    excluded |= blind
    if freeze_id in excluded:
        return 0
    q = Question(
        qid,
        row["event_id"],
        row["domain"],
        row["cohort"],
        instant(row["registered_at"]),
        instant(row["deadline"]),
    )
    values = {"raw": raw, "baseline": baseline, "specialist": specialist}
    arms = t.all(
        """SELECT arm,question_id,probability,strict_blind,created_at,cutoff,method
                   FROM forecasts WHERE freeze_id=? AND arm IN ('raw','baseline','specialist','official','calibrated')""",
        [freeze_id],
    )
    by_arm = {f["arm"]: f for f in arms}
    if len(arms) != len(by_arm) or not {*values, "official"} <= by_arm.keys():
        raise ValueError("冻结组缺少原始、基线、领域或正式预测，禁止生成配对")
    for f in arms:
        if (
            f["question_id"] != qid
            or (f["arm"] == "official" and f["method"] != plan["policy"])
            or (f["arm"] in values and values[f["arm"]] != f["probability"])
            or instant(f["created_at"]) != issued_at
            or instant(f["cutoff"]) != cutoff
        ):
            raise ValueError("配对输入必须逐项匹配冻结的原始概率、基准率和领域预测")
        if f["strict_blind"] != 1:
            return 0
    states = [s for s in _states(t) if _scope(s) == (q.domain, q.cohort)]
    if not states:
        return 0
    _check_cutoff(states, cutoff)
    revoked = _revocations(t, issued_at, excluded, states)
    q = replace(q, event_id=revoked.identities.event(q.event_id))
    active, enabled = _authorized(states, revoked)
    if cutoff < issued_at and any(
        s["status"] == "promoted" and s["experiment_id"] not in enabled for s in states
    ):
        if _authorized(states, _revoked_at(t, states, cutoff))[0] != active:
            return 0
    calibrated = by_arm.get("calibrated")
    added = 0
    for state in states:
        eid = state["experiment_id"]
        if eid not in enabled or not ev._meets_lead(
            issued_at, ev._lead(state), revoked.known.get(q.event_id)
        ):
            continue
        old = t.one(
            "SELECT pair_json FROM experiment_pairs WHERE experiment_id=? AND freeze_id=?",
            [eid, freeze_id],
        )
        if old:
            stored = json.loads(old["pair_json"])
            if (stored["probability"], stored["baseline"], stored["specialist"]) != (
                raw,
                baseline,
                specialist,
            ):
                raise ValueError("同组实验配对输入冲突")
            continue
        if row["resolved"]:
            raise ValueError("禁止在已揭晓题上补造实验配对")
        frozen = ev.shadow_pair(
            state,
            q,
            group_id=freeze_id,
            issued_at=issued_at,
            cutoff_at=cutoff,
            probability=raw,
            baseline=baseline,
            specialist=specialist,
        )
        if frozen is not None and _matches_policy(
            state,
            frozen,
            by_arm["official"]["probability"],
            active,
            (calibrated["method"], calibrated["probability"]) if calibrated else None,
            plan["policy"],
        ):
            added += t.insert(
                "experiment_pairs",
                id=key("pair", eid, freeze_id),
                experiment_id=eid,
                question_id=qid,
                freeze_id=freeze_id,
                # Keep the original event for receipt validation. Only the read model clusters it.
                pair_json=dumps({**frozen, "event_id": row["event_id"]}),
                created_at=iso(issued_at),
            )
    return added


def _alert(
    t: Tx,
    counts: dict,
    stamp: str,
    title: str,
    detail: str,
    token: str,
    *,
    qid: str | None = None,
    level: str = "warning",
) -> None:
    counts["alerts"] += t.insert(
        "alerts",
        ignore=True,
        id=key("science_alert", title, token),
        level=level,
        title=title,
        detail=detail,
        question_id=qid,
        created_at=stamp,
    )


def _save(t: Tx, state: ev.Experiment, counts: dict, previous: ev.Experiment | None = None) -> None:
    if previous and previous["digest"] == state["digest"]:
        return
    eid = state["experiment_id"]
    stamp = iso(state["last_at"])
    status = state["status"]
    if not previous:
        t.insert(
            "experiments",
            id=eid,
            hypothesis=state["hypothesis"],
            strategy=state["strategy"],
            plan=dumps(state),
            registered_at=stamp,
        )
    sequence = t.scalar("SELECT COUNT(*) FROM decisions WHERE experiment_id=?", [eid])
    decision = f"science_{sequence:012d}_" + key("decision", eid, state["digest"])
    t.insert(
        "decisions",
        id=decision,
        experiment_id=eid,
        status=status,
        reason=state["reason"],
        stats=dumps({**state["stats"], "state": state}),
        created_at=stamp,
    )
    counts["decisions"] += 1
    if state["stats"].get("best_case_upper") is not None:
        _alert(t, counts, stamp, "实验监测缺少同期配对", state["reason"], decision)
    if previous and status == previous["status"]:
        return
    counts[status] += 1
    lesson = {
        "registered": "candidate",
        "promoted": "validated",
        "retired": "retired",
        "rolled_back": "revoked",
    }.get(status)
    if lesson:
        t.insert(
            "lessons",
            id=key("lesson", decision),
            experiment_id=eid,
            decision_id=decision,
            title=state["hypothesis"],
            status=lesson,
            created_at=stamp,
        )
        counts["lessons"] += 1
    if status in ("promoted", "rolled_back", "retired"):
        title = {"promoted": "策略晋升", "rolled_back": "策略已回退", "retired": "实验已淘汰"}[
            status
        ]
        _alert(
            t,
            counts,
            stamp,
            title,
            f"{state['cohort']} / {state['domain']} / {state['strategy']}，{state['reason']}",
            decision,
            level="error" if status == "rolled_back" else "info",
        )


def _short_lead(view: _Snapshot, q: Question) -> bool:
    """A verified event was already too close at registration for the policy experiment."""
    plan = view.protocol(q.question_id)
    minimum = timedelta(days=int(plan["horizon"][:-1]))
    return q.registered_at + minimum > min(
        q.deadline, view.prior_events.get(q.event_id, q.deadline)
    )


def _valid_support(view: _Snapshot, qid: str, official: Forecast | None, lead: timedelta) -> bool:
    q = view.questions.get(qid)
    return bool(
        q
        and q.verified
        and official
        and official.question_id == qid
        and official.eligible
        and official.blind
        and q.registered_at <= official.cutoff
        and q.deadline > q.closes_at - lead
        and q.on_time(official.issued_at, lead, view.prior_events.get(q.event_id))
    )


def _current_failure(group: dict[str, Forecast], incumbent: str, boundary: datetime | None) -> bool:
    """按原签发认定失误归属。迟到的核验不能把前一任的失误转给现役。"""
    official = group.get("official")
    if not official or (
        boundary is not None and (official.cutoff < boundary or official.issued_at <= boundary)
    ):
        return False
    calibrated = group.get("calibrated")
    # 旧版无校准收据的组仍受签发时段约束。有收据则必须指向同一正式签发和策略。
    return calibrated is None or (
        calibrated.eligible
        and calibrated.blind
        and calibrated.question_id == official.question_id
        and calibrated.issued_at == official.issued_at
        and calibrated.cutoff == official.cutoff
        and calibrated.method_version == f"{incumbent}@{official.method_version}"
        and calibrated.probability == official.probability
    )


def _attributes(
    t: Tx, view: _Snapshot, counts: dict, groups: dict[str, dict[str, Forecast]]
) -> list[ev.Attribution]:
    """一题一份。归因只读取该次同信息截面的正式结果和对照。"""
    stamp = iso(view.now)
    for qid, reason in view.disputed.items():
        _alert(t, counts, stamp, "核验标签已隔离", reason, qid, qid=qid)
    existing = {
        a["question_id"]: json.loads(a["detail"])
        for a in t.all("SELECT question_id,detail FROM attributions ORDER BY created_at,id")
    }
    if existing and not groups:
        groups = view.groups()
    own = defaultdict(list)
    for group in groups.values():
        f = group.get("official")
        if f and f.probability is not None:
            own[f.question_id].append(f)
    observed = []
    for qid, q in sorted(view.questions.items()):
        if not q.verified:
            # 撤销只取消支持资格。保留已看过结果的事件用于样本外排除，不写新归因。
            if q.resolved_at is not None and q.event_id in view.prior_events:
                observed.append(ev.attribute_error(q, None, resolution_error=True))
            continue
        plan = view.protocol(qid)
        lead = timedelta(days=int(plan["horizon"][:-1]))
        public = view.prior_events.get(q.event_id)
        if qid in existing:
            previous = existing[qid]
            fid = previous.get("freeze_id")
            physical, _ = view.identities.original(q)
            # Old non-training records may have only a cause and eligibility
            # flag. Preserve the observed event for leakage checks. Missing
            # identity must never become positive support by reconstruction.
            if previous.get("event_id") not in (physical, q.event_id):
                prior = ev.attribute_error(q, None)
                observed.append({**prior, "eligible": False})
                continue
            if not _valid_support(view, qid, groups.get(fid, {}).get("official"), lead):
                previous = {**previous, "eligible": False}
            observed.append({**previous, "event_id": q.event_id})
            continue
        answers = [
            f for f in own[qid] if q.registered_at <= f.cutoff and f.issued_at <= q.closes_at - lead
        ]
        selected = select_answer(answers, strict=True, version=plan["policy"]) or select_answer(
            answers, strict=False, version=plan["policy"]
        )
        if _short_lead(view, q):
            # 短期核验也保留真实签发凭据。若登记日历根本没有七天截面，
            # 只作追溯，不把这次签发作为策略训练或验证样本。
            receipt = selected or select_answer(
                (f for f in own[qid] if q.registered_at <= f.cutoff and f.issued_at < q.closes_at),
                strict=False,
                version=plan["policy"],
            )
            result = {
                **ev.attribute_error(q, None),
                "cause": "insufficient_lead",
                "detail": "登记时至结果首次可知或停止出报的间隔短于策略所需提前量，不作训练归因",
                "horizon": plan["horizon"],
                **({"freeze_id": receipt.group_id} if receipt else {}),
            }
        elif selected and selected.eligible:
            study = view.studies[selected.group_id]

            def comparator(arm: str) -> float | None:
                ref = groups[selected.group_id].get(arm)
                if (
                    ref
                    and (ref.blind or not selected.blind)
                    and ref.eligible
                    and ref.cutoff == selected.cutoff
                    and ref.issued_at == selected.issued_at
                    and ref.question_id == qid
                ):
                    return ref.probability
                return None

            if not ev._meets_lead(selected.issued_at, lead, public):
                result = {
                    **ev.attribute_error(q, None),
                    "cause": "insufficient_lead",
                    "detail": "所选正式签发距同事件首次可知时刻不足登记提前量，不作训练归因",
                    "horizon": plan["horizon"],
                }
            elif q.deadline <= q.closes_at - lead or not q.on_time(selected.issued_at, lead):
                result = ev.attribute_error(q, None)
            else:
                result = ev.attribute_error(
                    q,
                    selected.probability,
                    baseline=comparator("baseline"),
                    raw=comparator("raw"),
                    specialist=comparator("specialist"),
                    cutoff_at=selected.cutoff,
                    evidence_count=study["n"] or 0,
                    latest_evidence_at=instant(study["latest"]) if study["latest"] else None,
                )
            result = {
                **result,
                "freeze_id": selected.group_id,
                "eligible": selected.blind and result["eligible"],
            }
        elif answers:
            invalid = selected or max(answers, key=lambda f: (f.issued_at, f.group_id))
            study = view.studies[invalid.group_id]
            result = ev.attribute_error(
                q,
                invalid.probability,
                source_error=True,
                cutoff_at=invalid.cutoff if invalid.issued_at < q.deadline else invalid.issued_at,
                latest_evidence_at=instant(study["latest"]) if study["latest"] else None,
            )
            result = {**result, "freeze_id": invalid.group_id}
        else:
            result = ev.attribute_error(q, None)
        t.insert(
            "attributions",
            id=key("attr", PROTOCOL, qid),
            question_id=qid,
            cause=result["cause"],
            detail=dumps({**result, "event_id": view.identities.original(q)[0]}),
            created_at=stamp,
        )
        counts["attributions"] += 1
        if result["cause"] in ("time_leakage", "source_error"):
            _alert(t, counts, stamp, "预测资格异常", result["detail"], qid, qid=qid)
        observed.append(result)
    return observed


def _frozen_pairs(
    t: Tx,
    groups: dict[str, dict[str, Forecast]],
    view: _Snapshot,
    states: list[ev.Experiment],
    revoked: _Revocations,
) -> tuple[dict[str, list[ev.ShadowPair]], set[str]]:
    pairs = defaultdict(list)
    latest = {}
    invalid_trials = set()
    by_id = {s["experiment_id"]: s for s in states if s["status"] not in ("retired", "rolled_back")}
    suspended = _monitor_suspensions(t, view, states, revoked)
    for row in t.all(
        "SELECT * FROM experiment_pairs WHERE created_at<=? ORDER BY created_at,freeze_id",
        [iso(view.now)],
    ):
        eid, qid, fid = row["experiment_id"], row["question_id"], row["freeze_id"]
        if eid not in by_id:
            continue
        if fid in view.excluded_freezes or fid in view.blind_exclusions:
            invalid_trials.add(eid)
            continue
        frozen = json.loads(row["pair_json"])
        question = view.questions.get(qid)
        if (
            not question
            or frozen["event_id"] != view.identities.original(question)[0]
            or frozen["question_id"] != row["question_id"]
            or frozen["group_id"] != fid
            or frozen["experiment_id"] != row["experiment_id"]
            or iso(frozen["issued_at"]) != row["created_at"]
            or frozen["isolated"]
        ):
            raise InvalidLedger("实验配对与不可变冻结记录不一致")
        if frozen["event_id"] != question.event_id:
            if question.event_id in by_id[eid]["candidate"]["training_event_ids"]:
                # A historical alias was counted as validation despite its training sibling.
                revoked.broken.setdefault(eid, set()).add(qid)
                continue
            frozen = {**frozen, "event_id": question.event_id}
        group = groups.get(fid, {})
        expected = {
            "raw": frozen["probability"],
            "baseline": frozen["baseline"],
            "specialist": frozen["specialist"],
        }
        arms = [*expected, "official"]
        if "calibrated" in group:
            arms.append("calibrated")
        if not all(
            arm in group
            and group[arm].eligible
            and group[arm].blind
            and group[arm].question_id == row["question_id"]
            and group[arm].cutoff == instant(frozen["cutoff_at"])
            and group[arm].issued_at == instant(frozen["issued_at"])
            for arm in arms
        ):
            invalid_trials.add(eid)
            continue
        if any(group[arm].probability != p for arm, p in expected.items()):
            invalid_trials.add(eid)
            continue
        state = by_id[eid]
        calibrated = group.get("calibrated")
        stops = suspended if frozen["phase"] == "monitor" else {}
        active = _policy_at(states, _scope(state), instant(frozen["issued_at"]), stops)
        if active != _policy_at(
            states, _scope(state), instant(frozen["cutoff_at"]), stops
        ) or not _matches_policy(
            state,
            frozen,
            group["official"].probability,
            active,
            (calibrated.method_version, calibrated.probability) if calibrated else None,
            view.protocol(qid)["policy"],
        ):
            invalid_trials.add(eid)
            continue
        latest[eid, qid] = fid
        pairs[eid].append(frozen)
    # 从正式签发流独立重建应有的配对。整轮漏写或撤销不能使实验倒退到旧的高分版本。
    official = defaultdict(list)
    for f in view.forecasts:
        if f.arm == "official" and f.probability is not None:
            official[f.question_id].append(f)
    leads = {s["experiment_id"]: timedelta(days=int(s["horizon"][:-1])) for s in states}
    blocked = set()
    for (eid, qid), fid in latest.items():
        q = view.questions[qid]
        target = select_answer(
            (
                f
                for f in official[qid]
                if q.registered_at <= f.cutoff and f.issued_at <= q.closes_at - leads[eid]
            ),
            strict=True,
            version=view.protocol(qid)["policy"],
        )
        if not target or target.group_id != fid or not target.eligible:
            invalid_trials.add(eid)
            blocked.add((eid, qid))
    for eid, rows in pairs.items():
        pairs[eid] = [r for r in rows if (eid, r["question_id"]) not in blocked]
    return pairs, invalid_trials


def _stop(
    state: ev.Experiment, now: datetime, reason: str, invalidated: list[str] | None = None
) -> ev.Experiment:
    """上游撤销授权依据时仅能关闭或回退，不能在这里赋予晋升资格。"""
    current = {
        **state,
        "history": state["history"].copy(),
        "last_at": now.isoformat(),
        "monitor_gains": {},
        "monitor_bounds": {},
    }
    status = "rolled_back" if state["status"] == "promoted" else "retired"
    stats = {"safety_stop": True}
    if invalidated:
        stats["invalidated_question_ids"] = invalidated
    ev._record(current, status, now, reason, stats)
    return ev._seal(current)


@dataclass(slots=True)
class _Review:
    view: _Snapshot
    revoked: _Revocations
    pairs: dict[str, list[ev.ShadowPair]]
    invalid_trials: set[str]

    def advance(self, state: ev.Experiment) -> ev.Experiment:
        eid, now = state["experiment_id"], self.view.now
        testing = state["status"] != "promoted"
        if self.revoked.invalid(state) or (testing and eid in self.invalid_trials):
            return _stop(
                state,
                now,
                "候选、验证或监测依据已撤销，停止本轮实验",
                self.revoked.invalidated(state),
            )
        if testing:
            # 只能按登记时已排除的非支持事件豁免，不能事后从验证分母中删题。
            candidate = state["candidate"]
            training_only = set(candidate["training_event_ids"]) - set(
                candidate["support_event_ids"]
            )
            for qid in self.view.disputed:
                q = self.view.questions[qid]
                if (
                    (q.domain, q.cohort) == _scope(state)
                    and q.event_id not in training_only
                    and instant(state["registered_at"]) <= q.registered_at
                    and q.closes_at <= instant(state["test_at"])
                ):
                    return _stop(state, now, "样本外核验结果被隔离，禁止晋升")
        current = ev.advance_experiment(
            state, self.pairs[eid], self.view.questions.values(), as_of=now, complete_ledger=True
        )
        if testing and current["status"] == "promoted":
            if self.revoked.invalid(current):
                return _stop(
                    state, now, "检验后资格失效，禁止晋升", self.revoked.invalidated(current)
                )
            if self.view.safeguards:
                barriers = governance.veto(
                    current["stats"].get("timing_sensitivity", {}), state["min_gain"]
                )
                if barriers:
                    return _stop(state, now, "部署审查未通过。" + "。".join(barriers))
        return current


def _legacy_snapshot(state, view, pairs) -> set[str]:
    """Recognize a sealed validation snapshot made from the physical spelling.

    Only an exact replay of the old digest can explain a change of identity.
    Leave unrelated inconsistencies to the normal experiment integrity checks.
    """
    digest = state.get("validation_snapshot")
    if not digest or not view.identities.originals or state["status"] == "promoted":
        return set()
    at = instant(state["last_at"])
    start, end = instant(state["registered_at"]), instant(state["test_at"])
    excluded = set(state["excluded_event_ids"])
    physical, moved = [], set()
    for q in view.questions.values():
        if q.registered_at > at:
            continue
        original, _ = view.identities.original(q)
        raw = replace(q, event_id=original) if original != q.event_id else q
        if ev._scope(state, raw, start, end, excluded):
            physical.append(raw)
            if raw is not q:
                moved.add(q.question_id)
    if not moved:
        return set()
    groups = defaultdict(list)
    for pair in pairs:
        qid = pair["question_id"]
        if qid in moved:
            pair = {**pair, "event_id": view.identities.originals[qid][0]}
        groups[qid].append(pair)
    return moved if ev._snapshot(physical, groups, at) == digest else set()


def _review(t: Tx, view: _Snapshot, states: list[ev.Experiment]) -> _Review:
    """同一事务、同一核验截止重读冻结组和正式臂，读取授权与演化共用撤销判定。"""
    forecasts = view.groups()
    revoked = _revocations(
        t, view.now, view.experiment_exclusions, states, identities=view.identities
    )
    revoked.support.update(view.questions[qid].event_id for qid in view.disputed)
    pairs, invalid_trials = _frozen_pairs(t, forecasts, view, states, revoked)
    for state in states:
        if (
            state["status"] in ("rolled_back", "retired")
            or instant(state["registered_at"]) > view.now
        ):
            continue
        eid = state["experiment_id"]
        if moved := _legacy_snapshot(state, view, pairs[eid]):
            revoked.broken.setdefault(eid, set()).update(moved)
        candidate = state["candidate"]
        support = set(candidate["support_event_ids"])
        attached = set()
        for event in support:
            for issue in revoked.support_issues.get(event, ()):
                if not issue.belongs_to(state):
                    continue
                attached.add(event)
                official = forecasts.get(issue.group_id, {}).get("official")
                if not _valid_support(view, issue.question_id, official, ev._lead(state)):
                    revoked.broken.setdefault(eid, set()).add(issue.question_id)
        # 账本内的支持、验证和监测是一整份证据，不能把缺失的批次当作未重送的内存增量。
        linked = (
            eid == _experiment_key(_scope(state), state["trial_index"], candidate)
            or bool(attached)
            or bool(state["validation_labels"].keys() & view.questions.keys())
        )
        if linked:
            revoked.support.update(support - attached)
        if state["status"] != "promoted":
            continue
        groups = defaultdict(list)
        for pair in pairs[eid]:
            groups[pair["question_id"]].append(pair)
        # 读授权时重核可追溯的已用批次。演化始终要求完整账本。
        if state.get("evidence"):
            invalid = ev._invalidated(state, view.questions, groups, revoked.known, linked)
            if invalid:
                revoked.broken.setdefault(eid, set()).update(invalid)
    return _Review(view, revoked, pairs, invalid_trials)


def _advance_windows(
    t: Tx, state: ev.Experiment, states: list[ev.Experiment], latest: _Review
) -> ev.Experiment:
    """按当时材料检查漏跑窗口，所有新决策只在真正执行的这一刻追加。"""
    if state["status"] != "promoted":
        return latest.advance(state)
    now = latest.view.now
    current = state
    for right in ev._look_ends(state, now):
        if right == now:
            break
        historical = _review(t, _load(t, right), states)
        current = historical.advance(current)
        if current["status"] == "rolled_back":
            break
    if current["status"] == "promoted":
        current = latest.advance(current)
    if current["look"] != state["look"] or current["status"] != state["status"]:
        for decision in current["history"][len(state["history"]) :]:
            decision["at"] = now.isoformat()
        current["last_at"] = now.isoformat()
        ev._seal(current)
    return current


def evolve(db: Ledger) -> dict:
    """序列化同一轮归因、决策和登记。每个领域和队列最多一项挑战者，现役继续监测。"""
    counts = dict.fromkeys(
        (
            "attributions",
            "registered",
            "testing",
            "promoted",
            "retired",
            "rolled_back",
            "decisions",
            "lessons",
            "alerts",
        ),
        0,
    )
    with db.tx(write=True) as t:
        now = instant(db.now())
        view = _load(t, now)
        groups = view.groups()
        attributes = _attributes(t, view, counts, groups)
        states = _states(t)
        review = _review(t, view, states)
        active = defaultdict(lambda: "identity")
        pending = set()
        used = defaultdict(set)
        boundary = {}
        for state in states:
            scope = _scope(state)
            current = state
            if state["status"] not in ("retired", "rolled_back"):
                if active[scope] != state["incumbent"]:
                    current = _stop(state, now, "现役对照已回退，依赖该对照的实验同时失效")
                else:
                    current = _advance_windows(t, state, states, review)
                if current["status"] == "registered" and current["stats"].get("eligible") == 0:
                    current = state
                _save(t, current, counts, state)
            if current["status"] == "promoted":
                active[scope] = current["active_strategy"]
                used[scope].add(active[scope])
            if current["status"] in ("registered", "testing"):
                pending.add(scope)
            else:
                mark = instant(
                    current["promoted_at"]
                    if current["status"] == "promoted"
                    else current["last_at"]
                )
                boundary[scope] = max(mark, boundary.get(scope, mark))

        # 8k+2 留给新策略实验。已登记的偶数编号保持不变。
        index = max([0, *(s["trial_index"] for s in states)])
        scopes = sorted({(a["domain"], a["cohort"]) for a in attributes if a["eligible"]})
        for scope in scopes:
            if scope in pending:
                continue
            selected = [
                {
                    **a,
                    "eligible": a["eligible"]
                    and (a["domain"], a["cohort"]) == scope
                    and a["event_id"] not in review.revoked.support
                    and (scope not in boundary or instant(a["resolved_at"]) > boundary[scope])
                    and _current_failure(
                        groups.get(a.get("freeze_id"), {}), active[scope], boundary.get(scope)
                    ),
                }
                for a in attributes
                if instant(a["resolved_at"]) < now
            ]
            candidate = next(
                (c for c in ev.propose_candidates(selected) if c["strategy"] not in used[scope]),
                None,
            )
            if candidate is None:
                continue
            index = 8 * ((index + 6) // 8) + 2
            state = ev.register_experiment(
                candidate,
                experiment_id=_experiment_key(scope, index, candidate),
                registered_at=now,
                test_at=now + timedelta(days=PLAN["test_days"]),
                trial_index=index,
                cohort=scope[1],
                incumbent=active[scope],
                min_events=PLAN["min_events"],
                min_gain=PLAN["min_gain"],
                horizon=PLAN["horizon"],
            )
            _save(t, state, counts)
    return counts


def _pending_market(t: Tx, view: _Snapshot) -> dict:
    """Describe receipts across open questions, without assigning a scoring horizon."""
    from .market import KALSHI, contract

    pending = {
        qid
        for qid, question in view.questions.items()
        if question.registered_at <= view.now
        and not question.verified
        and qid not in view.voided
        and qid not in view.disputed
    }
    targets = {}
    matches = {}
    for f in view.forecasts:
        qid = f.question_id
        if (
            f.arm != "market"
            or qid not in pending
            or not f.eligible
            or f.group_id in view.blind_exclusions
            or not view.questions[qid].registered_at <= f.issued_at <= view.now
            or f.issued_at >= view.questions[qid].closes_at
        ):
            continue
        study = view.studies[f.group_id]
        if not study["quote_checked"] or study["provider"] != "Kalshi":
            continue
        if qid not in targets:
            raw = t.scalar("SELECT rule_json FROM questions WHERE id=?", [qid])
            if sha(raw.encode()) != view.rule_hashes[qid]:
                raise InvalidLedger("同题报价的登记规则不匹配")
            targets[qid] = contract(Rule.model_validate_json(raw))
        ticker = targets[qid]
        if (
            ticker
            and study["contract"] == ticker
            and study["quote_url"] == KALSHI + ticker
            and json.loads(study["quote_metadata"]).get("signature") == study["quote_snapshot"]
        ):
            matches[qid] = max(matches.get(qid, ""), study["read_at"])
    latest = None
    if matches:
        qid = max(matches, key=lambda q: (matches[q], q))
        latest = dict(question_id=qid, read_at=matches[qid], contract=targets[qid])
    return dict(
        pending=len(pending),
        with_receipt=len(matches),
        registered=len(
            (matches.keys() & view.market_windows.keys()) - view.exposed_at_registration
        ),
        latest=latest,
    )


def dashboard(db: Ledger, cohort: str = "autonomous", horizon: str = "first") -> dict:
    """同一快照内提取看板数据。非正式比较一律保留探索性标记。"""
    _validate_selection(cohort, horizon, "official", "baseline", True)
    with db.tx() as t:
        stamp = db.now()
        view = _report_view(t, instant(stamp), cohort)
        pending_market = _pending_market(t, view)
        contrasts = challengers = leads = delivery = None
        if cohort == "benchmark":
            from . import checkpoints, delivery_weeks, shadow
            from .ablations import snapshot

            leads = checkpoints.overview(t, view, horizon)
            try:
                delivery = delivery_weeks.overview(t, stamp)
            except (InvalidLedger, ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
                delivery = {"error": type(exc).__name__, "official": False, "can_claim": False}
            try:
                challengers = shadow.snapshot(t, view.now, view)
            except (InvalidLedger, ValueError, KeyError, TypeError, RuntimeError, OSError) as exc:
                challengers = {"error": type(exc).__name__, "official": False, "methods": []}
            try:
                contrasts = snapshot(t, view.now, view)
            except (InvalidLedger, ValueError, KeyError, TypeError, RuntimeError) as exc:
                contrasts = {"error": type(exc).__name__, "official": False, "methods": []}
        states = [s for s in _states(t, view.now) if s["cohort"] == cohort]
        updated = {
            d["experiment_id"]: d["at"]
            for d in t.all(
                """SELECT experiment_id,MAX(created_at) AS at FROM decisions
                   WHERE created_at<=? GROUP BY experiment_id""",
                [stamp],
            )
        }
        experiment_ids = {s["experiment_id"] for s in states}
        suspended = set()
        if states:
            review = _review(t, view, states)
            for domain in {s["domain"] for s in states}:
                scoped = [s for s in states if s["domain"] == domain]
                _, enabled = _authorized(scoped, review.revoked)
                suspended.update(
                    s["experiment_id"]
                    for s in scoped
                    if s["status"] in ("registered", "testing", "promoted")
                    and (
                        s["experiment_id"] not in enabled
                        or (
                            s["status"] != "promoted"
                            and s["experiment_id"] in review.invalid_trials
                        )
                    )
                )
        lessons = {}
        for row in t.all(
            """SELECT experiment_id,title,status,created_at FROM lessons
               WHERE created_at<=? ORDER BY created_at DESC,decision_id DESC""",
            [stamp],
        ):
            eid = row.pop("experiment_id")
            if eid in experiment_ids and eid not in suspended:
                lessons.setdefault(eid, row)
        ignored = view.excluded_freezes if cohort == "user" else view.experiment_exclusions
        errors = Counter()
        attribution = dict(horizon=PLAN["horizon"], insufficient_lead=0, legacy_missing_labels=0)
        for row in t.all(
            "SELECT question_id,cause,detail FROM attributions WHERE created_at<=?", [stamp]
        ):
            q = view.questions.get(row["question_id"])
            if not q or not q.verified or json.loads(row["detail"]).get("freeze_id") in ignored:
                continue
            # Older releases classified short operational checks as data_missing.
            # Keep the original append-only diagnostic and explain it in this view.
            if row["cause"] == "insufficient_lead" or (
                row["cause"] == "data_missing" and _short_lead(view, q)
            ):
                attribution["insufficient_lead"] += 1
                attribution["legacy_missing_labels"] += int(row["cause"] == "data_missing")
                continue
            if row["cause"] not in ("ok", "pending"):
                errors[row["cause"]] += 1
    experiments = []
    for state in reversed(states):
        disabled = state["experiment_id"] in suspended
        stats = {} if disabled else state["stats"]
        experiments.append(
            dict(
                id=state["experiment_id"],
                hypothesis=state["hypothesis"],
                strategy=state["strategy"],
                status=state["status"],
                suspended=disabled,
                n=stats.get("events", 0),
                delta=stats.get("gain"),
                reason="依据已失效，暂停使用，等待演化轮记录决策" if disabled else state["reason"],
                created_at=iso(state["registered_at"]),
                updated_at=updated[state["experiment_id"]],
            )
        )
    # 用户问题允许自由文本研究，按实际服务显示；它永远没有独立优势声明资格。
    strict = cohort != "user"
    report_ = _assess(view, cohort, horizon, "baseline", strict, "official")
    primary = report_["primary"]
    service = primary["service"]
    comparisons = []
    for reference in ARMS:
        if reference == "official":
            continue
        other = (
            report_
            if reference == "baseline"
            else _assess(view, cohort, horizon, reference, strict, "official")
        )
        actual = other["test_kind"] == "independent"
        paired = other["primary"]["paired" if actual else "service_paired"]
        comparisons.append(
            dict(
                arm=reference,
                n=paired["n"],
                brier=paired["reference_brier"],
                service_brier=paired["brier"],
                plan_id=other["plan"]["plan_id"],
                source_selection=other.get("reference_audit", {}).get(
                    "source_selection", other["selection"]
                ),
                question_ids=[
                    r["question_id"]
                    for r in other["primary_rows"]
                    if r["ref"] is not None and (not actual or r["status"] == "answered")
                ],
                denominator=other["primary"]["service"]["n"],
                coverage=paired["n"] / other["primary"]["service"]["n"]
                if other["primary"]["service"]["n"]
                else None,
                selection=other["selection"],
                scope=other.get("reference_audit", {}).get("scope"),
                test_kind=other["test_kind"],
                delta=paired["gain"],
                ci=paired["ci"] or [None, None],
                events=paired["events"],
                can_claim=other["can_claim"],
                can_claim_market=other["can_claim_market"],
                **({"quote_audit": other["quote_audit"]} if reference in _MARKET else {}),
            )
        )
    return dict(
        metrics=dict(
            selection=report_["selection"],
            checkpoints=leads,
            pending_market=pending_market,
            plan_id=report_["plan"]["plan_id"],
            n=service["n"],
            events=len({r["event_id"] for r in report_["primary_rows"]}),
            brier=service["brier"],
            log_loss=service["log_loss"],
            reliability=service["reliability"],
            resolution=service["resolution"],
            cost_per_question=primary["cost_per_question"],
            answered_brier=primary["answered"]["brier"],
            answered_log_loss=primary["answered"]["log_loss"],
            unanswered_fallback=report_["plan"]["fallback"],
            annual=[
                dict(
                    id=r["cohort_id"],
                    selection=r["selection"],
                    test_kind=r["test_kind"],
                    enrolled=len(r["plan"]["question_ids"]),
                    eligible=r["primary"]["eligible"],
                    test_at=r["plan"]["test_at"],
                    n=r["primary"]["service"]["n"],
                    pending=r["primary"]["pending"],
                    answered=r["primary"]["answered"]["n"],
                    service_brier=r["primary"]["service"]["brier"],
                    actual_brier=r["primary"]["answered"]["brier"],
                    coverage=r["primary"]["coverage"],
                    required_events=r["plan"]["min_events"],
                    min_gain=r["plan"]["min_gain"],
                    min_coverage=r["plan"]["min_coverage"],
                    can_claim=r["can_claim"],
                )
                for r in report_["annual"]
            ],
            coverage=primary["coverage"],
            refusal_rate=primary["refusal_rate"],
            skill=primary["service_paired"]["brier_skill"],
            bins=[
                dict(predicted=b["mean_p"], observed=b["observed"], n=b["n"])
                for b in service["calibration"]
            ],
            comparisons=comparisons,
            by_domain=[
                dict(
                    domain=k,
                    n=v["service"]["n"],
                    brier=v["service"]["brier"],
                    answered=v["answered"]["n"],
                    answered_brier=v["answered"]["brier"],
                    coverage=v["coverage"],
                    substituted=v["substituted"],
                    refused=v["refused"],
                    missing=v["missing"],
                    disqualified=v["disqualified"],
                )
                for k, v in report_["domains"].items()
            ],
            by_horizon=[
                dict(horizon=k, n=v["service"]["n"], brier=v["service"]["brier"])
                for k, v in report_["horizons"].items()
            ],
            answered=primary["answered"]["n"],
            refused=primary["refused"],
            missing=primary["missing"],
            disqualified=primary["disqualified"],
            substituted=primary["substituted"],
            excluded_freezes=report_["excluded_freezes"],
            blind_exclusions=report_["blind_exclusions"],
            pending=primary["pending"],
            research=report_["research"],
            strict_blind=strict,
            refusals=report_["refusals"],
            can_claim=report_["can_claim"],
            reasons=report_["reasons"],
        ),
        ablations=contrasts,
        challengers=challengers,
        delivery=delivery,
        attribution=attribution,
        experiments=experiments,
        lessons=list(lessons.values()),
        errors=[dict(cause=cause, n=n) for cause, n in sorted(errors.items())],
    )
