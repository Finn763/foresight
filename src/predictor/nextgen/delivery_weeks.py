"""Owner-enrolled, non-promotable future windows. Reuse the durable job queue."""

from __future__ import annotations

import json

from . import delivery_model, delivery_proof, local
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger
from .delivery_cohort import (
    ASSESS,
    FRESH,
    ID,
    INPUT,
    ISSUE,
    VERIFY,
    ZERO_SCHEMA,
    ZERO_SYSTEM,
    Slot,
    put,
    read,
    record,
    slots,
    validate,
)
from .engines import Abstain
from .evidence import market_text
from .models import ModelError, ResearchClient
from .research import number
from .sources import Feeds


def _require(ok):
    if not ok:
        raise InvalidLedger("未来周研究的签发时间、输入或预测收据不一致")


def _measure(db, t, slot, seen):
    cutoff = seen["at"]
    _require(iso(slot.opens) <= seen["source"]["checked_at"] <= cutoff < iso(slot.cutoff))
    rows = delivery_proof.archive(db, t, slot, seen["source"], cutoff)
    try:
        model = delivery_model.predict([instant(r["at"]) for r in rows], slot.opens)
        number(model["candidate"])
        number(model["baseline"])
        return {**model, "refused": False}
    except Abstain as exc:
        return dict(baseline=None, candidate=None, refused=True, parameters={"reason": str(exc)})


def _question(slot, cutoff):
    return {"contract": slot.rule.model_dump(mode="json"), "as_of": cutoff}


def _zero(t, slot, seen, stamp):
    """One request per slot, selected before inspecting the answer. Missing stays missing."""
    rows = t.all(
        "SELECT * FROM local_calls WHERE purpose=? AND created_at<=? ORDER BY created_at,id",
        [slot.id, stamp],
    )
    if not rows:
        return {"probability": None, "status": "unavailable"}
    _require(len(rows) == 1 and seen["local"])
    r = rows[0]
    expected = dict(
        model=local.MODEL,
        temperature=0,
        max_tokens=180,
        chat_template_kwargs={"enable_thinking": False},
        messages=[
            dict(role="system", content=ZERO_SYSTEM),
            dict(role="user", content=dumps(_question(slot, seen["at"]))),
        ],
        response_format=dict(
            type="json_schema", json_schema=dict(name="assessment", strict=True, schema=ZERO_SCHEMA)
        ),
    )
    usage = json.loads(r["usage_json"])
    _require(
        seen["at"] <= r["created_at"] <= stamp
        and r["question_id"] is None
        and r["model"] == local.MODEL
        and usage.get("sha256") == local.MODEL_SHA
        and usage.get("requested_model") == local.MODEL
        and r["request_json"] == dumps(expected)
    )
    out = json.loads(r["response_json"])
    base = dict(
        call_id=r["id"],
        created_at=r["created_at"],
        request_sha256=sha(r["request_json"].encode()),
        response_sha256=sha(r["response_json"].encode()),
    )
    if (
        usage.get("reported_model") != local.MODEL
        or set(out) != {"reason", "probability"}
        or not isinstance(out.get("reason"), str)
        or not 1 <= len(out["reason"].strip()) <= 300
        or market_text(dumps(out))
    ):
        return dict(**base, status="invalid", probability=None)
    try:
        p = number(out["probability"])
    except ModelError:
        return dict(**base, status="invalid", probability=None)
    return dict(**base, status="answered", probability=p)


def _issue(db: Ledger, slot: Slot, feeds: Feeds, lease, client):
    if not slot.opens <= db.clock() < slot.cutoff:
        return {"skipped": True, "reason": "已过本题签发时间或尚未开窗"}
    with db.tx() as t:
        lease(t)
        seen = record(t, slot, INPUT)
    mine = False
    if not seen:
        _, ref, cutoff = delivery_proof.collect(db, slot, feeds)
        with db.tx(write=True) as t:
            lease(t)
            seen = record(t, slot, INPUT)
            if not seen:
                now = db.now()
                if now >= iso(slot.cutoff):
                    return {"skipped": True, "reason": "获取资料期间签发期已结束"}
                _require(cutoff <= now and instant(now) - instant(ref["checked_at"]) <= FRESH)
                # The durable input prevents resampling or repeating an interrupted call.
                seen = put(
                    t,
                    slot,
                    INPUT,
                    now,
                    dict(
                        at=now,
                        source=ref,
                        local=bool(client.local and client.enabled),
                    ),
                )
                mine = True
    with db.tx() as t:
        model = _measure(db, t, slot, seen)
    if mine and seen["local"] and db.clock() < slot.cutoff:
        try:
            client.ask(
                slot.id,
                ZERO_SYSTEM,
                _question(slot, seen["at"]),
                schema=ZERO_SCHEMA,
                max_tokens=180,
                model=local.MODEL,
            )
        except ModelError:
            # A failed or malformed local comparator cannot block the statistical service.
            pass
    with db.tx(write=True) as t:
        lease(t)
        if record(t, slot, ISSUE):
            return {"slot": slot.id, "reused": True}
        stamp = db.now()
        if (
            instant(stamp) >= slot.cutoff
            or instant(stamp) - instant(seen["source"]["checked_at"]) > FRESH
        ):
            return {"skipped": True, "reason": "已过签发时限或原始凭据过期，禁止补发"}
        _require(stamp >= seen["at"] and record(t, slot, INPUT) == seen)
        comparator = _zero(t, slot, seen, stamp)
        put(
            t,
            slot,
            ISSUE,
            stamp,
            dict(
                at=stamp,
                cutoff=seen["at"],
                input_sha256=sha(dumps(seen).encode()),
                model=model,
                zero_shot=comparator,
            ),
        )
    return dict(slot=slot.id, refused=model["refused"], zero_shot=comparator["status"])


def execute(db: Ledger, kind: str, sid: str, *, lease, feeds=None, client=None):
    with db.tx() as t:
        lease(t)
        plan = read(t, db.now())
        _require(plan and kind in (ISSUE, VERIFY, ASSESS))
        slot = next((s for s in slots(plan["registered_at"]) if s.id == sid), None)
        _require(slot is not None)
        prior = record(t, slot, kind)
        if prior and kind != VERIFY:
            return {"slot": sid, "reused": True}
    if prior:
        with db.tx(write=True) as t:
            lease(t)
            disputed = delivery_proof.hold(t, slot, prior, db.now())
        return dict(slot=sid, reused=True, status="review" if disputed else prior["status"])
    if kind == ASSESS:
        return _assess(db, slot, lease)
    if db.config.offline:
        return {"skipped": True, "reason": "离线模式暂停公开资料请求"}
    from predictor.config import Settings

    feeds = feeds or Feeds(db, settings=Settings.model_construct())
    if kind == VERIFY:
        return delivery_proof.verify(db, slot, feeds, lease)
    # An explicitly supplied remote configuration is never used by this experiment.
    client = client or ResearchClient(db, settings=object())
    return _issue(db, slot, feeds, lease, client)


def _result(db, t, slot, seen, signed, label, stamp):
    case = slot.calendar()
    case.update(
        issued_at=None,
        verified_at=None,
        outcome=None,
        baseline=None,
        candidate=None,
        refused=False,
        zero_shot=None,
        review=False,
    )
    if signed:
        at = signed["at"]
        _require(
            seen
            and seen["at"] == signed["cutoff"] <= at <= stamp
            and at < iso(slot.cutoff)
            and instant(at) - instant(seen["source"]["checked_at"]) <= FRESH
            and sha(dumps(seen).encode()) == signed["input_sha256"]
        )
        answer = _measure(db, t, slot, seen)
        comparator = _zero(t, slot, seen, at)
        _require(
            dumps(answer) == dumps(signed["model"])
            and dumps(comparator) == dumps(signed["zero_shot"])
        )
        case.update(
            issued_at=at,
            baseline=answer["baseline"],
            candidate=answer["candidate"],
            refused=answer["refused"],
            zero_shot=comparator["probability"],
        )
    if label:
        _require(label["at"] <= stamp)
        value = delivery_proof.read_label(db, t, slot, label)
        if delivery_proof.conflict(t, slot, label, stamp):
            value = None
        case.update(
            review=value is None,
            outcome=value,
            verified_at=label["at"] if value is not None else None,
        )
    return case


def _assessment(row, inputs):
    from .delivery_scores import summarize

    aggregate = summarize([row], as_of=instant(inputs[2]["at"]))
    return dict(
        digest=sha(dumps(inputs).encode()),
        row=row,
        service_brier={arm: summary["brier"] for arm, summary in aggregate["service"].items()},
    )


def _assess(db, slot, lease):
    # The verifier never needs to know whether the service issued anything.
    # Only after the verdict commits can this separate task inspect the arms.
    with db.tx() as t:
        lease(t)
        inputs = [record(t, slot, k) for k in (INPUT, ISSUE, VERIFY)]
        _require(inputs[2])
        result = _result(db, t, slot, *inputs, db.now())
        data = _assessment(result, inputs)
    with db.tx(write=True) as t:
        lease(t)
        at = db.now()
        if record(t, slot, ASSESS):
            return dict(slot=slot.id, reused=True)
        _require(
            at >= inputs[2]["at"] and inputs == [record(t, slot, k) for k in (INPUT, ISSUE, VERIFY)]
        )
        if delivery_proof.hold(t, slot, inputs[2], at):
            result.update(outcome=None, verified_at=None, review=True)
            data = _assessment(result, inputs)
        put(t, slot, ASSESS, at, dict(at=at, **data))
    return dict(slot=slot.id, review=result["review"], scored=result["verified_at"] is not None)


def overview(t, stamp):
    """Use only separately assessed rows for the display. Do not reread large catalogs here."""
    from .delivery_scores import summarize

    plan = read(t, stamp)
    if not plan:
        return None
    stamp = min(stamp, plan["test_at"])
    current = instant(stamp)
    artifacts = {
        r["id"]: r
        for r in t.all(
            "SELECT * FROM artifacts WHERE kind IN (?,?,?,?) AND created_at<=?",
            [INPUT, ISSUE, VERIFY, ASSESS, stamp],
        )
    }
    rows = []
    assessed = []
    missed = issued = refused = pending = overdue = 0
    next_at = None
    for s in slots(plan["registered_at"]):
        if s.opens > current:
            if not next_at:
                next_at = iso(s.opens)
            continue
        items = []
        for k in (INPUT, ISSUE, VERIFY, ASSESS):
            raw = artifacts.pop(key(k, s.id), None)
            items.append(validate(s, k, raw) if raw else None)
        seen, signed, label, assessment = items
        if signed:
            _require(
                seen
                and iso(s.opens) <= seen["at"] == signed["cutoff"] <= signed["at"] < iso(s.cutoff)
                and signed["input_sha256"] == sha(dumps(seen).encode())
            )
            issued += 1
            refused += bool(signed["model"]["refused"])
        elif s.cutoff <= current:
            missed += 1
        if assessment:
            _require(
                label
                and label["at"] <= assessment["at"]
                and assessment["digest"] == sha(dumps(items[:3]).encode())
            )
            _require(label["status"] in ("verified", "review"))
            assessed.append((s, signed, label, assessment["row"]))
        elif label:
            pending += 1
        elif current > s.expires:
            overdue += 1
    _require(not artifacts)
    verified = {s: label for s, _, label, _ in assessed if label["status"] == "verified"}
    disputed = delivery_proof.disputed(t, verified, stamp)
    for s, signed, label, row in assessed:
        held = s in disputed
        if held:
            row = {**row, "review": True, "verified_at": None, "outcome": None}
        _require(
            all(row[k] == v for k, v in s.calendar().items())
            and row["issued_at"] == (signed["at"] if signed else None)
            and row["outcome"] == (None if held else label["outcome"])
            and row["review"] == (held or label["status"] == "review")
            and row["verified_at"] == (None if row["review"] else label["at"])
            and row["candidate"] == (signed["model"]["candidate"] if signed else None)
            and row["baseline"] == (signed["model"]["baseline"] if signed else None)
            and row["zero_shot"] == (signed["zero_shot"]["probability"] if signed else None)
            and row["refused"] == (signed["model"]["refused"] if signed else False)
        )
        rows.append(row)
    metrics = summarize(rows, as_of=current)
    return dict(
        id=ID,
        official=False,
        can_claim=False,
        can_promote=False,
        starts_at=plan["starts_at"],
        test_at=plan["test_at"],
        next_at=next_at,
        targets=plan["targets"],
        issued=issued,
        refused=refused,
        missed=missed,
        verified=metrics["counts"]["verified"],
        review=metrics["counts"]["review"],
        awaiting_assessment=pending,
        overdue=overdue,
        service_brier={k: v["brier"] for k, v in metrics["service"].items()},
        pairs={k: v["n"] for k, v in metrics["comparisons"].items()},
    )


def report(db: Ledger, *, slot_id=None):
    """Audit the actual sealed evidence. The headline never combines this with official scores."""
    from .delivery_scores import summarize

    with db.tx() as t:
        now = db.now()
        plan = read(t, now)
        if not plan:
            return dict(registered=False, official=False, can_claim=False)
        stamp = min(now, plan["test_at"])
        index = slots(plan["registered_at"])
        if slot_id and not any(s.id == slot_id for s in index):
            raise ValueError("未知的未来周观察编号")
        populated = {
            row["id"]
            for row in t.all(
                "SELECT id FROM artifacts WHERE kind IN (?,?,?) AND created_at<=?",
                [INPUT, ISSUE, VERIFY, stamp],
            )
        }
        rows = []
        for s in index:
            if slot_id and s.id != slot_id:
                continue
            values = [
                record(t, s, k) if key(k, s.id) in populated else None
                for k in (INPUT, ISSUE, VERIFY)
            ]
            row = _result(db, t, s, *values, stamp)
            if slot_id:
                return dict(
                    registered=True,
                    official=False,
                    can_claim=False,
                    id=ID,
                    as_of=stamp,
                    rule=s.rule.model_dump(mode="json"),
                    row=row,
                    evidence=values[0],
                    issue=values[1],
                    verification=values[2],
                    dispute=delivery_proof.conflict(t, s, values[2], stamp),
                )
            rows.append(row)
    return dict(
        registered=True,
        official=False,
        can_claim=False,
        id=ID,
        plan=plan,
        as_of=stamp,
        report=summarize(rows, as_of=instant(stamp)),
        rows=rows,
    )
