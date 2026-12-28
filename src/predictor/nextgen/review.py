"""Private owner correspondence and deterministic re-examination of settlement holds."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta

from . import PROTOCOL, backup, contracts, polls, science, settlement
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .events import Identity
from .evidence import EvidenceStore
from .rules import Rule, check_pair, resolve
from .sources import Feed

_KIND = "owner_review"
_R07 = re.compile(
    r"Conflict: 截止后收录快照的结果或最早可知时刻不一致，需复核证据 (src_[0-9a-f]{24})"
)
_DIAGNOSTICS = {
    "exclusion": "已有核验被排除，保留原结果、评分和隔离记录",
    "closed": "已有终态结果，只能追加意见",
    "calendar": "存在首发日历变更或独立来源告警，后续日程恢复不能证明首发时刻",
    "clock": "存在早知或时钟异常，不能以复核时间替代首次可知时间",
    "no_evidence": "原判定未绑定证据，人工说明不能补作证明",
    "snapshot": "核对两份原件的申报口径、最早时点和全部历史快照",
    "other": "没有可重现的已知技术误报，继续隔离",
}
_CASES = """
    SELECT a.id AS review_id, 'adjudication' AS kind, a.question_id, q.title, q.adapter,
           a.rule_hash, a.reason, a.created_at, a.evidence_ids, r.id AS resolution_id
    FROM adjudications a JOIN questions q ON q.id=a.question_id
    LEFT JOIN resolutions r ON r.question_id=q.id
    WHERE a.status='review' AND q.cohort<>'replay'
    UNION ALL
    SELECT x.id, 'exclusion', q.id, q.title, q.adapter, a.rule_hash, x.reason, x.created_at,
           COALESCE(refs.detail,a.evidence_ids), r.id
    FROM exclusions x JOIN resolutions r ON x.resolution_id=r.id
    JOIN questions q ON q.id=r.question_id
    JOIN adjudications a ON a.id=r.adjudication_id AND a.question_id=q.id
    LEFT JOIN artifacts refs ON refs.id='evidence_'||x.id AND refs.kind='exclusion_evidence'
    WHERE q.cohort<>'replay'
"""


def evidence_ids(stored: str, reason: str) -> list[str]:
    """Older snapshot holds stored the second reference only in the diagnostic."""
    ids = json.loads(stored)
    if not isinstance(ids, list) or not all(type(i) is str and i for i in ids):
        raise InvalidLedger("复核证据清单无效")
    if match := _R07.fullmatch(reason):
        ids.append(match[1])
    return list(dict.fromkeys(ids))


def _case(row: dict, calendars: set[str]) -> dict:
    ids = evidence_ids(row["evidence_ids"], row["reason"])
    if row["kind"] == "exclusion":
        category = "exclusion"
    elif row["resolution_id"] is not None:
        category = "closed"
    elif row["question_id"] in calendars or "冻结日程" in row["reason"]:
        category = "calendar"
    elif row["reason"] == "登记前结果已可知，或可知时间出现异常":
        category = "clock"
    elif not ids:
        category = "no_evidence"
    else:
        category = "snapshot" if _R07.fullmatch(row["reason"]) else "other"
    return {
        **row,
        "evidence_ids": ids,
        "category": category,
        "diagnosis": _DIAGNOSTICS[category],
    }


def _find(t: Tx, qid: str, review_id: str) -> dict:
    if type(qid) is not str or type(review_id) is not str:
        raise ValueError("需要题号和复核编号")
    rows = t.all(
        f"SELECT * FROM ({_CASES}) c WHERE c.question_id=? AND c.review_id=?", [qid, review_id]
    )
    if len(rows) != 1:
        raise KeyError("没有对应的独立核验复核记录")
    case = _case(rows[0], science._calendar_reviews(t, None))
    rule = t.one("SELECT rule_json,rule_hash FROM questions WHERE id=?", [qid])
    if not sha(rule["rule_json"].encode()) == rule["rule_hash"] == case["rule_hash"]:
        raise InvalidLedger("复核与冻结判据不符")
    return case


def _history(t: Tx, qid: str | None = None) -> dict:
    history = defaultdict(list)
    for row in t.all("SELECT * FROM artifacts WHERE kind=? ORDER BY created_at,id", [_KIND]):
        entry = json.loads(row["detail"])
        if row["id"] != key("owner", entry):
            raise InvalidLedger("复核记录摘要不符")
        if qid is None or qid == entry["question_id"]:
            history[entry["review_id"]].append(
                {**entry, "id": row["id"], "created_at": row["created_at"]}
            )
    return history


def _pending(t: Tx) -> list[dict]:
    calendars = science._calendar_reviews(t, None)
    return [
        _case(r, calendars)
        for r in t.all(
            f"""SELECT * FROM ({_CASES}) c WHERE resolution_id IS NULL OR kind='exclusion'
                ORDER BY created_at,review_id"""
        )
    ]


def list_reviews(t: Tx) -> list[dict]:
    """Read within the dashboard's own snapshot. Never send the text of notes to a view."""
    history = _history(t)
    result = []
    for case in _pending(t):
        entries = history[case["review_id"]]
        result.append(
            dict(
                **case,
                status="review",
                note_count=sum(e["action"] in ("note", "handoff") for e in entries),
                handed_off=any(e["action"] == "handoff" for e in entries),
                last_action_at=entries[-1]["created_at"] if entries else None,
            )
        )
    return result


def review_detail(db: Ledger, qid: str, review_id: str) -> dict:
    """Private CLI only. Resolved cases stay addressable by their original IDs."""
    with db.tx() as t:
        case = _find(t, qid, review_id)
        evidence = []
        for eid in case["evidence_ids"]:
            item = t.one(
                """SELECT id,title,digest,version,fetched_at,trust,isolation FROM evidence
                     WHERE id=?""",
                [eid],
            ) or {"id": eid, "missing": True}
            try:
                item.update(_reference(db, t, case, eid), intact=True)
            except (InvalidLedger, ValueError, TypeError, KeyError, OSError):
                item["intact"] = False
            evidence.append(item)
        terminal = t.scalar(
            """SELECT r.status FROM resolutions r WHERE r.question_id=?
               AND NOT EXISTS(SELECT 1 FROM exclusions x WHERE x.resolution_id=r.id)""",
            [qid],
        )
        return {
            **case,
            "status": terminal or "review",
            "evidence": evidence,
            "history": _history(t, qid)[review_id],
        }


def _append(t: Tx, case: dict, stamp: str, **fields) -> dict:
    # Scope by the immutable hold, not by mutable queue position or event identity.
    entry = {k: case[k] for k in ("question_id", "review_id", "rule_hash")}
    entry.update(fields)
    rid = key("owner", entry)
    detail = dumps(entry)
    added = t.insert("artifacts", id=rid, kind=_KIND, created_at=stamp, detail=detail, ignore=True)
    if not added:
        old = t.one("SELECT * FROM artifacts WHERE id=?", [rid])
        if old["kind"] != _KIND or old["detail"] != detail or old["created_at"] > stamp:
            raise InvalidLedger("复核记录冲突或时钟回退")
        stamp = old["created_at"]
    return {"id": rid, "review_id": case["review_id"], "created_at": stamp, "reused": not added}


def _reference(db: Ledger, t: Tx, case: dict, eid: str) -> dict:
    doc, check = polls.source_receipt(t, eid, case["created_at"])
    try:
        EvidenceStore(db).body(doc)
    except OSError:
        raise InvalidLedger("证据原件不可读") from None
    ref = {k: doc[k] for k in ("id", "digest", "version", "fetched_at")}
    return {
        **ref,
        "check_id": check["id"],
        "checked_at": check["checked_at"],
        "source_date": check["source_date"],
    }


def add_note(
    db: Ledger,
    qid: str,
    review_id: str,
    *,
    note: str,
    evidence_ids: tuple[str, ...] | list[str] = (),
    action: str = "note",
) -> dict:
    """Append a note or a local handoff receipt. Text is never interpreted as evidence."""
    if type(action) is not str or action not in ("note", "handoff"):
        raise ValueError("仅允许注记或转交")
    if type(note) is not str or not note.strip() or len(note) > 1000 or not note.isprintable():
        raise ValueError("请提供 1 至 1000 字的单行复核说明")
    try:
        backup._private(note.encode())
    except InvalidLedger:
        raise ValueError("复核说明不得含凭据") from None
    if type(evidence_ids) not in (tuple, list) or any(type(i) is not str for i in evidence_ids):
        raise ValueError("证据编号须为字符串列表")
    with db.tx(write=True) as t:
        case = _find(t, qid, review_id)
        stamp = db.now()
        if stamp < case["created_at"]:
            raise InvalidLedger("复核时间早于待办")
        if not set(evidence_ids) <= set(case["evidence_ids"]):
            raise ValueError("证据不属于该待办")
        refs = [_reference(db, t, case, eid) for eid in sorted(set(evidence_ids))]
        return _append(t, case, stamp, action=action, evidence=refs, note=note)


class _Hold(Exception):
    """Fixed diagnostic text suitable for a private receipt."""


def _require(condition, reason="原件或收据不足以重建当时的核验"):
    if not condition:
        raise _Hold(reason)


def _sec_feed(db: Ledger, doc: dict, cik: str, subject: str) -> Feed:
    """Invert only the facts-v1 EDGAR projection. Never guess coverage from the URL."""
    body = EvidenceStore(db).body(doc)
    rows = json.loads(body)
    _require(isinstance(rows, list) and rows and dumps(rows) == body)
    item = rows[0]["item"]
    _require(item in ("1.01", "2.01", "2.02", "10-Q", "10-K"))
    form = item if item.startswith("10-") else "8-K"
    name = item if form == item else f"8-K Item {item}"
    title = f"{subject} · {name}"
    attrs = {k: doc[k] for k in ("url", "source", "title", "summary", "published_at")}
    attrs.update(metadata={"parser": "facts-v1"}, cites=[])
    meta = json.loads(doc["metadata"])
    if "verification" in meta:
        attrs["metadata"]["verification"] = meta["verification"]
    signature = sha(dumps([attrs, doc["digest"], "official", "facts", "structured"]).encode())
    _require(
        (doc["trust"], doc["retention"], doc["isolation"]) == ("official", "facts", "structured")
        and doc["source"] == "data.sec.gov"
        and doc["title"] == f"SEC EDGAR · {title}"
        and meta["parser"] == "facts-v1"
        and meta["signature"] == signature
        and doc["id"] == key("src", doc["url"], doc["version"], signature)
        and doc["published_at"] == rows[-1]["at"] <= doc["available_at"] <= doc["fetched_at"]
    )
    last = ""
    accessions = set()
    for r in rows:
        _require(
            set(r) == {"at", "accession", "form", "item"}
            and (r["form"], r["item"]) == (form, item)
            and re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", r["accession"])
            and r["accession"] not in accessions
            and last < r["at"] == iso(r["at"])
        )
        accessions.add(r["accession"])
        last = r["at"]
    return Feed(
        f"corporate:{cik}:{item}",
        "corporate",
        Identity("sec-cik", cik, subject),
        title,
        "SEC " + name,
        "次",
        doc["url"],
        rows,
        [doc],
        instant(doc["fetched_at"]),
        coverage_start=instant(rows[0]["at"]),
    )


def _archive(db: Ledger, t: Tx, q: dict, rule: Rule, case: dict, stamp: str) -> tuple[Feed, list]:
    """Reproduce the old cross-form comparison and examine every same-directory version."""
    _, cik, _ = q["adapter"].split(":")
    _require(rule.source == f"https://data.sec.gov/submissions/CIK{cik}.json")
    target, prior = case["evidence_ids"]
    feeds, receipts = {}, defaultdict(list)
    filings = {}
    previous = None
    for doc in t.all("SELECT * FROM evidence WHERE url=? ORDER BY version", [rule.source]):
        _require(doc["prior_id"] == previous and doc["version"] == len(feeds) + 1)
        _require(not previous or feeds[previous].fetched_at <= instant(doc["fetched_at"]))
        previous = doc["id"]
        feeds[previous] = _sec_feed(db, doc, cik, rule.subject)
        # One 8-K can cover several items, but its form and first acceptance cannot change.
        # Include receipts before the window, even when they never contained a window hit.
        for row in feeds[previous].rows:
            fact = row["form"], row["at"]
            _require(
                filings.setdefault(row["accession"], fact) == fact,
                "同一申报编号的表单或接收时间发生变化",
            )
    for c in t.all(
        """SELECT c.* FROM checks c JOIN evidence e ON c.evidence_id=e.id
           WHERE e.url=? ORDER BY c.checked_at,c.id""",
        [rule.source],
    ):
        eid, checked = c["evidence_id"], c["checked_at"]
        doc = feeds[eid].evidence[0]
        _require(
            doc["fetched_at"] <= checked <= stamp
            and checked == iso(checked)
            and c["id"] == key("check", eid, checked)
            and c["snapshot"] == json.loads(doc["metadata"])["signature"]
        )
        receipts[eid].append(c)
    _require(
        all(
            receipts[i] and receipts[i][0]["checked_at"] == f.evidence[0]["fetched_at"]
            for i, f in feeds.items()
        )
    )
    end = iso(rule.window_end)
    refs = []
    for eid in (target, prior):
        # One unambiguous observation per side at decision time. A later fetch cannot repair it.
        checks = [c for c in receipts[eid] if end <= c["checked_at"] <= case["created_at"]]
        _require(len(checks) == 1)
        check = checks[0]
        at = instant(check["checked_at"])
        _require(
            check["source_date"]
            and rule.window_end <= instant(check["source_date"]) <= at
            and at - instant(check["source_date"]) <= timedelta(minutes=15)
        )
        refs.append(_reference(db, t, case, eid))
    current, other = feeds[target], feeds[prior]
    _require(
        current.adapter == q["adapter"]
        and current.rows[0]["form"] != other.rows[0]["form"]
        and refs[1]["checked_at"] < refs[0]["checked_at"]
        and current.coverage_start <= rule.window_start,
        "无法证明是不同申报表单被混比",
    )

    def hits(feed):
        return [r for r in feed.rows if rule.window_start <= instant(r["at"]) < rule.window_end]

    expected = hits(current)
    _require(
        [r["at"] for r in expected[:1]] != [r["at"] for r in hits(other)[:1]],
        "两份原件无法重现旧误报",
    )
    for eid, f in feeds.items():
        if f.adapter != q["adapter"]:
            continue
        observed = hits(f)
        if observed or receipts[eid][-1]["checked_at"] >= end:
            _require(observed == expected, "同一表单的窗口记录曾经冲突")
    if not expected:
        _require(
            not t.one("SELECT id FROM artifacts WHERE id=?", [key("observed", q["id"])]),
            "已有窗口内事件记录，不能改判未发生",
        )
    # At enrollment verify that the immutable rule is exactly the one for this projection.
    seeds = t.all(
        """SELECT evidence_id,at FROM timeline WHERE event_id=? AND kind='evidence' AND at<=?
           ORDER BY at DESC,id""",
        [q["event_id"], q["created_at"]],
    )
    _require(seeds and (len(seeds) == 1 or seeds[0]["at"] != seeds[1]["at"]))
    # An unchanged directory keeps its original evidence.fetched_at. Only a receipt
    # available at enrollment can re-establish the proposal's freshness.
    seed_id = seeds[0]["evidence_id"]
    times = [c["checked_at"] for c in receipts[seed_id] if c["checked_at"] <= seeds[0]["at"]]
    _require(times)
    seed = replace(feeds[seed_id], fetched_at=instant(times[-1]))
    proposal = contracts.propose(seed, now=instant(q["created_at"]), until=rule.window_end)
    params = json.loads(q["params"])
    _require(
        seed.adapter == current.adapter
        and proposal.rule == rule
        and iso(proposal.deadline) == q["deadline"]
        and key("ev", key("ent", "sec-cik", cik), proposal.cluster) == q["event_id"]
        and isinstance(params, dict)
        and all(params.get(k) == v for k, v in proposal.params.items())
    )
    return replace(current, fetched_at=instant(refs[0]["checked_at"])), refs


def _replay(db: Ledger, t: Tx, case: dict, stamp: str):
    qid = case["question_id"]
    _require(case["category"] == "snapshot" and case["resolution_id"] is None, case["diagnosis"])
    _require(
        _R07.fullmatch(case["reason"])
        and re.fullmatch(r"corporate:[0-9]{10}:(?:1\.01|2\.0[12]|10-[QK])", case["adapter"]),
        "没有已知且可重现的技术误报，继续隔离",
    )
    _require(len(case["evidence_ids"]) == 2)
    target, _ = case["evidence_ids"]
    judges = t.all("SELECT * FROM adjudications WHERE question_id=?", [qid])
    _require(len(judges) == 1, "存在其他判定，不能解除隔离")
    a = judges[0]
    _require(
        a["id"] == case["review_id"] == key("judge", qid, "review", case["reason"], [target])
        and a["observations"] == "[]"
        and a["evidence_ids"] == dumps([target])
        and a["created_at"] < stamp
    )
    q = t.one(
        """SELECT q.*,g.registered_at,g.plan,g.protocol,g.fallback,e.domain
           FROM questions q JOIN registrations g ON g.question_id=q.id
           JOIN events e ON e.id=q.event_id WHERE q.id=?""",
        [qid],
    )
    _require(
        q
        and q["domain"] == "corporate"
        and q["protocol"] == PROTOCOL
        and q["created_at"] == q["registered_at"] < q["deadline"] <= a["created_at"]
        and sha(q["rule_json"].encode()) == q["rule_hash"] == a["rule_hash"]
    )
    _require(
        t.one(
            """SELECT 1 FROM alerts WHERE id=? AND level='review' AND question_id=?
               AND detail=? AND created_at=?""",
            [key("alert", a["id"]), qid, a["reason"], a["created_at"]],
        )
        and t.one(
            """SELECT 1 FROM timeline WHERE id=? AND event_id=? AND kind='review'
               AND detail=? AND evidence_id=? AND at=?""",
            [
                key("tl", q["event_id"], "review", a["id"], target),
                q["event_id"],
                a["reason"],
                target,
                a["created_at"],
            ],
        ),
        "原复核告警或时间线无法核实",
    )
    plan = json.loads(q["plan"])
    cohort = t.one("SELECT * FROM cohorts WHERE id=?", [plan.pop("cohort_id")])
    _require(
        cohort
        and cohort["cohort"] == q["cohort"]
        and cohort["plan"] == dumps(plan) in science._allowed_plans()
        and cohort["registered_at"] <= q["registered_at"] < cohort["test_at"]
        and q["fallback"] == plan["fallback"],
        "登记协议异常",
    )
    rule = Rule.model_validate_json(q["rule_json"])
    feed, refs = _archive(db, t, q, rule, case, stamp)
    obs, known, ids = settlement._proof(db, feed, rule, feeds=None)
    result = resolve(rule, [obs], now=instant(stamp))
    _require(
        result.status == "verified"
        and ids == [target]
        and result.evidence_ids == (target,)
        and q["registered_at"] < iso(known) <= a["created_at"],
        "独立判据或可知时刻未通过",
    )
    # The ordinary settle path may quarantine a peer. Owner review has no such authority.
    for peer in t.all(
        """SELECT q.rule_json,q.event_id,a.observations,a.reason,r.status,r.outcome,
                  r.observed_at,x.reason AS excluded
           FROM questions q JOIN adjudications a ON q.id=a.question_id
           LEFT JOIN resolutions r ON r.question_id=q.id
           LEFT JOIN exclusions x ON x.resolution_id=r.id
           WHERE q.id<>? AND (a.id=r.adjudication_id OR (a.status='review' AND r.id IS NULL))""",
        [qid],
    ):
        other = Rule.model_validate_json(peer["rule_json"])
        related = peer["event_id"] == q["event_id"] or (
            rule.source == other.source
            and rule.metric == other.metric
            and rule.window_start < other.window_end
            and other.window_start < rule.window_end
        )
        _require(
            not (
                qid in (peer["excluded"] or "")
                or qid in peer["reason"]
                or (
                    related
                    and (
                        peer["status"] != "verified"
                        or peer["excluded"] is not None
                        or peer["observed_at"] <= q["created_at"]
                    )
                )
                or check_pair(rule, result.outcome, other, peer["outcome"])
                or settlement._inconsistent_values([obs], peer["observations"], rule, other)
            ),
            "关联结果存在冲突、排除或早知风险",
        )
    return q, result, obs, known, ids, refs


def recheck_reviews(db: Ledger) -> dict:
    """Take the entire queue under the writer lock. Owner entries never select a case."""
    with db.tx(write=True) as t:
        stamp = db.now()
        rows = []
        verified = 0
        for case in _pending(t):
            qid = case["question_id"]
            info = dict(status="review", scored=0)
            if case["created_at"] > stamp:
                rows.append(
                    {
                        **info,
                        "question_id": qid,
                        "review_id": case["review_id"],
                        "reason": "复核时钟早于待办",
                    }
                )
                continue
            try:
                q, result, obs, known, ids, refs = _replay(db, t, case, stamp)
            except _Hold as exc:
                info["reason"] = str(exc)
            except (InvalidLedger, ValueError, TypeError, KeyError, OSError, OverflowError):
                info["reason"] = "无法验证原件、时点或登记，继续隔离"
            else:
                saved = settlement._record(t, q, stamp, result, [obs], known, ids)
                polls.record(t, q, stamp, saved, None, waiting=False)
                verified += 1
                info.update(
                    status="verified",
                    reason="已重现跨表单误报，按原判据重新核验",
                    scored=saved["scored"],
                    resolution_id=key("result", qid),
                    evidence=refs,
                )
            receipt = _append(t, case, stamp, action="recheck", **info)
            rows.append({**receipt, "question_id": qid, **info})
        return dict(verified=verified, held=len(rows) - verified, items=rows)
