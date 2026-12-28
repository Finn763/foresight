"""Prospective EIA-912 regional stocks. No target settlement, model or scoring access."""

from __future__ import annotations

import csv
import json
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Final

from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .evidence import EvidenceStore
from .polls import source_receipt
from .rules import Rule
from .sources import GAS, NY, DataError, Feed, Feeds, _day, gas_release

if TYPE_CHECKING:
    from .research import Study

DRIVER: Final = "gas_regions_v1"
_TITLE: Final = (
    "下期 EIA-912 周报中，中西部、山区、太平洋、南中部四区至少两区天然气工作气量低于本期"
)
TITLES: Final[dict[str, str]] = {DRIVER: _TITLE}
_NAME = "EIA-912 · 中西部、山区、太平洋、南中部工作气量较前周下降的地区数"
_REGIONS = {
    "Midwest": "png.nw2_epg0_swo_r32_bcf.w",
    "Mountain": "png.nw2_epg0_swo_r34_bcf.w",
    "Pacific": "png.nw2_epg0_swo_r35_bcf.w",
    "South Central": "png.nw2_epg0_swo_r33_bcf.w",
}
_ADAPTER = "supply:gas"
_JSON, _CSV, _HISTORY = (GAS + name for name in ("wngsr.json", "wngsr.csv", "ngshistory.xls"))
_VIEWS = (_JSON + "?view=" + DRIVER, _CSV + "?view=" + DRIVER)
_WEEK = timedelta(days=7)
_FRESH = timedelta(minutes=15)
_SKEW = timedelta(seconds=2)
_INVALID = (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError)


def supports(adapter: str, driver: str) -> bool:
    return adapter == _ADAPTER and driver == DRIVER


def _check(ok) -> None:
    if not ok:
        raise DataError("EIA-912 四区周报的来源、周次、发布时刻、修订或数值不符")


def _unique(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


def _padded(text: str) -> str:
    # EIA's long English dates may omit the leading zero on the day.
    return re.sub(r"([A-Za-z]+) ([1-9]), ", r"\1 0\2, ", text)


def _point(week: date, previous: dict, current: dict) -> dict:
    for values in previous, current:
        _check(
            isinstance(values, dict)
            and values.keys() == _REGIONS.keys()
            and all(type(n) is int and n > 0 for n in values.values())
        )
    declined = [r for r in _REGIONS if current[r] < previous[r]]
    return dict(
        period=week.isoformat(),
        previous_period=(week - _WEEK).isoformat(),
        at=iso(gas_release(week)),
        next_release=iso(gas_release(week + _WEEK)),
        previous=previous.copy(),
        current=current.copy(),
        stock_unit="Bcf",
        declined=declined,
        value=len(declined),
        unit="区",
    )


def _parse(week: date, raw: bytes, table: bytes) -> dict:
    """Match both stock columns by identity. Never count net change or implied flow as stocks."""
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    lines = list(csv.reader(table.decode("utf-8-sig").splitlines(), strict=True))
    prior = week - _WEEK
    local = gas_release(week).astimezone(NY)
    following = gas_release(week + _WEEK).astimezone(NY)
    release = local.strftime("%B %d, %Y at %I:%M ") + ("p.m." if local.hour >= 12 else "a.m.")
    _check(
        data["release_name"] == "Weekly Natural Gas Storage Report"
        and data["fuel_type"] == "natural gas"
        and data["process"] == "storage"
        and data["periodicity"] == "weekly"
        and all(data.get(k, "false") == "false" for k in ("revision_flag", "reclassification_flag"))
        and data["current_week"] == week.isoformat()
        and data["week_ago"] == prior.isoformat()
        and data["release_date"] == local.strftime("%Y-%b-%d 00:00:00")
        and lines[0] == ["Energy Information Administration"]
        and lines[1] == ["Working Gas in Underground Storage, Lower 48"]
        and list(map(_padded, lines[2]))
        == [f"Released: {release} (eastern time) for the Week Ending {week:%B %d, %Y}"]
        and list(map(_padded, lines[3])) == [f"Next Release: {following:%B %d, %Y}"]
        and sum(bool(r) and r[0].startswith(("Released:", "Next Release:")) for r in lines) == 2
        and lines[4][:2] == ["Region", "Stocks in billion (Bcf)"]
        and lines[6][1:8]
        == [f"{week:%d-%b-%y}", "", "", f"{prior:%d-%b-%y}", "", "", "net change (Bcf)"]
    )
    previous, current = {}, {}
    for region, code in _REGIONS.items():
        name = region.lower() + " region"
        (series,) = [
            s for s in data["series"] if s["series_id"] == code or s["name"].strip().lower() == name
        ]
        (row,) = [r for r in lines if r and r[0].strip().casefold() == region.casefold()]
        (day, value), (last, old), (annual, _) = series["data"]
        flags = series["calculated"]
        _check(
            series["series_id"] == code
            and series["name"] == name
            and series["source"] == "U.S. Energy Information Administration"
            and series["iso1366"] == "USA"
            and series["units"] == "billion cubic feet"
            and series["unitsshort"] == "bcf"
            and (day, last) == (week.isoformat(), prior.isoformat())
            and annual == data["year_ago"]
            and date.fromisoformat(annual) < prior
            and type(value) is int
            and type(old) is int
            and all(
                len(series[k]) == 3
                and series[k][:2] == ["false", "false"]
                and flags[k + "_net_change"] == "false"
                for k in ("revision_flag", "reclassification_flag")
            )
            and all(
                obj.get(k, "false") == "false"
                for obj in (data, series)
                for k in ("revised", "reclassified")
            )
            and type(flags["net_change"]) is int
            and flags["net_change"] == value - old
            and row[:10]
            == [region, f"{value:,}", "", "", f"{old:,}", "", "", str(value - old), "", ""]
        )
        previous[region], current[region] = old, value
    return _point(week, previous, current)


def _payload(view: str, point: dict) -> dict:
    # Retain only the checked fields. The two formats have distinct commitments.
    if view == _VIEWS[0]:
        return dict(rows=[point], series=_REGIONS, revised=False, reclassified=False)
    return dict(
        rows=[point], net_change={r: point["current"][r] - point["previous"][r] for r in _REGIONS}
    )


def _digest(obj) -> str:
    return sha(dumps(obj).encode())


def _summary(point: dict) -> str:
    return f"{point['period']} 当周，四区中有 {point['value']} 区工作气量较前周下降。"


def _receipt(
    source: datetime, checked: datetime, published: datetime, until: datetime, *, primary=False
) -> None:
    # Original primary receipts use HTTP reception time, not our later joint check.
    skew = _SKEW if primary else timedelta()
    _check(
        published <= source <= until
        and published <= checked <= until
        and -skew <= checked - source <= _FRESH
    )


def _collect(
    feeds: Feeds, week: date, earliest: datetime, until: datetime
) -> tuple[dict, list[str]]:
    """Only the fixed public files go on the wire. The view belongs to the evidence store."""
    from .hypothesis_review import _source_clock

    issued = gas_release(week)
    _check(issued <= feeds.db.clock() < gas_release(week + _WEEK))
    replies = feeds.request(_JSON), feeds.request(_CSV)
    _check(replies[0].fetched_at <= replies[1].fetched_at <= feeds.db.clock())
    for url, reply in zip((_JSON, _CSV), replies, strict=True):
        _check(
            reply.url == url
            and max(issued, earliest) <= reply.fetched_at
            and reply.server_at
            and reply.server_at - reply.fetched_at <= _SKEW
        )
    # The actual joint check may wait for a small HTTP Date lead. Never advance a cutoff.
    _source_clock(feeds.db, max(r.server_at for r in replies))
    joined = feeds.db.clock()
    _check(joined < gas_release(week + _WEEK))
    for reply in replies:
        _receipt(reply.server_at, joined, issued, until)
    try:
        point = _parse(week, replies[0].data, replies[1].data)
    except (*_INVALID, csv.Error):
        raise DataError("EIA-912 双表周次、格式、口径或修订标记未通过核对") from None
    refs = []
    stamp = iso(joined)
    for view, reply in zip(_VIEWS, replies, strict=True):
        payload = _payload(view, point)
        doc = feeds.facts(
            # Neither projection is available before the CSV confirms the release time.
            replace(reply, fetched_at=joined),
            url=view,
            title=_NAME,
            published_at=issued,
            cites=(_JSON, _CSV),
            summary=_summary(point),
            payload=payload,
        )
        _check(doc["url"] == view and doc["digest"] == _digest(payload))
        refs.append(dict(doc, checked_at=stamp, source_date=iso(reply.server_at)))
    _pair(refs, point, stamp)
    with feeds.db.tx() as t:
        for ref in refs:
            feeds.store.body(_authenticate(t, ref, stamp))
    return point, [r["id"] for r in refs]


def _rule(rule: Rule) -> date:
    target = date.fromisoformat(rule.period)
    _check(
        target.weekday() == 4
        and rule.period == target.isoformat()
        and target.year in (2025, 2026, 2027)
        and rule.subject == "美国本土 48 州天然气库存"
        and rule.source == _JSON
        and rule.metric == "working_gas_lower48"
        and rule.region == "US"
        and rule.unit == "Bcf"
        and rule.precision == 0
        and rule.measurement == rule.revision_policy == "first_release"
        and rule.timezone == "America/New_York"
        and rule.window_start == _day(rule.period)
        and rule.window_end == gas_release(target)
    )
    return target


def _primary_ids(study: Study) -> list[str]:
    return sorted(
        e for e, who in study.readings if who == "specialist" and (e, "agent") in study.readings
    )


def _primary(study: Study, cutoff: datetime) -> tuple[date, list[str], dict]:
    target = _rule(study.rule)
    week = target - _WEEK
    ids = _primary_ids(study)
    _check(
        study.question["adapter"] == _ADAPTER
        and len(ids) == 3
        and gas_release(week) <= cutoff < gas_release(target)
    )
    last = study.readings[ids[0], "agent"]["rows"][-1]
    _check(
        last["period"] == week.isoformat()
        and last["at"] == iso(_day(week.isoformat()))
        and set(last) == {"period", "at", "value"}
        and type(last["value"]) is int
        and last["value"] > 0
        and all(
            study.readings[e, "agent"]["name"] == "美国地下天然气库存"
            and dumps(study.readings[e, "agent"]["rows"][-1]) == dumps(last)
            for e in ids
        )
    )
    return target, ids, last


def capture(study: Study, feed: Feed, feeds: Feeds) -> dict | None:
    """Optional pre-cutoff reading, added as a pair only after both reports agree."""
    if feed.adapter != _ADAPTER:
        return None
    try:
        now = feeds.db.clock()
        target, primary, last = _primary(study, study.cutoff or now)
        _check(
            sorted(feed.ids) == primary
            and {doc["url"] for doc in feed.evidence} == {_JSON, _CSV, _HISTORY}
            and feed.domain == "supply"
            and feed.source == _JSON
            and feed.revised is False
            and feed.next_release == gas_release(target)
            and dumps(feed.last) == dumps(last)
            and feed.metric == study.rule.metric
            and feed.unit == "Bcf"
            and feed.entity.external_id == "png.nw2_epg0_swo_r48_bcf.w"
            and feed.entity.namespace == "eia"
            and feed.entity.name == study.rule.subject
            and timedelta() <= now - feed.fetched_at <= timedelta(minutes=20)
        )
        point, ids = _collect(
            feeds, target - _WEEK, feed.fetched_at, study.cutoff or gas_release(target)
        )
        result = dict(name=_NAME, rows=[point])
        for eid, view in zip(ids, _VIEWS, strict=True):
            study.readings[eid, "driver"] = dict(**result, digest=_digest(_payload(view, point)))
        return dict(**result, evidence_ids=ids)
    except (*_INVALID, InvalidLedger, OSError, csv.Error):
        raise DataError("无法取得同周未修订的 EIA-912 四区双表") from None


def _terms(target: date) -> dict:
    issued = iso(gas_release(target))
    return dict(
        spec_version="driver-v2",
        adapter=_ADAPTER,
        condition_title=_TITLE,
        metric="eia912_declining_regions",
        operator="ge",
        threshold=2,
        unit="区",
        stock_unit="Bcf",
        precision=0,
        series=_REGIONS.copy(),
        comparison="lt",
        frequency="weekly",
        timezone="America/New_York",
        revision_policy="unrevised_unreclassified",
        source=_VIEWS[0],
        corroboration=_VIEWS[1],
        reference_period=(target - _WEEK).isoformat(),
        target_period=target.isoformat(),
        scheduled_at=issued,
        earliest_verification_at=issued,
        expires_at=iso(gas_release(target + _WEEK)),
    )


def bind(spec: dict, study: Study, cutoff: datetime) -> None:
    """Use only fields available to hypothesis_review._contract, including evidence digests."""
    try:
        target, ids, last = _primary(study, cutoff)
        _check(
            supports(spec["target_adapter"], spec["driver_id"])
            and ids == spec["primary_evidence_ids"]
        )
        pairs = [
            (e, d)
            for (e, role), d in study.readings.items()
            if role == "driver" and d["name"] == _NAME
        ]
        _check(len(pairs) == 2)
        (row,) = pairs[0][1]["rows"]
        point = _point(target - _WEEK, row["previous"], row["current"])
        matches = {d["digest"]: e for e, d in pairs}
        anchors = [matches[_digest(_payload(v, point))] for v in _VIEWS]
        _check(
            len(set(ids + anchors)) == 5
            and all(dumps(d["rows"]) == dumps([point]) for _, d in pairs)
        )
        spec.update(
            **_terms(target), primary=last.copy(), baseline=dict(evidence_ids=anchors, **point)
        )
    except _INVALID:
        spec["missing"].append("eia912_regional_baseline")


def options(study: Study) -> dict[str, str]:
    if study.question.get("adapter") != _ADAPTER or study.cutoff is None:
        return {}
    spec = dict(
        target_adapter=_ADAPTER,
        driver_id=DRIVER,
        primary_evidence_ids=_primary_ids(study),
        missing=[],
    )
    bind(spec, study, study.cutoff)
    return {} if spec["missing"] else TITLES.copy()


def _contract(spec: dict) -> date:
    target = date.fromisoformat(spec["target_period"])
    terms = _terms(target)
    base = spec["baseline"]
    point = _point(target - _WEEK, base["previous"], base["current"])
    _check(
        target.weekday() == 4
        and target.year in (2025, 2026, 2027)
        and spec["complete"] is True
        and type(spec["inverse"]) is bool
        and spec["missing"] == []
        and supports(spec["target_adapter"], spec["driver_id"])
        and spec["spec_sha256"] == _digest({k: v for k, v in spec.items() if k != "spec_sha256"})
        and dumps({k: spec[k] for k in terms}) == dumps(terms)
        and dumps(base) == dumps(dict(evidence_ids=base["evidence_ids"], **point))
        and iso(spec["cutoff"]) == spec["cutoff"]
        and point["at"] <= spec["cutoff"] < point["next_release"]
        and len(spec["primary_evidence_ids"]) == 3
        and len(base["evidence_ids"]) == 2
    )
    return target


def _bound(row: dict, spec: dict, rule: Rule) -> date:
    target = _contract(spec)
    _check(
        supports(row["adapter"], row["driver"])
        and target == _rule(rule)
        and row["question_id"] == spec["question_id"]
        and sha(row["rule_json"].encode()) == row["rule_hash"] == spec["rule_hash"]
        and rule == Rule.model_validate_json(row["rule_json"])
        and row["cutoff"] == spec["cutoff"]
        and spec["baseline"]["at"]
        <= row["started_at"]
        <= row["cutoff"]
        <= row["created_at"]
        < spec["scheduled_at"]
    )
    return target


def _authenticate(t: Tx, ref: dict, stamp: str) -> dict:
    """Rebuild the store signature with the original citations, including on historical reads."""
    doc, receipt = source_receipt(t, ref["id"], ref["checked_at"])
    url = doc["url"]
    cites = [
        x["target_url"]
        for x in t.all(
            "SELECT target_url FROM citations WHERE evidence_id=? AND relation='cites' ORDER BY target_url",
            [doc["id"]],
        )
    ]
    signature = _signature(doc, doc["title"], doc["summary"], cites)
    _check(
        all(doc[k] == ref[k] for k in ("url", "digest", "published_at", "version", "fetched_at"))
        and doc["source"] == "ir.eia.gov"
        and doc["available_at"] == doc["fetched_at"]
        and json.loads(doc["metadata"])["parser"] == "facts-v1"
        and receipt["snapshot"] == signature
        and receipt["source_date"] == ref["source_date"]
        and receipt["checked_at"] == ref["checked_at"] <= stamp
    )
    if url in _VIEWS:
        _check(
            cites == sorted((_JSON, _CSV))
            and doc["title"] == _NAME
            and not t.one(
                """SELECT id FROM evidence WHERE url=? AND published_at=? AND fetched_at<=?
                   AND digest<>?""",
                [url, doc["published_at"], stamp, doc["digest"]],
            )
        )
    return doc


def _signature(ref: dict, title: str, summary: str, cites: list[str]) -> str:
    attrs = dict(
        title=title,
        summary=summary,
        url=ref["url"],
        source="ir.eia.gov",
        published_at=ref["published_at"],
        metadata={"parser": "facts-v1"},
        cites=cites,
    )
    return _digest([attrs, ref["digest"], "official", "facts", "structured"])


def _timing(ref: dict, published: str, until: str) -> None:
    _check(
        ref["published_at"] == (None if ref["url"] == _HISTORY else published)
        and published <= ref["fetched_at"] <= ref["checked_at"] <= until
        and type(ref["version"]) is int
        and ref["version"] > 0
        and re.fullmatch("[0-9a-f]{64}", ref["digest"])
        and ref["source_date"]
        and all(iso(ref[k]) == ref[k] for k in ("source_date", "fetched_at", "checked_at"))
    )
    _receipt(
        instant(ref["source_date"]),
        instant(ref["checked_at"]),
        instant(published),
        instant(until),
        primary=ref["url"] not in _VIEWS,
    )


def _pair(refs: list[dict], point: dict, until: str) -> None:
    _check(len(refs) == 2 and {r["url"] for r in refs} == set(_VIEWS))
    for ref in refs:
        _timing(ref, point["at"], until)
        signature = _signature(ref, _NAME, _summary(point), sorted((_JSON, _CSV)))
        _check(
            ref["digest"] == _digest(_payload(ref["url"], point))
            and ref["id"] == key("src", ref["url"], ref["version"], signature)
        )
    _check(refs[0]["checked_at"] == refs[1]["checked_at"])


def _frozen(spec: dict, refs: list[dict]) -> None:
    base = spec["baseline"]
    by_id = {r["id"]: r for r in refs}
    _check(len(refs) == len(by_id) == 5)
    primary = [by_id[e] for e in spec["primary_evidence_ids"]]
    _check({r["url"] for r in primary} == {_JSON, _CSV, _HISTORY})
    for ref in primary:
        _timing(ref, base["at"], spec["cutoff"])
    total = dict(period=base["period"], value=spec["primary"]["value"])
    day = instant(base["next_release"]).astimezone(NY)
    digests = {r["url"]: r["digest"] for r in primary}
    _check(
        type(total["value"]) is int
        and total["value"] > 0
        and dumps(spec["primary"]) == dumps(dict(**total, at=iso(_day(base["period"]))))
        and digests[_JSON] == _digest(dict(**total, revised=False, released_at=base["at"]))
        and digests[_CSV]
        in {
            _digest(dict(**total, next_release_date=d))
            for d in (f"{day:%B %d, %Y}", f"{day:%B} {day.day}, {day:%Y}")
        }
    )
    pair = [by_id[e] for e in base["evidence_ids"]]
    _check(tuple(r["url"] for r in pair) == _VIEWS)
    _pair(pair, {k: v for k, v in base.items() if k != "evidence_ids"}, spec["cutoff"])


def anchors(db: Ledger, row: dict, spec: dict) -> list[str]:
    """Authenticate the frozen primary reading and both regional projections before retrieval."""
    from .hypothesis_review import _references

    _bound(row, spec, Rule.model_validate_json(row["rule_json"]))
    ids = [*spec["primary_evidence_ids"], *spec["baseline"]["evidence_ids"]]
    refs = _references(db, row, ids)
    _frozen(spec, refs)
    _check(all(r["checked_at"] >= row["started_at"] for r in refs if r["url"] in _VIEWS))
    with db.tx() as t:
        docs = [_authenticate(t, r, db.now()) for r in refs]
    store = EvidenceStore(db)
    for doc in docs:
        body = store.body(doc)
        if doc["url"] == _HISTORY:
            history = json.loads(body)
            _check(
                dumps(history[-1]) == dumps(spec["primary"])
                and sum(p["period"] == spec["reference_period"] for p in history) == 1
            )
    return ids


def verify(db: Ledger, feeds: Feeds, row: dict, rule: Rule) -> tuple[bool, str, dict, list[str]]:
    """Measure the positive condition. Polarity is applied by the independent reviewer."""
    from .hypothesis_review import _wait_until

    spec = row["spec"]
    target = _bound(row, spec, rule)
    due = gas_release(target)
    _wait_until(db, due, "等待冻结的 EIA-912 目标周报")
    _check(feeds.db is db and db.now() < spec["expires_at"])
    point, ids = _collect(feeds, target, due, instant(spec["expires_at"]))
    _check(point["previous"] == spec["baseline"]["current"] and db.now() < spec["expires_at"])
    met = point["value"] >= 2
    reason = f"{target} 当周，四区中有 {point['value']} 区工作气量严格低于前周，至少两区下降的条件{'成立' if met else '未成立'}。"
    return met, reason, point, ids


def observed(spec: dict, facts: dict, met: bool, refs: list[dict], stamp: str) -> None:
    """Recompute from the four stocks, two format-specific commitments and frozen receipts."""
    try:
        target = _contract(spec)
        point = _point(target, facts["previous"], facts["current"])
        _check(
            iso(stamp) == stamp
            and point["at"] <= stamp < point["next_release"]
            and dumps(facts) == dumps(point)
            and met is (point["value"] >= 2)
            and point["previous"] == spec["baseline"]["current"]
            and len(refs) == len({r["id"] for r in refs}) == 7
        )
        bound = set(spec["primary_evidence_ids"] + spec["baseline"]["evidence_ids"])
        frozen = [r for r in refs if r["id"] in bound]
        current = [r for r in refs if r["id"] not in bound]
        _frozen(spec, frozen)
        _pair(current, point, stamp)
        versions = {r["url"]: r["version"] for r in frozen}
        _check(all(r["version"] > versions[r["url"]] for r in current))
    except _INVALID:
        raise ValueError("EIA-912 冻结证据与观察凭证不一致") from None


def audit(t: Tx, hid: str, data: dict, stamp: str) -> None:
    """After observed(), require exact evidence identities and check receipts in the same Tx."""
    binding = t.one(
        """SELECT h.question_id,h.research_id,b.id AS freeze_id,q.rule_hash,q.adapter,h.created_at
           FROM hypotheses h JOIN freezes b ON b.research_id=h.research_id
           JOIN questions q ON q.id=h.question_id WHERE h.id=?""",
        [hid],
    )
    _check(
        binding
        and supports(binding["adapter"], data["driver"])
        and data["hypothesis_id"] == hid
        and data["attribution"]["scope"] == "driver_only"
        and len(data["evidence_ids"]) == len(set(data["evidence_ids"])) == 7
        and binding["created_at"] < data["observations"]["at"] <= stamp
        and all(
            data[k] == binding[k] for k in ("question_id", "research_id", "freeze_id", "rule_hash")
        )
        and data["evidence_ids"] == [r["id"] for r in data["evidence"]]
    )
    for ref in data["evidence"]:
        _authenticate(t, ref, stamp)
