"""Reproduce issue seals, retained determinations and published loss entries offline."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict

from . import PROTOCOL, backup, market
from .common import DOMAINS, instant
from .db import InvalidLedger, Ledger
from .evidence import EvidenceStore
from .metrics import score
from .rules import Observation, Rule, resolve
from .science import _exclusions


def require(condition: bool, why: str):
    if not condition:
        raise InvalidLedger(why)


def audit(db: Ledger) -> dict:
    """Read one consistent snapshot. Never retrieve later evidence or call a model."""
    store = EvidenceStore(db)
    with db.tx() as t:
        stamp = db.now()
        backup._relations(t)
        blocked, blind = _exclusions(t, instant(stamp))
        counts = {name: t.scalar(f'SELECT count(*) FROM "{name}"') for name in backup.TABLES}
        object_count = 0
        for doc in t.stream("SELECT DISTINCT digest FROM evidence ORDER BY digest"):
            store.body(doc)
            object_count += 1
        # _relations has already bound each manifest to its exact reading set.
        # Check the temporal and source predicates on that same set without
        # keeping every edition of every unrelated document in memory.
        invalid = t.one("""SELECT 1 FROM readings i
            JOIN research x ON x.id=i.research_id JOIN freezes z ON z.research_id=x.id
            LEFT JOIN evidence e ON e.id=i.evidence_id
            WHERE e.id IS NULL OR e.fetched_at>x.cutoff OR e.available_at>x.cutoff
            OR e.retention='metadata' OR e.isolation NOT IN ('structured','screened')
            OR (x.strict_blind<>0 AND e.isolation<>'structured') LIMIT 1""")
        require(not invalid, "冻结输入晚于截止或不符合隔离范围")
        registered = t.all("""SELECT q.id,q.event_id,q.adapter,q.rule_json,q.deadline,
           e.domain,g.protocol,g.registered_at
           FROM questions q JOIN events e ON q.event_id=e.id
           JOIN registrations g ON g.question_id=q.id ORDER BY q.created_at""")
        require(
            len(registered) == counts["questions"] == counts["registrations"], "存在无登记的题目"
        )
        questions = {q["id"]: q for q in registered}
        arms = defaultdict(dict)
        for row in t.stream("""SELECT question_id,freeze_id,arm,method,probability,cutoff,created_at
                               FROM forecasts"""):
            q = questions[row["question_id"]]
            require(
                q["protocol"] == PROTOCOL
                and q["registered_at"] <= row["cutoff"] <= row["created_at"] < q["deadline"],
                "签发时间越过登记、输入截止或题目截止",
            )
            arms[row["freeze_id"]][row["arm"]] = row
        domains = {
            name: dict(
                registered=0,
                answered=0,
                strict=0,
                agent=0,
                refusals=0,
                refusals_without_freeze=0,
                refused_questions=0,
                unanswered_refused=0,
            )
            for name in DOMAINS
        }
        for q in registered:
            domains[q["domain"]]["registered"] += 1
        seen = defaultdict(set)
        first = {}
        for row in t.stream("""SELECT z.id,z.question_id,z.frozen_at,r.decision,r.strict_blind,r.cutoff,z.manifest
                FROM freezes z JOIN research r ON r.id=z.research_id ORDER BY z.frozen_at,z.id"""):
            group = row["id"]
            q = questions[row["question_id"]]
            manifest = json.loads(row["manifest"])
            require(
                set(arms[group]) - set(manifest["arms"]) <= {"market", "blend"},
                "存在未承诺的独立预测臂",
            )
            require(bool(manifest["evidence_ids"]), "无可回放的冻结输入")
            if group in blocked:
                continue
            if row["decision"] == "refuse":
                require("official" not in arms[group], "拒答出现正式概率")
                continue
            require(
                {"official", "baseline", "specialist", "calibrated", "raw"} <= set(arms[group]),
                "缺少必要签发臂",
            )
            for category, qualified in (
                ("answered", True),
                ("strict", row["strict_blind"] and group not in blind),
                ("agent", "agent" in arms[group]),
            ):
                if qualified and q["id"] not in seen[category]:
                    domains[q["domain"]][category] += 1
                    seen[category].add(q["id"])
            first.setdefault(
                q["domain"],
                dict(
                    question_id=q["id"],
                    freeze_id=group,
                    adapter=q["adapter"],
                    frozen_at=row["frozen_at"],
                    cutoff=row["cutoff"],
                    evidence=len(manifest["evidence_ids"]),
                    method=arms[group]["specialist"]["method"],
                ),
            )
        # A statistical abstention may precede every scoreable arm. Count attempts
        # separately from distinct questions and the absence of a valid answer.
        for row in t.stream("""SELECT r.question_id,b.id AS freeze_id FROM research r
                          LEFT JOIN freezes b ON r.id=b.research_id WHERE r.decision='refuse'"""):
            if row["freeze_id"] in blocked:
                continue
            qid = row["question_id"]
            domain = domains[questions[qid]["domain"]]
            domain["refusals"] += 1
            domain["refusals_without_freeze"] += int(row["freeze_id"] is None)
            if qid not in seen["refused"]:
                seen["refused"].add(qid)
                domain["refused_questions"] += 1
                domain["unanswered_refused"] += int(qid not in seen["answered"])
        for domain in domains.values():
            domain["unanswered"] = domain["registered"] - domain["answered"]

        matches = []
        paired = {fid for fid, group in arms.items() if "market" in group or "blend" in group}
        for quote in t.stream("""SELECT m.*,z.frozen_at,z.question_id FROM quotes m
                          JOIN freezes z ON z.id=m.freeze_id ORDER BY m.fetched_at"""):
            fid = quote["freeze_id"]
            group = arms[fid]
            require({"market", "official", "blend"} <= set(group), "报价缺少同批对照")
            paired.discard(fid)
            document = t.one("SELECT * FROM evidence WHERE id=?", [quote["evidence_id"]])
            require(
                quote["frozen_at"] < quote["fetched_at"] <= group["market"]["created_at"]
                and document
                and document["isolation"] == "quote",
                "报价时序不合格",
            )
            q = questions[quote["question_id"]]
            rule = Rule.model_validate_json(q["rule_json"])
            receipt = t.one(
                """SELECT source_date,snapshot FROM checks
                         WHERE evidence_id=? AND checked_at=?""",
                [document["id"], quote["fetched_at"]],
            )
            require(
                document["url"] == market.KALSHI + quote["contract"]
                and document["trust"] == "market"
                and quote["contract"] == market.contract(rule)
                and receipt
                and receipt["source_date"] == quote["observed_at"]
                and receipt["snapshot"] == json.loads(document["metadata"])["signature"],
                "市场合约、公开来源或时间收据不一致",
            )
            read = instant(quote["fetched_at"])
            issued = instant(quote["frozen_at"])
            require(
                instant(group["market"]["created_at"]) - issued <= market.MAX_SKEW
                and group["market"]["created_at"] == group["blend"]["created_at"],
                "同期报价窗口已关闭",
            )
            bid, ask, mid = market.parse(rule, json.loads(store.body(document)), read)
            require(
                (bid, ask) == (quote["bid"], quote["ask"])
                and abs(group["market"]["probability"] - mid) < 1e-12,
                "报价中点不符",
            )
            expected = market.blend(
                group["official"]["probability"],
                mid,
                frozen_at=issued,
                market_read_at=read,
                market_as_of=instant(quote["observed_at"]),
                max_quote_age=market.MAX_AGE,
                event_id=q["event_id"],
            )
            require(
                abs(expected["probability"] - group["blend"]["probability"]) < 1e-12,
                "融合概率复算不符",
            )
            matches.append(
                dict(
                    question_id=quote["question_id"],
                    freeze_id=fid,
                    frozen_at=quote["frozen_at"],
                    read_at=quote["fetched_at"],
                    contract=quote["contract"],
                    independent=group["official"]["probability"],
                    market=mid,
                    blend=group["blend"]["probability"],
                    excluded=fid in blocked,
                    blind_exclusion=fid in blind,
                )
            )
        require(not paired, "市场或融合对照缺少同批正式报价回执")
        decisions = []
        for row in t.stream("""SELECT r.*,a.observations,a.evidence_ids,x.reason AS disqualified
            FROM resolutions r JOIN adjudications a ON a.id=r.adjudication_id
            LEFT JOIN exclusions x ON x.resolution_id=r.id ORDER BY r.verified_at"""):
            q = questions[row["question_id"]]
            required = json.loads(row["evidence_ids"])
            require(
                bool(required)
                and all(
                    t.scalar(
                        """SELECT 1 FROM evidence WHERE id=? AND trust='official'
                           AND isolation='structured' AND fetched_at<=?""",
                        [e, row["verified_at"]],
                    )
                    for e in required
                ),
                "判定证据缺失或并非官方留存资料",
            )
            obs = [Observation.model_validate(x) for x in json.loads(row["observations"])]
            result = resolve(
                Rule.model_validate_json(q["rule_json"]), obs, now=instant(row["verified_at"])
            )
            require(
                result.status == row["status"]
                and result.outcome == row["outcome"]
                and set(result.evidence_ids) <= set(required),
                "根据冻结规则不能复现判定",
            )
            decisions.append(
                dict(
                    question_id=q["id"],
                    outcome=result.outcome,
                    verified_at=row["verified_at"],
                    disputed=bool(row["disqualified"]),
                    evidence_ids=required,
                )
            )
        missing = t.one(
            f"""SELECT f.id FROM forecasts f JOIN resolutions r ON r.question_id=f.question_id
                LEFT JOIN scores s ON s.forecast_id=f.id AND s.resolution_id=r.id
                WHERE r.status='verified' AND f.created_at<r.observed_at AND s.id IS NULL
                  AND {t.eligible("f.freeze_id")} LIMIT 1"""
        )
        require(not missing, "缺少应有的同题评分记录")
        eligible = Counter()
        for row in t.stream("""SELECT s.brier,s.log_loss,s.created_at AS scored_at,f.arm,f.probability,f.freeze_id,
              f.question_id,f.created_at,r.outcome,r.question_id AS result_qid,r.observed_at,r.verified_at,r.status,
              x.reason AS disputed FROM scores s JOIN forecasts f ON s.forecast_id=f.id
              JOIN resolutions r ON s.resolution_id=r.id LEFT JOIN exclusions x ON x.resolution_id=r.id"""):
            require(
                row["status"] == "verified"
                and row["question_id"] == row["result_qid"]
                and row["created_at"]
                < row["observed_at"]
                <= row["verified_at"]
                <= row["scored_at"],
                "错误真值或事后预测被计分",
            )
            losses = score([(row["probability"], row["outcome"])])
            for k in ("brier", "log_loss"):
                require(math.isclose(losses[k], row[k], rel_tol=0, abs_tol=1e-12), k + " 未能复算")
            if not row["disputed"] and row["freeze_id"] not in blocked:
                eligible[row["arm"]] += 1
        return dict(
            verified=True,
            protocol=PROTOCOL,
            as_of=stamp,
            counts=counts,
            objects=object_count,
            domains=domains,
            examples=first,
            quotes=matches,
            unmatched_receipts=t.scalar(
                "SELECT count(*) FROM artifacts WHERE kind='quote_attempt'"
            ),
            adjudications=decisions,
            eligible_score_rows=dict(eligible),
            excluded_freezes=len(blocked),
            nonblind_exclusions=len(blind),
            note="refusals 按研究尝试计，含无冻结组的统计拒答。refused_questions 按题去重，unanswered_refused 只计没有有效签发的拒答题。分数行含历次更新，独立事件数及检验资格以 report 为准。",
        )
