"""Prospective issuer. Commit independent arms in one transaction before any quote is fetched."""

from __future__ import annotations

import json
from datetime import timedelta

from . import intraday, observed_events, polls
from .common import dumps, instant, iso, key, safe_error, sha
from .contracts import observed_in_window
from .db import Ledger, Tx
from .engines import Abstain
from .events import calendar_change, question, signal, timeline
from .evidence import EvidenceStore, same_observation
from .evolution import predict_strategy
from .models import BudgetExceeded, ModelError, ResearchClient
from .research import Study, investigate, number
from .rules import Rule, _candle_step, same_observation_scope
from .sources import DataError, Feed, Feeds

POLICY = "policy-v1"
OBSERVED = "已见窗口内观测，暂停出报并等待独立核验"
CALENDAR_PAUSE = "官网发布时间与原判据不一致，暂停签发等待核验"


def pause_on_observation(
    db: Ledger, q: dict, rule: Rule, feed: Feed, *, lease=None, feeds=None, token=None
):
    """A watch and a new study may discover the same early fact in either order.

    This commits only the discovery and a stop to new forecasts. Independent
    settlement must still check the complete window, exceptions and retractions.
    """
    if rule.measurement not in ("event", "touch"):
        return None
    if (
        (feed.adapter, feed.domain, feed.entity.name, feed.source, feed.unit, feed.metric)
        != (q["adapter"], q["domain"], rule.subject, rule.source, rule.unit, rule.metric)
        or len(feed.evidence) != 1
        or not timedelta() <= db.clock() - feed.fetched_at <= timedelta(minutes=20)
        or any(instant(r["at"]) > feed.fetched_at for r in feed.rows)
    ):
        raise DataError("触发观测与冻结来源、指标或时钟不符")
    if intraday.applies(rule, q["adapter"]) and not observed_in_window(rule, feed):
        # The monitor only returns a hit for its caller. A completed hour can
        # still hit a different threshold, so inspect the receipts under lock.
        intraday.monitor(db, q, rule, feeds or Feeds(db))
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        stamp = db.now()
        if token and (final := _committed(t, token, q["id"], stamp=stamp)):
            return final
        return _pause_matches(db, t, q, rule, stamp, feed)


def _observation_windows(t: Tx, q: dict, rule: Rule, stamp: str, feed: Feed | None):
    # Event clusters can change with the end date. The adapter, entity and
    # frozen measurement determine which windows can use the same receipt.
    entity = t.scalar(
        """SELECT e.entity_id FROM questions q JOIN events e ON e.id=q.event_id
           WHERE q.id=? AND q.event_id=? AND q.adapter=? AND q.rule_hash=? AND e.domain=?""",
        [q["id"], q["event_id"], q["adapter"], q["rule_hash"], q["domain"]],
    )
    if (
        not entity
        or q["rule_hash"] != sha(dumps(rule.model_dump(mode="json")).encode())
        or (feed and entity != key("ent", feed.entity.namespace, feed.entity.external_id))
    ):
        raise DataError("触发问题与冻结判据不符")
    scope = observed_events.directory(rule, q["adapter"])
    if scope and not observed_events.bound(scope, rule, q["adapter"], q["domain"], entity):
        raise DataError("官方目录与冻结主体不符")
    project = scope and scope[0] == observed_events.PYPI
    if project:
        # PyPI resolves runs of dot, dash and underscore to the same project.
        # The SQL pattern is only a prefilter. Require exact identity below.
        where = "lower(q.adapter) LIKE ?"
        params = ["tech:" + scope[1].replace("-", "%")]
    else:
        where = "q.adapter=? AND e.entity_id=?"
        params = [q["adapter"], entity]
    for row in t.all(
        f"""SELECT q.*,r.registered_at,e.entity_id,e.domain
           FROM questions q JOIN events e ON e.id=q.event_id
           JOIN registrations r ON r.question_id=q.id
           WHERE {where} AND e.domain=? AND q.cohort<>'replay'
             AND q.created_at<=r.registered_at AND r.registered_at<=? AND q.deadline>?
             AND NOT EXISTS (SELECT 1 FROM resolutions z WHERE z.question_id=q.id)
           ORDER BY CASE WHEN q.id=? THEN 0 ELSE 1 END,q.id""",
        [*params, q["domain"], stamp, stamp, q["id"]],
    ):
        if row["rule_hash"] != sha(row["rule_json"].encode()):
            continue
        target = Rule.model_validate_json(row["rule_json"])
        comparable = target
        if project:
            if observed_events.directory(target, row["adapter"]) != scope:
                continue
            if row["entity_id"] != key("ent", "pypi", target.subject):
                continue
            comparable = target.model_copy(update={"subject": rule.subject, "source": rule.source})
        if (
            target.measurement == rule.measurement
            and target.metric == rule.metric
            and target.revision_policy == rule.revision_policy
            and same_observation_scope(rule, comparable)
            and (target.measurement != "touch" or _candle_step(target) is not None)
        ):
            yield row, target


def _observation_receipt(db: Ledger, t: Tx, rule: Rule, feed: Feed, stamp: str):
    """Bind the exact check, projection and retained rows before any marker is written."""
    checked = iso(feed.fetched_at)
    doc, receipt = polls.source_receipt(t, feed.ids[0], checked)
    if (
        receipt["checked_at"] != checked
        or doc != feed.evidence[0]
        or not timedelta() <= instant(stamp) - feed.fetched_at <= timedelta(minutes=20)
        or json.loads(EvidenceStore(db).body(doc)) != feed.rows
    ):
        raise DataError("没有此次观测的官方获取回执")
    # One directory URL can serve multiple SEC items or candle granularities.
    if rule.measurement == "touch":
        if (
            doc["url"].partition("?")[0] != rule.source
            or doc["title"] != f"Coinbase · {rule.subject} · {feed.granularity} 秒 K 线"
            or _candle_step(rule) != timedelta(seconds=feed.granularity)
        ):
            raise DataError("原件与冻结行情或周期不符")
    elif doc["url"] != rule.source or (
        rule.metric.startswith("SEC ")
        and doc["title"] != f"SEC EDGAR · {rule.subject} · {rule.metric.removeprefix('SEC ')}"
    ):
        raise DataError("原件与冻结目录或条目不符")
    elif (
        feed.rows
        and observed_events.directory(rule, feed.adapter)
        and not observed_events.authenticated(rule, feed.adapter, doc, receipt, feed.rows, stamp)
    ):
        raise DataError("发行或申报原件与官方目录回执不一致")


def _pause_matches(db: Ledger, t: Tx, q: dict, rule: Rule, stamp: str, feed: Feed | None = None):
    windows = list(_observation_windows(t, q, rule, stamp, feed))
    matches = {}
    if feed is not None:
        checked = iso(feed.fetched_at)
        for row, target in windows:
            if row["registered_at"] <= checked and observed_in_window(target, feed):
                matches[row["id"]] = feed.evidence[0], {}

    if observed_events.directory(rule, q["adapter"]):
        remaining = [(row, target) for row, target in windows if row["id"] not in matches]
        for qid, doc in observed_events.recorded(db, t, remaining, stamp).items():
            matches[qid] = doc, {}

    daily = [
        (row, target)
        for row, target in windows
        if row["id"] not in matches and intraday.applies(target, row["adapter"])
    ]
    if daily:
        earliest = min((target for _, target in daily), key=lambda r: r.window_start)
        for witness in intraday.recorded(db, t, earliest, stamp):
            for row, target in daily:
                if (
                    row["id"] not in matches
                    and row["registered_at"] <= witness.checked_at
                    and (hit := witness.hit(target))
                ):
                    extra = dict(
                        basis=intraday.KIND, checked_at=witness.checked_at, hour_end=hit["at"]
                    )
                    matches[row["id"]] = witness.doc, extra
            if len(matches) == len(windows):
                break
    if matches and feed is not None:
        _observation_receipt(db, t, rule, feed, stamp)
    new, affected = False, []
    notified = set()
    for row, _ in windows:
        if row["id"] in matches:
            change = _pause(t, row, stamp, *matches[row["id"]], notified)
            if row["id"] == q["id"]:
                new, affected = change
    expired = q["deadline"] <= stamp
    if not expired and q["id"] not in matches:
        return None
    return dict(
        question_id=q["id"],
        reason="观察期间已到停止出报时间，等待独立核验" if expired else OBSERVED,
        probability=None,
        skipped=True,
        checked_at=stamp,
        new=new,
        affected=affected,
    )


def _pause_archived(db, t, q, rule, stamp, lease):
    """Veto new work under the writer lock, after recovering any committed token."""
    # A sibling may already be open before this question's window starts.
    if not observed_events.directory(rule, q["adapter"]):
        return None
    result = _pause_matches(db, t, q, rule, stamp)
    if lease:
        lease(t)
    return result


def _pause(t: Tx, q: dict, stamp: str, doc: dict, extra: dict, notified: set):
    qid, eid = q["id"], q["event_id"]
    did = doc["id"]
    marker = key("observed", qid)
    if not t.insert(
        "artifacts",
        id=marker,
        kind="observed_window",
        ignore=True,
        created_at=stamp,
        detail=dumps(dict(question_id=qid, rule_hash=q["rule_hash"], evidence_id=did, **extra)),
    ):
        return False, []
    new = timeline(t, eid, stamp, "evidence", doc["summary"], did)
    timeline(t, eid, stamp, "observed", q["title"] + " " + OBSERVED, did, unique=qid)
    t.insert(
        "alerts",
        id=key("notice", marker),
        level="important",
        question_id=qid,
        title=q["title"],
        detail=OBSERVED,
        created_at=stamp,
    )
    if (eid, did) in notified:
        return new, []
    notified.add((eid, did))
    return new, signal(
        t,
        stamp,
        eid,
        "官方数据出现新版本",
        did,
        exclude_question=qid,
        unique=key("refresh", eid, did),
    )


def reconcile_observations(db: Ledger, t: Tx, rows: list[dict], stamp: str) -> None:
    """Adopt a committed directory hit even if its original observer stopped.

    The scheduler owns the writer lock from the read through the last marker.
    Independent verification and the urgent queue never wait for a network call here.
    """
    damaged = {}
    hits = observed_events.pending(db, t, stamp, damaged=damaged)
    if not hits and not damaged:
        return
    notified = set()
    for q in rows:
        qid = q["id"]
        if qid not in hits and qid not in damaged:
            continue
        if json.loads(q["params"]).get("operational_validation"):
            continue
        current = db.now()
        if not stamp <= current < q["deadline"]:
            continue
        if qid in damaged:
            did = damaged[qid]
            t.insert(
                "alerts",
                id=key("observation_damage", qid, did),
                ignore=True,
                level="important",
                question_id=qid,
                title="官方目录原件需要核查",
                detail=f"无法复验 {did} 的原件或读取回执。请核查证据归档与备份。",
                created_at=current,
            )
        if qid in hits:
            doc = t.one("SELECT id,summary FROM evidence WHERE id=?", [hits[qid]])
            _pause(t, q, current, doc, {}, notified)


def _check_open(t: Tx, q: dict, stamp: str):
    if stamp >= q["deadline"] or t.scalar(
        "SELECT id FROM resolutions WHERE question_id=?", [q["id"]]
    ):
        raise ValueError("question closed; past forecasts cannot be reconstructed")
    if not t.scalar(
        "SELECT id FROM registrations WHERE question_id=? AND registered_at<=?", [q["id"], stamp]
    ):
        raise ValueError("question has not been preregistered")
    if calendar_change(t, q, stamp):
        raise ValueError(CALENDAR_PAUSE)
    if t.scalar(
        "SELECT 1 FROM artifacts WHERE id=? AND kind='observed_window'", [key("observed", q["id"])]
    ):
        raise ValueError(OBSERVED)


def _summary(t: Tx, freeze: dict) -> dict:
    # Market and blend arms can be attached later. They were never part of this receipt.
    parts = t.all(
        "SELECT * FROM forecasts WHERE freeze_id=? AND created_at<=? ORDER BY arm",
        [freeze["id"], freeze["frozen_at"]],
    )
    arms = {r["arm"]: r["probability"] for r in parts}
    official = next((r for r in parts if r["arm"] == "official"), None)
    study = t.one("SELECT * FROM research WHERE id=?", [freeze["research_id"]])
    return dict(
        question_id=freeze["question_id"],
        freeze_id=freeze["id"],
        issued_at=freeze["frozen_at"],
        cutoff=study["cutoff"],
        decision=study["decision"],
        strict_blind=bool(study["strict_blind"]),
        probability=arms.get("official"),
        arms=arms,
        rationale=official["rationale"] if official else study["reason"],
        evidence_ids=json.loads(freeze["manifest"])["evidence_ids"],
        warnings=json.loads(study["record"])["warnings"],
    )


def _committed(t: Tx, token: str, qid: str, *, stamp: str | None = None) -> dict | None:
    """Recover a committed job, or validate its answer for reissue at the supplied clock."""
    refusal = t.one(
        "SELECT question_id,result,received_at FROM requests WHERE id=?", [key("abstain", token)]
    )
    frozen = t.one("SELECT * FROM freezes WHERE idempotency=?", [token])
    if refusal and frozen:
        raise ValueError("conflicting terminal records for issue token")
    if (refusal or frozen) and (refusal or frozen)["question_id"] != qid:
        raise ValueError("idempotency key conflict")
    if stamp is not None and (
        (refusal and refusal["received_at"] > stamp) or (frozen and frozen["frozen_at"] > stamp)
    ):
        raise ValueError("签发回执晚于当前时钟，禁止重试")
    if refusal:
        return json.loads(refusal["result"])
    if not frozen:
        return None
    # A committed job stays committed even if its output was later withdrawn.
    # Never use an earlier read clock to bypass a current withdrawal on a write path.
    flags = t.one(
        f"""SELECT {t.eligible("b.id")} AS eligible,
                   {t.eligible("b.id", strict=True)} AS blind
            FROM freezes b WHERE b.id=?""",
        [frozen["id"]],
    )
    if not flags["eligible"]:
        reason = "该次签发已隔离，不能重新展示原判断"
        if stamp is not None:
            raise ValueError(reason)
        return dict(
            question_id=qid,
            freeze_id=frozen["id"],
            skipped=True,
            reason=reason,
            probability=None,
            arms={},
            strict_blind=False,
        )
    if stamp is not None:
        _check_open(t, t.one("SELECT * FROM questions WHERE id=?", [qid]), stamp)
    result = _summary(t, frozen)
    result["strict_blind"] = result["strict_blind"] and bool(flags["blind"])
    return result


def record_forecast(
    t: Tx,
    *,
    freeze_id: str,
    qid: str,
    arm: str,
    data: dict,
    stamp: str,
    cutoff: str,
    blind: bool,
    cost=0,
) -> str:
    fid = key("p", freeze_id, arm)
    method = data["method"]
    if arm != "official":
        method += "@" + str(data["version"])
    t.insert(
        "forecasts",
        id=fid,
        freeze_id=freeze_id,
        question_id=qid,
        arm=arm,
        probability=number(data["probability"]),
        method=method,
        parameters=dumps(data["parameters"]),
        created_at=stamp,
        cutoff=cutoff,
        rationale=data["rationale"],
        strict_blind=int(blind),
        cost_micro=int(cost),
    )
    return fid


def _policy(t: Tx, study: Study):
    from .science import active_strategy

    q = study.question
    # Predeclared default. The agent's conditional model is a paired challenger, never a forced vote.
    engine = study.arms["specialist"]
    if t.scalar(
        "SELECT id FROM decisions WHERE created_at>? AND status IN ('promoted','rolled_back') LIMIT 1",
        [iso(study.cutoff)],
    ):
        raise ValueError("策略在本轮信息截止后有变动，需重新研究")
    p = engine["probability"]
    study.arms["raw"] = {**engine, "method": "raw/" + engine["method"]}
    strategy = active_strategy(t, q["domain"], q["cohort"])
    if not study.strict:
        strategy = "identity"
    calibrated = predict_strategy(
        strategy,
        p,
        domain=q["domain"],
        baseline=study.arms["baseline"]["probability"],
        specialist=p,
    )
    explanation = engine["rationale"]
    if strategy != "identity":
        explanation += f" 经验证策略 {strategy} 从 {p:.2%} 调整为 {calibrated:.2%}。"
    param = {
        "strategy": strategy,
        "input": p,
        "engine": engine["method"],
        "engine_version": engine["version"],
    }
    study.arms["calibrated"] = dict(
        probability=calibrated,
        method=strategy,
        version=POLICY,
        rationale=explanation,
        parameters=param,
    )
    study.arms["official"] = {**study.arms["calibrated"], "method": POLICY}


def _seen(t: Tx, qid: str, stamp: str, ids: list[str]) -> set[str]:
    # A supplementary source can disappear for a round. Consider all prior
    # eligible study inputs, while retaining the source and publication clocks.
    params = ",".join("?" for _ in ids)
    current = t.all(f"SELECT * FROM evidence WHERE id IN ({params})", ids)
    prior = t.all(
        f"""SELECT e.* FROM evidence e
            WHERE e.digest IN (SELECT digest FROM evidence WHERE id IN ({params}))
              AND e.id IN (
                SELECT i.evidence_id FROM readings i JOIN freezes b ON b.research_id=i.research_id
                JOIN forecasts f ON f.freeze_id=b.id AND f.arm='official'
                WHERE b.question_id=? AND b.frozen_at<? AND {t.eligible("b.id")})""",
        [*ids, qid, stamp],
    )
    return {doc["id"] for doc in current if same_observation(prior, doc)}


def _update(t: Tx, study: Study, fid: str, stamp: str, previous: dict | None):
    qid = study.question["id"]
    p = study.arms["official"]["probability"]
    prior = None
    prior_ids = set()
    if previous:
        prior = previous["probability"]
        prior_ids = _seen(t, qid, stamp, study.ids)
    added = [doc for doc in study.ids if doc not in prior_ids]
    details = [x["reason"] for x in study.changes]
    if added:
        details.extend(t.scalar("SELECT summary FROM evidence WHERE id=?", [doc]) for doc in added)
    elif previous:
        details.append("没有新证据，按剩余预测期限重新估算")
    t.insert(
        "updates",
        id=key("update", fid),
        forecast_id=fid,
        previous_id=previous["id"] if previous else None,
        old_probability=prior,
        new_probability=p,
        reason=study.reason,
        evidence_ids=dumps(added),
        changes=dumps(details),
        created_at=stamp,
    )
    message = f"{study.reason}，{prior:.1%} → {p:.1%}" if previous else f"首次正式预测 {p:.1%}"
    timeline(t, study.question["event_id"], stamp, "forecast", message, study.ids[0], unique=fid)
    if previous and abs(p - prior) >= 0.10:
        t.insert(
            "alerts",
            id=key("alert", fid),
            level="important",
            title=study.question["title"],
            detail=message,
            question_id=qid,
            created_at=stamp,
        )


def _offer_method(t, study, fid, stamp):
    if study.question["cohort"] != "benchmark":
        return
    from . import shadow
    from .ablations import isolated

    with isolated(t, "offer", study.id, stamp, protocol=shadow.ID):
        shadow.offer(t, study, fid, stamp)


def _check_triggers(t: Tx, qid: str, signals: tuple[str, ...], at: str) -> bool:
    """Check the trigger's own clock, separately from the documents sent to the model."""
    contaminated = False
    for sid in signals:
        row = t.one(
            """SELECT s.created_at,s.evidence_id,e.isolation,e.fetched_at,e.available_at,e.published_at
               FROM signals s LEFT JOIN evidence e ON e.id=s.evidence_id
               WHERE s.id=? AND s.question_id=? AND s.created_at<=?""",
            [sid, qid, at],
        )
        if not row or (
            row["evidence_id"]
            and (
                not row["fetched_at"]
                or max(row["fetched_at"], row["available_at"], row["published_at"] or "")
                > row["created_at"]
            )
        ):
            raise ValueError("无效或未来的研究信号")
        contaminated |= row["isolation"] != "structured"
    return contaminated


def freeze(
    db: Ledger, study: Study, token: str, *, signals: tuple[str, ...] = (), lease=None
) -> dict:
    from .science import freeze_pairs

    q = study.question
    qid = q["id"]
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        final = _committed(t, token, qid, stamp=db.now())
        if final:
            return final
        if study.decision not in ("refuse", "forecast") or not study.ids or study.cutoff is None:
            raise ValueError("research incomplete")
        if not {"baseline", "specialist"} <= study.arms.keys():
            raise ValueError("no professional forecasts")
        if set(study.arms) - {"agent", "baseline", "specialist", "zero_shot"}:
            raise ValueError("unauthorized independent forecast arm")
        if iso(study.cutoff) < q["created_at"] or study.cutoff < study.started:
            raise ValueError("invalid cutoff")
        if _check_triggers(t, qid, signals, iso(study.started)) and study.strict:
            raise ValueError("本轮触发条件不符合严格盲测")
        previous = t.one(
            f"""SELECT * FROM forecasts WHERE question_id=? AND arm='official'
                        AND {t.eligible("forecasts.freeze_id")}
                        ORDER BY created_at DESC LIMIT 1""",
            [qid],
        )
        if previous and previous["created_at"] >= iso(study.started):
            raise ValueError("a newer forecast has already been frozen")
        if (
            intraday.applies(study.rule, q["adapter"])
            and db.clock() >= study.rule.window_start + intraday.HOUR
        ):
            # A parallel reader may have received an hourly hit during research.
            # Fence publication under the same writer lock, without a request.
            if paused := _pause_matches(db, t, q, study.rule, db.now()):
                if lease:
                    lease(t)
                return paused
        if study.decision == "forecast":
            _policy(t, study)
        stamp = db.now()
        _check_open(t, q, stamp)
        if paused := _pause_archived(db, t, q, study.rule, stamp, lease):
            return paused
        if stamp < iso(study.cutoff) or instant(stamp) - study.cutoff > timedelta(minutes=20):
            raise ValueError("stale or future input")
        study.save(t, stamp)
        sealed = dumps(
            dict(
                question=qid,
                rule_hash=q["rule_hash"],
                study=study.id,
                cutoff=iso(study.cutoff),
                evidence_ids=study.ids,
                arms=study.arms,
                frozen_at=stamp,
                record_sha256=sha(dumps(study.record()).encode()),
                reads_sha256=sha(
                    dumps([[a, b, x] for (a, b), x in sorted(study.readings.items())]).encode()
                ),
            )
        )
        fid = key("batch", token, qid)
        frozen = dict(
            id=fid,
            question_id=qid,
            research_id=study.id,
            frozen_at=stamp,
            idempotency=token,
            manifest=sealed,
            digest=sha(sealed.encode()),
        )
        t.insert("freezes", **frozen)
        _offer_method(t, study, fid, stamp)
        billed = sum(call["micro"] for call in study.calls if call["purpose"] != "zero_shot")
        zero = sum(call["micro"] for call in study.calls if call["purpose"] == "zero_shot")
        for arm, data in study.arms.items():
            cost = billed if arm in ("agent", "official") else zero if arm == "zero_shot" else 0
            pid = record_forecast(
                t,
                freeze_id=fid,
                qid=qid,
                arm=arm,
                data=data,
                stamp=stamp,
                cutoff=iso(study.cutoff),
                blind=study.strict,
                cost=cost,
            )
            if arm == "official":
                _update(t, study, pid, stamp, previous)
        if study.decision == "forecast" and study.strict:
            freeze_pairs(
                t,
                qid,
                fid,
                instant(stamp),
                study.cutoff,
                study.arms["raw"]["probability"],
                study.arms["baseline"]["probability"],
                study.arms["specialist"]["probability"],
            )
            from .ablations import isolated, offer

            with isolated(t, "offer", fid, stamp):
                offer(t, study, fid, stamp)
            # Commit the outbox entry with the seal. A worker that stops just after
            # COMMIT must not lose the five-minute quote window. The reader can
            # only claim this row after the whole independent study is visible.
            from .jobs import enqueue
            from .market import contract

            if not db.config.offline and contract(study.rule):
                enqueue(
                    t, kind="quote", payload={"freeze_id": fid}, token=fid, now=stamp, priority=1
                )
        for sid in signals:
            t.insert(
                "signal_receipts",
                id=key("seen", sid),
                ignore=True,
                signal_id=sid,
                research_id=study.id,
                created_at=stamp,
            )
        return _summary(t, frozen)


def attempt(db: Ledger, study: Study, error: Exception, *, lease=None, signals=(), token=None):
    study.decision = "refuse" if isinstance(error, Abstain) else "failed"
    study.warnings.append(safe_error(error))
    study.cutoff = study.cutoff or db.clock()
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        stamp = db.now()
        if token:
            final = _committed(t, token, study.question["id"], stamp=stamp)
            if final:
                return final
        if study.decision == "refuse" and (
            token or observed_events.directory(study.rule, study.question["adapter"])
        ):
            _check_open(t, study.question, stamp)
            if paused := _pause_archived(db, t, study.question, study.rule, stamp, lease):
                return paused
        if study.decision == "refuse" and token:
            if (
                _check_triggers(t, study.question["id"], signals, iso(study.started))
                and study.strict
            ):
                raise ValueError("本轮触发条件不符合严格盲测")
            t.insert(
                "requests",
                id=key("abstain", token),
                kind="refusal",
                fingerprint=token,
                received_at=stamp,
                question_id=study.question["id"],
                result=dumps(
                    dict(
                        decision="refuse",
                        reason=str(error),
                        question_id=study.question["id"],
                        probability=None,
                        arms={},
                    )
                ),
            )
            study.reason = str(error)
        study.save(t, stamp)
        if study.decision == "refuse":
            _offer_method(t, study, None, stamp)
            for sid in signals:
                t.insert(
                    "signal_receipts",
                    id=key("seen", sid),
                    ignore=True,
                    signal_id=sid,
                    research_id=study.id,
                    created_at=stamp,
                )
        timeline(
            t,
            study.question["event_id"],
            stamp,
            study.decision,
            study.warnings[-1],
            unique=study.id,
        )


def issue(
    db: Ledger,
    qid: str,
    *,
    token: str | None = None,
    reason: str = "首次研究",
    feeds: Feeds | None = None,
    manual: bool = False,
    client: ResearchClient | None = None,
    feed: Feed | None = None,
    signals: tuple[str, ...] = (),
    lease=None,
) -> dict:
    """No clock or probability override is exposed by the CLI. The job id fences retries."""
    token = token or key("manual" if manual else "issue", qid, db.now()[:13])
    q, rule, params = question(db, qid)
    preflight = feed is None and observed_events.directory(rule, q["adapter"]) is not None
    with db.tx(write=preflight) as t:
        stamp = db.now()
        existing = _committed(t, token, qid, stamp=stamp)
        if existing:
            return existing
        _check_open(t, q, stamp)
        if preflight and (paused := _pause_archived(db, t, q, rule, stamp, lease)):
            return paused
        priority = bool(t.scalar("SELECT id FROM freezes WHERE question_id=? LIMIT 1", [qid]))
        contaminated = _check_triggers(t, qid, signals, stamp)
    study = Study(
        q,
        rule,
        db.clock(),
        reason,
        strict=not manual
        and not contaminated
        and q["cohort"] != "user"
        and params.get("selection") != "news_screened",
    )
    feeds = feeds or Feeds(db)
    client = client or ResearchClient(db)
    try:
        if feed is None:
            feed = feeds.fetch(q["adapter"])
        if feed.adapter != q["adapter"]:
            raise DataError("adapter mismatch")
        if paused := pause_on_observation(db, q, rule, feed, lease=lease, feeds=feeds, token=token):
            return paused
        investigate(db, study, feed, client=client, feeds=feeds, priority=priority)
        if study.decision == "refuse":
            study.reason = study.plan[-1].get(
                "reason", study.plan[-1].get("rationale", "证据不足，拒答")
            )
        elif client.enabled and ("agent" not in study.arms or not study.calls):
            raise ModelError("Agent 未完成有效研究")
    except Abstain as e:
        result = attempt(db, study, e, lease=lease, signals=signals, token=token)
        return result or dict(
            decision="refuse", reason=str(e), question_id=qid, probability=None, arms={}
        )
    except (DataError, ValueError, BudgetExceeded, ConnectionError, ModelError, RuntimeError) as e:
        result = attempt(db, study, e, lease=lease, token=token)
        if result:
            return result
        raise
    return freeze(db, study, token, signals=signals, lease=lease)
