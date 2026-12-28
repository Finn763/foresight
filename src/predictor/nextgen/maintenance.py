"""Owner-only inspection receipts. These actions have no truth or scoring authority."""

from __future__ import annotations

import calendar
import json
import re
from collections import defaultdict
from itertools import batched

from . import legacy_case
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx

LEGACY = "owner_legacy_inspection"
TIME = "owner_maintenance_minutes"
MONTHLY_TARGET = 120
_STALE = "资料或处理记录已变化，请重新核对当前版本。"
_OLD = re.compile(r"legacy-[1-9][0-9]{0,18}")
_MONTH = re.compile(r"[0-9]{4}-(?:0[1-9]|1[0-2])")


def _ticket(kind, subject, version, prior):
    return key("inspect", kind, subject, version, prior["id"] if prior else None)


def _entries(t: Tx, kind: str, stamp: str) -> dict:
    """Validate each append-only chain, including two clicks on the same clock tick."""
    records = []
    for row in t.all("SELECT * FROM artifacts WHERE kind=? AND created_at<=?", [kind, stamp]):
        entry = json.loads(row["detail"])
        if (
            row["id"] != key("owner", kind, entry)
            or row["created_at"] != entry["at"]
            or type(entry["seq"]) is not int
            or (
                kind == LEGACY
                and (not _OLD.fullmatch(entry["subject"]) or type(entry["value"]) is not bool)
            )
            or (
                kind == TIME
                and (not _MONTH.fullmatch(entry["subject"]) or type(entry["value"]) is not int)
            )
        ):
            raise InvalidLedger("维护记录与原回执不符")
        records.append(dict(id=row["id"], **entry))
    heads = {}
    for item in sorted(records, key=lambda r: r["seq"]):
        subject = item["subject"]
        old = heads.get(subject)
        if (
            item["seq"] != (old["seq"] + 1 if old else 1)
            or (old and item["at"] < old["at"])
            or item["ticket"] != _ticket(kind, subject, item["version"], old)
        ):
            raise InvalidLedger("维护记录的顺序或版本不符")
        heads[subject] = item
    return heads


def _record(t, kind, subject, stamp, version, prior, ticket, value):
    if (
        prior
        and ticket == prior["ticket"]
        and value == prior["value"]
        and prior["version"] == version
    ):
        return prior
    if ticket != _ticket(kind, subject, version, prior):
        raise ValueError(_STALE)
    # A clock rollback must not create a branch hidden behind a later receipt.
    if t.scalar("SELECT 1 FROM artifacts WHERE kind=? AND created_at>? LIMIT 1", [kind, stamp]):
        raise ValueError("发现晚于本机时钟的维护回执，请先核实时间。")
    data = dict(
        subject=subject,
        version=version,
        ticket=ticket,
        value=value,
        seq=prior["seq"] + 1 if prior else 1,
        at=stamp,
    )
    rid = key("owner", kind, data)
    t.insert("artifacts", id=rid, kind=kind, detail=dumps(data), created_at=stamp)
    return dict(id=rid, **data)


def _versions(t: Tx, ids, stamp: str) -> dict:
    """Coalesce identical polling results. A change and reversal is a new history."""
    states = {}
    for group in batched(ids, 350):
        placeholders = ",".join("?" for _ in group)
        changes = defaultdict(list)
        for row in t.all(
            f"""SELECT watch_id,status,reason,evidence_id FROM watch_checks
                WHERE watch_id IN ({placeholders}) AND checked_at<=?
                ORDER BY watch_id,checked_at,id""",
            [*group, stamp],
        ):
            history = changes[row["watch_id"]]
            if not history or row != history[-1]:
                history.append(row)
        for watch in t.all(
            f"""SELECT * FROM watchlist WHERE origin='legacy' AND eligibility='legacy_only'
                AND id IN ({placeholders}) AND created_at<=?""",
            [*group, stamp],
        ):
            qid = watch["id"]
            history = changes[qid]
            initial = json.loads(watch["metadata"])["status"]
            status = history[-1]["status"] if history else initial
            if status == "archived" or (
                initial != "conflict" and status not in ("conflict", "changed", "settled_review")
            ):
                continue
            version = sha(dumps([watch, history]).encode())
            evidence = history[-1]["evidence_id"] if history else None
            states[qid] = (version, watch, status, evidence)
    return states


def inspected(t: Tx, stamp: str) -> set[str]:
    """Only a matching, unreopened version leaves the owner's short list."""
    heads = _entries(t, LEGACY, stamp)
    targets = [qid for qid, h in heads.items() if h["value"]]
    return {
        qid
        for qid, (version, *_) in _versions(t, targets, stamp).items()
        if heads[qid]["version"] == version
    }


def legacy_review(db: Ledger, qid: str, *, checked=None, reopen=None) -> dict:
    if not _OLD.fullmatch(qid) or (checked is not None and reopen is not None):
        raise ValueError("只接受单个旧档编号和一项明确操作。")
    with db.tx() as t:
        stamp = db.now()
        if not (state := _versions(t, [qid], stamp).get(qid)):
            raise ValueError("未找到需要人工核查的旧档。")
        version, watch, status, eid = state
        head = _entries(t, LEGACY, stamp).get(qid)
        evidence = None
        if eid:
            evidence = t.one(
                """SELECT id,source,digest,version,fetched_at FROM evidence
                   WHERE id=? AND fetched_at<=? AND available_at<=?""",
                [eid, stamp, stamp],
            )
            if evidence is None:
                raise InvalidLedger("无法复验旧档跟踪证据。")
            t.evidence_body(evidence)
    # File verification can be slow. It never runs under the scheduler's writer lock.
    case = legacy_case.describe(db.home, watch)
    ticket = checked if checked is not None else reopen
    if ticket is not None:
        if not case["available"]:
            raise ValueError("缺少经过核验的旧档版本。")
        with db.tx(write=True) as t:
            at = db.now()
            state = _versions(t, [qid], at).get(qid)
            if not state or state[0] != version or at < stamp:
                raise ValueError(_STALE)
            head = _entries(t, LEGACY, at).get(qid)
            already = bool(head and head["version"] == version and head["value"])
            desired = checked is not None
            if already == desired and not (
                head and head["version"] == version and head["ticket"] == ticket
            ):
                raise ValueError("该旧档当前状态无需重复操作。")
            head = _record(t, LEGACY, qid, at, version, head, ticket, desired)
    current = bool(head and head["version"] == version)
    return dict(
        question_id=qid,
        case=case,
        evidence=evidence,
        status=status,
        checked=bool(current and head["value"]),
        last_action_at=head["at"] if current else None,
        ticket=_ticket(LEGACY, qid, version, head) if case["available"] else None,
        eligible_v2=False,
        note="仅记录已核查的旧档版本。旧标签、冲突、历史得分和新协议资格不变。",
    )


def _month(stamp, value):
    name = stamp[:7] if value is None else value
    if not _MONTH.fullmatch(name) or name[:4] == "0000" or name > stamp[:7]:
        raise ValueError("请指定当前或过去的 UTC 月份，格式 YYYY-MM。")
    return name


def totals(t: Tx, stamp: str, month: str | None = None) -> dict:
    """The latest owner estimate visible at this instant. Absence is unknown."""
    stamp = iso(instant(stamp))
    name = _month(stamp, month)
    head = _entries(t, TIME, stamp).get(name)
    value = head["value"] if head else None
    return dict(
        month=name,
        target_minutes=MONTHLY_TARGET,
        minutes=value,
        reported_at=head["at"] if head else None,
        source="owner" if head else None,
        remaining=max(0, MONTHLY_TARGET - value) if head else None,
        over_by=max(0, value - MONTHLY_TARGET) if head else None,
        ticket=_ticket(TIME, name, name, head),
        note="仅为所有者自报的 UTC 月累计分钟数。未填报的时间未知，运行时长不计作人工时间。",
    )


def month(
    db: Ledger, month: str | None = None, *, minutes: int | None = None, ticket: str | None = None
) -> dict:
    if (minutes is None) != (ticket is None):
        raise ValueError("记录累计时间须同时提供分钟数和本月回执。")
    with db.tx(write=minutes is not None) as t:
        stamp = db.now()
        name = _month(stamp, month)
        if minutes is not None:
            days = calendar.monthrange(int(name[:4]), int(name[5:]))[1]
            if type(minutes) is not int or not 0 <= minutes <= days * 1440:
                raise ValueError("请填写该月合理的整数分钟数。")
            head = _entries(t, TIME, stamp).get(name)
            _record(t, TIME, name, stamp, name, head, ticket, minutes)
        return totals(t, stamp, name)
