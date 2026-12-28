"""A falsifiable delivery trend one reporting week before the BNSF target."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal

from . import rail
from .common import dumps, instant, iso, sha
from .db import InvalidLedger
from .evidence import EvidenceStore
from .polls import source_receipt
from .sources import Conflict, DataError, _day

DRIVER = "bnsf_prior_week_v1"
TITLE = "目标周前一周的 BNSF 普货 OETA 交付率高于本轮读取的最近一周"


def supports(adapter, name):
    return adapter == rail.BNSF and name == DRIVER


def bind(spec, study, cutoff, baseline):
    rule = study.rule
    target = date.fromisoformat(rule.period) - timedelta(weeks=1)
    end = _day((target + timedelta(days=1)).isoformat())
    ids = spec["primary_evidence_ids"]
    if (
        not baseline
        or len(ids) != 2
        or rule.source != rail.SOURCE
        or rule.subject != "BNSF Railway"
        or rule.measurement != "value"
        or rule.expected_version != "stb_ep787_bnsf_oeta_unamended_v1"
        or rule.unit != "%"
        or target.weekday() != 4
        or end != rule.window_start
        or not _day(baseline["period"])
        < instant(baseline["at"])
        <= cutoff
        < _day(target.isoformat())
        or instant(baseline["at"])
        != _day((date.fromisoformat(baseline["period"]) + timedelta(days=1)).isoformat())
        or any(study.readings[i, "agent"]["rows"][-1].get("amended") != 0 for i in ids)
    ):
        spec["missing"].append("unamended_rail_baseline")
        return
    spec.update(
        adapter=rail.BNSF,
        metric=rule.metric,
        unit="%",
        precision=3,
        operator="gt",
        frequency="weekly",
        source=rail.RECORDS_URL,
        corroboration=rail.CSV_URL,
        baseline=baseline,
        reference_period=baseline["period"],
        target_period=target.isoformat(),
        window_end=iso(end),
        earliest_verification_at=iso(end),
        revision_policy="same_unamended_baseline_and_prior_week",
    )


def _pair(spec, rows):
    need = spec["reference_period"], spec["target_period"]
    previous, current = [item for item in rows if item["period"] in need]
    if (
        (previous["period"], current["period"]) != need
        or previous["value"] != spec["baseline"]["value"]
        or previous["at"] != spec["baseline"]["at"]
        or current["at"] != spec["window_end"]
        or previous["amended"] != 0
        or current["amended"] != 0
    ):
        raise Conflict("铁路交期比较周、基准或修订状态不符")
    return previous, current


def verify(db, feeds, row, rule):
    spec = row["spec"]
    if (
        iso(rule.window_start) != spec["window_end"]
        or not spec["cutoff"] <= row["created_at"] < spec["window_end"]
    ):
        raise Conflict("交付率比较须早于目标周且在签发后")
    feed = feeds.fetch(rail.BNSF, end=rule.window_start)
    if feed.adapter != rail.BNSF or tuple(v["url"] for v in feed.evidence) != rail.fact_urls(
        end=rule.window_start
    ):
        raise Conflict("铁路交期来源或周界不符")
    for item in feed.evidence:
        doc = EvidenceStore(db).read(item["id"], as_of=db.clock(), strict=True)
        rail.verify_document(feed, doc)
        with db.tx() as t:
            _, check = source_receipt(t, item["id"], item["checked_at"])
            if (check["checked_at"], check["source_date"]) != (
                item["checked_at"],
                item["server_at"],
            ):
                raise InvalidLedger("铁路周报缺少相符的核验回执")
    if feed.last["period"] < spec["target_period"]:
        raise DataError("铁路条件的报告周尚未发布")
    previous, current = _pair(spec, feed.rows)
    met = Decimal(current["value"]) > Decimal(previous["value"])
    reason = f"BNSF 目标周前一周（{current['period']}）交付率 {current['value']}%，签发时参照周（{previous['period']}）为 {previous['value']}%。"
    return met, reason, dict(archive=feed.rows, previous=previous, current=current), feed.ids


def observed(spec, facts, met, refs, stamp):
    """Recompute both the public pair and its link to the two archived representations."""
    previous, current = _pair(spec, facts["archive"])
    end = instant(spec["window_end"])
    if (
        len(refs) != 4
        or {r["id"] for r in refs[2:]} != set(spec["primary_evidence_ids"])
        or {r["url"] for r in refs[2:]} != set(rail.fact_urls())
        or tuple(r["url"] for r in refs[:2]) != rail.fact_urls(end=end)
        or not all(r["checked_at"] <= spec["cutoff"] for r in refs[2:])
        or any(
            not r["source_date"]
            or not spec["window_end"] <= r["source_date"] <= stamp
            or not spec["window_end"] <= r["fetched_at"] <= r["checked_at"] <= stamp
            or r["digest"] != sha(dumps(facts["archive"]).encode())
            for r in refs[:2]
        )
        or facts["previous"] != previous
        or facts["current"] != current
        or met is not (Decimal(current["value"]) > Decimal(previous["value"]))
    ):
        raise Conflict("铁路交期条件与冻结参照或官方核对记录不符")


def audit(t, data):
    for item in data["evidence"]:
        doc, check = source_receipt(t, item["id"], item["checked_at"])
        if (
            any(
                item[k] != doc[k]
                for k in ("url", "digest", "published_at", "version", "fetched_at")
            )
            or item["checked_at"] != check["checked_at"]
            or item["source_date"] != check["source_date"]
            or json.loads(doc["metadata"])["parser"] != "facts-v1"
        ):
            raise InvalidLedger("铁路交期凭据无法重建")
