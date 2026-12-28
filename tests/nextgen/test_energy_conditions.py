"""Only an isolated SQLite ledger and local wire fixtures. The target report is synthetic."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_driver_contracts import prepare, seal
from test_hypothesis_review import TemporaryConfig

from predictor.nextgen import energy_conditions as energy
from predictor.nextgen import hypothesis_review as review
from predictor.nextgen.common import dumps, instant, iso, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.driver_contracts import build_spec
from predictor.nextgen.events import Identity
from predictor.nextgen.sources import GAS, DataError, Feed, Feeds, Response, _day

JSON, CSV, XLS = (GAS + s for s in ("wngsr.json", "wngsr.csv", "ngshistory.xls"))
START = instant("2026-12-27T10:00Z")
ISSUED = instant("2026-12-23T17:00Z")  # holiday release Wednesday at noon Eastern
DUE = instant("2026-12-31T15:30Z")
EXPIRES = instant("2027-01-07T15:30Z")
REGIONS = ("Midwest", "Mountain", "Pacific", "South Central")
PRIOR = (1064, 247, 290, 1260)
BASE = (1025, 239, 281, 1238)
TWO = (1024, 239, 282, 1236)


def report(target=False, current=TWO, previous=BASE):
    if target:
        day, release, following = 25, "December 31, 2026 at 10:30 a.m.", "January 07, 2027"
    else:
        day, release, following = 18, "December 23, 2026 at 12:00 p.m.", "December 31, 2026"
        current, previous = BASE, PRIOR
    week, prior, annual = f"2026-12-{day}", f"2026-12-{day - 7}", f"2025-12-{day}"
    data = dict(
        release_name="Weekly Natural Gas Storage Report",
        release_date=f"2026-Dec-{'31' if target else '23'} 00:00:00",
        current_week=week,
        week_ago=prior,
        year_ago=annual,
        periodicity="weekly",
        fuel_type="natural gas",
        process="storage",
        series=[],
    )
    lines = [
        "Energy Information Administration",
        '"Working Gas in Underground Storage, Lower 48"',
        f'"Released: {release} (eastern time) for the Week Ending December {day}, 2026"',
        f'"Next Release: {following}"',
        "Region,Stocks in billion (Bcf),,,,,,,,,,,,Historical Comparisons",
        ",,,,,,,,,,,,,Year Ago",
        f",{day}-Dec-26,,,{day - 7}-Dec-26,,,net change (Bcf),,,implied flow (Bcf)",
    ]
    for region, code, old, n in zip(REGIONS, (32, 34, 35, 33), previous, current, strict=True):
        data["series"].append(
            dict(
                name=region.lower() + " region",
                series_id=f"png.nw2_epg0_swo_r{code}_bcf.w",
                source="U.S. Energy Information Administration",
                iso1366="USA",
                units="billion cubic feet",
                unitsshort="bcf",
                data=[[week, n], [prior, old], [annual, 200]],
                revision_flag=["false"] * 3,
                reclassification_flag=["false"] * 3,
                calculated=dict(
                    net_change=n - old,
                    revision_flag_net_change="false",
                    reclassification_flag_net_change="false",
                ),
            )
        )
        lines.append(f'{region},"{n:,}",,,"{old:,}",,,{n - old},,,{n - old},,')
    # These declines must never supply a missing second region.
    lines.extend(
        ["East,600,,,700,,,-100,,", "  Salt,200,,,210,,,-10,,", "Total,3000,,,4000,,,-1000,,"]
    )
    return {JSON: data, CSV: "\r\n".join(lines).encode()}


@pytest.fixture
def case(tmp_path):
    cfg = TemporaryConfig.model_construct(home=tmp_path, offline=True, provider="none")
    db = Ledger(cfg, clock=lambda: START)
    assert db.init() and not db.pg
    feeds = Feeds(db, settings=object())
    state = SimpleNamespace(db=db, feeds=feeds, calls=[], wire=report(), lag=timedelta())

    def request(url):
        state.calls.append(url)
        raw = state.wire[url]
        raw = raw if isinstance(raw, bytes) else dumps(raw).encode()
        return Response(url, raw, db.clock(), db.clock() - state.lag)

    feeds.request = request
    total = dict(period="2026-12-18", value=3655)
    rows = [dict(**total, at=iso(_day(total["period"])))]
    docs = [
        feeds.facts(
            Response(url, b"", START, START),
            title="EIA",
            summary="EIA-912",
            payload=payload,
            published_at=ISSUED if url != XLS else None,
            cites=(CSV,) if url == JSON else (),
        )
        for url, payload in (
            (JSON, dict(**total, revised=False, released_at=iso(ISSUED))),
            (CSV, dict(**total, next_release_date="December 31, 2026")),
            (XLS, rows),
        )
    ]
    state.feed = Feed(
        "supply:gas",
        "supply",
        Identity("eia", "png.nw2_epg0_swo_r48_bcf.w", "美国本土 48 州天然气库存"),
        "美国地下天然气库存",
        "working_gas_lower48",
        "Bcf",
        JSON,
        rows,
        docs,
        START,
        next_release=DUE,
    )
    state.study = prepare(db, feeds, state.feed, threshold=3600)
    state.study.cutoff = None
    return state


def bind(study):
    return build_spec(study, energy.DRIVER)


def freeze(case):
    db, study = case.db, case.study
    extra = energy.capture(study, case.feed, case.feeds)
    assert set(extra) == {"name", "rows", "evidence_ids"} and len(extra["evidence_ids"]) == 2
    study.cutoff = db.clock()
    assert energy.options(study) == energy.TITLES
    spec = bind(study)
    assert spec["complete"] and spec["baseline"]["evidence_ids"] == extra["evidence_ids"]
    assert spec["scheduled_at"] == iso(DUE) and spec["expires_at"] == iso(EXPIRES)
    # Recreate the narrow inputs from _contract, without plan prose, model or specialist data.
    narrow = SimpleNamespace(
        question={k: study.question[k] for k in ("adapter", "id", "rule_hash")},
        readings={
            (e, role): {k: v for k, v in payload.items() if k in ("name", "rows", "digest")}
            for (e, role), payload in reversed(study.readings.items())
        },
        rule=study.rule,
        cutoff=study.cutoff,
    )
    assert dumps(bind(narrow)) == dumps(spec)
    case.row = dict(
        **{k: study.question[k] for k in ("adapter", "rule_hash", "rule_json")},
        question_id=study.question["id"],
        driver=energy.DRIVER,
        spec=spec,
        started_at=iso(study.started),
        cutoff=spec["cutoff"],
        created_at=db.now(),
    )
    case.calls.clear()
    case.ids = energy.anchors(db, case.row, spec)
    assert not case.calls and set(case.ids) == set(study.ids)
    db.clock = lambda: DUE + timedelta(minutes=2)
    case.wire = report(True)
    return spec


def measure(case):
    met, reason, facts, ids = energy.verify(case.db, case.feeds, case.row, case.study.rule)
    refs = review._references(case.db, case.row, [*ids, *case.ids])
    energy.observed(case.row["spec"], facts, met, refs, case.db.now())
    assert len(ids) == 2 and len(refs) == 7 and "工作气量" in reason
    return met, facts, refs


@pytest.mark.parametrize(
    ("values", "count"),
    [
        (BASE, 0),
        ((1024, 239, 282, 1238), 1),
        (TWO, 2),
        ((1024, 238, 280, 1237), 4),
    ],
)
def test_only_the_four_frozen_regions_can_support_or_refute(case, values, count):
    spec = freeze(case)
    case.wire = report(True, values)
    case.wire[JSON]["series"].reverse()
    met, facts, refs = measure(case)
    assert met is (count >= 2) and facts["value"] == count
    assert facts["current"] == dict(zip(REGIONS, values, strict=True))
    assert facts["previous"] == spec["baseline"]["current"] and facts["stock_unit"] == "Bcf"
    assert case.calls == [JSON, CSV]
    case.db.clock = lambda: DUE + timedelta(minutes=3)
    _, _, again = measure(case)
    assert [r["id"] for r in refs] == [r["id"] for r in again]
    assert again[0]["checked_at"] > refs[0]["checked_at"]
    with case.db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 7
        assert t.scalar("SELECT COUNT(*) FROM evidence WHERE url IN (?,?)", [JSON, CSV]) == 2
        assert t.scalar("SELECT COUNT(*) FROM citations WHERE relation='cites'") == 9
        for table in ("forecasts", "resolutions", "scores"):
            assert t.scalar(f"SELECT COUNT(*) FROM {table}") == 0


def test_closed_dispatch_and_missing_or_ambiguous_readings(case):
    assert energy.supports("supply:gas", "gas_regions_v1")
    for adapter in ("supply:eia:crude", "supply:eia:crude_imports", "supply:bis"):
        assert energy.capture(case.study, replace(case.feed, adapter=adapter), case.feeds) is None
        assert not energy.supports(adapter, energy.DRIVER)
    assert not case.calls
    for old in ("flow", "production", "inventory"):
        assert not energy.supports("supply:gas", old)
    assert energy.options(case.study) == {}
    freeze(case)
    reading = case.study.readings[case.ids[-1], "driver"]
    assert set(reading) == {"name", "rows", "digest"}
    reading["digest"] = "0" * 64
    assert energy.options(case.study) == {} and not bind(case.study)["complete"]


def test_join_is_not_available_until_both_responses_and_rechecks_are_idempotent(case):
    request, db = case.feeds.request, case.db
    later = START + timedelta(seconds=2)

    def delayed(url):
        if url == CSV:
            db.clock = lambda: later
        return request(url)

    case.feeds.request = delayed
    extra = energy.capture(case.study, case.feed, case.feeds)
    # Two different HTTP Dates cannot occupy the same (evidence_id, checked_at) receipt.
    with pytest.raises(DataError):
        energy.capture(case.study, case.feed, case.feeds)
    case.feeds.request = request
    db.clock = lambda: later + timedelta(seconds=1)
    assert extra == energy.capture(case.study, case.feed, case.feeds)
    for eid in extra["evidence_ids"]:
        with pytest.raises(ValueError):
            case.feeds.store.read(eid, as_of=START, strict=True)
        assert case.feeds.store.read(eid, as_of=later, strict=True)["fetched_at"] == iso(later)


def test_the_model_projection_maps_to_both_receipts_and_never_to_a_primary_id(case):
    study = case.study
    extra = energy.capture(study, case.feed, case.feeds)
    visible = {k: extra[k] for k in ("name", "rows")}
    request = dict(evidence={"B": visible}, as_of=case.db.now())
    study.present(SimpleNamespace(calls=[], ask=lambda *_: {}), "synthesis", "", request)
    delivery = study.deliveries[-1]["materials"]["B"]
    assert delivery["ids"] == sorted(extra["evidence_ids"])
    assert set(delivery["ids"]).isdisjoint(case.feed.ids)
    assert delivery["sha256"] == sha(dumps(visible).encode())
    study.cutoff = DUE
    assert energy.options(study) == {} and not bind(study)["complete"]


def test_waiting_for_a_late_file_never_refutes_either_arm(case):
    study, db = case.study, case.db
    energy.capture(study, case.feed, case.feeds)
    study.cutoff = db.clock()
    arms = seal(db, study, energy.DRIVER)
    db.clock = lambda: DUE
    assert review.review(db, feeds=case.feeds)["uncertain"] == 2
    with db.tx() as t:
        for hid in arms:
            record = review.verified_status(t, hid, db.now())
            assert record["attribution"]["condition_met"] is None
            assert record["status"] == "uncertain" and record["retry_at"]
    case.calls.clear()
    db.clock = lambda: EXPIRES
    assert review.review(db, feeds=case.feeds)["uncertain"] == 2
    assert case.calls == []


@pytest.mark.parametrize("positive", [True, False])
def test_closed_study_and_exact_ledger_receipts_are_required_for_history(case, positive):
    study, db = case.study, case.db
    energy.capture(study, case.feed, case.feeds)
    study.cutoff = db.clock()
    spec = bind(study)
    hid, opposite = seal(db, study, energy.DRIVER)
    with db.tx() as t:
        assert review._seal(t, hid)["matches"]
        assert review._contract(t, hid)[0] == spec
        assert review._contract(t, opposite)[0]["inverse"] is True
    case.calls.clear()
    assert review.review(db, feeds=case.feeds)["uncertain"] == 2
    assert not case.calls
    db.clock = lambda: DUE
    case.wire = report(True, TWO if positive else BASE)
    result = review.review(db, feeds=case.feeds)
    assert result["supported"] == result["refuted"] == 1
    assert case.calls == [JSON, CSV]
    with db.tx() as t:
        data = review.verified_status(t, hid, db.now())
        negative = review.verified_status(t, opposite, db.now())
        assert data["status"] == ("supported" if positive else "refuted")
        assert data["status"] != negative["status"]
        assert data["attribution"] == dict(scope="driver_only", condition_met=positive)
        assert data["evidence_ids"] == negative["evidence_ids"]
        assert review.verified_status(t, hid, START)["status"] == "uncertain"
        energy.audit(t, hid, data, db.now())
        forged = deepcopy(data)
        forged["evidence"][0]["source_date"] = iso(DUE + timedelta(seconds=1))
        with pytest.raises(ValueError):
            energy.audit(t, hid, forged, db.now())
        with pytest.raises(ValueError):
            energy.audit(t, hid, dict(data, freeze_id="another"), db.now())


@pytest.mark.parametrize(
    "defect",
    [
        "series",
        "duplicate",
        "duplicate_key",
        "units",
        "revision",
        "reclassified",
        "date",
        "boolean",
        "csv_repeat",
        "csv_change",
        "release",
        "next",
        "clock",
        "stale",
    ],
)
def test_bad_capture_does_not_add_driver_readings(case, defect):
    data, table = case.wire[JSON], case.wire[CSV]
    s = data["series"][0]
    match defect:
        case "series":
            s["series_id"] = "png.nw2_epg0_sso_r33_bcf.w"
        case "duplicate":
            data["series"].append(s)
        case "duplicate_key":
            case.wire[JSON] = dumps(data).replace("{", '{"current_week":"2026-12-18",', 1).encode()
        case "units":
            s["unitsshort"] = "mcf"
        case "revision":
            s["revision_flag"][1] = "true"
        case "reclassified":
            s["reclassification_flag"][0] = "true"
        case "date":
            s["data"][0][0] = "2026-12-11"
        case "boolean":
            s["data"][0][1] = True
        case "csv_repeat":
            case.wire[CSV] = table + b"\r\nMidwest,9"
        case "csv_change":
            case.wire[CSV] = table.replace(b"1,025", b"1,024")
        case "release":
            case.wire[CSV] = table.replace(b"12:00 p.m.", b"10:30 a.m.")
        case "next":
            case.wire[CSV] = table.replace(b"December 31", b"December 30")
        case "clock":
            case.lag = timedelta(seconds=-1)
        case "stale":
            case.lag = timedelta(minutes=16)
    with pytest.raises(DataError):
        energy.capture(case.study, case.feed, case.feeds)
    assert set(case.study.ids) == set(case.feed.ids)
    assert not any(role == "driver" for _, role in case.study.readings)


def test_no_early_or_late_request_and_no_substitution_of_another_week(case):
    freeze(case)
    for clock in (DUE - timedelta(microseconds=1), EXPIRES):
        case.db.clock = lambda: clock
        with pytest.raises(ValueError):
            measure(case)
    assert not case.calls
    case.db.clock = lambda: DUE
    case.wire = report(False)
    with pytest.raises(ValueError):
        measure(case)
    case.wire = report(True, previous=(1026, 239, 281, 1238))
    with pytest.raises(ValueError):
        measure(case)


@pytest.mark.parametrize(
    "defect", ["revision", "reclassification", "flow", "date", "wrong_week", "clock", "duplicate"]
)
def test_a_bad_target_is_unresolved_not_a_negative(case, defect):
    freeze(case)
    case.wire = report(True, BASE)
    series = case.wire[JSON]["series"][1]
    match defect:
        case "revision":
            series["revision_flag"][0] = "true"
        case "reclassification":
            series["reclassification_flag"][1] = "true"
        case "flow":
            series["calculated"]["net_change"] = -4
        case "date":
            case.wire[JSON]["release_date"] = "2026-Dec-30 00:00:00"
        case "wrong_week":
            case.wire[CSV] = case.wire[CSV].replace(b"18-Dec-26", b"11-Dec-26")
        case "clock":
            case.lag = timedelta(minutes=3)
        case "duplicate":
            case.wire[JSON]["series"].append(series)
    with pytest.raises(ValueError):
        measure(case)


def test_changed_archived_value_even_with_same_direction_stays_unresolved(case):
    freeze(case)
    assert measure(case)[0]
    case.db.clock = lambda: DUE + timedelta(minutes=5)
    case.wire = report(True, (1023, 239, 282, 1236))
    with pytest.raises(ValueError):
        measure(case)


def test_offline_revalidation_rejects_tampered_data_and_receipts(case):
    spec = freeze(case)
    met, facts, refs = measure(case)
    stamp = case.db.now()
    altered = deepcopy(facts)
    altered["current"]["Midwest"] -= 1
    for bad in (
        altered,
        dict(facts, value=3),
        dict(facts, period="2026-12-18"),
        dict(facts, stock_unit="Mcf"),
    ):
        with pytest.raises(ValueError):
            energy.observed(spec, bad, met, refs, stamp)
    for bad in (refs[1:], refs + refs[:1], [refs[1], *refs[1:]]):
        with pytest.raises(ValueError):
            energy.observed(spec, facts, met, bad, stamp)
    for field, value in (
        ("id", "src_invalid"),
        ("digest", "0" * 64),
        ("url", JSON),
        ("source_date", iso(START)),
        ("checked_at", iso(EXPIRES)),
    ):
        with pytest.raises(ValueError):
            energy.observed(spec, facts, met, [dict(refs[0], **{field: value}), *refs[1:]], stamp)
    for url in (JSON, CSV):
        forged_refs = [dict(r, digest="0" * 64) if r["url"] == url else r for r in refs]
        with pytest.raises(ValueError):
            energy.observed(spec, facts, met, forged_refs, stamp)
    with pytest.raises(ValueError):
        energy.observed(spec, facts, not met, refs, stamp)
    with pytest.raises(ValueError):
        energy.observed(spec, facts, met, refs, iso(EXPIRES))
    forged = deepcopy(spec)
    forged["primary"]["value"] += 1
    forged["spec_sha256"] = sha(
        dumps({k: v for k, v in forged.items() if k != "spec_sha256"}).encode()
    )
    with pytest.raises(ValueError):
        energy.anchors(case.db, case.row, forged)
