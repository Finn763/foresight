"""Diagnostic forecasting methods. The real issuer, adjudicator and strategy selector never read them."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from functools import lru_cache
from itertools import batched
from pathlib import Path

from . import event_challenger, event_identity, numeric_challenger
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .engines import Abstain
from .evidence import EvidenceStore
from .jobs import enqueue
from .metrics import clustered_test, score, timing_sensitivity
from .research import number

ID = "domain-methods-1"
MODELS = {"event": event_challenger, "numeric": numeric_challenger}
LABELS = {"event": "近期发行与等待时间", "numeric": "稳健数值变化与波动"}
LEAD = timedelta(days=7)
FRESH = timedelta(minutes=20)
TEST = timedelta(days=365)
FALLBACK = 0.5


@lru_cache(maxsize=1)
def _design():
    def digest(mod):
        text = (
            Path(__file__)
            .with_name(mod.__name__.split(".")[-1] + ".py")
            .read_text(encoding="utf-8")
        )
        return sha(text.encode())

    return dumps(
        dict(
            id=ID,
            cohort="benchmark",
            arms={k: dict(version=v.VERSION, sha256=digest(v)) for k, v in MODELS.items()},
            enrollment="new benchmark registrations only, first question per new event, one first terminal attempt",
            excludes=[
                "operational checks",
                "market-linked",
                "screened or manual",
                "preexisting events",
                "withdrawn data",
            ],
            lead_seconds=int(LEAD.total_seconds()),
            fresh_seconds=int(FRESH.total_seconds()),
            test_days=TEST.days,
            schedule="as signed, seven days minimum before the earlier of cutoff and first knowledge",
            fallback=FALLBACK,
            reference="specialist in that same attempt",
            loss="Brier(reference)-Brier(candidate)",
            report="service population and completed pairs separately",
            alpha_per_method=0.025,
            min_events=300,
            min_gain=0.015,
            min_coverage=0.95,
            diagnostic_only=True,
            can_promote=False,
        )
    )


def _protocol(t: Tx):
    plan = t.one("SELECT * FROM artifacts WHERE id=?", [ID])
    if plan and (plan["kind"] != "method_protocol" or plan["detail"] != _design()):
        raise InvalidLedger("候选算法版本或比较方案与原登记不符")
    return plan


def register(t: Tx, stamp: str):
    t.insert(
        "artifacts", id=ID, kind="method_protocol", created_at=stamp, detail=_design(), ignore=True
    )
    return _protocol(t)


def enroll(t: Tx, qid: str, stamp: str, rule, params: dict):
    from .market import contract

    plan = _protocol(t)
    if not plan or contract(rule) or params.get("operational_validation"):
        return
    q = t.one("SELECT * FROM questions WHERE id=?", [qid])
    if (
        not q
        or q["cohort"] != "benchmark"
        or q["created_at"] != stamp
        or stamp < plan["created_at"]
        or not instant(stamp) + LEAD + FRESH
        < instant(q["deadline"])
        <= instant(plan["created_at"]) + TEST
    ):
        return
    if t.scalar("SELECT 1 FROM questions WHERE event_id=? AND id<>?", [q["event_id"], qid]):
        return
    if rule.metric == "stable_release" and len(event_identity.related(t, q["event_id"], stamp)) > 1:
        return
    model = "event" if rule.measurement == "event" else "numeric"
    t.insert(
        "artifacts",
        id=key("method", ID, q["event_id"]),
        kind="method_entry",
        created_at=stamp,
        detail=dumps(
            dict(
                protocol=ID,
                question_id=qid,
                event_id=q["event_id"],
                rule_hash=q["rule_hash"],
                model=model,
            )
        ),
        ignore=True,
    )


def offer(t: Tx, study, fid: str | None, stamp: str):
    q = study.question
    if q["cohort"] != "benchmark" or study.decision not in ("forecast", "refuse"):
        return
    aid = key("method", ID, q["event_id"])
    assigned = t.scalar("SELECT detail FROM artifacts WHERE id=? AND kind='method_entry'", [aid])
    if not assigned or json.loads(assigned)["question_id"] != q["id"] or not _protocol(t):
        return
    entry = dict(
        entry=aid, study=study.id, freeze_id=fid, cutoff=iso(study.cutoff), strict=study.strict
    )
    if not t.insert(
        "artifacts",
        id=key("method_input", aid),
        kind="method_input",
        detail=dumps(entry),
        created_at=stamp,
        ignore=True,
    ):
        return
    if (
        study.strict
        and instant(stamp) + LEAD <= instant(q["deadline"])
        and any(role == "specialist" for _, role in study.readings)
    ):
        enqueue(t, kind="method_check", token=aid, payload={"entry": aid}, now=stamp)


def _source(t: Tx, aid: str, stamp: str):
    plan = _protocol(t)
    a = t.one("SELECT * FROM artifacts WHERE kind='method_entry' AND id=?", [aid])
    candidate = t.one(
        "SELECT * FROM artifacts WHERE kind='method_input' AND id=?", [key("method_input", aid)]
    )
    if not a or not candidate or not plan:
        raise InvalidLedger("候选比较缺少事前登记")
    entry = json.loads(a["detail"])
    anchor = json.loads(candidate["detail"])
    qid = entry["question_id"]
    row = t.one(
        """SELECT q.id,q.created_at,q.deadline,q.rule_hash,q.event_id,
        r.started_at,r.cutoff,r.finished_at,r.strict_blind,r.decision,z.id AS fid,z.frozen_at
        FROM questions q JOIN research r ON r.question_id=q.id LEFT JOIN freezes z ON z.research_id=r.id
        WHERE q.id=? AND q.cohort='benchmark' AND r.id=?""",
        [qid, anchor["study"]],
    )
    if (
        not row
        or aid != key("method", ID, row["event_id"])
        or anchor["entry"] != aid
        or entry["protocol"] != ID
        or entry["rule_hash"] != row["rule_hash"]
        or row["event_id"] != entry["event_id"]
        or row["created_at"] != a["created_at"]
        or row["fid"] != anchor["freeze_id"]
        or row["finished_at"] != candidate["created_at"]
        or row["cutoff"] != anchor["cutoff"]
        or row["decision"] not in ("forecast", "refuse")
        or row["fid"] is None
        and row["decision"] != "refuse"
        or row["fid"]
        and row["frozen_at"] != row["finished_at"]
        or not plan["created_at"]
        <= row["created_at"]
        <= row["started_at"]
        <= row["cutoff"]
        <= row["finished_at"]
        <= stamp
    ):
        raise InvalidLedger("候选方法输入与冻结时间或身份不匹配")
    if (
        not anchor["strict"]
        or not row["strict_blind"]
        or instant(stamp) + LEAD > instant(row["deadline"])
        or instant(stamp) - instant(row["cutoff"]) > FRESH
        or event_identity.blocked(t, row["event_id"], stamp, "method", ID)
        or row["fid"]
        and not t.scalar(
            f"SELECT 1 FROM freezes z WHERE z.id=? AND {t.eligible('z.id', strict=True)}",
            [row["fid"]],
        )
    ):
        return None
    return entry, anchor, t.all(_MATERIAL + " AND r.research_id=? ORDER BY e.id", [anchor["study"]])


_MATERIAL = """SELECT r.research_id,r.payload,e.id,e.available_at,e.fetched_at,
                  e.digest,e.isolation,e.trust,e.retention
               FROM readings r JOIN evidence e ON e.id=r.evidence_id WHERE r.consumer='specialist'"""


def _reconstruct(entry, anchor, docs):
    """Reproduce the whole record using only the specialist's exact retained inputs."""
    if not docs or len({doc["payload"] for doc in docs}) != 1:
        raise InvalidLedger("候选方法缺少唯一专业输入")
    if not all(
        d["trust"] == "official"
        and d["retention"] == "facts"
        and d["isolation"] == "structured"
        and d["research_id"] == anchor["study"]
        and max(d["available_at"], d["fetched_at"]) <= anchor["cutoff"]
        for d in docs
    ):
        raise InvalidLedger("非官方或事后材料不能进入研究对照")
    raw = docs[0]["payload"]
    model = MODELS[entry["model"]]
    x = json.loads(raw)
    count = len(x["history"]) + sum(len(s) for s in x.get("prior_segments", []))
    # A conservative common clock for every observation in this retained version.
    available = max(instant(max(d["available_at"], d["fetched_at"])) for d in docs)
    try:
        estimate = model.predict(
            **x, cutoff_at=instant(anchor["cutoff"]), available_at=[available] * count
        )
        p = number(estimate["probability"])
        if estimate["version"] != model.VERSION or not estimate.get("method"):
            raise InvalidLedger("候选版本不符")
    except Abstain as exc:
        estimate = dict(probability=None, version=model.VERSION, rationale=str(exc))
        p = None
    return dict(
        **anchor,
        model=entry["model"],
        probability=p,
        estimate=estimate,
        input_sha256=sha(raw.encode()),
        available_at=iso(available),
        evidence=[d["id"] for d in docs],
    )


def execute(db: Ledger, aid: str, *, lease=None):
    rid = key("method_readout", aid)
    with db.tx() as t:
        if t.scalar("SELECT 1 FROM artifacts WHERE id=?", [rid]):
            return dict(reused=True, official=False)
        selected = _source(t, aid, db.now())
    if not selected:
        return dict(skipped=True, reason="候选算法的独立资格或签发时限已失效")
    entry, anchor, docs = selected
    for doc in docs:
        EvidenceStore(db).body(doc)
    detail = _reconstruct(entry, anchor, docs)
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        stamp = db.now()
        if not _source(t, aid, stamp):
            return dict(skipped=True, reason="计算后窗口已关闭，禁止追补历史")
        stored = t.insert(
            "artifacts",
            id=rid,
            kind="method_readout",
            created_at=stamp,
            detail=dumps(detail),
            ignore=True,
        )
    return dict(
        recorded=stored,
        arm=entry["model"],
        decision="forecast" if detail["probability"] is not None else "refuse",
        official=False,
    )


def _records(t: Tx, stamp: str):
    entries, inputs, outcomes = {}, {}, {}
    for row in t.all(
        """SELECT * FROM artifacts WHERE kind IN ('method_entry','method_input','method_readout')
                      AND created_at<=? ORDER BY created_at,id""",
        [stamp],
    ):
        data = json.loads(row["detail"])
        if row["kind"] == "method_entry":
            if (
                data["protocol"] != ID
                or row["id"] != key("method", ID, data["event_id"])
                or data["model"] not in MODELS
            ):
                raise InvalidLedger("候选登记不一致")
            entries[row["id"]] = dict(data, registered_at=row["created_at"])
            continue
        aid = data["entry"]
        if row["id"] != key(row["kind"], aid):
            raise InvalidLedger("候选记录未经授权")
        pack = inputs if row["kind"] == "method_input" else outcomes
        pack[aid] = (data, row["created_at"])
    if inputs.keys() - entries.keys() or outcomes.keys() - inputs.keys():
        raise InvalidLedger("候选对照存在未登记记录")
    return entries, inputs, outcomes


def _materials(t: Tx, inputs, outcomes):
    docs = defaultdict(list)
    for batch in batched((inputs[aid][0]["study"] for aid in outcomes), 400):
        placeholders = ",".join("?" for _ in batch)
        for doc in t.all(
            _MATERIAL + f" AND r.research_id IN ({placeholders}) ORDER BY r.research_id,e.id",
            batch,
        ):
            docs[doc["research_id"]].append(doc)
    return docs


def snapshot(t: Tx, at: datetime, view=None):
    from .science import _load

    plan = _protocol(t)
    if not plan or plan["created_at"] > iso(at):
        return dict(registered=False, official=False, methods=[])
    end = instant(plan["created_at"]) + TEST
    now = min(at, end)
    if view is None or view.now != now:
        view = _load(t, now, "benchmark")
    entries, inputs, outcomes = _records(t, iso(now))
    first = event_identity.first_entries(view.identities, entries)
    material = _materials(t, inputs, outcomes)
    first_terminal = {}
    for study in view.research.values():
        if study["decision"] in ("forecast", "refuse"):
            first_terminal[study["question_id"]] = min(
                study["finished_at"], first_terminal.get(study["question_id"], study["finished_at"])
            )
    refs = {
        f.group_id: f for f in view.forecasts if f.arm == "specialist" and f.eligible and f.blind
    }
    groups = []
    for kind, model in MODELS.items():
        assigned = {k: v for k, v in entries.items() if v["model"] == kind}
        pending = completed = declined = excluded = 0
        live, ref, paired, paired_ref = [], [], [], []
        gains, observations, pair_gains = [], [], []
        answered = reference_answered = missing = short_lead = 0
        for aid, record in assigned.items():
            qid = record["question_id"]
            q = view.questions.get(qid)
            if (
                not q
                or q.cohort != "benchmark"
                or view.identities.original(q)[0] != record["event_id"]
                or record["rule_hash"] != view.rule_hashes[qid]
                or record["registered_at"] != iso(q.registered_at)
                or record["registered_at"] < plan["created_at"]
                or not q.registered_at + LEAD + FRESH < q.closes_at <= end
            ):
                raise InvalidLedger("候选登记与题目不符")
            if aid not in first:
                continue
            anchor, signed = inputs.get(aid, ({}, None))
            fid = anchor.get("freeze_id")
            if signed:
                study = view.research.get(anchor["study"])
                if (
                    not study
                    or study["question_id"] != qid
                    or study["decision"] not in ("forecast", "refuse")
                    or study["finished_at"] != signed
                    or signed != first_terminal.get(qid)
                    or study["freeze_id"] != fid
                    or (not fid and study["decision"] != "refuse")
                    or study["cutoff"] != anchor["cutoff"]
                    or bool(study["strict_blind"]) is not anchor["strict"]
                    or not record["registered_at"]
                    <= study["started_at"]
                    <= study["cutoff"]
                    <= signed
                ):
                    raise InvalidLedger("候选未绑定首次终态研究")
            if (
                qid in view.disputed
                or fid in view.experiment_exclusions
                or (signed and not anchor["strict"])
            ):
                excluded += 1
                continue
            base = refs.get(fid)
            if base and (base.question_id != qid or iso(base.issued_at) != signed):
                raise InvalidLedger("对照来自其他批次")
            item, issued = outcomes.get(aid, ({}, None))
            p = item.get("probability")
            if issued:
                if (
                    not signed <= issued <= iso(instant(anchor["cutoff"]) + FRESH)
                    or instant(issued) + LEAD > q.closes_at
                    or dumps(item) != dumps(_reconstruct(record, anchor, material[anchor["study"]]))
                ):
                    raise InvalidLedger("候选计算与签发资料不一致")
                completed += 1
                declined += p is None
            elif now > min(
                q.closes_at - LEAD, instant(anchor["cutoff"]) + FRESH if signed else q.closes_at
            ):
                missing += 1
            if not q.scorable(now):
                pending += 1
                continue
            # First public knowledge may come from another threshold or cohort.
            public = min(
                q.known_at or q.resolved_at, view.prior_events.get(q.event_id, q.resolved_at)
            )
            if public <= q.registered_at:
                excluded += 1
                continue
            cutoff = min(q.deadline, public) - LEAD
            # A post-registration surprise can invalidate one or both signed
            # answers. It cannot remove the preassigned event from service.
            short_lead += q.registered_at > cutoff
            left = p if issued and instant(issued) <= cutoff else None
            right = base.probability if base and base.issued_at <= cutoff else None
            answered += left is not None
            reference_answered += right is not None
            y = q.outcome
            lp = FALLBACK if left is None else left
            rp = FALLBACK if right is None else right
            live.append((lp, y))
            ref.append((rp, y))
            gain = (rp - y) ** 2 - (lp - y) ** 2
            gains.append((q.event_id, gain))
            # A signed refusal is terminal. A missing answer is known only
            # when the applicable signing window has expired.
            limit = q.closes_at - LEAD
            if signed:
                limit = min(limit, instant(anchor["cutoff"]) + FRESH)
            joint = instant(issued) if issued and instant(issued) <= cutoff else limit
            observed = replace(q, known_at=public)
            observations.append((observed, max(q.registered_at, min(joint, public)), gain))
            if left is not None and right is not None:
                paired.append((left, y))
                paired_ref.append((right, y))
                pair_gains.append((q.event_id, gain))
        test = clustered_test(gains, alpha=0.025)
        paired_test = clustered_test(pair_gains, alpha=0.025)
        groups.append(
            dict(
                model=kind,
                title=LABELS[kind],
                version=model.VERSION,
                assigned=len(first.intersection(assigned)),
                completed=completed,
                refused=declined,
                missing=missing,
                short_lead=short_lead,
                excluded=excluded,
                pending=pending,
                events=test["events"],
                answered=answered,
                reference_answered=reference_answered,
                coverage=answered / len(live) if live else None,
                reference_coverage=reference_answered / len(live) if live else None,
                service_brier=score(live)["brier"],
                reference_brier=score(ref)["brier"],
                delta=test["gain"],
                interval=test["ci"],
                paired=len(paired),
                paired_delta=paired_test["gain"],
                paired_interval=paired_test["ci"],
                paired_brier=score(paired)["brier"],
                paired_reference_brier=score(paired_ref)["brier"],
                timing=timing_sensitivity(observations, alpha=0.025, min_gain=0.015)
                if observations
                else None,
            )
        )
    errors = sum(
        json.loads(s["detail"])["plan"] == ID
        for s in t.all(
            "SELECT detail FROM artifacts WHERE kind='research_error' AND created_at<=?", [iso(now)]
        )
    )
    return dict(
        registered=True,
        registered_at=plan["created_at"],
        test_at=iso(end),
        as_of=iso(now),
        errors=errors,
        methods=groups,
        can_promote=False,
        official=False,
        note="仅作诊断。按事件登记，单列实际配对，缺答按 0.5 评估服务。不会更改现役策略或正式分数。",
    )


def report(db: Ledger):
    with db.tx() as t:
        return snapshot(t, db.clock())
