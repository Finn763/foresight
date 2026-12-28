"""Deterministic observation and accounting, independent of the research process.

A caller supplies a question ID, never a Boolean, outcome, confidence or price. Recheck the
origin and retained bytes of each official observation before issuing a label.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal

from . import intraday, polls, retained_truth
from .common import dumps, instant, iso, key, safe_error, sha
from .db import InvalidLedger, Ledger, Tx
from .events import calendar_change, question, signal, timeline
from .evidence import EvidenceStore
from .metrics import score
from .rules import (
    Observation,
    Resolution,
    Rule,
    _candle_step,
    _possible,
    check_pair,
    price_observation_conflict,
    resolve,
    same_observation_scope,
)
from .sources import NY, SERIES, Conflict, DataError, Feed, Feeds, IndexPending, _day, project_name


def _require_source(rule: Rule, feed: Feed):
    if (feed.entity.name, feed.source, feed.metric, feed.unit) != (
        rule.subject,
        rule.source,
        rule.metric,
        rule.unit,
    ):
        raise Conflict("已冻结的身份、来源、指标或单位改变")


def _reported(rule: Rule, feed: Feed, doc: dict) -> tuple[object, datetime, datetime, str | None]:
    """Return value, observation clock, conservative first-known clock and statistic."""
    from .series import specialist

    module = specialist(feed.adapter)
    if module:
        return module.reported(rule, feed, doc)
    _require_source(rule, feed)
    if feed.fetched_at < rule.window_end:
        raise DataError("数据快照早于观察窗口末端")
    rows = [x for x in feed.rows if rule.window_start <= instant(x["at"]) < rule.window_end]
    if rule.measurement == "event":
        if rows:
            first = instant(rows[0]["at"])
            if feed.adapter == "supply:bis":
                if not all(r.get("first_public") for r in rows):
                    raise DataError("缺少联邦公报预公开时间，暂不计分")
                return True, first, min([first, *(instant(r["first_public"]) for r in rows)]), None
            return True, first, first, None
        if not feed.coverage_start or feed.coverage_start > rule.window_start:
            raise DataError("无完整的未发生证明")
        # A stale index cannot prove an absence. Delay negative SEC/publication decisions.
        grace = timedelta(hours=48 if feed.domain in ("corporate", "supply") else 1)
        if feed.fetched_at < rule.window_end + grace:
            raise IndexPending("等待发布目录完成收录")
        return False, rule.window_end, rule.window_end, None
    if rule.measurement in ("close", "touch"):
        if feed.domain != "price" or not feed.granularity:
            raise Conflict("行情判据与数据源不符")
        if feed.fetched_at < rule.window_end + timedelta(minutes=2):
            raise DataError("尚在收盘数据稳定等待期")
        bars = [x for x in feed.rows if rule.window_start < instant(x["at"]) <= rule.window_end]
        step = timedelta(seconds=feed.granularity)
        expected = (rule.window_end - rule.window_start) / step
        if (
            not bars
            or len(bars) != expected
            or any(instant(x["at"]) != rule.window_start + step * i for i, x in enumerate(bars, 1))
        ):
            raise DataError("行情没有覆盖完整窗口")
        if rule.measurement == "close":
            if len(bars) != 1:
                raise Conflict("收盘定义必须准确指定一根 K 线")
            return Decimal(bars[-1]["value"]), rule.window_end, rule.window_end, None
        high = rule.operator in ("gt", "ge")
        field = "high" if high else "low"
        v = (max if high else min)(Decimal(x[field]) for x in bars)
        # An earlier touch makes later forecasts ineligible even when the window is still open.
        first = next(
            (instant(x["at"]) - step for x in bars if rule.touches(x)),
            rule.window_end,
        )
        return v, rule.window_end, first, field
    if rule.measurement != "first_release":
        raise DataError("没有可核验此口径的官方原始数据")
    if feed.revised:
        raise Conflict("来源带修订标记，不能代替首次公布")
    match = [x for x in feed.rows if x["period"] == rule.period]
    if len(match) != 1:
        raise DataError("指定观察期的初值不可得")
    x = match[0]
    if feed.domain == "macro":
        # ALFRED timestamps are dates, not intraday timestamps. Constrain eligibility
        # by the earlier of actual vintage day and the preregistered release instant.
        first = _day(x["vintage"], 8, 30)
        if feed.metric == "DFEDTARU":
            if _day(x["vintage"]) < _day(rule.window_start.astimezone(NY).date().isoformat()):
                raise Conflict("已公布的目标利率早于会议，需人工检查首次公开时点")
            first = rule.window_start
        elif first.astimezone(NY).date() < rule.window_end.astimezone(NY).date():
            raise Conflict("初值早于冻结日程，需人工核对实际首次发布时间")
        elif first.astimezone(NY).date() == rule.window_end.astimezone(NY).date():
            first = rule.window_end
        if first > feed.fetched_at or rule.window_end > feed.fetched_at:
            raise DataError("发布日尚未到达约定的可用时间")
        # A late ALFRED ingestion cannot give an already published observation more lead time.
        return Decimal(x["value"]), rule.window_start, min(first, rule.window_end), None
    if feed.adapter == "supply:gas":
        if feed.last["period"] != rule.period:
            raise DataError("当周首发报告已滚动，不能用当前修订历史倒推初值")
        if feed.revised:
            raise Conflict("周报含修订标记")
        first = instant(doc["published_at"])
        if first < rule.window_end:
            raise Conflict("实际公布时间早于预登记日历")
        return Decimal(x["value"]), rule.window_start, first, None
    raise DataError("无独立揭晓适配器")


def _crosscheck(feeds: Feeds | None, rule: Rule, value, feed: Feed) -> dict | None:
    from . import bls_changes

    # The monthly-change adapter checks both levels from the very same vintage
    # against BLS. Comparing a change with an index level would be invalid.
    if bls_changes.supports(feed.adapter):
        return None
    if feed.domain != "macro" or not SERIES[feed.metric][2]:
        return None
    if feeds is None:
        raise InvalidLedger("missing independent cross-check client")
    series = SERIES[feed.metric][2]
    r = feeds.request("https://api.bls.gov/publicAPI/v2/timeseries/data/" + series)
    data = r.json()
    if data.get("status") != "REQUEST_SUCCEEDED":
        raise DataError("BLS 暂未返回对应序列")
    data = data["Results"]["series"]
    if len(data) != 1 or data[0]["seriesID"] != series:
        raise Conflict("BLS 序列标识不匹配")
    target = rule.period
    rows = [
        v for v in data[0]["data"] if v["year"] == target[:4] and v["period"] == "M" + target[5:7]
    ]
    if len(rows) != 1:
        raise DataError("BLS 交叉核对尚缺该期")
    raw = rows[0].get("value")
    if type(raw) not in (str, int, float) or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", str(raw)):
        raise DataError("BLS 对应月份尚无可核对数值")
    if any(
        isinstance(note, dict)
        and (
            str(note.get("code", "")).lower() == "r"
            or re.search(r"\brevis(?:ed|ion)\b", str(note.get("text", "")), re.I)
        )
        for note in rows[0].get("footnotes", [])
    ):
        raise Conflict("BLS 对应期有修订标记，不得替代首次公布")
    result = feeds.facts(
        r,
        title="BLS · 首次观测交叉核对",
        summary=f"{series} {target}，本次取值 {rows[0]['value']}",
        payload={"series": series, "period": target, "value": rows[0]["value"]},
    )
    if Decimal(str(raw)) != value:
        raise Conflict(f"BLS 与 ALFRED 观测不同，可能涉及修订。核查证据 {result['id']}")
    return result


def _index_clock(proof, fetched, end):
    water = instant(proof["source_date"]) if proof and proof["source_date"] else None
    if (
        not water
        or water < end
        or water > fetched + timedelta(minutes=3)
        or fetched - water > timedelta(minutes=15)
    ):
        raise DataError("收录目录未提供足以覆盖窗口终点的本次来源时间")


def _check_index(db, feed, rule):
    # A deduplicated document may have many independent HTTP responses.
    with db.tx() as t:
        receipt = t.one(
            "SELECT source_date FROM checks WHERE evidence_id=? AND checked_at=?",
            [feed.ids[0], iso(feed.fetched_at)],
        )
    _index_clock(receipt, feed.fetched_at, rule.window_end)
    if retained_truth.applies(rule, feed.adapter) and instant(receipt["source_date"]) > db.clock():
        raise DataError("等待核验时钟达到目录响应时间")


class _IdentityConflict(Conflict):
    acceptances = ()

    def __init__(self, message, prior):
        self.prior = prior["id"]
        super().__init__(f"{message}，核查 {self.prior}")


def _same_project(prior, subject: str) -> bool:
    # Both callers restrict the projection to stable releases. Older titles can use
    # the canonical spelling even when the retained directory URL uses an alias.
    from .package_identity import project_at

    return project_at(prior["url"]) == project_name(subject)


def _prior_identity(db, feed, saved, rule, store):
    """Compare immutable first-publication identities across all earlier retained snapshots."""
    ns = feed.entity.namespace
    if ns not in ("pypi", "sec-cik", "fred"):
        return
    stamp = iso(feed.fetched_at)
    if rule.measurement != ("first_release" if ns == "fred" else "event"):
        return
    # A misrouted index can hold this request, but can never discredit a different issuer.
    _require_source(rule, feed)
    if ns == "pypi":
        target = {
            row["version"]: row["at"]
            for row in feed.rows
            if rule.window_start <= instant(row["at"]) < rule.window_end
        }
        if not target:
            return
    elif ns == "sec-cik":
        seen = {r["accession"]: (r["form"], r["at"]) for r in feed.rows}
    else:
        matches = [row for row in feed.rows if row.get("period") == rule.period]
        if len(matches) != 1:
            return
        current = matches[0]
    with db.tx() as t:
        query = """SELECT id,digest,url,title FROM evidence WHERE fetched_at<=?
                   AND isolation='structured' AND trust='official' AND retention='facts' AND id<>? """
        params = [stamp, saved["id"]]
        if ns == "pypi":
            query += " AND url LIKE ? AND title LIKE ?"
            params.extend(["https://pypi.org/pypi/%/json", "PyPI · % 正式发行"])
        else:
            query += " AND url=?"
            params.append(saved["url"])
        snapshots = t.all(query, params)
    for prior in snapshots:
        if prior["digest"] == saved["digest"]:
            continue
        if ns == "pypi" and not _same_project(prior, rule.subject):
            continue
        if ns == "sec-cik" and not prior["title"].startswith("SEC EDGAR · "):
            continue
        if ns == "fred" and prior["title"] != saved["title"]:
            continue
        for row in json.loads(store.body(prior)):
            if ns == "pypi":
                if row["version"] in target and target[row["version"]] != row["at"]:
                    raise _IdentityConflict("同版本首次上传时间变化，须核查撤回或重传", prior)
            elif ns == "sec-cik":
                identity = (row["form"], row["at"])
                if seen.setdefault(row["accession"], identity) != identity:
                    raise _IdentityConflict("同一申报编号的表单或接收时间发生变化", prior)
                if (
                    prior["title"] == saved["title"]
                    and rule.window_start <= instant(row["at"]) < rule.window_end
                    and not any(r["accession"] == row["accession"] for r in feed.rows)
                ):
                    raise _IdentityConflict("窗口内已见申报从官方索引消失", prior)
            elif row["period"] == rule.period and (
                row["vintage"] != current["vintage"]
                or Decimal(str(row["value"])) != Decimal(str(current["value"]))
            ):
                raise _IdentityConflict("同一参考期的官方初值或首个版本日发生变化", prior)


def _proof(
    db: Ledger, feed: Feed, rule: Rule, *, feeds: Feeds | None, history_at_commit=False
) -> tuple[Observation, datetime, list[str]]:
    # Only archived SEC filings can be re-examined without an online cross-check client.
    if feeds is None and (
        feed.domain != "corporate"
        or feed.entity.namespace != "sec-cik"
        or not feed.adapter.startswith("corporate:")
    ):
        raise InvalidLedger("unsupported offline verification")
    doc = feed.evidence[0]
    store = EvidenceStore(db)
    saved = store.read(doc["id"], as_of=db.clock(), strict=True)
    if saved["trust"] != "official" or saved["digest"] != doc["digest"]:
        raise InvalidLedger("untrusted official evidence")
    from .series import verify_projection

    for record in feed.evidence:
        corroboration = store.read(record["id"], as_of=db.clock(), strict=True)
        if corroboration["trust"] != "official" or corroboration["digest"] != record["digest"]:
            raise InvalidLedger("untrusted corroboration")
        verify_projection(feed, corroboration)
    facts = json.loads(saved["content"])
    if feed.adapter == "supply:gas":
        if facts["period"] != feed.last["period"] or facts["value"] != feed.last["value"]:
            raise Conflict("EIA 取值未被保留的周报支持")
    elif facts != feed.rows:
        raise InvalidLedger("adapter output differs from retained evidence")
    # Standalone and historical proofs compare as of the archived fetch. A live
    # directory is instead reconciled once, under the same writer lock as its scores.
    if not history_at_commit:
        _prior_identity(db, feed, saved, rule, store)
    inspection_ids = []
    attested = feed
    if feed.adapter == "supply:bis":
        from dataclasses import replace

        if feeds is None:
            raise InvalidLedger("missing public inspection client")
        needed = {
            n: x["at"]
            for x in feed.rows
            if rule.window_start <= instant(x["at"]) < rule.window_end
            for n in x["numbers"]
        }
        if needed:
            checked = feeds.inspections(needed)
            inspection_ids = list(dict.fromkeys(d["id"] for _, d in checked.values()))
            rows = []
            for x in feed.rows:
                if rule.window_start <= instant(x["at"]) < rule.window_end:
                    earliest = min(checked[n][0] for n in x["numbers"])
                    if x.get("first_public") and instant(x["first_public"]) != instant(earliest):
                        raise Conflict("两次预公开核查时间不同")
                    x = {**x, "first_public": earliest}
                rows.append(x)
            attested = replace(feed, rows=rows)
    try:
        value, observed, known, statistic = _reported(rule, attested, saved)
    except IndexPending:
        _check_index(db, feed, rule)
        raise
    if rule.measurement == "event":
        _check_index(db, feed, rule)
    if rule.measurement == "event" and not history_at_commit:
        with db.tx() as t:
            pypi = feed.entity.namespace == "pypi"
            scope = "e.url LIKE ? AND e.title LIKE ?" if pypi else "e.url=? AND e.title=?"
            target = (
                ["https://pypi.org/pypi/%/json", "PyPI · % 正式发行"]
                if pypi
                else [saved["url"], saved["title"]]
            )
            history = t.all(
                f"""SELECT e.id,e.digest,e.url,e.title,MIN(c.checked_at) AS first_check
                    FROM checks c JOIN evidence e ON c.evidence_id=e.id
                    WHERE {scope} AND c.checked_at BETWEEN ? AND ? AND c.source_date>=?
                      AND e.trust='official' AND e.isolation='structured' AND e.retention='facts'
                      AND e.digest<>?
                    GROUP BY e.id,e.digest,e.url,e.title ORDER BY first_check,e.id""",
                [
                    *target,
                    iso(rule.window_end),
                    iso(feed.fetched_at),
                    iso(rule.window_end),
                    saved["digest"],
                ],
            )
            if feed.entity.namespace == "github" and value:
                # A different asset for an existing release does not start a new release clock.
                hits = {
                    v: row["at"]
                    for row in feed.rows
                    if rule.window_start <= instant(row["at"]) < rule.window_end
                    for v in row["version"].split(",")
                }
                earlier = t.all(
                    """SELECT id,digest FROM evidence WHERE url=? AND title=? AND fetched_at<?
                        AND isolation='structured' AND trust='official' AND digest<>?""",
                    [saved["url"], saved["title"], iso(feed.fetched_at), saved["digest"]],
                )
                for prior in earlier:
                    for row in json.loads(store.body(prior)):
                        if any(
                            v in hits and row["at"] != hits[v] for v in row["version"].split(",")
                        ):
                            raise Conflict(
                                f"同版本首次上传时间变化，须核查撤回或重传。先前目录 {prior['id']}"
                            )
        for previous in history:
            if pypi and not _same_project(previous, rule.subject):
                continue
            prior = json.loads(store.body(previous))
            from .expansion import comparable_snapshot

            if not comparable_snapshot(rule, prior):
                continue
            hits = [x for x in prior if rule.window_start <= instant(x["at"]) < rule.window_end]
            if bool(hits) != value or (
                hits
                and (
                    min(instant(x["at"]) for x in hits) != observed
                    or (
                        all(x.get("first_public") for x in hits)
                        and min(instant(x["first_public"]) for x in hits) != known
                    )
                )
            ):
                raise _IdentityConflict("截止后收录快照的结果或最早可知时刻不一致", previous)
    backup = _crosscheck(feeds, rule, value, feed)
    ids = [*feed.ids, *inspection_ids, *([backup["id"]] if backup else [])]
    if known > feed.fetched_at:
        raise DataError("尚无已发布结果")
    # For an index of releases, a complete request after window close attests absence.
    # This is the verification snapshot's publication time, separate from first-known.
    published = max(
        observed,
        known,
        rule.window_end if rule.measurement != "event" or value is False else observed,
    )
    target = rule.model_dump(
        include=set(Observation.model_fields).intersection(Rule.model_fields) - {"version"}
    )
    obs = Observation(
        **target,
        evidence_id=saved["id"],
        version=rule.expected_version,
        observed_at=observed,
        published_at=published,
        available_at=feed.fetched_at,
        retrieved_at=feed.fetched_at,
        value=value,
        statistic=statistic,
        exceptions_checked=True,
        complete=True,
    )
    return obs, known, ids


def _early_touch(db, t, q, rule, known, ids) -> _IdentityConflict | None:
    """A stop to issuance is a witness to recheck, never a substitute for the final tape."""
    if rule.measurement != "touch":
        return None
    step = _candle_step(rule)
    hours = []
    detail = "CAST(m.detail AS jsonb)" if t.pg else "m.detail"
    markers = t.all(
        f"""SELECT m.id,m.created_at,m.detail,s.created_at AS enrolled,s.rule_hash,s.rule_json
            FROM artifacts m JOIN questions s ON ({detail} ->> 'question_id')=s.id
            WHERE m.kind='observed_window' AND s.adapter=? AND s.deadline=?
            ORDER BY m.created_at,m.id""",
        [q["adapter"], q["deadline"]],
    )
    for marker in markers:
        witness_rule = Rule.model_validate_json(marker["rule_json"])
        if not _same_target(rule, witness_rule):
            continue
        seen = json.loads(marker["detail"])
        if (
            marker["id"] != key("observed", seen["question_id"])
            or not seen["rule_hash"] == marker["rule_hash"] == sha(marker["rule_json"].encode())
            or not marker["enrolled"] <= marker["created_at"] < q["deadline"]
        ):
            raise InvalidLedger("首次观测与冻结判据或观察期不符")
        if seen.get("basis") == intraday.KIND:
            if not intraday.applies(witness_rule, q["adapter"]):
                raise InvalidLedger("小时观测不能替代其他市场或其他周期的行情")
            hours.append(intraday.reopen(db, t, witness_rule, seen, marker["created_at"]))
            continue
        eid = seen["evidence_id"]
        doc, check = polls.source_receipt(t, eid, marker["created_at"])
        if (
            not step
            or doc["url"].partition("?")[0] != rule.source
            or doc["title"] != f"Coinbase · {rule.subject} · {int(step.total_seconds())} 秒 K 线"
        ):
            raise InvalidLedger("首次观测与冻结的行情来源或周期不符")
        bars = [
            bar
            for bar in json.loads(EvidenceStore(db).body(doc))
            if iso(rule.window_start) < bar["at"] <= check["checked_at"]
        ]
        if not any(witness_rule.touches(bar) for bar in bars):
            raise InvalidLedger("暂停出报的观测没有对应的已触及交易桶")
        # A sibling can stop at a weaker threshold. Only its actual bars constrain this rule.
        first = next((instant(bar["at"]) - step for bar in bars if rule.touches(bar)), None)
        if first is None:
            continue
        if eid not in ids:
            ids.append(eid)
        if first != known:
            return _IdentityConflict("已留存的完整交易桶与期末行情的首次触及时刻冲突", doc)
    if intraday.applies(rule, q["adapter"]):
        clash = intraday.compare_daily(db, t, rule, db.now(), known, ids, hours)
        if clash:
            return _IdentityConflict("已留存的小时成交与完整日线的价格区间或首次触及日冲突", clash)
    return None


def _first_conflict(
    touch: Rule, first: datetime, other: Rule, earlier: datetime, obs: Observation
) -> bool:
    """Only a whole traded bucket inside the no-hit prefix proves an earlier hit."""
    if touch.measurement != "touch" or not _candle_step(touch) or not (step := _candle_step(other)):
        return False
    if other.measurement == "close":
        return (
            touch.window_start <= other.window_start
            and other.window_end <= first
            and touch.meets_threshold(obs.value)
        )
    return (
        touch.window_start <= earlier < other.window_end
        and earlier + step <= first
        and (True, False) not in _possible(other, touch)
    )


def _inconsistent_values(
    current: list[Observation],
    stored: str,
    rule: Rule | None = None,
    other: Rule | None = None,
    *,
    known: datetime | None = None,
    previous: datetime | None = None,
) -> str | None:
    """Compare like-for-like facts before thresholding. Separate sources and extrema stay distinct."""
    bound = rule is not None and other is not None
    comparable = bound and same_observation_scope(rule, other)
    for entry in json.loads(stored):
        prior = Observation.model_validate(entry)
        for obs in current:
            if (
                bound
                and obs.measurement in ("touch", "close")
                and prior.measurement in ("touch", "close")
            ):
                if not comparable:
                    continue
                if conflict := price_observation_conflict(obs, prior):
                    return conflict
                if (
                    known
                    and previous
                    and (
                        _first_conflict(rule, known, other, previous, prior)
                        or _first_conflict(other, previous, rule, known, obs)
                    )
                ):
                    return "同一市场的已核验成交与首次触及时刻矛盾"
            fields = (
                "subject",
                "metric",
                "unit",
                "source",
                "period",
                "region",
                "measurement",
                "window_start",
                "window_end",
                "version",
                "statistic",
            )
            if obs.kind != prior.kind or any(getattr(obs, k) != getattr(prior, k) for k in fields):
                continue
            if obs.value != prior.value or obs.observed_at != prior.observed_at:
                return "同源同口径的观测值或首次发生时间不一致"
    return None


def _same_target(left: Rule, right: Rule) -> bool:
    """An unresolved fact blocks other thresholds on that fact, not the entire event."""
    if left.measurement != right.measurement:
        return False
    if not same_observation_scope(left, right) or left.window_end != right.window_end:
        return False
    candles = _candle_step(left) and _candle_step(right)
    if left.measurement == "close" and candles:
        return True
    if left.window_start != right.window_start or (left.metric != right.metric and not candles):
        return False
    if left.measurement == "touch":
        return (left.operator in ("gt", "ge")) == (right.operator in ("gt", "ge"))
    return left.measurement != "event" or left.event_id == right.event_id


def _peers(t, qid, rule, result, observations, known, ids, stamp, identity):
    """Record both sides atomically. A held observation cannot certify a later question."""
    conflicts = []
    linked = list(ids)
    for peer in t.all(
        """SELECT q.id AS question_id,q.rule_json,a.observations,a.evidence_ids,
                  r.id,r.outcome,r.observed_at,x.id AS excluded,refs.detail AS linked
           FROM questions q JOIN adjudications a ON a.question_id=q.id
           LEFT JOIN resolutions r ON r.question_id=q.id
           LEFT JOIN exclusions x ON x.resolution_id=r.id
           LEFT JOIN artifacts refs ON refs.id='evidence_'||x.id AND refs.kind='exclusion_evidence'
           WHERE q.id<>? AND a.created_at<=? AND (r.verified_at IS NULL OR r.verified_at<=?)
             AND ((a.id=r.adjudication_id AND r.status='verified')
                              OR (a.status='review' AND r.id IS NULL))
           ORDER BY q.id,a.id""",
        [qid, stamp, stamp],
    ):
        other = Rule.model_validate_json(peer["rule_json"])
        held = peer["id"] is None or peer["excluded"] is not None
        if held:
            if not _same_target(rule, other):
                continue
            conflict = "同一观测已有未解除的争议"
        elif identity:
            # A directory can support many windows. An absent filing only invalidates
            # a different horizon if it supplied that horizon's first acceptance.
            if not _same_target(rule, other) and not (
                identity.acceptances
                and peer["outcome"] == 1
                and other.measurement == rule.measurement == "event"
                and other.metric == rule.metric
                and same_observation_scope(rule, other)
                and any(
                    (obs["evidence_id"], peer["observed_at"]) in identity.acceptances
                    for obs in json.loads(peer["observations"])
                )
            ):
                continue
            conflict = "核验所据的官方记录发生冲突"
        else:
            conflict = check_pair(rule, result.outcome, other, peer["outcome"])
            conflict = conflict or _inconsistent_values(
                observations,
                peer["observations"],
                rule,
                other,
                known=known,
                previous=instant(peer["observed_at"]),
            )
        if not conflict:
            continue
        prior_ids = json.loads(peer["linked"] or peer["evidence_ids"])
        linked.extend(prior_ids)
        conflicts.append(f"{conflict}，关联 {peer['question_id']}")
        if not held:
            xid = key("conflict", peer["id"])
            t.insert(
                "exclusions",
                id=xid,
                resolution_id=peer["id"],
                reason=f"{conflict}，关联 {qid}",
                created_at=stamp,
            )
            t.insert(
                "artifacts",
                id="evidence_" + xid,
                kind="exclusion_evidence",
                detail=dumps(list(dict.fromkeys([*prior_ids, *ids]))),
                created_at=stamp,
            )
    if conflicts:
        if result.status == "review":
            conflicts.insert(0, result.reason)
        result = Resolution(status="review", reason=" / ".join(conflicts))
    return result, list(dict.fromkeys(linked))


def _post(
    db: Ledger,
    q: dict,
    rule: Rule,
    result: Resolution,
    observations: list[Observation],
    known: datetime | None,
    ids: list[str],
    *,
    lease=None,
    job_id=None,
    waiting=False,
    identity=None,
    directory=None,
) -> dict:
    qid = q["id"]
    with db.tx(write=True) as t:
        if lease:
            lease(t)
        if existing := polls.finalized(t, qid):
            return existing
        stamp = db.now()
        if directory is not None and (
            result.status == "verified" or (waiting and directory.entity.namespace == "sec-cik")
        ):
            try:
                dispute = retained_truth.inspect(db, t, q, rule, directory, stamp)
            except (InvalidLedger, OSError, *retained_truth.MALFORMED):
                result = Resolution(status="review", reason="独立核验无法复验官方目录及获取回执")
            else:
                ids = list(dict.fromkeys([*ids, *dispute.ids, *dispute.unreadable]))
                if dispute.ids:
                    identity = dispute
                    result = Resolution(
                        status="review", reason=f"{dispute.reason}，核查 {dispute.ids[0]}"
                    )
                elif dispute.unreadable:
                    result = Resolution(status="review", reason="已留存目录的原件或收据不可复验")
        if result.status == "verified":
            if (
                not observations
                or known is None
                or not ids
                or not set(result.evidence_ids) <= set(ids)
            ):
                raise InvalidLedger("no certification for label")
            if iso(known) <= q["created_at"] or iso(known) > stamp:
                result = Resolution(status="review", reason="登记前结果已可知，或可知时间出现异常")
            shift = calendar_change(t, q, stamp, historical=True)
            if shift:
                ids = list(dict.fromkeys([*ids, shift["evidence_id"]]))
                result = Resolution(
                    status="review", reason="发布时间曾与冻结日程不符，须核实首发时刻后再判定"
                )
            if result.status == "verified":
                identity = _early_touch(db, t, q, rule, known, ids)
                if identity:
                    result = Resolution(status="review", reason=safe_error(identity))
        if result.status == "verified" or identity:
            result, ids = _peers(t, qid, rule, result, observations, known, ids, stamp, identity)
        summary = _record(t, q, stamp, result, observations, known, ids)
        polls.record(t, q, stamp, summary, job_id, waiting)
        if lease:
            lease(t)
        return summary


def _record(
    t: Tx,
    q: dict,
    stamp: str,
    result: Resolution,
    observations: list[Observation],
    known: datetime | None,
    ids: list[str],
) -> dict:
    """Persist a checked decision and all its eligible scores in the caller's write transaction."""
    qid = q["id"]
    if result.status in ("verified", "void") and (
        not observations
        or not known
        or not result.evidence_ids
        or not set(result.evidence_ids) <= set(ids)
        or not q["created_at"] < iso(known) <= stamp
        or resolve(Rule.model_validate_json(q["rule_json"]), observations, now=instant(stamp))
        != result
    ):
        raise InvalidLedger("cannot reproduce certified decision")
    aid = key("judge", qid, result.status, result.reason, ids)
    added = t.insert(
        "adjudications",
        id=aid,
        ignore=True,
        question_id=qid,
        rule_hash=q["rule_hash"],
        status=result.status,
        reason=result.reason,
        evidence_ids=dumps(ids),
        observations=dumps([o.model_dump(mode="json") for o in observations]),
        created_at=stamp,
    )
    summary = dict(
        question_id=qid,
        status=result.status,
        outcome=result.outcome,
        reason=result.reason,
        evidence_ids=ids,
        scored=0,
    )
    if added:
        timeline(
            t,
            q["event_id"],
            stamp,
            result.status,
            result.reason,
            ids[0] if ids else None,
            unique=aid,
        )
    if result.status == "review":
        t.insert(
            "alerts",
            id=key("alert", aid),
            ignore=True,
            level="review",
            question_id=qid,
            title=q["title"],
            detail=result.reason,
            created_at=stamp,
        )
    if result.status in ("verified", "void"):
        if not added or not ids or not known:
            raise InvalidLedger("adjudication and label must commit together")
        rid = key("result", qid)
        t.insert(
            "resolutions",
            id=rid,
            question_id=qid,
            adjudication_id=aid,
            outcome=result.outcome,
            status=result.status,
            observed_at=iso(known),
            verified_at=stamp,
        )
        if result.status == "verified":
            for row in t.all(
                f"""SELECT f.* FROM forecasts f JOIN freezes b ON f.freeze_id=b.id
                            JOIN research s ON b.research_id=s.id
                            WHERE f.question_id=? AND f.created_at<? AND s.question_id=f.question_id
                            AND {t.eligible("b.id")}""",
                [qid, min(iso(known), q["deadline"])],
            ):
                grades = score([(row["probability"], result.outcome)])
                t.insert(
                    "scores",
                    id=key("score", rid, row["id"]),
                    forecast_id=row["id"],
                    resolution_id=rid,
                    brier=grades["brier"],
                    log_loss=grades["log_loss"],
                    created_at=stamp,
                )
                summary["scored"] += 1
            signal(
                t,
                stamp,
                q["event_id"],
                "关联事件已独立核验",
                ids[0],
                unique=rid,
                include_source=False,
            )
    return summary


def settle(db: Ledger, qid: str, *, feeds: Feeds | None = None, lease=None, job_id=None) -> dict:
    """Only an adapter can create observations. Incomplete data remains eligible for retry."""
    q, rule, _ = question(db, qid)
    with db.tx() as t:
        if job_id:
            if not lease:
                raise InvalidLedger("队列核验缺少有效租约")
            lease(t)
            prior = polls.committed(t, job_id, qid)
            if prior:
                return prior
        if existing := polls.finalized(t, qid):
            return existing
    feeds = feeds or Feeds(db)
    ids = []
    known = None
    observations = []
    waiting = False
    identity = None
    directory = None
    if db.clock() < rule.window_end:
        return dict(question_id=qid, status="pending", reason="观察期未结束", outcome=None)
    try:
        capped = q["domain"] == "price" or q["adapter"] == "supply:stb:bnsf_oeta"
        feed = feeds.fetch(q["adapter"], end=rule.window_end if capped else None)
        ids = feed.ids
        if feed.adapter != q["adapter"]:
            raise Conflict("核验所用适配器与登记不符")
        if retained_truth.applies(rule, feed.adapter):
            _require_source(rule, feed)
            directory = feed
        obs, known, ids = _proof(
            db, feed, rule, feeds=feeds, history_at_commit=directory is not None
        )
        observations.append(obs)
        result = resolve(rule, observations, now=db.clock())
        waiting = result.status == "pending"
    except Conflict as exc:
        if isinstance(exc, _IdentityConflict):
            identity = exc
            ids = list(dict.fromkeys([*ids, exc.prior]))
        result = Resolution(status="review", reason=safe_error(exc))
    except DataError as exc:
        if not ids or "HTTP " in str(exc) or "response" in str(exc):
            raise
        result = Resolution(status="pending", reason=safe_error(exc))
        waiting = isinstance(exc, IndexPending)
    except (InvalidLedger, OSError, UnicodeError):
        if directory is None:
            raise
        result = Resolution(status="review", reason="独立核验的目录原件丢失或无法复验")
    return _post(
        db,
        q,
        rule,
        result,
        observations,
        known,
        ids,
        lease=lease,
        job_id=job_id,
        waiting=waiting,
        identity=identity,
        directory=directory,
    )
