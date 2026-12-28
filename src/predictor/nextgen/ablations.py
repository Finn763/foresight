"""Pre-registered local-only research contrasts. No live retrieval, odds, promotion or voting."""

from __future__ import annotations

import json
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta

from . import event_identity, local
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .jobs import enqueue
from .metrics import clustered_test, score
from .models import ModelError, ResearchClient

ID = "research-design-1"
METHODS = {
    "sources": "去掉补充原始资料",
    "examples": "去掉正反例",
    "prior": "隐藏历史基准率摘要",
    "memory": "去掉先前假设和相似案例",
}
PLAN = dict(
    id=ID,
    cohort="benchmark",
    test_days=365,
    min_lead_days=7,
    window_minutes=20,
    methods=list(METHODS),
    assignment="event hash mod 4, first eligible study per event",
    maximum_daily_events=4,
    clock="first eligible signed group, 20 minute cutoff freshness",
    metric="Brier of reduced context minus Brier of full research",
    fallback=0.5,
    min_gain=0.015,
    alpha_per_method=0.05 / len(METHODS),
    prompt="research-1.3",
    scope="first assigned question per event, one local synthesis, no correction calls",
    provider="local",
    model=local.MODEL,
    model_sha256=local.MODEL_SHA,
    estimand="same local model, final synthesis only, subset actually using component",
    excluded="market-linked, prior-known, nonblind, disputed, expired or operational windows",
    outcome="diagnostic only, never authorizes a switch or enters official scores",
)

_LEAD = timedelta(days=PLAN["min_lead_days"])
_FRESH = timedelta(minutes=PLAN["window_minutes"])
_DURATION = timedelta(days=PLAN["test_days"])
_FULL_METHODS = (PLAN["prompt"], f"conditional-scenarios/{PLAN['model']}@{PLAN['prompt']}")


@contextmanager
def isolated(t: Tx, stage: str, subject: str, stamp: str, *, protocol: str = ID):
    """An auxiliary contrast must never cancel registration, scheduling or a live forecast."""
    t.execute("SAVEPOINT diagnostic")
    try:
        yield
    except Exception as error:
        t.execute("ROLLBACK TO SAVEPOINT diagnostic")
        # A provider response or a database exception can contain private material.
        t.insert(
            "artifacts",
            id=key("research_error", protocol, stage, subject),
            kind="research_error",
            detail=dumps(
                dict(plan=protocol, stage=stage, subject=subject, error=type(error).__name__)
            ),
            created_at=stamp,
            ignore=True,
        )
    finally:
        t.execute("RELEASE SAVEPOINT diagnostic")


def register(t: Tx, now: str):
    t.insert(
        "artifacts",
        id=ID,
        kind="research_protocol",
        detail=dumps(PLAN),
        created_at=now,
        ignore=True,
    )
    return _plan(t, now)


def _plan(t: Tx, at: str):
    row = t.one("SELECT * FROM artifacts WHERE id=? AND created_at<=?", [ID, at])
    if row and (row["kind"] != "research_protocol" or row["detail"] != dumps(PLAN)):
        raise InvalidLedger("研究对照预登记与实现不符")
    return row


def _assignment(plan, qid, event_id, registered, deadline):
    """Reconstruct exactly the condition available at question registration."""
    start = instant(plan["created_at"])
    end = start + _DURATION
    if not (start <= registered and registered + _LEAD + _FRESH < deadline <= end):
        return None
    arm = assigned_method(key("assign", ID, event_id))
    return dict(question_id=qid, event_id=event_id, arm=arm, test_at=iso(end))


def nominate(t: Tx, now: str, *, qid: str, event_id: str, deadline: str, rule, params: dict):
    """Assign before observing a model output. Neither the assignment nor its result enters policy."""
    from .market import contract

    plan = _plan(t, now)
    if not plan or params.get("operational_validation") or contract(rule):
        return
    detail = _assignment(plan, qid, event_id, instant(now), instant(deadline))
    if not detail or not t.scalar(
        """SELECT 1 FROM questions q JOIN registrations g ON g.question_id=q.id
           WHERE q.id=? AND q.event_id=? AND q.cohort='benchmark' AND q.deadline=?
           AND g.registered_at=?""",
        [qid, event_id, deadline, now],
    ):
        return
    if rule.metric == "stable_release" and event_identity.first_assignment(
        t, event_identity.related(t, event_id, now), now, "assign", ID
    ):
        return
    if (
        t.scalar(
            "SELECT COUNT(*) FROM artifacts WHERE kind='research_assignment' AND created_at BETWEEN ? AND ?",
            [now[:10], now],
        )
        >= PLAN["maximum_daily_events"]
    ):
        return
    t.insert(
        "artifacts",
        id=key("assign", ID, event_id),
        kind="research_assignment",
        detail=dumps(detail),
        created_at=now,
        ignore=True,
    )


def assigned_method(assignment: str) -> str:
    return PLAN["methods"][int(assignment[-8:], 16) % len(PLAN["methods"])]


def _synthesis(calls):
    """Only one local synthesis, with no follow-up correction."""
    if not isinstance(calls, list) or not all(isinstance(c, dict) for c in calls):
        return None
    answers = [c for c in calls if c.get("purpose") == "synthesis"]
    if (
        len(answers) != 1
        or answers[0].get("sha256") != PLAN["model_sha256"]
        or answers[0].get("model", PLAN["model"]) != PLAN["model"]
        or any(c.get("purpose") in ("counterexample", "independent_review") for c in calls)
    ):
        return None
    return answers[0].get("id")


def _full_input(t: Tx, qid: str, call_id: str, cutoff: str, signed: str, *, probability=None):
    # The ablation worker and the first-group check only need the original inputs.
    response = ",response_json" if probability is not None else ""
    call = t.one(
        f"""SELECT request_json,usage_json{response} FROM local_calls
            WHERE id=? AND question_id=? AND purpose='synthesis'
            AND model=? AND created_at BETWEEN ? AND ?""",
        [call_id, qid, PLAN["model"], cutoff, signed],
    )
    if not call or not _identity(call):
        raise InvalidLedger("完整研究收据缺失、身份或时序无效")
    request = call["request_json"]
    context = json.loads(json.loads(request)["messages"][1]["content"])
    if context.get("as_of") != cutoff:
        raise InvalidLedger("完整研究输入与信息截止时间不符")
    if (
        probability is not None
        and _probability(context, json.loads(call["response_json"])) != probability
    ):
        raise InvalidLedger("完整研究概率复算失败")
    return request, context


def offer(t: Tx, study, fid: str, now: str):
    """Bind one previously assigned question to the first usable original freeze."""
    q = study.question
    if q["cohort"] != "benchmark" or not study.strict or "agent" not in study.arms:
        return
    assignment = key("assign", ID, q["event_id"])
    row = t.one("SELECT * FROM artifacts WHERE id=? AND kind='research_assignment'", [assignment])
    if not row or row["created_at"] > iso(study.started):
        return
    info = json.loads(row["detail"])
    if (
        info["question_id"] != q["id"]
        or instant(now) + _LEAD > instant(q["deadline"])
        or t.scalar("SELECT 1 FROM artifacts WHERE id=?", [key("offer", assignment)])
    ):
        return
    call_id = _synthesis(study.calls)
    arm = study.arms["agent"]
    if (
        not call_id
        or arm["parameters"].get("models") != [local.MODEL]
        or arm["version"] != PLAN["prompt"]
    ):
        return
    request, context = _full_input(
        t, q["id"], call_id, iso(study.cutoff), now, probability=arm["probability"]
    )
    if context["future_event"] != study.rule.claim:
        raise InvalidLedger("完整研究输入与原始题目不一致")
    reduced = _reduce(context, info["arm"])
    if reduced is None:
        return
    bind = dict(
        **info,
        assignment=assignment,
        freeze_id=fid,
        call_id=call_id,
        cutoff=iso(study.cutoff),
        request_sha256=sha(request.encode()),
        reduced_sha256=sha(dumps(reduced).encode()),
    )
    if not _allowed(t, bind, now, now):
        return
    t.insert(
        "artifacts",
        id=key("offer", assignment),
        kind="research_offer",
        created_at=now,
        detail=dumps(bind),
    )
    enqueue(t, kind="ablation", payload={"assignment": assignment}, token=assignment, now=now)


def _reduce(context: dict, arm: str) -> dict | None:
    """Use exact copies of the inputs read by the full arm. No access to its answer."""
    data = deepcopy(context)
    primary = data["evidence"]["A"]
    if arm == "sources":
        if len(data["evidence"]) == 1:
            return None
        data["evidence"] = {"A": primary}
        for factor in ("peer", "dependency", "peer_release"):
            data["candidate_drivers"].pop(factor, None)
        if not data["candidate_drivers"]:
            return None
    elif arm == "examples":
        counts = primary.get("contrasts", {})
        if not counts.get("miss_examples") and not counts.get("hit_examples"):
            return None
        primary["contrasts"] = {**counts, "hit_examples": [], "miss_examples": []}
    elif arm == "prior":
        if "reference_class" not in primary:
            return None
        primary["reference_class"] = data["prior"] = {"status": "withheld"}
    elif arm == "memory":
        if not data["previous_hypotheses"] and not primary.get("historical_cases"):
            return None
        data["previous_hypotheses"] = []
        primary.pop("historical_cases", None)
    else:
        raise InvalidLedger("未知研究方法对照")
    return data


def _identity(receipt: dict) -> bool:
    audit = json.loads(receipt["usage_json"])
    return (
        audit.get("sha256") == PLAN["model_sha256"]
        and audit.get("reported_model") == audit.get("requested_model") == PLAN["model"]
    )


def _probability(context: dict, out: dict) -> float | None:
    from .research import line, number

    if out.get("data_quality") in ("incompatible", "conflict"):
        line(out.get("reason"))
        return None
    if out.get("data_quality") != "usable":
        raise ModelError("对照响应状态不明")
    citations = ("support_id", "against_id", "check_id")
    if (
        not all(isinstance(out.get(k), str) for k in ("driver", *citations))
        or out["driver"] not in context["candidate_drivers"]
        or any(out[k] not in context["evidence"] for k in citations)
        or line(out.get("support")) == line(out.get("against"))
    ):
        raise ModelError("对照研究未提供可区分的正反依据")
    for k in ("unknown", "reason"):
        line(out.get(k))
    h = number(out.get("h"))
    return h * number(out.get("yes_if_h")) + (1 - h) * number(out.get("yes_other"))


def _first_terminal(t: Tx, info: dict, signed: str) -> bool:
    """Use only original blind decisions and inputs, never later exclusions or outcomes."""
    qid = info["question_id"]
    for study in t.all(
        """SELECT r.decision,r.record,r.cutoff,r.finished_at,f.method FROM research r
           LEFT JOIN freezes z ON z.research_id=r.id AND z.question_id=r.question_id
               AND z.frozen_at=r.finished_at
           LEFT JOIN forecasts f ON f.freeze_id=z.id AND f.arm='agent' AND f.strict_blind=1
               AND f.question_id=r.question_id AND f.created_at=z.frozen_at
           WHERE r.question_id=? AND r.strict_blind=1 AND r.finished_at<?
           AND r.decision IN ('forecast','refuse')""",
        [qid, signed],
    ):
        if study["decision"] == "refuse":
            return False
        # A group with no removable material never qualified for this condition.
        if study["method"] not in _FULL_METHODS:
            continue
        cid = _synthesis(json.loads(study["record"]).get("calls"))
        if cid:
            _, context = _full_input(t, qid, cid, study["cutoff"], study["finished_at"])
            if _reduce(context, info["arm"]) is not None:
                return False
    return True


def _allowed(t: Tx, info: dict, bound: str, stamp: str) -> bool:
    """Recheck the immutable assignment and the current window before and after inference."""
    plan = _plan(t, stamp)
    qid, event = info["question_id"], info["event_id"]
    aid = key("assign", ID, event)
    if (
        not plan
        or info["assignment"] != aid
        or not info["cutoff"] <= bound <= stamp
        or instant(stamp) - instant(info["cutoff"]) > _FRESH
    ):
        return False
    row = t.one(
        f"""SELECT q.deadline,g.registered_at,a.detail,r.record,f.method FROM freezes z
            JOIN questions q ON q.id=z.question_id JOIN registrations g ON g.question_id=q.id
            JOIN artifacts a ON a.id=? AND a.kind='research_assignment'
            JOIN research r ON r.id=z.research_id AND r.question_id=q.id
            JOIN forecasts f ON f.freeze_id=z.id AND f.question_id=q.id AND f.arm='agent'
            WHERE z.id=? AND q.id=? AND q.event_id=? AND q.cohort='benchmark'
            AND a.created_at=g.registered_at AND a.created_at<=r.started_at
            AND r.started_at<=r.cutoff AND r.cutoff=? AND r.finished_at=z.frozen_at
            AND z.frozen_at=? AND r.decision='forecast' AND r.strict_blind=1
            AND f.created_at=z.frozen_at AND f.cutoff=r.cutoff AND f.strict_blind=1
            AND {t.eligible("z.id", strict=True)}
            AND NOT EXISTS(SELECT 1 FROM adjudications x WHERE x.question_id=q.id)
            AND NOT EXISTS(SELECT 1 FROM artifacts x WHERE x.id=?)""",
        [aid, info["freeze_id"], qid, event, info["cutoff"], bound, key("observed", qid)],
    )
    if not row or event_identity.blocked(t, event, stamp, "assign", ID):
        return False
    deadline = instant(row["deadline"])
    expected = _assignment(plan, qid, event, instant(row["registered_at"]), deadline)
    return (
        expected is not None
        and row["method"] in _FULL_METHODS
        and json.loads(row["detail"]) == expected
        and all(info.get(k) == v for k, v in expected.items())
        and _synthesis(json.loads(row["record"]).get("calls")) == info["call_id"]
        and instant(stamp) + _LEAD <= deadline
        and _first_terminal(t, info, bound)
    )


def _first_answer(t: Tx, info: dict, expected: dict, until: str):
    """Use the first completed response. Do not select a more favorable answer on retry."""
    records = t.all(
        """SELECT a.* FROM local_calls a JOIN freezes z ON z.id=?
                   WHERE a.question_id=? AND a.purpose='ablation' AND a.model=?
                   AND a.created_at BETWEEN z.frozen_at AND ? AND a.request_json=?
                   ORDER BY a.created_at,a.id""",
        [info["freeze_id"], info["question_id"], PLAN["model"], until, dumps(expected)],
    )
    for row in records:
        if "error" in json.loads(row["response_json"]):
            continue
        if not _identity(row):
            raise InvalidLedger("研究对照调用身份不一致")
        return row
    return None


def _decision(context: dict, out: dict):
    try:
        p = _probability(context, out)
    except ModelError:
        return "invalid", None
    return ("forecast" if p is not None else "refuse"), p


def execute(db: Ledger, assignment: str, *, lease=None) -> dict:
    if not local.selected(db.config) or not db.config.model_enabled:
        return {"skipped": True, "reason": "未授权本机研究对照"}
    rid = key("ablate", assignment)
    with db.tx() as t:
        started = db.now()
        recorded = t.scalar("SELECT created_at FROM artifacts WHERE id=?", [rid])
        if recorded:
            if recorded > started:
                return dict(skipped=True, reason="时钟早于已签发的对照，不补录")
            return dict(reused=True)
        row = t.one(
            "SELECT detail,created_at FROM artifacts WHERE id=? AND kind='research_offer' AND created_at<=?",
            [key("offer", assignment), started],
        )
        if not row:
            raise InvalidLedger("研究实验缺少预登记")
        info = json.loads(row["detail"])
        bound = row["created_at"]
        if info["assignment"] != assignment or not _allowed(t, info, bound, started):
            return dict(skipped=True, reason="对照资格或时间窗口已失效")
        request, _ = _full_input(t, info["question_id"], info["call_id"], info["cutoff"], bound)
    if sha(request.encode()) != info["request_sha256"]:
        raise InvalidLedger("研究对照输入与原始调用不符")
    expected = _request(request, info)
    prompt, user = expected["messages"]
    context = json.loads(user["content"])
    schema = expected["response_format"]["json_schema"]["schema"]
    client = ResearchClient(db)
    if not client.local or not client.enabled or client.model != local.MODEL:
        return dict(skipped=True, reason="本机模型身份不符")
    with db.tx() as t:
        # A lost lease may leave a receipt but no result. A clock rollback must
        # never turn that receipt into permission for another model call.
        before = db.now()
        if before < started or t.scalar(
            """SELECT 1 FROM local_calls WHERE question_id=? AND purpose='ablation'
               AND created_at>? LIMIT 1""",
            [info["question_id"], before],
        ):
            return dict(skipped=True, reason="研究时钟回退，不重抽判断")
        if before != started and not _allowed(t, info, bound, before):
            return dict(skipped=True, reason="准备对照期间窗口已关闭")
        previous = _first_answer(t, info, expected, before)
    if not previous:
        client.ask(
            "ablation",
            prompt["content"],
            context,
            qid=info["question_id"],
            max_tokens=expected["max_tokens"],
            schema=schema,
        )
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        stamp = db.now()
        if stamp < before or not _allowed(t, info, bound, stamp):
            return dict(skipped=True, reason="研究期间窗口关闭，不补录")
        receipt = _first_answer(t, info, expected, stamp)
        if (
            not receipt
            or not _identity(receipt)
            or not bound <= receipt["created_at"] <= stamp
            or receipt["request_json"] != dumps(expected)
        ):
            raise InvalidLedger("对照研究收据与实际调用不符")
        decision, p = _decision(context, json.loads(receipt["response_json"]))
        detail = dict(
            **info,
            probability=p,
            decision=decision,
            shadow_call=receipt["id"],
            elapsed=json.loads(receipt["usage_json"])["elapsed_ms"] / 1000,
            cost_micro=0,
            shadow_sha256=sha(receipt["request_json"].encode()),
        )
        inserted = t.insert(
            "artifacts",
            id=rid,
            kind="research_contrast",
            detail=dumps(detail),
            created_at=stamp,
            ignore=True,
        )
    if decision == "invalid":
        return dict(
            recorded=inserted,
            decision="invalid",
            skipped=True,
            official=False,
            reason="首个有效调用的研究内容校验未通过。保留收据及服务分母，不重抽判断。",
        )
    return dict(recorded=inserted, decision=decision, official=False)


def _request(request: str, info: dict) -> dict:
    """Rebuild the exact local request, including the decoder grammar."""
    original = json.loads(request)
    user = original["messages"][1]
    context = _reduce(json.loads(user["content"]), info["arm"])
    if not context or sha(dumps(context).encode()) != info["reduced_sha256"]:
        raise InvalidLedger("研究对照的材料清单已变")
    user["content"] = dumps(context)
    fields = original["response_format"]["json_schema"]["schema"]["properties"]
    # Retain original enum order. Reordering labels changes greedy decoding.
    for name in ("support_id", "against_id", "check_id", "driver"):
        valid = context["candidate_drivers"] if name == "driver" else context["evidence"]
        fields[name]["enum"] = [x for x in fields[name]["enum"] if x in valid]
        if not fields[name]["enum"]:
            raise InvalidLedger("对照后没有可用的编号")
    if not context["previous_hypotheses"]:
        fields["prior_check"]["enum"] = ["uncertain"]
    return original


def report(db: Ledger) -> dict:
    with db.tx() as t:
        return snapshot(t, db.clock())


def _records(t, plan, view, stamp):
    """Keep the times of both the assignment and its unique, signed offer."""
    assignments, offers, results = {}, {}, {}
    for row in t.all(
        """SELECT * FROM artifacts WHERE kind IN
                 ('research_assignment','research_offer','research_contrast')
                 AND created_at<=? ORDER BY created_at,id""",
        [stamp],
    ):
        data = json.loads(row["detail"])
        when = row["created_at"]
        if row["kind"] == "research_assignment":
            aid = row["id"]
            q = view.questions.get(data.get("question_id"))
            physical = view.identities.original(q)[0] if q else None
            if (
                not q
                or q.cohort != PLAN["cohort"]
                or aid != key("assign", ID, physical)
                or when != iso(q.registered_at)
                or data != _assignment(plan, q.question_id, physical, q.registered_at, q.closes_at)
            ):
                raise InvalidLedger("事件分组、对照条件或时间与原登记不一致")
            assignments[aid] = data
            continue
        aid = data["assignment"]
        is_offer = row["kind"] == "research_offer"
        if row["id"] != key("offer" if is_offer else "ablate", aid):
            raise InvalidLedger("研究对照绑定或结果编号不符")
        target = offers if is_offer else results
        target[aid] = data, when
    if results.keys() - offers.keys() or offers.keys() - assignments.keys():
        raise InvalidLedger("对照实验存在未登记或未绑定的结果")
    for aid, (info, _) in offers.items():
        if any(info.get(k) != v for k, v in assignments[aid].items()):
            raise InvalidLedger("研究绑定与原登记不一致")
    first = event_identity.first_entries(view.identities, assignments)
    return {aid: d for aid, d in assignments.items() if aid in first}, offers, results


def _replay_request(t, q, study, f, info, bound, stamp):
    """The offer is written in the full forecast's freeze transaction."""
    if (
        not study
        or f.question_id != q.question_id
        or f.method_version not in _FULL_METHODS
        or study["decision"] != "forecast"
        or study["freeze_id"] != info["freeze_id"]
        or not iso(q.registered_at) <= study["started_at"] <= info["cutoff"] <= bound <= stamp
        or not study["cutoff"] == info["cutoff"] == iso(f.cutoff_at)
        or not study["finished_at"] == study["frozen_at"] == iso(f.issued_at) == bound
        or f.issued_at - f.cutoff > _FRESH
        or not _first_terminal(t, info, bound)
        or _synthesis(json.loads(study["attempts"]).get("calls")) != info["call_id"]
    ):
        raise InvalidLedger("研究对照未绑定首个合格终态或冻结时序不符")
    request, _ = _full_input(
        t, q.question_id, info["call_id"], info["cutoff"], bound, probability=f.probability
    )
    if sha(request.encode()) != info["request_sha256"]:
        raise InvalidLedger("完整研究请求摘要与原绑定不一致")
    return _request(request, info)


def _replay_result(t, info, bound, expected, result, issued):
    if (
        any(result.get(k) != v for k, v in info.items())
        or issued < bound
        or instant(issued) - instant(info["cutoff"]) > _FRESH
    ):
        raise InvalidLedger("对照结果与冻结研究或签发窗口不一致")
    first = _first_answer(t, info, expected, issued)
    if (
        not first
        or first["id"] != result["shadow_call"]
        or not bound <= first["created_at"] <= issued
        or sha(first["request_json"].encode()) != result["shadow_sha256"]
    ):
        raise InvalidLedger("研究对照未绑定首个完整回答")
    context = json.loads(expected["messages"][1]["content"])
    decision, p = _decision(context, json.loads(first["response_json"]))
    if (
        result.get("decision", "forecast" if p is not None else "refuse") != decision
        or result.get("probability") != p
    ):
        raise InvalidLedger("对照模型决定或概率复算失败")
    return decision, p


def _on_time(q, issued, first_public):
    """Keep the question's calendar veto and apply the event lead to this signature."""
    return q.on_time(issued, _LEAD) and issued + _LEAD <= first_public


def snapshot(t: Tx, at, view=None) -> dict:
    """A frozen denominator for each subset. No evidence after the registered test time."""
    from .science import _load

    plan = _plan(t, iso(at))
    if not plan:
        return {"registered": False, "official": False, "methods": []}
    end = instant(plan["created_at"]) + _DURATION
    now = min(end, at)
    stamp = iso(now)
    errors = sum(
        json.loads(s["detail"])["plan"] == ID
        for s in t.all(
            "SELECT detail FROM artifacts WHERE kind='research_error' AND created_at<=?", [stamp]
        )
    )
    if view is None or now != view.now:
        view = _load(t, now, "benchmark")
    assignments, offers, results = _records(t, plan, view, stamp)
    agents = {
        f.group_id: f
        for f in view.forecasts
        if f.arm == "agent" and f.eligible and f.blind and f.probability is not None
    }
    items = []
    for arm, title in METHODS.items():
        assigned = [a for a, d in assignments.items() if d["arm"] == arm]
        attempts = completed = refused = invalid = excluded = unresolved = 0
        full = []
        reduced = []
        service = []
        service_full = []
        gains = []
        latency = 0
        for aid in assigned:
            if aid not in offers:
                continue
            attempts += 1
            info, bound = offers[aid]
            q = view.questions[info["question_id"]]
            fid = info["freeze_id"]
            f = agents.get(fid)
            if not f or fid in view.experiment_exclusions or q.question_id in view.disputed:
                excluded += 1
                continue
            expected = _replay_request(t, q, view.studies.get(fid), f, info, bound, stamp)
            p = None
            result, issued = results.get(aid, ({}, None))
            if issued is not None:
                decision, p = _replay_result(t, info, bound, expected, result, issued)
                completed += decision != "invalid"
                refused += decision == "refuse"
                invalid += decision == "invalid"
                latency += result["elapsed"]
            if not q.scorable(now):
                unresolved += 1
                continue
            # Select the signed group first. Later knowledge may veto either signature,
            # never move the group or substitute the earlier local inference time.
            public = view.prior_events.get(q.event_id, q.deadline)
            if not _on_time(q, f.issued_at, public):
                excluded += 1
                continue
            if issued is not None and not _on_time(q, instant(issued), public):
                p = None
            y = q.outcome
            service.append((p if p is not None else PLAN["fallback"], y))
            service_full.append((f.probability, y))
            if p is not None:
                full.append((f.probability, y))
                reduced.append((p, y))
                gains.append((q.event_id, (p - y) ** 2 - (f.probability - y) ** 2))
        test = clustered_test(gains, alpha=PLAN["alpha_per_method"], min_gain=PLAN["min_gain"])
        items.append(
            dict(
                arm=arm,
                title=title,
                assigned=len(assigned),
                exposed=attempts,
                completed=completed,
                refused=refused,
                invalid=invalid,
                pending=unresolved,
                excluded=excluded,
                scored=len(service),
                paired=len(full),
                events=test["events"],
                full_brier=score(full)["brier"],
                ablation_brier=score(reduced)["brier"],
                service_full_brier=score(service_full)["brier"],
                service_ablation_brier=score(service)["brier"],
                delta=test["gain"],
                interval=test["ci"],
                inference_seconds=round(latency, 2),
            )
        )
    return dict(
        registered=True,
        official=False,
        can_promote=False,
        cohort="benchmark",
        errors=errors,
        min_lead_days=PLAN["min_lead_days"],
        fallback=PLAN["fallback"],
        registered_at=plan["created_at"],
        test_at=iso(end),
        as_of=stamp,
        methods=items,
        note="同一快照上的局部研究对照。只评价实际用过该材料的合格事件，无法证明每种方法的普遍因果增益。",
    )
