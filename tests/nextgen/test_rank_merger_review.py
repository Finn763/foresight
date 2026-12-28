"""Independent rank and merger signals, using a temporary ledger and official response shapes."""

import json
from datetime import timedelta

import pytest
from test_compute import pages
from test_driver_contracts import prepare, seal
from test_expansion import merger
from test_hypothesis_review import DAY, Official, TemporaryConfig, status

from predictor.nextgen import compute, driver_contracts, expansion, research
from predictor.nextgen import hypothesis_review as review
from predictor.nextgen.common import dumps, instant, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore
from predictor.nextgen.sources import _day


@pytest.fixture
def db(tmp_path):
    ledger = Ledger(
        TemporaryConfig.model_construct(home=tmp_path, offline=True, provider="none"),
        clock=lambda: instant("2026-07-10T14:00Z"),
    )
    assert ledger.init() and not ledger.pg
    return ledger


def set_pages(feeds, count=67, edit=None):
    bodies = pages(count)
    if edit:
        edit(bodies)
    for url, body in bodies.items():
        feeds.responses[url] = body.encode()


def top(db, feeds, *, capture=True):
    set_pages(feeds)
    primary = feeds.fetch(compute.TOP500)
    study = prepare(db, feeds, primary)
    if capture:
        result = review.capture_driver_inputs(study, primary, feeds)
        assert result["status"] == "ready", result
        assert len(result["evidence_ids"]) == 1
    feeds.calls.clear()
    return study, primary


@pytest.mark.parametrize(
    "driver,rank,old,new,expected",
    [
        ("leader", 1, "2.19840000000", "2.19840000000", "refuted"),
        ("entry", 500, "0.00266146000", "0.00286764000", "supported"),
    ],
)
def test_rank_specific_baseline_window_and_official_retrieval(db, driver, rank, old, new, expected):
    feeds = Official(db)
    study, primary = top(db, feeds)
    spec = driver_contracts.build_spec(study, driver)
    assert spec["complete"] and spec["rank"] == rank
    assert spec["baseline"]["value"] == old and spec["unit"] == "EFlop/s"
    assert spec["reference_period"] == "2026-06-01" and spec["target_period"] == "2026-11-01"
    assert spec["earliest_verification_at"] == iso(study.rule.window_end)
    yes, no = seal(db, study, driver)
    db.clock = lambda: study.rule.window_end - timedelta(microseconds=1)
    assert review.review(db, feeds=feeds)["uncertain"] == 2 and not feeds.calls
    set_pages(feeds, 68)
    db.clock = lambda: study.rule.window_end
    assert review.review(db, feeds=feeds)["supported"] == 1
    actual = status(db, yes)
    assert actual["status"] == expected and status(db, no)["status"] != expected
    assert actual["observations"]["current"]["value"] == new
    assert actual["observations"]["rank"] == rank
    assert actual["observations"]["current"]["published"] == "2026-11-17"
    assert set(primary.ids + spec["baseline"]["evidence_ids"]) < set(actual["evidence_ids"])
    assert actual["evidence_ids"] == status(db, no)["evidence_ids"]
    # Neither the independent projection nor a review changes the official current Sum.
    original = EvidenceStore(db).as_of([compute.CHART], db.clock(), strict=True)
    assert len(original) == 1 and original[0]["id"] == primary.ids[0]
    assert json.loads(original[0]["content"]) == primary.rows
    assert review.review(db, feeds=feeds)["checked"] == 0
    assert db.integrity()["scores"] == 0


def test_absent_or_inconsistent_rank_input_does_not_break_issuance_or_guess_from_sum(db):
    feeds = Official(db)
    study, primary = top(db, feeds, capture=False)
    before = dumps(primary.rows)
    set_pages(feeds, 68)
    assert review.capture_driver_inputs(study, primary, feeds)["status"] == "unavailable"
    assert dumps(primary.rows) == before and all(k[1] != "driver" for k in study.readings)
    spec = driver_contracts.build_spec(study, "entry")
    assert not spec["complete"] and "rank_500_snapshot" in spec["missing"]
    yes, no = seal(db, study, "entry")
    db.clock = lambda: study.rule.window_end
    feeds.calls.clear()
    assert review.review(db, feeds=feeds)["uncertain"] == 2 and not feeds.calls
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def registry(feeds, records, *, updated=None, mutate=None):
    def response(params):
        meta = dict(
            total=len(records),
            parameters={
                k: str(v)
                for k, v in params.items()
                if k in ("filters", "fields", "limit", "offset")
            },
            index=dict(
                name="history_20260710100007", createTimestamp=iso(updated or feeds.db.clock())
            ),
        )
        data = dict(meta=meta, data=[dict(data=x) for x in records])
        if mutate:
            mutate(data)
        return data

    feeds.responses[expansion._FDIC_URL] = response


def bank_study(db, feeds, days=14):
    registry(feeds, [merger(EFFDATE="2026-06-10", PROCDATE="2026-06-17", TRANSNUM=777)])
    primary = feeds.fetch(expansion.FDIC)
    return prepare(db, feeds, primary, days=days)


def issue_small(db, feeds, monkeypatch, *, ambiguous=False):
    study = bank_study(db, feeds)
    if ambiguous:
        with monkeypatch.context() as m:
            title = "同窗 FDIC 登记至少一项涉及不足十家网点的无援助银行合并"
            m.setattr(research, "drivers", lambda _: {"small": title})
            ids = seal(db, study, "small")
    else:
        assert research.drivers(study)["small"] == driver_contracts.FDIC_SMALL_TITLE
        ids = seal(db, study, "small")
    feeds.calls.clear()
    return study, ids


def small(**kwargs):
    return merger(
        **(
            dict(
                EFFDATE="2026-07-11T00:00:00",
                PROCDATE="2026-07-15T00:00:00",
                TRANSNUM=781,
                ACQ_BRANCHES=9,
            )
            | kwargs
        )
    )


@pytest.mark.parametrize("branches", [1, 9, 10, 25])
def test_small_exact_boundary_complete_scope_and_index_lag(db, monkeypatch, branches):
    feeds = Official(db)
    study, (yes, no) = issue_small(db, feeds, monkeypatch)
    spec = driver_contracts.build_spec(study, "small")
    assert spec["complete"] and spec["branch_field"] == "ACQ_BRANCHES"
    assert spec["branch_min"] == 1 and spec["branch_max"] == 9
    assert spec["earliest_verification_at"] == iso(study.rule.window_end)
    assert spec["negative_index_date"] == "2026-09-23"
    db.clock = lambda: study.rule.window_end - timedelta(microseconds=1)
    assert review.review(db, feeds=feeds)["uncertain"] == 2 and not feeds.calls
    db.clock = lambda: study.rule.window_end + DAY
    registry(feeds, [small(ACQ_BRANCHES=branches)])
    review.review(db, feeds=feeds)
    assert feeds.calls[0][0] == expansion._FDIC_URL
    query = feeds.calls[0][1]
    assert query["filters"] == "CHANGECODE:223 AND EFFDATE:[2026-07-11 TO 2026-07-24]"
    assert "ACQ_BRANCHES" in query["fields"]
    if branches < 10:
        assert status(db, yes)["status"] == "supported" and status(db, no)["status"] == "refuted"
        hit = status(db, yes)["observations"]["event"]
        assert (
            hit["id"] == 781
            and hit["branches"] == branches
            and hit["at"] == iso(_day("2026-07-11"))
        )
    else:
        assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"
        db.clock = lambda: _day("2026-09-23", 12)
        assert review.review(db, feeds=feeds)["refuted"] == 1
        assert status(db, yes)["status"] == "refuted" and status(db, no)["status"] == "supported"
        assert status(db, yes)["observations"]["event"] is None
    assert db.integrity()["scores"] == 0


def test_fdic_ambiguous_old_wording_never_acquires_a_new_meaning(db, monkeypatch):
    feeds = Official(db)
    study, (yes, no) = issue_small(db, feeds, monkeypatch, ambiguous=True)
    db.clock = lambda: study.rule.window_end + 100 * DAY
    registry(feeds, [small()])
    assert review.review(db, feeds=feeds)["uncertain"] == 2 and not feeds.calls
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


@pytest.mark.parametrize(
    "bad",
    [
        dict(CHANGECODE=225),
        dict(REPORT_TYPE=713),
        dict(CHANGECODE_DESC="Merger"),
        dict(ACQ_BRANCHES=0),
        dict(ACQ_BRANCHES=None),
        dict(ACQ_BRANCHES=True),
        dict(ACQ_BRANCHES="9"),
        dict(SUR_CERT=777),
        dict(OUT_CERT=5304),
        dict(TRANSNUM=True),
        dict(EFFDATE="2026-07-10"),
        dict(EFFDATE="2026-07-25", PROCDATE="2026-07-26"),
        dict(PROCDATE="2026-07-01"),
        dict(PROCDATE="2027-03-01"),
        dict(revised=True),
    ],
)
def test_bad_or_outside_deal_never_proves_presence_or_absence(db, monkeypatch, bad):
    feeds = Official(db)
    _, (yes, no) = issue_small(db, feeds, monkeypatch)
    db.clock = lambda: _day("2026-09-24", 14)
    registry(feeds, [small(**bad)])
    assert review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


@pytest.mark.parametrize(
    "error",
    [
        "unpublished",
        "stale",
        "filters",
        "offset",
        "limit",
        "duplicate",
        "truncated",
        "revised",
        "wrong_fields",
    ],
)
def test_fdic_must_have_a_unique_complete_current_unrevised_official_index(db, monkeypatch, error):
    feeds = Official(db)
    _, (yes, no) = issue_small(db, feeds, monkeypatch)
    db.clock = lambda: _day("2026-09-24", 14)

    def mutate(data):
        meta = data["meta"]
        if error == "unpublished":
            meta["index"]["createTimestamp"] = iso(db.clock() + DAY)
        elif error == "stale":
            meta["index"]["createTimestamp"] = iso(db.clock() - 22 * DAY)
        elif error == "filters":
            meta["parameters"]["filters"] = "CHANGECODE:223"
        elif error == "wrong_fields":
            meta["parameters"]["fields"] = "EFFDATE"
        elif error == "limit":
            meta["parameters"]["limit"] = "1"
        elif error == "offset":
            meta["parameters"]["offset"] = "1"
        elif error == "truncated":
            meta["total"] = 2
        elif error == "revised":
            meta["index"]["revised"] = True

    registry(feeds, [small(), small()] if error == "duplicate" else [small()], mutate=mutate)
    assert review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def test_fdic_empty_is_not_a_negative_before_sixty_local_days_and_complete_index(db, monkeypatch):
    feeds = Official(db)
    _, (yes, no) = issue_small(db, feeds, monkeypatch)
    db.clock = lambda: _day("2026-09-23", 1)
    registry(feeds, [], updated=_day("2026-09-22", 23))
    assert review.review(db, feeds=feeds)["uncertain"] == 2
    db.clock = lambda: _day("2026-09-24", 12)
    registry(feeds, [])
    assert review.review(db, feeds=feeds)["refuted"] == 1
    assert status(db, yes)["status"] == "refuted" and status(db, no)["status"] == "supported"
    assert status(db, yes)["observations"]["index_date"] == "2026-09-24"


def test_fdic_prior_snapshot_conflict_stays_unresolved(db, monkeypatch):
    feeds = Official(db)
    study, (yes, no) = issue_small(db, feeds, monkeypatch)
    db.clock = lambda: study.rule.window_end + DAY
    registry(feeds, [small(ACQ_BRANCHES=12)])
    assert review.review(db, feeds=feeds)["uncertain"] == 2
    db.clock = lambda: _day("2026-09-24", 14)
    registry(feeds, [small(ACQ_BRANCHES=2)])
    assert review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def test_financial_revenue_route_uses_actual_retained_quarters(tmp_path):
    import test_commitments as earnings

    from predictor.nextgen import commitments, financial_drivers

    db = earnings.ledger(tmp_path, now=instant("2026-09-20T12:00Z"))
    early = earnings.client(db, earnings.pages(15))
    study = prepare(db, early, early.fetch(commitments.MARGIN))
    assert research.drivers(study)["revenue_growth"] == financial_drivers.TITLES["revenue_growth"]
    assert not driver_contracts.build_spec(study, "first_settlement")["complete"]
    assert not financial_drivers.supports("price:BTC-USD:3600", "first_settlement")
    yes, no = seal(db, study, "revenue_growth")
    db.clock = lambda: earnings.NOW
    late = earnings.client(db, earnings.pages())
    assert review.review(db, feeds=late)["supported"] == 1
    facts = status(db, yes)["observations"]
    assert (facts["previous"]["value"], facts["current"]["value"]) == (96221000000, 115844000000)
    assert status(db, no)["status"] == "refuted" and db.integrity()["scores"] == 0


def test_financial_settlement_route_uses_previous_exchange_day_without_spot_logic(tmp_path):
    import test_settlement_price as exchange

    from predictor.nextgen import financial_drivers

    reports = exchange._Reports(tmp_path)
    db = reports.db
    study = prepare(db, reports.feeds, reports.fetch())
    assert (
        research.drivers(study)["first_settlement"] == financial_drivers.TITLES["first_settlement"]
    )
    assert not driver_contracts.build_spec(study, "revenue_growth")["complete"]
    yes, no = seal(db, study, "first_settlement")
    reports.now = exchange.TARGET + DAY
    assert review.review(db, feeds=reports.feeds)["refuted"] == 1
    result = status(db, yes)
    assert result["observations"]["current"]["period"] == "2026-12-28"
    assert result["status"] == "refuted" and status(db, no)["status"] == "supported"
    assert result["observations"]["previous"]["period"] == "2026-12-25"
    assert db.integrity()["scores"] == 0


@pytest.mark.parametrize("driver", ["leader", "entry", "small"])
def test_actual_research_uses_separate_rank_reading_and_bound_small_title(db, driver):
    from test_science_review import ScriptedStudy

    from predictor.nextgen import contracts, forecasting

    feeds = Official(db)
    if driver == "small":
        registry(
            feeds,
            [
                merger(
                    TRANSNUM=1000 + i,
                    EFFDATE=(db.clock() - i * 25 * DAY).date().isoformat(),
                    PROCDATE=(db.clock() - i * 25 * DAY).date().isoformat(),
                )
                for i in range(1, 23)
            ],
        )
        primary = feeds.fetch(expansion.FDIC)
    else:
        set_pages(feeds)
        primary = feeds.fetch(compute.TOP500)
    proposal = contracts.propose(primary, now=db.clock())
    qid = proposal.enroll(db)

    class SelectDriver(ScriptedStudy):
        def ask(self, purpose, prompt, payload, **kwargs):
            result = super().ask(purpose, prompt, payload, **kwargs)
            if purpose == "synthesis":
                assert driver in payload["candidate_drivers"]
                if driver == "small":
                    assert payload["candidate_drivers"][driver] == driver_contracts.FDIC_SMALL_TITLE
                else:
                    rank = payload["evidence"]["B"]["rows"][-1]
                    assert rank["leader"] == "2.19840000000" and rank["entry"] == "0.00266146000"
                    assert rank["sum"] == payload["evidence"]["A"]["rows"][-1]["value"]
                    result["support_id"] = "B"
                result["driver"] = driver
            return result

    issued = forecasting.issue(db, qid, feed=primary, feeds=feeds, client=SelectDriver())
    assert issued["strict_blind"] and issued["decision"] == "forecast"
    with db.tx() as t:
        rows = t.all("SELECT id,scenario FROM hypotheses WHERE question_id=?", [qid])
        assert len(rows) == 2
        for row in rows:
            spec = json.loads(row["scenario"])["driver_spec"]
            assert spec["complete"] and spec["driver_id"] == driver
            if not spec["inverse"]:
                yes = row["id"]
        if driver != "small":
            eid = t.scalar("SELECT evidence_id FROM readings WHERE consumer='driver'")
            assert eid in issued["evidence_ids"] and eid not in primary.ids
            assert t.scalar("SELECT evidence_id FROM claims WHERE stance='support'") == eid
    db.clock = lambda: proposal.rule.window_end + DAY
    if driver == "small":
        registry(feeds, [small()])
    else:
        set_pages(feeds, 68)
    outcome = review.review(db, feeds=feeds)
    assert outcome["supported"] == outcome["refuted"] == 1, status(db, yes)
    assert status(db, yes)["status"] == ("refuted" if driver == "leader" else "supported")
    assert db.integrity()["scores"] == 0


def test_small_rejects_a_previously_published_large_merger_with_reassigned_id(db, monkeypatch):
    feeds = Official(db)
    study, (yes, no) = issue_small(db, feeds, monkeypatch)
    db.clock = lambda: study.rule.window_end + DAY
    registry(feeds, [small(TRANSNUM=777)])
    assert review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def test_small_preserves_civil_midnights_and_never_retrofits_a_live_window(db):
    feeds = Official(db)
    db.clock = lambda: instant("2026-10-27T15:00Z")
    study = bank_study(db, feeds)
    spec = driver_contracts.build_spec(study, "small")
    assert spec["complete"]
    assert spec["window_start"] == "2026-10-28T04:00:00.000000Z"
    assert spec["window_end"] == "2026-11-11T05:00:00.000000Z"
    assert spec["negative_index_date"] == "2027-01-10"
    assert spec["query"]["filters"].endswith("[2026-10-28 TO 2026-11-10]")
    study.cutoff = study.rule.window_start
    assert "pre_window_freeze" in driver_contracts.build_spec(study, "small")["missing"]


def test_rank_only_current_edition_and_a_sealed_baseline_are_allowed(db):
    from test_hypothesis_review import register

    feeds = Official(db)
    db.clock = lambda: instant("2026-01-09T15:00Z")
    set_pages(feeds, 66)
    feed = feeds.fetch(compute.TOP500)
    old_yes, _ = register(db, compute.propose(feed, now=db.clock()), "leader")
    study = prepare(db, feeds, feed)
    assert review.capture_driver_inputs(study, feed, feeds)["status"] == "ready"
    yes, no = seal(db, study, "leader")
    set_pages(feeds, 68)
    db.clock = lambda: instant("2026-12-10T18:00Z")
    feeds.calls.clear()
    assert review.review(db, feeds=feeds)["uncertain"] == 4
    assert all(status(db, h)["status"] == "uncertain" for h in (old_yes, yes, no))
    assert len(feeds.calls) == 1 and feeds.calls[0][0] == compute.LISTS


def test_capture_does_not_clobber_preexisting_primary_readings(db):
    feeds = Official(db)
    study, base = top(db, feeds, capture=False)
    before = dumps([[a, b, p] for (a, b), p in study.readings.items()])
    got = review.capture_driver_inputs(study, base, feeds)
    assert got["status"] == "ready" and got["rows"][0]["edition"] == 67
    assert before == dumps([[a, b, p] for (a, b), p in study.readings.items() if b != "driver"])
    assert review.capture_driver_inputs(study, base, feeds)["evidence_ids"] == got["evidence_ids"]
    assert len([key for key in study.readings if key[1] == "driver"]) == 1
    other = bank_study(db, feeds)
    feed = feeds.fetch(expansion.FDIC)
    feeds.calls.clear()
    assert (
        review.capture_driver_inputs(other, feed, feeds)["status"] == "skipped" and not feeds.calls
    )


@pytest.mark.parametrize(
    "error", ["correction", "other_rank", "invalid_label", "stale", "future", "rolled", "missing"]
)
def test_no_ranking_from_revisions_bad_labels_or_wrong_editions(db, error):
    feeds = Official(db)
    study, _ = top(db, feeds)
    yes, no = seal(db, study, "entry")
    db.clock = lambda: study.rule.window_end

    def edit(data):
        if error == "correction":
            data[compute.CHART] = data[compute.CHART].replace("2661460.00", "2661460.01")
        if error == "other_rank":
            data[compute.CHART] = data[compute.CHART].replace("2198400000.00", "2198400000.01")
        if error == "invalid_label":
            data[compute.CHART] = data[compute.CHART].replace("'#500'", "'#499'")
        if error == "future":
            data[compute.LISTS] = data[compute.LISTS].replace("Nov. 17, 2026", "Nov. 17, 2027")
        if error == "missing":
            data[compute.CHART] = ""

    set_pages(feeds, 67 if error == "rolled" else 68, edit)
    if error == "stale":
        from dataclasses import replace

        request = feeds.request
        feeds.request = lambda *a, **k: replace(request(*a, **k), server_at=db.clock() - DAY)
    assert review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"
