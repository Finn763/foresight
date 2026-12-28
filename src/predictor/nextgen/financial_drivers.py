"""Independent, falsifiable conditions for an earnings guide and a daily settlement.

The hypothesis is about a different observation from the question's terminal value.
Only the frozen projection and the corresponding official records may supply inputs.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from . import commitments as sec
from . import settlement_price as shfe
from .common import instant, iso
from .evidence import EvidenceStore
from .rules import Rule

TITLES = {
    "revenue_growth": "本财季原始合并财报的单季收入高于上一财季",
    "first_settlement": "目标交易日前一交易日的同合约每日结算价高于签发时最近的结算价",
}
_KEYS = {sec.MARGIN: "revenue_growth", shfe.AG2706: "first_settlement"}


def supports(adapter: str, driver: str) -> bool:
    return adapter in _KEYS and _KEYS[adapter] == driver


def bind(spec: dict, study, cutoff):
    """During independent review this is recomputed from the sealed Study, without I/O."""
    adapter = spec["target_adapter"]
    ids = spec["primary_evidence_ids"]
    rule = study.rule
    if not supports(adapter, spec["driver_id"]) or not ids or cutoff >= rule.window_end:
        spec["missing"].append("financial_driver_binding")
        return
    rows = study.readings[ids[0], "agent"]["rows"]
    if any(study.readings[i, "agent"]["rows"] != rows for i in ids):
        spec["missing"].append("inconsistent_primary_projections")
        return
    if adapter == sec.MARGIN:
        prior, current = rows[-2:]
        if (
            rule.measurement != "value"
            or len(ids) != 3
            or current["period"] != rule.period
            or current.get("reported_bp") is not None
            or current.get("revenue_usd") is not None
            or not prior.get("actual_at")
            or instant(prior["actual_at"]) > cutoff
            or type(prior["revenue_usd"]) is not int
            or prior["revenue_usd"] <= 0
        ):
            spec["missing"].append("previous_quarter")
            return
        spec.update(
            source=sec.REVENUE,
            unit="USD",
            metric="单季合并收入",
            frequency="fiscal_quarter",
            reference_period=prior["period"],
            target_period=current["period"],
            earliest_verification_at=iso(rule.window_end),
            window_end=iso(rule.window_end),
            baseline=dict(
                evidence_ids=ids,
                period=prior["period"],
                at=prior["actual_at"],
                value=prior["revenue_usd"],
            ),
        )
    else:
        index = shfe._index(date.fromisoformat(rule.period))
        prior = rows[-1]
        if (
            rule.measurement != "settlement"
            or len(ids) != 2
            or index < 2
            or prior["period"] != shfe._SESSIONS[index - 2].isoformat()
            or type(prior["value"]) is not int
            or prior["value"] <= 0
            or instant(prior["at"]) != shfe._stamp(shfe._SESSIONS[index - 2])
            or cutoff >= shfe._deadline(rule)
        ):
            spec["missing"].append("prior_contract_settlement")
            return
        first = shfe._SESSIONS[index - 1]
        end = shfe._stamp(first)
        spec.update(
            source=shfe._url(first),
            unit=rule.unit,
            metric="ag2706 每日结算价",
            frequency="trading_day",
            reference_period=prior["period"],
            target_period=first.isoformat(),
            earliest_verification_at=iso(end + shfe._BUFFER),
            window_end=iso(end),
            baseline=dict(
                evidence_ids=ids, period=prior["period"], at=prior["at"], value=prior["value"]
            ),
        )
    spec.update(adapter=adapter, operator="gt")


def anchors(db, row, spec):
    """The original filings or the two exchange tables must independently support the baseline."""
    from .hypothesis_review import _require

    rule = Rule.model_validate_json(row["rule_json"])
    _require(supports(row["adapter"], row["driver"]) and spec["complete"])
    ids = spec["primary_evidence_ids"]
    at = instant(spec["cutoff"])
    docs = {}
    store = EvidenceStore(db)
    for eid in ids:
        d = store.read(eid, as_of=at, strict=True)
        _require(
            d["trust"] == "official"
            and d["retention"] == "facts"
            and json.loads(d["metadata"])["parser"] == "facts-v1"
        )
        docs[d["url"]] = json.loads(d["content"])
    base = spec["baseline"]
    if row["adapter"] == sec.MARGIN:
        facts = docs[sec.SUBMISSIONS]
        _require(
            len(ids) == 3 and docs == {url: payload for url, _, payload in sec._receipts(facts)}
        )
        i = len(facts) - 1
        _require(
            i > 0
            and facts[i] == dict(**sec._guide(i), actual=None)
            and rule == sec._rule(facts[:i], sec._guide(i))
        )
        sec._check_archive(facts)
        before = facts[i - 1]
        actual = before["actual"]
        _require(
            actual
            == sec._actual(facts[: i - 1], sec._guide(i - 1), actual["filing"], actual["facts"])
        )
        _require(
            before["period"] == base["period"]
            and actual["Revenues"] == base["value"]
            and actual["at"] == base["at"]
        )
    else:
        day = date.fromisoformat(base["period"])
        facts = docs[shfe._url(day)]
        proof = docs[shfe._url(day, shfe.DAILY)]
        shfe._rows(facts, day, at)
        shfe._check_rule(rule, facts)
        _require(
            len(ids) == len(docs) == 2
            and proof["period"] == base["period"]
            and proof["contract"] == "ag2706"
            and proof["previous"] == facts[-2]["value"]
            and proof["value"] == facts[-1]["value"] == base["value"]
            and facts[-1]["at"] == base["at"]
        )
    return ids


def verify(db, feeds, row, rule):
    from .hypothesis_review import _comparison, _require, _Uncertain, _wait_until

    spec = row.get("spec") or {}
    _require(spec.get("complete") and supports(row["adapter"], row["driver"]))
    _wait_until(db, instant(spec["earliest_verification_at"]), "未到冻结的独立条件核验时刻")
    target = spec["target_period"]
    end = instant(spec["window_end"])
    is_sec = row["adapter"] == sec.MARGIN
    feed = feeds.fetch(row["adapter"], end=None if is_sec else end)
    _require(feed.adapter == row["adapter"] and end <= feed.fetched_at <= db.clock())
    store = EvidenceStore(db)
    for eid in feed.ids:
        doc = store.read(eid, as_of=db.clock(), strict=True)
        (sec if is_sec else shfe).verify_document(feed, doc)
    if is_sec:
        matches = [i for i, r in enumerate(feed.rows) if r["period"] == target]
        _require(len(matches) == 1 and matches[0] > 0)
        i = matches[0]
        _require(rule == sec._rule(feed.rows[:i], sec._guide(i)))
        if not feed.rows[i]["actual"]:
            raise _Uncertain("等待目标财季的原始财报", db.clock() + timedelta(days=1))

        def datum(entry):
            a = entry["actual"]
            _require(instant(a["at"]) <= feed.fetched_at)
            return dict(period=entry["period"], at=a["at"], value=a["Revenues"])

        previous, current = map(datum, feed.rows[i - 1 : i + 1])
    else:
        previous, current = feed.rows[-2:]
        _require(
            current["at"] == iso(end)
            and feed.last["period"] == target
            and feed.evidence[1]["proof"]["previous"] == previous["value"]
        )
    _require(
        previous["period"] == spec["reference_period"]
        and current["period"] == target
        and previous["at"] == spec["baseline"]["at"]
        and previous["value"] == spec["baseline"]["value"]
    )
    return _comparison(spec["metric"], spec["unit"], previous, current, "gt", feed.ids)
