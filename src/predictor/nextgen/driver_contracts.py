"""Versioned, deterministic driver definitions. No ledger, network or wall clock."""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from . import (
    calendars,
    compute,
    energy_conditions,
    expansion,
    financial_drivers,
    peer_release,
    rail_condition,
    transport,
)
from .common import dumps, instant, iso, sha
from .sources import FRED, GAS, NY, SERIES, _day, gas_release

SPEC_VERSION = "driver-v1"
RANK_MERGER_VERSION = "driver-v2"
RANKS = {"leader": 1, "entry": 500}
RANK_TITLE = "TOP500 · HPL Rmax 第 1 名与第 500 名"
RANK_QUERY = {"view": "rmax-ranks"}
RANK_CHART = compute.CHART + "?view=rmax-ranks"
RANK_INDEX = compute.LISTS + "?view=rmax-ranks"
FDIC_SMALL_TITLE = "同窗 FDIC 至少一笔无援助银行合并生效，登记字段 ACQ_BRANCHES 为 1 至 9"
_MONTHLY = {"labor": ("PAYEMS", "gt"), "jobs": ("UNRATE", "lt"), "prices": ("CPIAUCSL", "gt")}
_WEEK = timedelta(days=7)
_EXCHANGE = "https://api.exchange.coinbase.com/products/"
_UNSUPPORTED = {
    "flow": ["region_codes", "regional_series"],
    "trade": ["week_boundaries", "publication_policy"],
    "imports": ["commercial_import_series_excluding_spr"],
    "production": ["production_series", "production_vintage"],
    "dependency": ["dependency_identity", "dependency_evidence"],
    "patch": ["code_file_policy", "merge_evidence"],
    "calendar": ["issuer_calendar_source", "first_publication_at"],
    "leader": ["rank_1_snapshot", "next_edition"],
    "entry": ["rank_500_snapshot", "next_edition"],
    "supplement": ["supplement_registry", "comparison_window"],
    "review": ["panel_meeting_registry"],
    "filing": ["application_register"],
    "small": ["unassisted_merger_register", "branch_count_basis"],
}


def _anchor(ids, row):
    return dict(
        evidence_ids=sorted(ids),
        **{k: row[k] for k in ("at", "period", "value", "vintage") if k in row},
    )


def _related(study, adapter, title):
    """A plan action alone is not a reading. Never infer an instrument from list order."""
    selected = any(step.get("next") == adapter for step in study.plan)
    failed = any(
        step.get("action") == "unavailable" and step.get("source") == adapter for step in study.plan
    )
    if not selected or failed:
        return None
    matches = [
        (eid, payload["rows"][-1])
        for (eid, who), payload in study.readings.items()
        if who == "agent" and payload.get("name") == title and payload.get("rows")
    ]
    if not matches or any(row != matches[0][1] for _, row in matches):
        return None
    return _anchor([eid for eid, _ in matches], matches[0][1])


def _month(spec, study, cutoff, primary):
    from . import bls_changes

    rule = study.rule
    metric, op = _MONTHLY[spec["driver_id"]]
    title, unit, _, precision = SERIES[metric]
    adapter = "macro:" + metric
    missing = spec["missing"]
    spec.update(
        adapter=adapter,
        entity_id=metric,
        metric=metric,
        unit=unit,
        precision=precision,
        source=f"{FRED}?series_id={metric}&output_type=4",
        operator=op,
        region="US",
        adjustment="seasonally_adjusted",
        revision_policy="initial_only",
        timezone="America/New_York",
        frequency="monthly",
        comparison="previous_initial",
    )
    change = bls_changes._SPECS.get(spec["target_adapter"])
    target = change.series if change else rule.metric
    if (
        target == metric
        or target not in SERIES
        or rule.measurement != "first_release"
        or spec["target_adapter"] != "macro:" + rule.metric
        or change
        and (
            rule.source != change.source or rule.unit != change.unit or rule.subject != change.title
        )
    ):
        missing.append("independent_metric")
        return
    anchor = _related(study, adapter, title)
    if anchor:
        spec["baseline"] = anchor
    # PAYEMS and UNRATE are two series in the same Employment Situation bulletin.
    shared = {target, metric} == {"PAYEMS", "UNRATE"}
    if shared:
        period = date.fromisoformat(rule.period)
        previous = (period - timedelta(days=1)).replace(day=1)
        scheduled = rule.window_end
        if not primary or primary.get("period") != previous.isoformat():
            missing.append("primary_reference_period")
        spec["calendar_source"] = calendars.EMPLOYMENT
    else:
        if not anchor:
            missing.extend(["baseline", "target_period", "scheduled_at"])
            return
        previous = date.fromisoformat(anchor["period"])
        period = (previous.replace(day=28) + timedelta(days=4)).replace(day=1)
        url = calendars.SOURCES[metric]
        entries = []
        for (eid, role), data in study.readings.items():
            if role != "calendar":
                continue
            if data.get("source") == url:
                entries.append((eid, data["entries"].get(period.isoformat())))
            elif data.get("source") == calendars.OMB_2027 and url in data["entries"]:
                entries.append((eid, data["entries"][url].get(period.isoformat())))
                spec["calendar_basis"] = "reviewed-calendar-2027"
        spec["calendar_source"] = url
        scheduled = None
        if len(entries) == 1 and entries[0][1]:
            spec["calendar_evidence_id"] = entries[0][0]
            scheduled = instant(entries[0][1])
        else:
            missing.extend(["calendar_evidence_id", "scheduled_at"])
    if previous.day != 1 or period.day != 1:
        missing.append("reference_period")
    if anchor and (
        anchor.get("period") != previous.isoformat()
        or date.fromisoformat(anchor["vintage"]) >= cutoff.astimezone(NY).date()
        or instant(anchor["at"]) > cutoff
        or len(anchor["evidence_ids"]) != 1
    ):
        missing.append("initial_baseline")
    spec.update(reference_period=previous.isoformat(), target_period=period.isoformat())
    if scheduled:
        local = scheduled.astimezone(NY)
        if (
            scheduled <= cutoff
            or local.date().replace(day=1) <= period
            or (local.hour, local.minute, local.second, local.microsecond) != (8, 30, 0, 0)
        ):
            missing.append("scheduled_at")
        spec.update(scheduled_at=iso(scheduled), earliest_verification_at=iso(scheduled))


def _price(spec, study, cutoff, primary):
    rule = study.rule
    _, original, granularity = spec["target_adapter"].split(":")
    missing = spec["missing"]
    step = int(granularity)
    delta = timedelta(seconds=step)
    peer = spec["driver_id"] == "peer"
    if (
        rule.subject != original
        or rule.source != _EXCHANGE + original + "/candles"
        or rule.metric != f"{original} {step}s"
        or rule.unit != "USD"
        or rule.measurement not in ("close", "touch")
        or step not in {60, 300, 900, 3600, 21600, 86400}
        or any(
            d.microsecond or int(d.timestamp()) % step for d in (rule.window_start, rule.window_end)
        )
    ):
        missing.append("candle_definition")
        return
    start = rule.window_start
    end = rule.window_end if peer else start + delta
    spec.update(
        exchange="coinbase",
        granularity=step,
        unit="USD",
        operator="gt",
        timezone="UTC",
        window_start=iso(start),
        window_end=iso(end),
        revision_policy="complete_unmodified",
        wait_seconds=120,
        earliest_verification_at=iso(end + timedelta(minutes=2)),
    )
    if peer:
        pairs = {
            m[1]
            for step_info in study.plan
            if (
                m := re.fullmatch(
                    rf"price:([A-Z0-9]{{2,10}}-USD):{step}", str(step_info.get("next", ""))
                )
            )
            and m[1] != original
        }
        if len(pairs) != 1:
            missing.append("peer")
            return
        (pair,) = pairs
        anchor = _related(study, f"price:{pair}:{step}", "Coinbase · " + pair)
        if not anchor:
            missing.append("peer")
            return
        spec.update(measurement="close", comparison="research_close")
    else:
        pair = original
        anchor = primary
        spec.update(
            measurement="high_minus_low",
            comparison="preceding_ranges",
            lookback=20,
            aggregation="median",
            first_open=iso(start),
            lookback_start=iso(start - 20 * delta),
        )
    spec.update(
        adapter=f"price:{pair}:{step}",
        entity_id=pair,
        metric=f"{pair} {step}s",
        source=f"{_EXCHANGE}{pair}/candles",
    )
    if end > rule.window_end or end <= cutoff or (not peer and start < cutoff):
        missing.append("prospective_window")
    if not anchor or len(anchor["evidence_ids"]) != 1:
        missing.append("baseline")
        return
    at = instant(anchor["at"])
    value = Decimal(str(anchor["value"]))
    if (
        at.microsecond
        or int(at.timestamp()) % step
        or not at <= cutoff < at + delta
        or not value.is_finite()
        or value <= 0
    ):
        missing.append("baseline_close")
    spec["baseline"] = anchor


def _inventory(spec, study, cutoff):
    gas = spec["target_adapter"] == "supply:bis"
    adapter = "supply:gas" if gas else expansion.CRUDE
    title = "美国地下天然气库存" if gas else "美国商业原油库存（不含战略储备）"
    anchor = _related(study, adapter, title)
    metric = "png.nw2_epg0_swo_r48_bcf.w" if gas else "WCESTUS1"
    prefix = GAS + "wngsr." if gas else transport.CLOCK.removesuffix("json")
    spec.update(
        adapter=adapter,
        metric=metric,
        entity_id=metric,
        unit="Bcf" if gas else "千桶",
        operator="lt",
        precision=0,
        revision_policy="current_week_unrevised",
        region="US_lower48" if gas else "US_excluding_SPR",
        source=prefix + "json",
        corroboration=prefix + "csv",
        timezone="America/New_York",
        frequency="weekly",
    )
    if not anchor or len(anchor["evidence_ids"]) != (3 if gas else 2):
        spec["missing"].append("weekly_baseline")
        return
    previous = date.fromisoformat(anchor["period"])
    target = previous + _WEEK
    clock = gas_release if gas else expansion._schedule
    last, release, following = (clock(day) for day in (previous, target, target + _WEEK))
    if (
        previous.weekday() != 4
        or not last
        or not release
        or not following
        or not last <= cutoff < release
        or instant(anchor["at"]) > cutoff
        or type(anchor["value"]) is not int
        or anchor["value"] <= 0
        or (gas and target.year not in (2025, 2026, 2027))
        or (
            not gas
            and (study.rule.period != target.isoformat() or study.rule.window_end != release)
        )
    ):
        spec["missing"].append("scheduled_at")
        return
    spec.update(
        baseline=anchor,
        reference_period=previous.isoformat(),
        target_period=target.isoformat(),
        scheduled_at=iso(release),
        earliest_verification_at=iso(release),
        expires_at=iso(following),
    )


def _event(spec, study, cutoff):
    rule, adapter = study.rule, spec["target_adapter"]
    start = rule.window_start
    middle = start + (rule.window_end - start) / 2
    if rule.measurement != "event" or cutoff >= middle or rule.revision_policy != "final":
        spec["missing"].append("prospective_window")
        return
    spec.update(
        adapter=adapter,
        operator="exists",
        source=rule.source,
        unit="次",
        window_start=iso(start),
        window_end=iso(middle),
        bounds="[)",
        timezone="UTC",
        earliest_verification_at=iso(middle),
        absence_policy="uncertain",
        revision_policy="unmodified",
        require_first_hit_after_freeze=True,
    )
    if adapter.startswith(expansion.GITHUB) and expansion.supports(adapter):
        spec.update(
            metric="github_prerelease",
            entity_id=adapter.removeprefix(expansion.GITHUB),
            timestamp="published_at",
            identity="id,tag_name",
            max_pages=1,
            per_page=100,
            draft=False,
            prerelease=True,
        )
    elif re.fullmatch(r"tech:[a-z0-9][a-z0-9_.-]{0,63}", adapter):
        spec.update(
            metric="pypi_prerelease_file",
            entity_id=adapter.split(":")[1],
            timestamp="upload_time_iso_8601",
            identity="sha256",
            yanked=False,
            versions=["a", "b", "rc"],
            types=["bdist_wheel", "sdist"],
        )
        for (eid, role), data in sorted(study.readings.items()):
            if role == "agent" and data.get("name") == f"PyPI · {rule.subject} 预发行":
                spec.setdefault("preview_evidence_ids", []).append(eid)
                if any(instant(r["at"]) >= start for r in data["rows"]):
                    spec["missing"].append("unobserved_at_cutoff")
    elif re.fullmatch(r"corporate:[0-9]{10}:(?:1\.01|2\.01|2\.02|10-Q|10-K)", adapter):
        _, cik, item = adapter.split(":")
        excluded = item if item.startswith("10-") else "8-K"
        spec.update(
            metric="other_sec_form",
            entity_id=cik,
            timestamp="acceptanceDateTime",
            identity="accessionNumber",
            exclude_form=excluded,
            forms=sorted({"8-K", "10-K", "10-Q", "20-F", "40-F", "6-K"} - {excluded}),
        )
    else:
        spec["missing"].append("event_identity")


def _rank(spec, study, cutoff, primary):
    rule = study.rule
    driver = spec["driver_id"]
    rank = RANKS[driver]
    spec.update(
        spec_version=RANK_MERGER_VERSION,
        adapter=compute.TOP500,
        entity_id=f"top500-rank-{rank}",
        metric=f"top500_hpl_rmax_{rank}",
        rank=rank,
        unit="EFlop/s",
        precision=11,
        source=RANK_CHART,
        calendar_source=RANK_INDEX,
        operator="gt",
        frequency="edition",
        revision_policy="unchanged_prefix_current_edition",
        timezone="UTC",
        window_start=iso(rule.window_start),
        window_end=iso(rule.window_end),
        target_period=rule.period,
        earliest_verification_at=iso(rule.window_end),
    )
    if (
        rule.source != compute.CHART
        or rule.metric != "top500_hpl_rmax_sum"
        or rule.unit != "EFlop/s"
        or rule.measurement != "value"
        or not rule.expected_version.startswith("top500_current_v1_")
        or cutoff >= rule.window_start
        or len(spec["primary_evidence_ids"]) != 2
    ):
        spec["missing"].append("top500_current_contract")
        return
    matches = [
        (eid, data)
        for (eid, role), data in study.readings.items()
        if role == "driver" and data.get("name") == RANK_TITLE
    ]
    if len(matches) != 1:
        spec["missing"].append(f"rank_{rank}_snapshot")
        return
    ((eid, data),) = matches
    (point,) = data["rows"]
    edition = point["edition"]
    if (
        type(edition) is not int
        or not 12 <= edition <= 500
        or not primary
        or point["period"] != primary["period"]
        or point["sum"] != primary["value"]
        or point["at"] != primary["at"]
        or instant(point["at"]) > cutoff
        or compute._period(compute._edition(edition - 1)) != point["period"]
        or compute._period(compute._edition(edition)) != rule.period
        or not re.fullmatch("[0-9a-f]{64}", data["digest"])
        or not all(
            re.fullmatch(r"\d{1,7}\.\d{11}", point[k]) and Decimal(point[k]) > 0
            for k in ("entry", "leader", "sum")
        )
        or not Decimal(point["entry"]) <= Decimal(point["leader"]) < Decimal(point["sum"])
    ):
        spec["missing"].append("rank_edition_binding")
        return
    spec.update(
        reference_period=point["period"],
        reference_edition=edition,
        target_edition=edition + 1,
        rank_archive_sha256=data["digest"],
        baseline=dict(
            at=point["at"], period=point["period"], value=point[driver], evidence_ids=[eid]
        ),
    )


def _small(spec, study, cutoff):
    rule = study.rule
    first = rule.window_start.astimezone(NY).date()
    end = rule.window_end.astimezone(NY).date()
    day = timedelta(days=1)
    spec["spec_version"] = RANK_MERGER_VERSION
    if (
        rule.metric != "fdic_unassisted_merger_10_branches"
        or rule.measurement != "event"
        or rule.revision_policy != "final"
        or rule.timezone != "America/New_York"
        or rule.region != "US"
        or rule.unit != "次"
        or rule.subject != expansion._DECISIONS[expansion.FDIC][0]
        or rule.source != expansion._FDIC_URL + "?" + urlencode(expansion._FDIC_QUERY)
        or len(spec["primary_evidence_ids"]) != 1
        or not 1 <= (end - first).days <= 365
        or _day(first.isoformat()) != rule.window_start
        or _day(end.isoformat()) != rule.window_end
    ):
        spec["missing"].append("fdic_effective_window")
        return
    if cutoff >= rule.window_start:
        spec["missing"].append("pre_window_freeze")
        return
    # No branch filter in the request. Missing counts, truncation and reclassified
    # transactions must not disappear from the population used for a negative.
    query = dict(
        expansion._FDIC_QUERY,
        filters=f"CHANGECODE:223 AND EFFDATE:[{first} TO {end - day}]",
        offset=0,
    )
    query = dict(sorted(query.items()))
    spec.update(
        adapter=expansion.FDIC,
        entity_id="fdic_history",
        metric="fdic_223_acq_branches_1_9",
        source=expansion._FDIC_URL + "?" + urlencode(query),
        query=query,
        operator="exists",
        condition_title=FDIC_SMALL_TITLE,
        unit="次",
        region="US",
        timezone="America/New_York",
        branch_field="ACQ_BRANCHES",
        branch_min=1,
        branch_max=9,
        change_code=223,
        timestamp="EFFDATE",
        identity="TRANSNUM",
        bounds="[)",
        revision_policy="first_complete_index",
        window_start=iso(rule.window_start),
        window_end=iso(rule.window_end),
        earliest_verification_at=iso(rule.window_end),
        negative_index_date=(end + 60 * day).isoformat(),
    )


def build_spec(study, driver: str, *, inverse: bool = False) -> dict:
    """Bind only structured, already-read fields. Missing requirements are explicit data."""
    if type(inverse) is not bool or not isinstance(driver, str):
        raise ValueError("invalid driver or polarity")
    rule, question = study.rule, study.question
    adapter = question.get("adapter", "")
    digest = sha(dumps(rule.model_dump(mode="json")).encode())
    missing = []
    spec = dict(
        spec_version=SPEC_VERSION,
        driver_id=driver,
        inverse=inverse,
        question_id=question.get("id"),
        rule_hash=digest,
        target_adapter=adapter,
        cutoff=None,
        missing=missing,
        earliest_verification_at=None,
    )
    if not question.get("id") or question.get("rule_hash") != digest:
        missing.append("question_binding")
    try:
        if study.cutoff is None:
            missing.append("cutoff")
        else:
            cutoff = instant(study.cutoff)
            spec["cutoff"] = iso(cutoff)
            primary_ids = sorted(
                eid
                for eid, who in study.readings
                if who == "specialist" and (eid, "agent") in study.readings
            )
            spec["primary_evidence_ids"] = primary_ids
            primary = None
            if not primary_ids:
                missing.append("primary_evidence")
            else:
                last = [study.readings[eid, "agent"]["rows"][-1] for eid in primary_ids]
                if any(x != last[0] or instant(x["at"]) > cutoff for x in last):
                    missing.append("primary_evidence")
                else:
                    primary = _anchor(primary_ids, last[0])
            if financial_drivers.supports(adapter, driver):
                financial_drivers.bind(spec, study, cutoff)
            elif rail_condition.supports(adapter, driver):
                rail_condition.bind(spec, study, cutoff, primary)
            elif energy_conditions.supports(adapter, driver):
                energy_conditions.bind(spec, study, cutoff)
            elif driver == peer_release.DRIVER:
                peer_release.bind(spec, study)
            elif adapter == compute.TOP500 and driver in RANKS:
                _rank(spec, study, cutoff, primary)
            elif adapter == expansion.FDIC and driver == "small":
                _small(spec, study, cutoff)
            elif driver in _MONTHLY and adapter.startswith("macro:"):
                _month(spec, study, cutoff, primary)
            elif driver in ("peer", "volatility") and adapter.startswith("price:"):
                _price(spec, study, cutoff, primary)
            elif driver == "inventory" and adapter in (transport.IMPORTS, "supply:bis"):
                _inventory(spec, study, cutoff)
            elif (driver == "preview" and adapter.startswith("tech:")) or (
                driver == "filing" and re.fullmatch(r"corporate:[0-9]{10}:[^:]+", adapter)
            ):
                _event(spec, study, cutoff)
            else:
                missing.extend(_UNSUPPORTED.get(driver, ["driver_definition"]))
    except (
        TypeError,
        KeyError,
        IndexError,
        ValueError,
        InvalidOperation,
        AttributeError,
        OverflowError,
    ):
        missing.append("valid_source_fields")
    spec["missing"] = sorted(set(missing))
    spec["complete"] = not missing
    if missing:
        spec["earliest_verification_at"] = None
    spec["spec_sha256"] = sha(dumps(spec).encode())
    return spec
