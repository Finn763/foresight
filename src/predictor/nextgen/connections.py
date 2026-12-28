"""Link open questions using a cited release timetable or a sealed choice of research peer.

The relationship is an observation made now. It cannot change an old study, target,
eligibility, or label. A later signal requests fresh research, never a new probability.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict

from . import calendars, hypothesis_review, peer_release
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .events import calendar_change, relate
from .evidence import EvidenceStore, readable
from .rules import Rule
from .sources import DataError


def _open(t: Tx, at: str):
    return t.all(
        """SELECT q.* FROM questions q JOIN registrations g ON g.question_id=q.id
           WHERE q.cohort<>'replay' AND q.deadline>? AND q.created_at<=? AND g.registered_at<=?
             AND NOT EXISTS (SELECT 1 FROM resolutions r WHERE r.question_id=q.id AND r.verified_at<=?)
           ORDER BY q.created_at,q.id""",
        [at, at, at, at],
    )


def _rule(row):
    if sha(row["rule_json"].encode()) != row["rule_hash"]:
        raise InvalidLedger("关系所引用的问题判据不一致")
    return Rule.model_validate_json(row["rule_json"])


def _shared_report(db, t, at, live):
    """Confirm a shared *planned* date only. These series are different surveys."""
    cases = defaultdict(dict)
    for q in live:
        if q["adapter"] not in ("macro:UNRATE", "macro:PAYEMS") or calendar_change(t, q, at):
            continue
        rule = _rule(q)
        if (
            q["adapter"] != "macro:" + rule.metric
            or rule.measurement != "first_release"
            or not rule.period
            or json.loads(q["params"]).get("calendar") != calendars.EMPLOYMENT
        ):
            continue
        cases[(rule.period, iso(rule.window_end))].setdefault(rule.metric, q)
    for (period, release), pair in cases.items():
        if len(pair) != 2:
            continue
        a, b = pair["PAYEMS"], pair["UNRATE"]
        try:
            left, right = [
                calendars.for_enrollment(t, metric, period, instant(at))
                for metric in ("PAYEMS", "UNRATE")
            ]
        except DataError:
            continue
        if left != right:
            continue
        (month, scheduled, url), eid, manual = left
        if (month, iso(scheduled), url) != (period, release, calendars.EMPLOYMENT):
            continue
        proof = readable(t, eid, instant(at), strict=True)
        body = json.loads(EvidenceStore(db).body(proof))
        rows = body[url] if manual else body
        if rows.get(month) != release or proof["trust"] != "official":
            raise InvalidLedger("日历事实缺少对应来源")
        source = "人工核对的 BLS 与 OMB 参考日程" if manual else "BLS 直接日历"
        yield dict(
            upstream=a["event_id"],
            downstream=b["event_id"],
            kind="fact",
            basis=f"{source}将 {month[:7]} 非农和失业率列在同一份就业报告，计划于 {release} 公布。两项调查口径不同，实际公布时间仍待核实。",
            invalidation="公布计划变动、参考期改变或任一题停止出报后不再联动。",
            evidence_id=eid,
            evidence_ids=[eid],
            question_ids=[a["id"], b["id"]],
            freeze_ids=[],
            starts_at=max(a["created_at"], b["created_at"], proof["fetched_at"]),
            ends_at=min(a["deadline"], b["deadline"]),
            method="shared_employment_schedule",
            period=period,
            scheduled=release,
            manual=manual,
        )


def _latest(t, qid, at):
    return t.scalar(
        """SELECT f.freeze_id FROM forecasts f WHERE f.question_id=? AND f.arm='official'
           AND f.created_at<=? ORDER BY f.created_at DESC,f.id DESC LIMIT 1""",
        [qid, at],
    )


def _peers(db, t, at, live, skips):
    by_id = {q["id"]: q for q in live}
    by_adapter = defaultdict(list)
    for q in live:
        by_adapter[q["adapter"]].append(q)
    candidates = t.all(
        f"""SELECT h.id,h.question_id,h.scenario,s.started_at,f.freeze_id,f.created_at
            FROM hypotheses h JOIN research s ON s.id=h.research_id
            JOIN freezes b ON b.research_id=h.research_id
            JOIN forecasts f ON f.freeze_id=b.id AND f.arm='official'
            JOIN questions q ON q.id=h.question_id
            WHERE s.strict_blind=1 AND f.strict_blind=1 AND f.created_at<=? AND q.deadline>?
            AND h.scenario LIKE ? AND {t.eligible("b.id", strict=True)} ORDER BY h.created_at DESC,h.id""",
        [at, at, '%"driver":"peer_release"%'],
    )
    for item in candidates:
        q = by_id.get(item["question_id"])
        raw = json.loads(item["scenario"]).get("driver_spec") or {}
        if not q or raw.get("inverse") is not False or not raw.get("complete"):
            continue
        if item["freeze_id"] != _latest(t, q["id"], at):
            continue
        try:
            spec, _ = hypothesis_review._contract(t, item["id"])
            if item["created_at"] >= spec["window_end"] or at >= spec["window_end"]:
                continue
            peers = []
            for other in by_adapter[spec["adapter"]]:
                source = _rule(other)
                if (
                    other["event_id"] != q["event_id"]
                    and source.measurement == "event"
                    and source.source == spec["source"]
                    and source.subject == spec["entity_id"]
                    and source.metric == "stable_release"
                    and source.event_id == key("cycle", "stable_release", spec["baseline"]["at"])
                    and iso(source.window_start) <= spec["window_start"]
                    and iso(source.window_end) >= spec["window_end"]
                    and other["created_at"] <= item["created_at"]
                ):
                    peers.append(other)
            if len({p["event_id"] for p in peers}) != 1:
                skips["no_matching_peer_window"] += 1
                continue
            upstream = peers[0]
            (eid,) = spec["baseline"]["evidence_ids"]
            (main,) = spec["primary_evidence_ids"]
            projection = {k: v for k, v in spec["baseline"].items() if k != "evidence_ids"}
            peer_release._anchor(
                db, eid, spec["entity_id"], projection, spec["cutoff"], started=item["started_at"]
            )
            peer_release._anchor(
                db, main, _rule(q).subject, spec["primary_projection"], spec["cutoff"]
            )
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            skips["unconfirmed_peer_input"] += 1
            continue
        yield dict(
            upstream=upstream["event_id"],
            downstream=q["event_id"],
            kind="hypothesis",
            basis=f"{_rule(q).subject} 的研究选用 {spec['entity_id']} 在前半段是否发行正式版作情景条件。仅为同类项目对照，未证明软件依赖或因果影响。",
            invalidation="条件窗口结束、相关版本撤回、该次签发失效或下一次签发替换研究依据时停止联动。",
            evidence_id=eid,
            evidence_ids=[eid, main],
            question_ids=[upstream["id"], q["id"]],
            freeze_ids=[item["freeze_id"]],
            hypothesis_id=item["id"],
            method="peer_release",
            starts_at=spec["window_start"],
            ends_at=min(spec["window_end"], q["deadline"], upstream["deadline"]),
        )


def _scoped(t, obj, stamp):
    """An edge with withdrawn or outdated inputs cannot drive another refresh."""
    if obj.get("valid_until", obj["ends_at"]) <= stamp:
        return False
    for qid in obj["question_ids"]:
        if t.scalar(
            "SELECT 1 FROM resolutions WHERE question_id=? AND verified_at<=?", [qid, stamp]
        ):
            return False
        if obj["kind"] == "correlation":
            q = t.one("SELECT * FROM questions WHERE id=?", [qid])
            if (
                not q
                or calendar_change(t, q, stamp)
                or t.scalar(
                    "SELECT 1 FROM artifacts WHERE id=? AND kind='observed_window' AND created_at<=?",
                    [key("observed", qid), stamp],
                )
            ):
                return False
    ids = obj["freeze_ids"]
    if ids:
        from .science import _exclusions

        excluded, blind = _exclusions(t, instant(stamp))
        if set(ids) & (excluded | blind):
            return False
        if any(_latest(t, q, stamp) not in ids for q in obj["question_ids"][-len(ids) :]):
            return False
    if obj["method"] == "shared_employment_schedule":
        for qid in obj["question_ids"]:
            q = t.one("SELECT * FROM questions WHERE id=?", [qid])
            if not q or calendar_change(t, q, stamp):
                return False
        try:
            (_, when, _), eid, _ = calendars.for_enrollment(
                t, "UNRATE", obj["period"], instant(stamp)
            )
        except DataError:
            return False
        if eid != obj["evidence_id"] or iso(when) != obj["scheduled"]:
            return False
    return True


def links(t: Tx, stamp: str, *, event_id=None, outbound=False):
    extra = ""
    args = [stamp, stamp]
    if event_id:
        if outbound:
            extra = " AND r.upstream=?"
            args.append(event_id)
        else:
            extra = " AND (r.upstream=? OR r.downstream=?)"
            args.extend([event_id, event_id])
    rows = t.all(
        """SELECT r.*,a.detail AS binding FROM relationships r
           LEFT JOIN artifacts a ON a.id='scope_'||r.id AND a.kind='relationship_scope'
                AND a.created_at=r.created_at
           WHERE r.created_at<=? AND NOT EXISTS (SELECT 1 FROM invalidations i
               WHERE i.relationship_id=r.id AND i.created_at<=?)"""
        + extra
        + " ORDER BY r.created_at DESC,r.id",
        args,
    )
    for row in rows:
        # A symmetric descriptive statistic is not a directed signal.
        if outbound and row["kind"] == "correlation":
            continue
        scope = row.pop("binding")
        if not scope and row["id"].startswith("bound_rel_"):
            raise InvalidLedger("关系缺少来源绑定")
        if not scope:
            # A newly resolved upstream report can still matter to a later target.
            # A target for which every question has closed cannot receive a refresh.
            target = t.one(
                """SELECT COUNT(*) AS n,MAX(CASE WHEN q.deadline>? AND NOT EXISTS (
                       SELECT 1 FROM resolutions r WHERE r.question_id=q.id AND r.verified_at<=?
                   ) THEN 1 ELSE 0 END) AS active
                   FROM questions q WHERE q.event_id=? AND q.created_at<=?""",
                [stamp, stamp, row["downstream"], stamp],
            )
            if target["n"] and not target["active"]:
                continue
        if scope:
            record = json.loads(scope)
            rid = record.pop("relationship_id", None)
            names = ("upstream", "downstream", "kind", "basis", "invalidation", "evidence_id")
            original = key("rel", *(row[k] for k in names))
            if (
                rid != row["id"]
                or rid != key("bound_rel", original, key("scope", record))
                or any(row[k] != record.get(k) for k in names)
            ):
                raise InvalidLedger("关系与来源绑定不符")
            if not _scoped(t, record, stamp) or (outbound and record["starts_at"] > stamp):
                continue
            row["scope"] = record
        yield row


def propose(db: Ledger):
    from .associations import proposals as associations

    stamp = db.now()
    skips = Counter()
    with db.tx() as t:
        opened = _open(t, stamp)
        links = [*_shared_report(db, t, stamp, opened), *_peers(db, t, stamp, opened, skips)]
    links.extend(associations(db, as_of=stamp))
    return dict(as_of=stamp, proposals=links, unconfirmed=dict(skips))


def refresh(db: Ledger, *, lease=None):
    """Only local evidence. A fresh write transaction checks the proposals again."""
    draft = propose(db)
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        now = db.now()
        if now < draft["as_of"]:
            raise InvalidLedger("关系核对期间时钟回退")
        open_ids = {q["id"]: q["event_id"] for q in _open(t, now)}
        inserted = Counter()
        for item in draft["proposals"]:
            if [open_ids.get(q) for q in item["question_ids"]] != [
                item["upstream"],
                item["downstream"],
            ] or not _scoped(t, item, now):
                continue
            for eid in item["evidence_ids"]:
                proof = readable(t, eid, instant(now), strict=True)
                if proof["trust"] != "official" or proof["retention"] != "facts":
                    raise InvalidLedger("关联缺少可核查的官方快照")
            identity = key("scope", item)
            fields = {
                k: item[k]
                for k in ("upstream", "downstream", "kind", "basis", "invalidation", "evidence_id")
            }
            rid = relate(t, now, **fields, scope_id=identity)
            if t.insert(
                "artifacts",
                id="scope_" + rid,
                kind="relationship_scope",
                created_at=now,
                detail=dumps(dict(relationship_id=rid, **item)),
                ignore=True,
            ):
                inserted[item["kind"]] += 1
        if lease:
            lease(t)
    return dict(as_of=now, inserted=dict(inserted), unconfirmed=draft["unconfirmed"])


def report(db: Ledger):
    with db.tx() as t:
        stamp = db.now()
        records = list(links(t, stamp))
        return dict(
            as_of=stamp,
            counts=dict(Counter(r["kind"] for r in records)),
            relationships=records,
            note="关联只帮助识别复核对象。同期统计相关不触发方向性判断。",
        )
