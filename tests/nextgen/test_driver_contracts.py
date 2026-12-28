"""Prospective contracts on genuine Study inputs, with only temporary SQLite and fake HTTP."""

import json
from copy import deepcopy
from datetime import timedelta

import pytest
from test_hypothesis_review import (
    DAY,
    HOUR,
    ORIGIN,
    START,
    Official,
    TemporaryConfig,
    bars,
    candles,
    observations,
    status,
)

from predictor.nextgen import contracts, events, research
from predictor.nextgen.common import dumps, instant, iso, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.hypothesis_review import review
from predictor.nextgen.sources import FRED


@pytest.fixture
def db(tmp_path):
    db = Ledger(
        TemporaryConfig.model_construct(home=tmp_path, offline=True, provider="none"),
        clock=lambda: START,
    )
    assert db.init() and not db.pg
    return db


def prepare(db, feeds, primary, supplemental=(), **options):
    proposal = contracts.propose(primary, now=db.clock(), **options)
    qid = proposal.enroll(db)
    q, rule, _ = events.question(db, qid)
    study = research.Study(q, rule, db.clock(), "测试", decision="forecast", cutoff=db.clock())
    study.plan.append(dict(action="read_primary", source=primary.source))
    study.read(db, primary, "specialist", {})
    study.read(db, primary, "agent", research.brief(primary))
    for feed in supplemental:
        study.plan.append(dict(next=feed.adapter))
        study.read(db, feed, "agent", research.brief(feed))
    return study


def employment(db, feeds):
    feeds.responses[FRED] = observations([("2026-11-01", "2026-12-04", "4.2")])
    return prepare(db, feeds, feeds.fetch("macro:UNRATE"))


def market_bars(db, feeds, peers=()):
    feeds.responses[candles("BTC-USD")] = bars(ORIGIN)
    main = feeds.fetch("price:BTC-USD:3600")
    others = []
    for peer in peers:
        feeds.responses[candles(peer)] = bars(ORIGIN)
        others.append(feeds.fetch(f"price:{peer}:3600"))
    return prepare(db, feeds, main, others, measurement="touch", threshold=300, steps=4)


def test_official_report_identity_polarity_and_digest_are_fixed_before_issue(db, monkeypatch):
    from predictor.nextgen.driver_contracts import build_spec

    study = employment(db, Official(db))
    original = deepcopy(study)
    monkeypatch.setattr(db, "tx", lambda *a, **kw: pytest.fail("build_spec accessed storage"))
    monkeypatch.setattr(db, "clock", lambda: pytest.fail("build_spec accessed a live clock"))
    spec = build_spec(study, "labor")
    assert study == original and spec == build_spec(study, "labor")
    assert spec == build_spec(study, "labor", inverse=False)
    assert spec["complete"] and spec["missing"] == []
    assert spec["adapter"] == "macro:PAYEMS" and spec["operator"] == "gt"
    assert spec["target_period"] == "2026-12-01" and spec["reference_period"] == "2026-11-01"
    assert spec["earliest_verification_at"] == "2027-01-08T13:30:00.000000Z"
    assert spec["rule_hash"] == study.question["rule_hash"]
    assert spec["spec_sha256"] == sha(
        dumps({k: v for k, v in spec.items() if k != "spec_sha256"}).encode()
    )
    negative = build_spec(study, "labor", inverse=True)
    assert {k for k in spec if spec[k] != negative[k]} == {"inverse", "spec_sha256"}
    assert negative == build_spec(study, "labor", inverse=True)
    assert negative["inverse"] is True
    assert not build_spec(study, "jobs")["complete"]
    cross = build_spec(study, "prices")
    assert not cross["complete"] and "scheduled_at" in cross["missing"]


@pytest.mark.parametrize("peers", [(), ("ETH-USD",), ("ETH-USD", "SOL-USD")])
def test_peer_contract_cannot_guess_an_unread_or_ambiguous_comparison(db, peers):
    from predictor.nextgen.driver_contracts import build_spec

    study = market_bars(db, Official(db), peers)
    vol = build_spec(study, "volatility")
    assert vol["complete"] and vol["lookback"] == 20 and vol["aggregation"] == "median"
    assert vol["earliest_verification_at"] == "2026-12-16T20:02:00.000000Z"
    spec = build_spec(study, "peer")
    if len(peers) != 1:
        assert not spec["complete"] and "peer" in spec["missing"]
        return
    assert spec["complete"] and spec["adapter"] == "price:ETH-USD:3600"
    assert spec["baseline"]["at"] == iso(ORIGIN)
    assert spec["baseline"]["value"] == "100"
    assert spec["baseline"]["evidence_ids"][0] in study.ids
    assert spec["earliest_verification_at"] == "2026-12-16T22:02:00.000000Z"
    study.plan.append({"action": "unavailable", "source": spec["adapter"]})
    assert not build_spec(study, "peer")["complete"]


def test_spec_refuses_unsupported_or_incomplete_inputs_without_model_text(db):
    from predictor.nextgen.driver_contracts import build_spec

    study = employment(db, Official(db))
    study.plan.append(dict(next="finish", reason="NEVER COPY THIS"))
    assert "NEVER COPY" not in dumps(build_spec(study, "labor"))
    for bad in ("production", "dependency", "patch", "unknown"):
        spec = build_spec(study, bad)
        assert not spec["complete"] and spec["missing"] and spec["earliest_verification_at"] is None
    study.readings.clear()
    assert "primary_evidence" in build_spec(study, "labor")["missing"]
    study.cutoff = None
    assert "cutoff" in build_spec(study, "labor")["missing"]


def seal(db, study, driver, *, defect=None):
    """Exercise Study.save with the same commitments as the issuer, without model or score tables."""
    from predictor.nextgen.driver_contracts import build_spec

    title = research.drivers(study)[driver]
    opposite = f"未满足条件「{title}」"
    for inverse, shown, other in ((False, title, opposite), (True, opposite, title)):
        spec = build_spec(study, driver, inverse=inverse)
        if defect == "hash":
            spec["spec_sha256"] = "0" * 64
        if defect == "forged":
            spec["operator"] = "lt"
            del spec["spec_sha256"]
            spec["spec_sha256"] = sha(dumps(spec).encode())
        if defect == "inverse":
            spec = build_spec(study, driver, inverse=not inverse)
        if defect == "null":
            spec = None
        study.hypotheses.append(
            dict(
                title=shown,
                falsifier=other,
                scenario=dict(driver=driver, alternative=other, driver_spec=spec),
            )
        )
    record = dumps(study.record())
    if defect == "stripped":
        for h in study.hypotheses:
            del h["scenario"]["driver_spec"]
    if defect == "scenario":
        for h in study.hypotheses:
            h["scenario"]["driver_spec"]["operator"] = "lt"
    stamp = db.now()
    inputs = dumps([[a, b, x] for (a, b), x in sorted(study.readings.items())])
    manifest = dict(
        question=study.question["id"],
        study=study.id,
        cutoff=iso(study.cutoff),
        frozen_at=stamp,
        evidence_ids=study.ids,
        rule_hash=study.question["rule_hash"],
        arms={"other": {"never": "read"}},
        record_sha256=sha(record.encode()),
        reads_sha256=sha(inputs.encode()),
    )
    if defect in ("record_sha256", "reads_sha256", "question", "cutoff", "rule_hash"):
        manifest[defect] = "0" * 64
    encoded = dumps(manifest)
    digest = sha(encoded.encode()) if defect != "manifest" else "0" * 64
    with db.tx(write=True) as t:
        # Simulate disagreement across immutable copies at the insertion boundary.
        insert = t.insert

        def write(table, **fields):
            if table == "research":
                fields["record"] = record
            return insert(table, **fields)

        t.insert = write
        study.save(t, stamp)
        t.insert(
            "freezes",
            id="f-" + study.id,
            question_id=study.question["id"],
            research_id=study.id,
            manifest=encoded,
            digest=digest,
            idempotency=study.id,
            frozen_at=stamp,
        )
        rows = t.all("SELECT id,title FROM hypotheses WHERE research_id=?", [study.id])
    ids = {r["title"]: r["id"] for r in rows}
    return ids[title], ids[opposite]


@pytest.mark.parametrize(
    "defect",
    [
        "hash",
        "forged",
        "inverse",
        "null",
        "stripped",
        "scenario",
        "record_sha256",
        "reads_sha256",
        "question",
        "cutoff",
        "rule_hash",
        "manifest",
    ],
)
def test_bad_contract_or_seal_never_falls_back_to_legacy_or_fetches(db, defect):
    feeds = Official(db)
    study = employment(db, feeds)
    yes, no = seal(db, study, "labor", defect=defect)
    db.clock = lambda: instant("2027-01-09T17:00Z")
    feeds.calls.clear()
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-04", "150010"), ("2026-12-01", "2027-01-08", "150012")]
    )
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert feeds.calls == []
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def test_exact_contract_fences_fetch_and_as_of_evidence(db):
    feeds = Official(db)
    study = employment(db, feeds)
    yes, no = seal(db, study, "labor")
    due = study.rule.window_end
    feeds.calls.clear()
    db.clock = lambda: due - timedelta(microseconds=1)
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert not feeds.calls
    pending = status(db, yes)
    assert pending["retry_at"] == iso(due)
    db.clock = lambda: due
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-04", "150010"), ("2026-12-01", "2027-01-08", "150012")]
    )
    assert review(db, feeds=feeds)["supported"] == 1
    assert status(db, yes, due - timedelta(microseconds=1)) == pending
    for i, h in enumerate((yes, no)):
        check = status(db, h)
        assert check["status"] == ("supported", "refuted")[i]
        assert (
            check["contract"]["spec_sha256"]
            == study.hypotheses[i]["scenario"]["driver_spec"]["spec_sha256"]
        )
        assert check["contract"]["record_sha256"] == sha(dumps(study.record()).encode())
        assert check["contract"]["earliest_verification_at"] == iso(due)
        assert "never" not in dumps(check)
    assert db.integrity()["scores"] == 0


def test_incomplete_freeze_stays_uncertain_even_with_new_data(db):
    feeds = Official(db)
    study = employment(db, feeds)
    yes, no = seal(db, study, "prices")
    db.clock = lambda: instant("2027-01-14T17:00Z")
    feeds.calls.clear()
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-10", "320.111"), ("2026-12-01", "2027-01-13", "320.222")]
    )
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert "scheduled_at" in status(db, yes)["contract"]["missing"]
    assert status(db, no)["evidence_ids"] == [] and not feeds.calls


@pytest.mark.parametrize("driver", ["volatility", "peer"])
def test_candle_contract_measures_only_its_bound_interval_and_baseline(db, driver):
    feeds = Official(db)
    study = market_bars(db, feeds, ("ETH-USD",))
    yes, no = seal(db, study, driver)
    end = ORIGIN + (2 if driver == "volatility" else 4) * HOUR
    db.clock = lambda: end + timedelta(minutes=2)
    pair = "BTC-USD" if driver == "volatility" else "ETH-USD"
    feeds.responses[candles(pair)] = bars(end)
    assert review(db, feeds=feeds, limit=1)["checked"] == 1
    assert review(db, feeds=feeds, limit=1)["checked"] == 1
    assert status(db, yes)["status"] == "supported" and status(db, no)["status"] == "refuted"
    assert status(db, yes)["contract"]["spec_sha256"] != status(db, no)["contract"]["spec_sha256"]


def test_agreed_digest_alone_cannot_replace_an_archived_peer_close(db):
    feeds = Official(db)
    study = market_bars(db, feeds, ("ETH-USD",))
    comparison = next(
        v for (_, who), v in study.readings.items() if who == "agent" and "ETH-USD" in v["name"]
    )
    comparison["rows"][-1]["value"] = "99"
    yes, no = seal(db, study, "peer")
    end = ORIGIN + 4 * HOUR
    db.clock = lambda: end + HOUR
    feeds.responses[candles("ETH-USD")] = bars(end)
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


@pytest.mark.parametrize("vintage", ["2027-01-13", "2027-01-14"])
def test_cross_series_must_use_its_own_frozen_calendar_and_archived_reference(db, vintage):
    from predictor.nextgen import calendars
    from predictor.nextgen.driver_contracts import build_spec
    from predictor.nextgen.evidence import Source

    feeds = Official(db)
    feeds.responses[FRED] = observations([("2026-11-01", "2026-12-04", "4.2")])
    main = feeds.fetch("macro:UNRATE")
    feeds.responses[FRED] = observations([("2026-11-01", "2026-12-10", "320.111")])
    cpi = feeds.fetch("macro:CPIAUCSL")
    study = prepare(db, feeds, main, [cpi])
    assert not build_spec(study, "prices")["complete"]
    entries = {"2026-12-01": "2027-01-13T13:30:00.000000Z"}
    calendar = feeds.store.collect(
        Source(
            url=calendars.CPI,
            title="BLS · CPI",
            summary="已核对参考月和发布时间",
            source="www.bls.gov",
            fetched_at=START,
            source_date=START,
            trust="official",
            retention="facts",
            content=dumps(entries),
            metadata={"parser": "calendar-v2"},
        ),
        structured=True,
    )
    study.readings[calendar["id"], "calendar"] = dict(source=calendars.CPI, entries=entries)
    spec = build_spec(study, "prices")
    assert spec["complete"] and spec["scheduled_at"] == entries["2026-12-01"]
    yes, no = seal(db, study, "prices")
    feeds.calls.clear()
    db.clock = lambda: instant("2027-01-10T16:00Z")
    assert review(db, feeds=feeds)["uncertain"] == 2 and not feeds.calls
    db.clock = lambda: instant("2027-01-15T16:00Z")
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-10", "320.111"), ("2026-12-01", vintage, "320.222")]
    )
    review(db, feeds=feeds)
    record = status(db, yes)
    if vintage == "2027-01-13":
        assert record["status"] == "supported" and status(db, no)["status"] == "refuted"
        assert {calendar["id"], *cpi.ids} <= set(record["evidence_ids"])
    else:
        assert record["status"] == status(db, no)["status"] == "uncertain"


def test_read_model_does_not_accept_an_early_or_unsigned_artifact_on_a_new_freeze(db):
    from predictor.nextgen.common import key
    from predictor.nextgen.hypothesis_review import KIND, VERSION

    feeds = Official(db)
    study = employment(db, feeds)
    yes, _ = seal(db, study, "labor")
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id=key("hv", yes),
            kind=KIND,
            created_at=db.now(),
            detail=dumps(
                dict(
                    version=VERSION,
                    freeze_id="f-" + study.id,
                    hypothesis_id=yes,
                    status="supported",
                    evidence_ids=study.ids,
                )
            ),
        )
    assert status(db, yes) is None


def prospective_issuer(feeds, extra=()):
    def issue(db, proposal, driver, *, prior=None):
        qid = proposal.enroll(db)
        q, rule, _ = events.question(db, qid)
        study = research.Study(q, rule, db.clock(), "协议", decision="forecast", cutoff=db.clock())
        study.read(db, proposal.feed, "specialist", {})
        study.read(db, proposal.feed, "agent", research.brief(proposal.feed))
        for peer in prior or extra:
            study.plan.append(dict(next=peer.adapter))
            study.read(db, peer, "agent", research.brief(peer))
        return seal(db, study, driver)

    return issue


@pytest.mark.parametrize("kind", ["github", "pypi", "sec"])
def test_prospective_publication_waits_for_fixed_half_open_window(db, kind):
    from test_hypothesis_review import event_case

    feeds = Official(db)
    yes, no = event_case(db, feeds, kind, "valid", issuer=prospective_issuer(feeds))
    start = START + timedelta(minutes=1)
    feeds.calls.clear()
    db.clock = lambda: start + 4 * DAY
    assert review(db, feeds=feeds)["uncertain"] == 2 and feeds.calls == []
    assert status(db, yes)["retry_at"] == iso(start + 5 * DAY)
    db.clock = lambda: start + 5 * DAY
    assert review(db, feeds=feeds)["supported"] == 1
    assert status(db, yes)["status"] == "supported" and status(db, no)["status"] == "refuted"


@pytest.mark.parametrize("archive", [True, False])
def test_crude_must_have_both_previous_week_tables_in_the_original_study(db, archive):
    from test_hypothesis_review import imported, oil

    feeds = Official(db)
    prior = oil(feeds, prior=True)
    yes, no = imported(db, feeds, [prior] if archive else [], issuer=prospective_issuer(feeds))
    feeds.calls.clear()
    oil(feeds)
    db.clock = lambda: START + 7 * DAY
    review(db, feeds=feeds)
    if archive:
        assert status(db, yes)["status"] == "supported" and status(db, no)["status"] == "refuted"
        assert set(prior.ids) <= set(status(db, yes)["evidence_ids"])
    else:
        assert not feeds.calls and "weekly_baseline" in status(db, yes)["contract"]["missing"]


@pytest.mark.parametrize("edit", [False, True])
def test_gas_contract_checks_the_frozen_week_and_previous_volume(db, edit):
    from test_hypothesis_review import gas

    from predictor.nextgen.sources import GAS, Feed, Response, _day, gas_release

    feeds = Official(db)
    db.clock = lambda: START + 2 * DAY
    week = "2026-12-11"
    previous = 3755 if edit else 3756
    published = gas_release(instant("2026-12-11T00:00Z").date())
    rows = [dict(period=week, value=previous, at=iso(_day(week)))]
    docs = []
    for file, data in (
        (
            "wngsr.json",
            dict(period=week, value=previous, revised=False, released_at=iso(published)),
        ),
        ("wngsr.csv", dict(period=week, value=previous, next_release_date="December 23, 2026")),
        ("ngshistory.xls", rows),
    ):
        docs.append(
            feeds.facts(
                Response(GAS + file, b"", db.clock(), db.clock()),
                title=file,
                summary="上期库存",
                payload=data,
                published_at=published,
            )
        )
    peer = Feed(
        "supply:gas",
        "supply",
        events.Identity("eia", "gas", "库存"),
        "美国地下天然气库存",
        "working_gas_lower48",
        "Bcf",
        GAS + "wngsr.json",
        rows,
        docs,
        db.clock(),
    )
    yes, no = gas(db, feeds, case="valid", issuer=prospective_issuer(feeds, [peer]))
    db.clock = lambda: START + 7 * DAY
    review(db, feeds=feeds)
    record = status(db, yes)
    assert record["contract"]["earliest_verification_at"] == "2026-12-23T17:00:00.000000Z"
    if edit:
        assert record["status"] == status(db, no)["status"] == "uncertain"
    else:
        assert record["status"] == "supported" and status(db, no)["status"] == "refuted"
        assert set(peer.ids) <= set(record["evidence_ids"])


@pytest.mark.parametrize("inject", [False, True], ids=["no-options", "explicit-options"])
def test_real_issuer_and_legacy_records_coexist_with_or_without_review_options(
    db, monkeypatch, inject
):
    """Exercise the production research -> save -> freeze path. Replace only HTTP and model I/O."""
    from test_hypothesis_review import register
    from test_science_review import ScriptedStudy, _preview_index

    from predictor.nextgen import forecasting
    from predictor.nextgen.sources import Feeds

    feeds = _preview_index(db, (4,))
    feeds.server_at = db.clock()
    proposal = contracts.propose(feeds.fetch("tech:transformers"), now=db.clock(), days=10)
    old = register(db, proposal, "preview")
    qid = proposal.enroll(db)
    db.clock = lambda: START + DAY
    feeds.server_at = db.clock()
    issued = forecasting.issue(db, qid, feeds=feeds, client=ScriptedStudy())
    assert issued["strict_blind"] and issued["decision"] == "forecast"
    with db.tx() as t:
        freeze = t.one(
            "SELECT research_id,manifest,digest FROM freezes WHERE id=?", [issued["freeze_id"]]
        )
        record = t.scalar("SELECT record FROM research WHERE id=?", [freeze["research_id"]])
        rows = t.all(
            "SELECT id,title,scenario FROM hypotheses WHERE research_id=?", [freeze["research_id"]]
        )
        originals = t.all(
            "SELECT id,scenario FROM hypotheses WHERE question_id=? ORDER BY id", [qid]
        )
    assert sha(freeze["manifest"].encode()) == freeze["digest"]
    assert json.loads(freeze["manifest"])["record_sha256"] == sha(record.encode())
    assert len(rows) == 2
    recorded = {
        item["title"]: item["scenario"]["driver_spec"] for item in json.loads(record)["hypotheses"]
    }
    for row in rows:
        spec = json.loads(row["scenario"])["driver_spec"]
        assert spec["inverse"] == row["title"].startswith("未满足条件")
        assert spec["complete"] and spec == recorded[row["title"]]
    assert not any(
        "driver_spec" in json.loads(row["scenario"]) for row in originals if row["id"] in old
    )
    due = proposal.rule.window_start + 5 * DAY
    db.clock = lambda: due
    feeds.server_at = due
    if inject:
        outcome = review(db, feeds=feeds, limit=4, lease=lambda t: t.scalar("SELECT 1"))
    else:
        monkeypatch.setenv("FRED_API_KEY", "inert-offline-value")
        monkeypatch.setattr(
            Feeds, "request", lambda self, url, params=None: feeds.request(url, params)
        )
        outcome = review(db)
    assert (outcome["supported"], outcome["refuted"], outcome["uncertain"]) == (2, 2, 0)
    for row in originals:
        record = status(db, row["id"], db.now())
        assert record == status(db, row["id"], due)
        assert status(db, row["id"], due - timedelta(microseconds=1)) is None
        assert bool(record["contract"]) == (row["id"] not in old)
    with db.tx() as t:
        assert (
            t.all("SELECT id,scenario FROM hypotheses WHERE question_id=? ORDER BY id", [qid])
            == originals
        )
    assert review(db, feeds=feeds)["checked"] == 0 and db.integrity()["scores"] == 0
