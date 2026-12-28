"""Minimal, typed commands shared by Pi and the interactive engine."""

from __future__ import annotations

import json
import math
import statistics
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from . import engines
from .common import iso, key
from .contracts import live_proposal
from .db import Ledger
from .discovery import discover
from .events import question
from .evidence import normal, replay
from .forecasting import issue
from .package_identity import adapter_key
from .question_scope import macro_scope, named_entity, price_scope, project_scope
from .science import dashboard
from .sources import Feeds
from .views import detail, status, world

_ALIASES = {
    "macro:CPI_MOM": ("CPI环比", "CPI月增幅", "通胀环比"),
    "macro:PAYEMS_CHANGE": ("新增非农", "非农新增", "非农增量", "非农就业变化"),
    "corporate:0001045810:gaap_margin_guidance": (
        "英伟达毛利率",
        "英伟达指引",
        "NVIDIA",
        "NVDA",
        "毛利率",
    ),
    "price:shfe:ag2706:settlement": ("上期所", "白银", "ag2706", "白银结算"),
    "tech:top500:hpl": ("算力", "HPL", "超算", "TOP500"),
    "corporate:fda:pma": ("FDA", "医疗器械", "审批"),
    "corporate:fdic:mergers": ("FDIC", "银行合并", "并购交割"),
    "supply:eia:crude": ("EIA 原油", "商业原油库存"),
    "supply:eia:crude_imports": ("原油进口", "进口量", "运输量"),
    "supply:stb:bnsf_oeta": ("铁路交期", "铁路货运", "BNSF", "OETA", "铁路交付率"),
    "macro:UNRATE": ("美国失业率", "失业率", "U3", "美国就业报告"),
    "macro:PAYEMS": ("非农", "非农就业", "美国非农", "非农人数"),
    "macro:CPIAUCSL": ("美国CPI", "通胀", "消费者物价", "美国通胀"),
    "macro:DFEDTARU": ("美联储", "联储", "联邦基金利率", "FOMC", "利率决议"),
    "supply:gas": ("美国天然气库存", "地下库存", "EIA", "储气"),
    "supply:bis": ("BIS", "出口管制", "规则发布", "美国工业与安全局"),
    "price:BTC-USD": ("比特币", "BTC", "Bitcoin"),
    "price:ETH-USD": ("以太币", "以太坊", "ETH", "Ethereum"),
}


def _matches(text: str, query: str, adapter: str) -> bool:
    if not query or query in text:
        return True
    for prefix, names in _ALIASES.items():
        if adapter.startswith(prefix) and any(normal(name) in query for name in names):
            return True
    return False


class Request(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True
    )
    action: Literal[
        "overview",
        "events",
        "question",
        "experiments",
        "health",
        "scenario",
        "performance",
        "predict",
        "discover",
        "research",
    ]
    q: str | None = Field(None, min_length=1, max_length=500)
    question_id: str | None = Field(None, min_length=1, max_length=128)
    domain: Literal["tech", "macro", "corporate", "supply", "price"] | None = None
    cohort: Literal["user", "benchmark", "autonomous"] | None = None
    horizon: Literal["first", "final", "1d", "7d", "30d"] = "first"
    threshold: float | None = None
    adapter: str | None = Field(None, min_length=3, max_length=128)
    days: int | None = Field(None, ge=1, le=365)
    operator: Literal["ge", "gt", "lt", "le", "eq"] | None = None
    measurement: (
        Literal["close", "touch", "settlement", "event", "first_release", "value"] | None
    ) = None
    driver_probability: float | None = Field(None, ge=0, le=1)


def _find(db: Ledger, r: Request) -> list[dict]:
    with db.tx() as t:
        events = world(t, db.now())
    matches = []
    test = normal(r.q or "")
    read = r.action in ("question", "events", "overview")
    scope = (macro_scope(r.q or "") or price_scope(r.q or "")) if read else None
    for e in events:
        if r.domain and r.domain != e["domain"]:
            continue
        for q in e["questions"]:
            if r.cohort and r.cohort != q["cohort"]:
                continue
            if r.question_id and r.question_id != q["id"]:
                continue
            if r.adapter and r.adapter != q["adapter"]:
                pkg = adapter_key(r.adapter)
                if (
                    not pkg
                    or not (read or r.action == "scenario")
                    or pkg != adapter_key(q["adapter"])
                ):
                    continue
            text = normal(
                " ".join([e["entity"], e["title"], q["title"], q["adapter"], *e["topics"]])
            )
            if not r.question_id:
                project = project_scope(r.q or "", q["adapter"])
                if scope is not None:
                    if not scope.matches(q):
                        continue
                elif project is not None:
                    if not project or (not read and not _matches(text, test, q["adapter"])):
                        continue
                elif not _matches(text, test, q["adapter"]) and not (
                    read and named_entity(r.q or "", e["entity"], q["adapter"])
                ):
                    continue
            matches.append(
                {
                    "question_id": q["id"],
                    "domain": e["domain"],
                    "event_title": e["title"],
                    "title": q["title"],
                    "probability": q["probability"],
                    "previous": q["previous"],
                    "deadline": q["deadline"],
                    "status": q["status"],
                    "cohort": q["cohort"],
                    "decision": q["decision"],
                    "finished_at": q["finished_at"],
                    "study_excluded": q["study_excluded"],
                    "issued_at": q["issued_at"],
                    "outcome": q["outcome"],
                    "strict_blind": q["strict_blind"],
                }
            )
    return matches


def _qid(db: Ledger, r: Request) -> str:
    if r.question_id:
        return r.question_id
    matches = _find(db, r)
    if len(matches) != 1:
        raise ValueError("找不到唯一问题。请先使用 events 和关键词查询，再指定 question_id。")
    return matches[0]["question_id"]


def _compact(item: dict) -> dict:
    if item.get("cohort") == "legacy":
        # Keep the audit in its own namespace. No legacy label is a current outcome.
        case = item["archive_case"]
        details = {"available": case["available"], "eligible_v2": False}
        if case["available"]:
            market = case["polymarket"]
            details.update(
                legacy_outcome=case["legacy_outcome"],
                basis=case["basis"],
                grade=case["grade"],
                flags=case.get("flags", []),
                scores=case["scores"],
                polymarket=(
                    {
                        k: market.get(k)
                        for k in ("market_id", "comparison", "market_outcome", "data_resolved_at")
                    }
                    if market
                    else None
                ),
            )
        return dict(
            id=item["id"],
            title=item["title"],
            deadline=item["deadline"],
            status="review",
            cohort="legacy",
            latest=None,
            quote=None,
            outcome=item["resolution"],
            negative_outcome=None,
            archive_case=details,
        )
    # A refusal may have a signed baseline and no official arm. Its materials and
    # any withdrawn batch must never become the rationale for an earlier answer.
    last = next(iter(item.get("research", [])), None)
    batch = next((f for f in item["forecasts"] if last and f["research_id"] == last["id"]), None)
    held = batch.get("exclusion") if batch else None
    current = next(
        (f for f in item["forecasts"] if not f.get("exclusion") and f["probability"] is not None),
        None,
    )
    if not current and not held and last and last["decision"] == "refuse":
        current = batch or {
            "decision": "refuse",
            "probability": None,
            "reason": last["reason"],
            "attempt_at": last["finished_at"],
        }
    market = current.get("market") if current else None
    if current:
        current = {
            field: value
            for field, value in current.items()
            if field not in ("versions", "added_ids", "original_reason", "market")
        }
    study_id = (current or {}).get("research_id")
    latest_study = next((s for s in item.get("research", []) if s["id"] == study_id), None)
    proof = latest_study["record"] if latest_study else {}
    docs = {d["id"]: d for d in item.get("evidence", [])}
    consulted = [
        docs[eid]
        for eid in (current or {}).get("evidence_ids", [])
        if eid in docs and docs[eid].get("isolation") in ("structured", "screened")
    ]
    rule = item["rule"]
    reverse = {"gt": "不高于", "ge": "低于", "le": "高于", "lt": "不低于", "eq": "不等于"}
    opposite = (
        f"{reverse[rule['operator']]} {rule['threshold']} {rule['unit']}"
        if rule.get("operator") in reverse
        else "窗口内未发生符合判据的事件"
    )
    if rule.get("metric") == "nvda_gaap_gross_margin_absolute_error":
        opposite = "披露的 GAAP 毛利率低于指引下限或高于指引上限"
    elif rule.get("measurement") == "touch":
        measure = "最高价" if rule["operator"] in ("gt", "ge") else "最低价"
        opposite = f"整个观察窗口内的{measure}{opposite}"
    hypotheses = []
    for hypothesis in item.get("hypotheses", []):
        if hypothesis.get("research_id") != study_id or len(hypotheses) >= 2:
            continue
        check = hypothesis.get("verification")
        spec = hypothesis.get("scenario", {}).get("driver_spec")
        hypotheses.append(
            dict(
                title=hypothesis["title"],
                status=hypothesis["status"],
                falsifier=hypothesis["falsifier"],
                reason=check["reason"] if check else None,
                source_ids=check["evidence_ids"] if check else [],
                specification_complete=spec["complete"] if spec else None,
            )
        )
    observation = None
    if item["status"] == "pending" and (doc := docs.get(item.get("observed_evidence"))):
        if doc["trust"] == "official" and doc["isolation"] == "structured":
            observation = dict(
                evidence_id=doc["id"],
                recorded_at=item["pause_recorded_at"],
                description=doc["summary"],
                title=doc["title"],
                url=doc["url"],
            )
    return dict(
        id=item["id"],
        title=item["title"],
        deadline=item["deadline"],
        status=item["status"],
        cohort=item["cohort"],
        outcome=item["resolution"],
        decision=last["decision"] if last else None,
        finished_at=last["finished_at"] if last else None,
        study_excluded=bool(held),
        attempt_reason=held or (last["reason"] if last and last["decision"] == "refuse" else None),
        latest=current,
        quote=market,
        negative_outcome=opposite,
        relationships=[
            {key: r[key] for key in ("kind", "direction", "basis", "invalidation", "evidence_ids")}
            for r in item.get("relationships", [])[:4]
        ],
        evidence=[
            {k: v[k] for k in ("title", "url", "id", "summary", "available_at")}
            for v in consulted[:4]
        ],
        claims=proof.get("claims", [])[:3],
        hypotheses=hypotheses,
        warnings=proof.get("warnings", []),
        changes=proof.get("changes", []),
        **({"observation": observation} if observation else {}),
    )


def scenario(db: Ledger, qid: str, r: Request) -> dict:
    """Counterfactual at the frozen inputs. No HTTP requests, grants or historical inserts."""
    with db.tx() as t:
        at = db.now()
        fid = t.scalar(
            f"""SELECT freeze_id FROM forecasts WHERE question_id=? AND arm='official'
                      AND created_at<=? AND {t.eligible("forecasts.freeze_id", as_of=at)}
                      ORDER BY created_at DESC,id DESC LIMIT 1""",
            [qid, at, at],
        )
    if not fid:
        raise ValueError("本题还没有正式预测")
    snapshot = replay(db, fid, as_of=at)
    arm = {f["arm"]: f for f in snapshot["forecasts"]}
    base = arm["official"]["probability"]
    if r.driver_probability is not None:
        if r.days or r.threshold is not None or r.operator or r.measurement:
            raise ValueError("条件概率试算不可同时更改判据")
        if "agent" not in arm:
            raise ValueError("没有可独立改变的研究假设")
        parameters = json.loads(arm["agent"]["parameters"])
        s = parameters["scenarios"]
        opinions = parameters.get("opinions", [])
        original = arm["agent"]["probability"]
        initial = s["h"] * s["yes_if_h"] + (1 - s["h"]) * s["yes_other"]
        if (
            not opinions
            or len(opinions) != len(parameters.get("models", []))
            or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in opinions)
            or not math.isclose(initial, opinions[0], abs_tol=1e-12, rel_tol=0)
            or not math.isclose(statistics.mean(opinions), original, abs_tol=1e-12, rel_tol=0)
        ):
            raise ValueError("原始研究臂的条件概率无法复算")
        hypotheses = json.loads(snapshot["study"]["record"]).get("hypotheses", [])
        if not hypotheses or hypotheses[0]["scenario"]["driver"] != s["driver"]:
            raise ValueError("未找到对应的冻结假设")
        driver = hypotheses[0]["title"]
        p = r.driver_probability
        z = statistics.mean([p * s["yes_if_h"] + (1 - p) * s["yes_other"], *opinions[1:]])
        return dict(
            kind="scenario",
            saved=False,
            freeze_id=fid,
            issued_at=snapshot["freeze"]["frozen_at"],
            cutoff=snapshot["study"]["cutoff"],
            arm="agent",
            assumptions={**s, "unknown": driver},
            driver=driver,
            driver_probability=p,
            reviewers_held_fixed=len(opinions) - 1,
            original=original,
            official=base,
            conditional=z,
            interpretation="仅条件推演，正式历史保持不变",
        )
    x = next(row["payload"] for row in snapshot["inputs"] if row["consumer"] == "specialist")
    if r.threshold is None and r.days is None and r.operator is None:
        raise ValueError("试算需指定阈值、期限或假设成立概率")
    registered, rule, _ = question(db, qid)
    if (
        registered["adapter"] == "supply:stb:bnsf_oeta"
        and r.threshold is not None
        and not 0 <= r.threshold <= 100
    ):
        raise ValueError("铁路交付率阈值须在 0% 至 100% 之间")
    if rule.metric == "nvda_gaap_gross_margin_absolute_error":
        raise ValueError("指引区间固定。可用 driver_probability 调整收入假设做条件试算。")
    if r.measurement and r.measurement != rule.measurement:
        raise ValueError("所选统计口径与原始快照不符")
    if r.days:
        if rule.measurement == "event":
            x["horizon_steps"] = r.days
        elif rule.measurement == "settlement":
            raise ValueError("每日结算按已冻结的交易所日历取值，只支持替换阈值或比较符")
        elif x["domain"] == "price":
            step = int(rule.metric.split()[-1].removesuffix("s"))
            x["horizon_steps"] = r.days * 86400 // step
        else:
            raise ValueError("官方发布时间不能随意移位")
    if r.operator:
        x["operator"] = r.operator
    if r.threshold is not None:
        x["threshold"] = r.threshold
    parts = engines.predict(**x)
    estimate = parts["specialist"]
    return dict(
        kind="scenario",
        saved=False,
        freeze_id=fid,
        issued_at=snapshot["freeze"]["frozen_at"],
        arm="specialist",
        original=arm["specialist"]["probability"],
        official=base,
        conditional=estimate["probability"],
        method=estimate["method"],
        cutoff=snapshot["study"]["cutoff"],
        threshold=x["threshold"],
        steps=x["horizon_steps"],
        interpretation="同一快照的假设推演，未写入正式历史",
    )


def ask(db: Ledger, r: Request) -> dict:
    action = r.action
    if r.measurement is not None and action not in ("predict", "scenario"):
        raise ValueError("统计口径仅用于建题或试算，已有问题的判据已经冻结")
    if r.driver_probability is not None and action != "scenario":
        raise ValueError("假设概率仅用于情景试算")
    if action == "health":
        from .triage import summary

        stats = status(db)
        with db.tx() as t:
            work = summary(t, db.now())
        return {
            **stats,
            "jobs": stats["jobs"][:4],
            "triage": {
                k: work[k]
                for k in ("counts", "first_batch", "monthly_target_minutes", "maintenance")
            },
        }
    if action in ("overview", "events"):
        items = _find(db, r)
        from .briefing import event_summary, shortlist

        summary = action == "overview" or (
            not r.q and not r.domain and not r.cohort and not r.adapter and not r.question_id
        )
        ordering = (
            "优先复核、明显变动、待揭晓与临近截止的题，各领域先取一项。"
            if summary
            else "按事件最近更新时间排列。"
        )
        return {
            "as_of": db.now(),
            "count": len(items),
            "items": shortlist(items, db.clock()) if summary else items[:7],
            "protocol": "prospective-1",
            "note": event_summary(items) + ordering + "概率为空表示没有有效的正式预测。",
        }
    if action == "question":
        if r.question_id:
            return _compact(detail(db, r.question_id))
        matches = _find(db, r)
        if len(matches) == 1:
            return _compact(detail(db, matches[0]["question_id"]))
        return {
            "count": len(matches),
            "items": [
                {k: row[k] for k in ("question_id", "title", "cohort", "deadline")}
                for row in matches[:7]
            ],
        }
    if action == "experiments":
        data = dashboard(db, r.cohort or "benchmark", r.horizon)
        if r.days:
            since = iso(db.clock() - timedelta(days=r.days))
            data["lessons"] = [x for x in data["lessons"] if x["created_at"] >= since]
            data["experiments"] = [x for x in data["experiments"] if x["updated_at"] >= since]
        challengers = data.get("challengers")
        if challengers:
            challengers = {
                **challengers,
                "methods": [
                    {k: v for k, v in m.items() if k != "timing"} for m in challengers["methods"]
                ],
            }
        return {
            **{
                k: data[k] for k in ("lessons", "experiments", "errors", "ablations", "attribution")
            },
            "challengers": challengers,
            "delivery": data.get("delivery"),
            "days": r.days,
            "note": "时段筛选经验和策略决定。错误归因与研究对照按累计显示。只有正式晋升且未被回退的策略可投入使用。",
        }
    if action == "performance":
        cohort = r.cohort or "benchmark"
        metrics = dashboard(db, cohort, r.horizon)["metrics"]
        # Only the compact paired summaries belong in the conversational context.
        # The full set of question IDs and their receipts remain available via report.
        metrics["comparisons"] = [
            {
                k: row[k]
                for k in (
                    "arm",
                    "n",
                    "brier",
                    "service_brier",
                    "denominator",
                    "coverage",
                    "selection",
                    "source_selection",
                    "scope",
                    "delta",
                    "ci",
                    "events",
                    "test_kind",
                    "can_claim",
                    "can_claim_market",
                )
            }
            for row in metrics["comparisons"]
        ]
        metrics.pop("refusals", None)
        metrics.pop("bins", None)
        checkpoints = metrics.pop("checkpoints", None)
        if checkpoints:
            if checkpoints.get("readiness"):
                metrics["readiness"] = checkpoints["readiness"]
            metrics["checkpoints"] = [
                {
                    k: w[k]
                    for k in ("selection", "pending", "void", "locked", "locked_pairs", "next_at")
                }
                for w in checkpoints["windows"]
            ]
            metrics["upcoming"] = [
                {k: row[k] for k in ("question_id", "adapter", "cutoff")}
                for row in checkpoints["upcoming"][:3]
            ]
        metrics["annual"] = [
            {k: entry[k] for k in ("selection", "enrolled", "n", "test_at", "pending", "can_claim")}
            for entry in metrics["annual"]
        ]
        if r.domain:
            metrics = {
                "domain": r.domain,
                "selection": metrics["selection"],
                "rows": [row for row in metrics["by_domain"] if row["domain"] == r.domain],
            }
        return {
            "cohort": cohort,
            "horizon": r.horizon,
            **metrics,
            "note": "相同事件只作一个独立统计单元。缺少配对样本不得声称领先。",
        }
    if action == "scenario":
        return scenario(db, _qid(db, r), r)
    if action == "research":
        qid = _qid(db, r)
        q, _, params = question(db, qid)
        if params.get("operational_validation"):
            raise ValueError("短时验证题按预登记约定仅出报一次")
        if q["cohort"] == "benchmark":
            raise ValueError("独立评测题按预登记策略更新，不接受交互干预")
        result = issue(db, qid, reason="用户请求重新研究", manual=True)
        return {**result, "title": q["title"], "cohort": q["cohort"], "deadline": q["deadline"]}
    if action == "discover":
        if not r.domain:
            raise ValueError("请指定研究领域")
        return discover(db, r.domain, widen=True)
    if not r.adapter:
        raise ValueError(
            "预测需明确数据系列。可选 tech:transformers、macro:UNRATE、"
            "corporate:0000051143:2.02、supply:gas、price:BTC-USD:86400 等。"
        )
    feed = Feeds(db).fetch(r.adapter)
    if r.domain and feed.domain != r.domain:
        raise ValueError("指定领域与数据源不符")
    p = live_proposal(
        db,
        feed,
        days=r.days,
        operator=r.operator,
        threshold=r.threshold,
        measurement=r.measurement,
    )
    qid = p.enroll(db, "user")
    result = issue(db, qid, token=key("user", qid), reason="用户明确建题")
    return {**result, "title": p.rule.claim, "cohort": "user", "source": p.rule.source}
