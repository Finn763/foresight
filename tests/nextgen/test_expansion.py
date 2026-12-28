"""Public-source protocol tests. Only the HTTP boundary is simulated."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from predictor.nextgen import contracts, engines, expansion, forecasting, replay, settlement
from predictor.nextgen.common import Config, instant, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import Conflict, DataError, Feeds

NOW = datetime(2026, 12, 27, 8, 0, tzinfo=UTC)
DAY = timedelta(days=1)
GH = "tech:github:duckdb/duckdb"


@pytest.fixture
def db(tmp_path):
    ledger = Ledger(
        Config.model_construct(home=tmp_path, database_url=None, provider="none"), clock=lambda: NOW
    )
    assert not ledger.pg
    ledger.init()
    return ledger


def client(db, body):
    def serve(request):
        data = body(request) if callable(body) else body
        content = data if isinstance(data, bytes) else json.dumps(data).encode()
        return httpx.Response(200, content=content, headers={"Date": format_datetime(db.clock())})

    return Feeds(db, settings=object(), transport=httpx.MockTransport(serve))


def release(n, at=None, *, tag=None, **changes):
    tag = tag or f"v1.0.{n}"
    root = "https://api.github.com/repos/duckdb/duckdb"
    return (
        dict(
            id=n,
            url=f"{root}/releases/{n}",
            tag_name=tag,
            draft=False,
            prerelease=False,
            published_at=iso(at or NOW - (100 - n) * DAY),
            created_at="2018-02-01T00:00:00Z",
            zipball_url=f"{root}/zipball/{tag}",
            html_url=f"https://github.com/duckdb/duckdb/releases/tag/{tag}",
            body="untrusted notes and odds",
            author={"login": "ignored"},
        )
        | changes
    )


def test_public_releases_only_freeze_the_official_clock_and_retained_facts(db):
    records = [release(i) for i in range(1, 10)]
    records.extend(
        [
            release(10, draft=True, published_at=None),
            release(11, prerelease=True),
            release(12, tag="v1.0.12-rc.1"),
            release(13, tag="other/v1.2.3"),
            release(14, tag="v1.0.9", at=NOW - 91 * DAY),
        ]
    )
    feeds = client(db, records[::-1])
    feed = expansion.fetch(feeds, GH)
    assert len(feed.rows) == 9
    assert feed.last["at"] == "2026-09-27T08:00:00.000000Z"
    assert feed.last["version"] == "v1.0.9"
    assert feed.last["ids"] == [9, 14]
    saved = feeds.store.read(feed.ids[0], as_of=NOW, strict=True)
    assert json.loads(saved["content"]) == feed.rows
    assert "untrusted" not in saved["content"] and "ignored" not in saved["content"]
    p = expansion.propose(feed, now=NOW, days=14)
    assert p.rule.window_start == NOW + timedelta(minutes=1)
    assert p.rule.window_end == p.deadline == p.rule.window_start + 14 * DAY
    assert p.rule.measurement == "event" and p.rule.operator == "occurs"
    assert p.rule.subject == "duckdb/duckdb"
    assert p.rule.source == saved["url"]
    assert contracts.features(p.rule, feed, cutoff=NOW)["history"] == [1.0] * 8
    assert p.enroll(db, "benchmark") == p.enroll(db, "benchmark")


@pytest.mark.parametrize(
    "bad",
    [
        {"url": "https://api.github.com/repos/other/other/releases/1"},
        {"zipball_url": "https://example.org/archive"},
        {"prerelease": 0},
        {"draft": "false"},
        {"published_at": None},
        {"published_at": iso(NOW + DAY)},
        {"id": True},
        {"tag_name": None},
    ],
)
def test_an_invalid_release_cannot_become_a_negative(db, bad):
    with pytest.raises(DataError):
        expansion.fetch(client(db, [release(2), release(1, **bad)]), GH)


def test_missing_pages_and_republished_tags_fail_closed(db):
    head = [release(i) for i in range(1, 101)]
    with pytest.raises(Conflict):
        expansion.fetch(client(db, head), GH)
    with pytest.raises(Conflict):
        expansion.fetch(client(db, [release(1), release(2, tag="v1.0.1")]), GH)
    with pytest.raises(DataError):
        expansion.fetch(client(db, head), "tech:github:attacker/unknown")
    with pytest.raises(DataError):
        expansion.fetch(client(db, b"<html>oops</html>"), GH)


def test_earlier_pages_and_closed_open_boundaries(db):
    past = release(101, at=NOW - 101 * DAY)
    head = [release(i) for i in range(100, 0, -1)]

    def pages(req):
        return head if req.url.params.get("page", "1") == "1" else [past]

    feed = expansion.fetch(client(db, pages), GH)
    assert feed.coverage_start == NOW - 101 * DAY
    assert len(feed.rows) == 101
    proposal = expansion.propose(feed, now=NOW, days=7)
    rule = proposal.rule
    arms = engines.predict(**contracts.features(rule, feed, cutoff=NOW), cutoff_at=NOW)
    assert set(arms) == {"baseline", "specialist"}
    db.clock = lambda: rule.window_end + timedelta(minutes=10)
    with pytest.raises(DataError):
        expansion.reported(rule, feed, feed.evidence[0])
    recent = expansion.fetch(client(db, [past, release(102, at=rule.window_end)]), GH)
    with pytest.raises(DataError):
        expansion.reported(rule, recent, recent.evidence[0])
    db.clock = lambda: rule.window_end + DAY
    absence = expansion.fetch(client(db, [past, release(102, at=rule.window_end)]), GH)
    assert expansion.reported(rule, absence, absence.evidence[0]) == (
        False,
        rule.window_end,
        rule.window_end,
        None,
    )
    with pytest.raises(DataError):
        expansion.reported(rule, replace(absence, coverage_start=None), absence.evidence[0])
    yes = expansion.fetch(client(db, [past, release(103, at=rule.window_start)]), GH)
    assert expansion.reported(rule, yes, yes.evidence[0]) == (
        True,
        rule.window_start,
        rule.window_start,
        None,
    )
    with pytest.raises(Conflict):
        expansion.reported(rule, replace(yes, metric="other"), yes.evidence[0])
    with pytest.raises(ValueError):
        expansion.propose(yes, now=db.clock(), threshold=3)


FDA = "corporate:fda:pma"
FDIC = "corporate:fdic:mergers"


@pytest.fixture
def official(db):
    return lambda body: client(db, body)


def pma(number="P260014", decision="2026-12-02", **extra):
    return (
        dict(
            pma_number=number,
            supplement_number="",
            supplement_type="",
            decision_code="APPR",
            date_received="2026-03-23",
            decision_date=decision,
            ao_statement="untrusted",
        )
        | extra
    )


def fda(*records, updated="2026-12-14"):
    return {
        "meta": {
            "last_updated": updated,
            "results": {"total": len(records), "skip": 0, "limit": 1000},
        },
        "results": list(records),
    }


def merger(**extra):
    return (
        dict(
            CHANGECODE=223,
            REPORT_TYPE=223,
            CHANGECODE_DESC="Merger -Without Assistance",
            TRANSNUM=2026035301,
            ACQ_CERT=5304,
            OUT_CERT=18569,
            SUR_CERT=5304,
            ACQ_BRANCHES=12,
            PROCDATE="2026-12-18T00:00:00",
            EFFDATE="2026-12-04T00:00:00",
        )
        | extra
    )


def fdic(*records, updated="2026-12-25T11:26:15Z"):
    def respond(req):
        meta = {
            "total": len(records),
            "parameters": dict(req.url.params),
            "index": {"name": "history_20261225100007", "createTimestamp": updated},
        }
        return {"meta": meta, "data": [{"data": record} for record in records]}

    return respond


def test_original_approvals_group_by_decision_date_and_wait_for_database(official, db):
    feed = expansion.fetch(official(fda(pma(), pma("P260024"))), FDA)
    assert len(feed.rows) == 1
    assert feed.last["at"] == "2026-12-02T05:00:00.000000Z"
    assert feed.last["count"] == 2
    assert feed.last["ids"] == ["P260014", "P260024"]
    assert "untrusted" not in json.dumps(feed.rows)
    idea = expansion.propose(feed, now=NOW, days=14)
    rule = idea.rule
    assert rule.window_start == instant("2026-12-28T05:00:00Z")
    assert rule.window_end == instant("2027-01-11T05:00:00Z")
    db.clock = lambda: instant("2027-01-20T10:00:00Z")
    immature = expansion.fetch(official(fda(pma(), updated="2027-01-15")), FDA)
    with pytest.raises(DataError):
        expansion.reported(rule, immature, immature.evidence[0])
    db.clock = lambda: instant("2027-03-10T10:00:00Z")
    mature = expansion.fetch(official(fda(pma(), updated="2027-03-04")), FDA)
    assert expansion.reported(rule, mature, mature.evidence[0])[0] is False
    approved = expansion.fetch(
        official(fda(pma("P260033", "2027-01-10"), pma(), updated="2027-03-05")), FDA
    )
    when = instant("2027-01-10T05:00:00Z")
    assert expansion.reported(rule, approved, approved.evidence[0]) == (True, when, when, None)


@pytest.mark.parametrize(
    "extra",
    [
        {"supplement_number": "S001"},
        {"decision_code": "APWD"},
        {"pma_number": "not-a-PMA"},
        {"decision_date": "2026-12-15"},
        {"date_received": "2026-12-03"},
    ],
)
def test_fda_rejects_supplements_wrong_codes_and_dates(official, extra):
    with pytest.raises(DataError):
        expansion.fetch(official(fda(pma(**extra))), FDA)


def test_a_recent_http_date_cannot_rescue_an_incomplete_or_old_registry(official):
    truncated = fda(pma())
    truncated["meta"]["results"]["total"] = 2
    for bad in [
        truncated,
        fda(pma(), pma()),
        fda(pma(decision="2026-07-01"), updated="2026-08-01"),
    ]:
        with pytest.raises(DataError):
            expansion.fetch(official(bad), FDA)


def test_merger_uses_effective_date_not_processing_date_and_obeys_dst(official, db):
    initial = expansion.fetch(official(fdic(merger())), FDIC)
    assert initial.last["at"] == "2026-12-04T05:00:00.000000Z"
    assert initial.last["deals"] == [
        {
            "id": 2026035301,
            "out": 18569,
            "acquirer": 5304,
            "branches": 12,
            "processed": "2026-12-18",
        }
    ]

    rule = expansion.propose(initial, now=NOW, days=10).rule
    db.clock = lambda: instant("2027-01-13T12:00:00Z")
    sig = merger(
        TRANSNUM=2027000001,
        OUT_CERT=444,
        EFFDATE="2027-01-01T00:00:00",
        PROCDATE="2027-01-11T00:00:00",
    )
    current = expansion.fetch(official(fdic(sig, merger(), updated="2027-01-12T11:01:02Z")), FDIC)
    assert (
        expansion.reported(rule, current, current.evidence[0])[1:3]
        == (instant("2027-01-01T05:00:00Z"),) * 2
    )
    db.clock = lambda: instant("2027-03-09T12:00:00Z")
    ref = expansion.fetch(official(fdic(merger(), updated="2027-03-08T13:00:00Z")), FDIC)
    span = expansion.propose(ref, now=db.clock(), days=7).rule
    assert span.window_end - span.window_start == 7 * DAY - timedelta(hours=1)


@pytest.mark.parametrize(
    "extra",
    [
        {"CHANGECODE": 211},
        {"REPORT_TYPE": 224},
        {"ACQ_BRANCHES": 9},
        {"SUR_CERT": 42},
        {"OUT_CERT": 5304},
        {"TRANSNUM": False},
        {"PROCDATE": "2026-12-28T00:00:00"},
    ],
)
def test_invalid_mergers_cannot_certify_closure(official, extra):
    with pytest.raises(DataError):
        expansion.fetch(official(fdic(merger(**extra))), FDIC)


CRUDE = "supply:eia:crude"


def oil(period="2026-12-18", published="2026-12-23", clock="10:30 am", value=423309, mutate=None):
    stop = datetime.fromisoformat(period).date()
    series = [
        {
            "date": (stop - i * 7 * DAY).isoformat(),
            "value": float(value - i),
            "suppression_flag": None,
        }
        for i in reversed(range(110))
    ]
    body = {
        "metadata": {
            "source": "U.S. Energy Information Administration",
            "release_name": "Weekly Petroleum Status Report",
            "data_description": "Commercial Crude Oil Stocks (Excluding SPR)",
            "periodicity": "Weekly",
            "release_date": published,
            "release_time": clock,
            "time_period": {"start_date": series[0]["date"], "end_date": period},
        },
        "data": {
            "U.S.": {"sourcekey": "WCESTUS1", "units": "thousand barrels", "time_series": series}
        },
    }
    csv = "Release_Date,Date,Region,Sourcekey,Value,Suppression_Flag\r\n" + "".join(
        f"{published},{x['date']},U.S.,WCESTUS1,{x['value']},\r\n" for x in series
    )
    if mutate:
        mutate(body)
    return lambda req: csv.encode() if req.url.path.endswith(".csv") else body


def test_crude_crosscheck_weekly_features_and_current_week_only(db):
    feeds = client(db, oil())
    feed = expansion.fetch(feeds, CRUDE)
    assert feed.last["period"] == "2026-12-18" and feed.last["value"] == 423309
    assert len(feed.ids) == 2
    for doc_id in feed.ids:
        assert json.loads(feeds.store.read(doc_id, as_of=NOW, strict=True)["content"]) == feed.rows
    idea = expansion.propose(feed, now=NOW)
    rule = idea.rule
    assert rule.operator == "gt" and rule.threshold == 423309
    assert rule.period == "2026-12-25" and rule.measurement == "value"
    assert rule.window_end == instant("2026-12-30T15:30:00Z")
    assert idea.deadline == instant("2026-12-30T05:00:00Z")
    x = contracts.features(rule, feed, cutoff=NOW)
    assert x["season_steps"] == 52 and x["history"][-1] == 423309
    assert set(engines.predict(**x, cutoff_at=NOW)) == {"baseline", "specialist"}
    db.clock = lambda: instant("2026-12-30T17:00:00Z")
    fresh = expansion.fetch(client(db, oil("2026-12-25", "2026-12-30", value=419921)), CRUDE)
    assert expansion.reported(rule, fresh, fresh.evidence[0]) == (
        419921,
        rule.window_start,
        rule.window_end,
        None,
    )
    with pytest.raises(Conflict):
        expansion.reported(rule, replace(fresh, revised=True), fresh.evidence[0])
    db.clock = lambda: instant("2027-01-06T17:00:00Z")
    rolled = expansion.fetch(client(db, oil("2027-01-01", "2027-01-06")), CRUDE)
    with pytest.raises(DataError):
        expansion.reported(rule, rolled, rolled.evidence[0])


def test_eia_holiday_and_issue_cutoff(db):
    db.clock = lambda: instant("2027-01-14T18:00:00Z")
    feeds = client(db, oil("2027-01-08", "2027-01-13"))
    prior = expansion.fetch(feeds, CRUDE)
    p = expansion.propose(prior, now=db.clock(), operator="lt")
    assert p.rule.window_end == instant("2027-01-21T17:00:00Z")
    assert p.rule.threshold == 423309 and p.rule.operator == "lt"
    db.clock = lambda: p.deadline
    with pytest.raises(DataError, match="too late"):
        expansion.propose(expansion.fetch(feeds, CRUDE), now=db.clock())


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["data"]["U.S."].update(sourcekey="WCESTP51"),
        lambda b: b["data"]["U.S."].update(units="million barrels"),
        lambda b: b["data"]["U.S."]["time_series"].pop(2),
        lambda b: b["data"]["U.S."]["time_series"][-1].update(value=423310.0),
        lambda b: b["data"]["U.S."]["time_series"][-1].update(value=True),
        lambda b: b["data"]["U.S."]["time_series"][-1].update(suppression_flag="--"),
        lambda b: b["metadata"].update(release_date="2026-12-29"),
        lambda b: b["metadata"]["time_period"].update(end_date="2026-12-25"),
    ],
)
def test_eia_rejects_wrong_units_missing_weeks_and_inconsistent_files(db, mutate):
    with pytest.raises(DataError):
        expansion.fetch(client(db, oil(mutate=mutate)), CRUDE)
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM evidence") == 0


def test_replay_hides_future_releases_and_never_registers_questions(db):
    month = instant("2026-01-01T00:00:00Z")
    past = [release(i, at=month - ((14 - i) * 21 + 1) * DAY) for i in range(1, 15)]
    feeds = client(db, past)
    archive = expansion.fetch(feeds, GH)
    base = list(expansion.replay(archive, start=month))
    assert base and base[0]["resolution"]["outcome"] == 0
    assert replay.summarize(base)["paired"] > 0
    opening = instant(base[0]["rule"]["window_start"])
    later = expansion.fetch(client(db, [*past, release(20, at=opening + DAY)]), GH)
    amended = next(expansion.replay(later, start=month))
    assert amended["resolution"]["outcome"] == 1
    for field in ("sample_id", "history_sha256", "features_sha256", "arms", "rule"):
        assert amended[field] == base[0][field]
    assert amended["cohort"] == "replay" and amended["production_eligible"] is False
    assert amended["rule"]["version"] == "retrieved_snapshot"
    assert amended["archive_fetched_at"] == iso(NOW)
    assert instant(amended["last_input_at"]) <= instant(amended["cutoff_at"]) < opening
    assert not list(expansion.replay(later, start=NOW))
    with db.tx() as t:
        assert (
            t.scalar("SELECT count(*) FROM questions")
            == t.scalar("SELECT count(*) FROM forecasts")
            == 0
        )


def test_replay_rejects_modified_and_untrusted_facts(db):
    feed = expansion.fetch(client(db, [release(i) for i in range(1, 15)]), GH)
    for altered in [
        replace(feed, rows=feed.rows[:-1]),
        replace(feed, evidence=[]),
        replace(feed, evidence=[dict(feed.evidence[0], isolation="screened")]),
        replace(feed, source="https://other.example.org/"),
    ]:
        with pytest.raises(DataError):
            list(expansion.replay(altered))


def test_replay_uses_processing_lag_and_holds_back_immature_registry_windows(official):
    first = merger(
        TRANSNUM=1, OUT_CERT=111, EFFDATE="2025-05-10T00:00:00", PROCDATE="2025-05-15T00:00:00"
    )
    delayed = merger(
        TRANSNUM=2, OUT_CERT=222, EFFDATE="2025-06-01T00:00:00", PROCDATE="2026-06-30T00:00:00"
    )
    feed = expansion.fetch(official(fdic(merger(), delayed, first)), FDIC)
    samples = list(expansion.replay(feed, start=instant("2026-01-01T00:00:00Z")))
    assert samples[0]["last_input_at"] == "2025-05-10T04:00:00.000000Z"
    assert samples[0]["refusal"] and not samples[0]["arms"]
    assert samples[-1]["resolution"]["status"] == "pending"
    assert any(row["last_input_at"] == "2025-06-01T04:00:00.000000Z" for row in samples)


def test_weekly_replay_does_not_label_a_revised_archive_as_an_initial_release(db):
    feed = expansion.fetch(client(db, oil()), CRUDE)
    before = list(expansion.replay(feed))
    assert before and before[0]["arms"]
    for sample in before:
        assert sample["rule"]["measurement"] == "value"
        assert sample["rule"]["revision_policy"] == "exact"
        assert sample["rule"]["version"] == "retrieved_snapshot"
        assert sample["resolution"]["outcome"] == 1
        assert sample["production_eligible"] is False
    sample = before[-1]
    assert sample["rule"]["period"] == "2026-12-18"
    assert sample["rule"]["threshold"] == "423308"
    assert sample["resolution"]["observation"]["value"] == "423309"


def test_only_immature_empty_registry_results_are_incomparable(official, db):
    seed = expansion.fetch(official(fda(pma())), FDA)
    rule = expansion.propose(seed, now=NOW, days=14).rule
    db.clock = lambda: instant("2027-01-21T07:00:00Z")
    early = expansion.fetch(official(fda(pma(), updated="2027-01-14")), FDA)
    assert not expansion.comparable_snapshot(rule, early.rows)
    known = expansion.fetch(official(fda(pma(decision="2027-01-01"), updated="2027-01-14")), FDA)
    assert expansion.comparable_snapshot(rule, known.rows)
    db.clock = lambda: instant("2027-03-01T07:00:00Z")
    mature = expansion.fetch(official(fda(pma(), updated="2027-02-25")), FDA)
    assert expansion.comparable_snapshot(rule, mature.rows)


def test_wrong_instrument_cannot_borrow_a_valid_snapshot(db):
    current = expansion.fetch(client(db, [release(1), release(2)]), GH)
    for changed in (
        replace(current, adapter="tech:github:rust-lang/rust"),
        replace(current, unit="USD"),
        replace(current, source="https://example.org/"),
    ):
        with pytest.raises(DataError):
            expansion.propose(changed, now=NOW)
        with pytest.raises(DataError):
            list(expansion.replay(changed))


def test_crude_has_no_proof_of_the_first_vintage_and_checks_revision_flags(db):
    feed = expansion.fetch(client(db, oil()), CRUDE)
    rule = expansion.propose(feed, now=NOW).rule
    assert (rule.measurement, rule.revision_policy, rule.version) == (
        "value",
        "exact",
        "wpsr_current_week",
    )
    with pytest.raises(ValueError):
        expansion.propose(feed, now=NOW, measurement="first_release")
    with pytest.raises(Conflict):
        expansion.fetch(
            client(db, oil(mutate=lambda b: b["metadata"].update(revision_flag=True))), CRUDE
        )


def test_github_separates_deadline_miss_from_later_observed_delivery(db):
    first = release(1)
    seed = expansion.fetch(client(db, [first]), GH)
    rule = expansion.propose(seed, now=NOW, days=14).rule
    with pytest.raises(DataError):
        expansion.delivery_timing(rule, seed)
    db.clock = lambda: rule.window_end + 10 * DAY
    missing = expansion.fetch(client(db, [first]), GH)
    open_end = expansion.delivery_timing(rule, missing)
    assert open_end["status"] == "not_yet_observed" and open_end["delay_seconds"] is None
    late = expansion.fetch(client(db, [first, release(2, at=rule.window_end + 2 * DAY)]), GH)
    timing = expansion.delivery_timing(rule, late)
    assert timing["status"] == "late" and timing["delay_seconds"] == 172800
    assert timing["version"] == "v1.0.2" and timing["ids"] == [2]
    assert expansion.reported(rule, late, late.evidence[0])[0] is False
    at_end = expansion.fetch(client(db, [first, release(3, at=rule.window_end)]), GH)
    assert expansion.delivery_timing(rule, at_end)["status"] == "late"
    on_time = expansion.fetch(client(db, [first, release(4, at=rule.window_start)]), GH)
    assert expansion.delivery_timing(rule, on_time)["status"] == "on_time"


@pytest.mark.parametrize(("name", "outcome"), [(GH, 0), (GH, 1), (FDA, 1), (FDIC, 1), (CRUDE, 1)])
def test_statistical_issue_authenticated_observation_and_idempotent_settlement(
    db, official, name, outcome
):
    from types import SimpleNamespace

    if name == GH:
        history = [release(i, at=NOW - (10 - i) * 20 * DAY) for i in range(1, 11)]
        before = history
        after = history + ([release(11, at=NOW + 3 * DAY)] if outcome else [])
    elif name == FDA:
        records = [pma(f"P26{i:04d}", decision=f"2026-{i:02d}-01") for i in range(4, 13)]
        before = fda(*records)
        after = fda(pma("P260091", "2027-01-05"), *records, updated="2027-01-15")
    elif name == FDIC:
        deals = [
            merger(
                TRANSNUM=1000 + i,
                OUT_CERT=100 + i,
                EFFDATE=f"2026-{i:02d}-01T00:00:00",
                PROCDATE=f"2026-{i:02d}-03T00:00:00",
            )
            for i in range(3, 13)
        ]
        before = fdic(*deals)
        after = fdic(
            merger(EFFDATE="2027-01-04T00:00:00", PROCDATE="2027-01-07T00:00:00"),
            *deals,
            updated="2027-01-14T16:00:00Z",
        )
    else:
        before = oil()
        after = oil("2026-12-25", "2026-12-30", value=423310)
    feeds = official(before)
    seed = feeds.fetch(name)
    p = contracts.propose(seed, now=db.clock(), **expansion.PANEL[name])
    qid = p.enroll(db, "benchmark")
    issued = forecasting.issue(
        db, qid, feeds=feeds, feed=seed, client=SimpleNamespace(enabled=False, calls=[])
    )
    assert (
        issued["strict_blind"] and {"baseline", "specialist", "official"} <= issued["arms"].keys()
    )
    assert settlement.settle(db, qid, feeds=feeds)["status"] == "pending"
    db.clock = lambda: p.rule.window_end + (DAY if name == CRUDE else 7 * DAY)
    later = official(after)
    result = settlement.settle(db, qid, feeds=later)
    assert result["status"] == "verified" and result["outcome"] == outcome
    assert result["scored"] == len(issued["arms"])
    assert settlement.settle(db, qid, feeds=later)["reused"]
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM resolutions") == 1
        assert t.scalar("SELECT count(*) FROM scores") == len(issued["arms"])
        assert t.scalar("SELECT count(*) FROM forecasts WHERE cost_micro>0") == 0


def test_registry_features_exclude_immature_days_and_keep_full_horizon(official, db):
    # Index dated Nov 15, so only 14-day windows ending by Oct 1 are mature.
    records = [pma(f"P26{i:04d}", decision=f"2026-{i:02d}-01") for i in range(4, 10)]
    feed = expansion.fetch(
        official(fda(pma(decision="2026-11-14"), *records, updated="2026-11-15")), FDA
    )
    rule = expansion.propose(feed, now=NOW, days=14).rule
    x = expansion.registry_features(rule, feed, cutoff=NOW)
    assert x["age_steps"] == 0 and x["horizon_steps"] == 14
    assert set(x["statuses"]) == {"event", "censored"}
    assert all((v < 14) == (s == "event") for v, s in zip(x["history"], x["statuses"], strict=True))
    assert set(engines.predict(**x, cutoff_at=NOW)) == {"baseline", "specialist"}
    examples = expansion.registry_examples(feed, rule, x)
    assert examples["hit_count"] == x["statuses"].count("event")
    assert examples["miss_count"] == x["statuses"].count("censored")
    assert all(
        item["end"] <= "2026-10-01" for item in examples["hit_examples"] + examples["miss_examples"]
    )
    db.clock = lambda: NOW + 10 * DAY
    later = expansion.fetch(
        official(fda(pma(decision="2026-10-14"), *records, updated="2026-11-15")), FDA
    )
    assert expansion.registry_features(rule, later, cutoff=db.clock()) == x
    with pytest.raises(DataError):
        expansion.registry_features(rule, feed, cutoff=db.clock())
    hit = expansion.fetch(
        official(fda(pma(decision="2027-01-02"), *records, updated="2027-01-05")), FDA
    )
    with pytest.raises(DataError):
        expansion.registry_features(rule, hit, cutoff=db.clock())


def test_registry_intervals_are_civil_dates_across_dst(official, db):
    db.clock = lambda: instant("2027-03-09T13:00:00Z")
    deals = [
        merger(
            TRANSNUM=100 + i,
            OUT_CERT=500 + i,
            EFFDATE=f"2026-{i:02d}-01T00:00:00",
            PROCDATE=f"2026-{i:02d}-03T00:00:00",
        )
        for i in range(1, 13)
    ]
    feed = expansion.fetch(official(fdic(*deals, updated="2027-03-08T11:00:00Z")), FDIC)
    rule = expansion.propose(feed, now=db.clock(), days=7).rule
    x = expansion.registry_features(rule, feed, cutoff=db.clock())
    assert x["horizon_steps"] == 7 and x["age_steps"] == 0
    assert x["statuses"].count("event") > 5
    assert all(t == 7 or t % 1 == 0.5 for t in x["history"])


def test_actual_settlement_distinguishes_late_indexing_from_a_withdrawal(official, db):
    seed = official(fda(pma())).fetch(FDA)
    p = contracts.propose(seed, now=NOW, days=14)
    qid = p.enroll(db, "benchmark")
    db.clock = lambda: instant("2027-01-15T12:00:00Z")
    immature = official(fda(pma(), updated="2027-01-13"))
    assert settlement.settle(db, qid, feeds=immature)["status"] == "pending"
    db.clock = lambda: instant("2027-02-18T12:00:00Z")
    populated = official(fda(pma("P260077", "2027-01-06"), pma(), updated="2027-02-15"))
    result = settlement.settle(db, qid, feeds=populated)
    assert (result["status"], result["outcome"]) == ("verified", 1)


def test_a_seen_approval_must_not_disappear_into_a_negative(official, db):
    seed = official(fda(pma())).fetch(FDA)
    p = contracts.propose(seed, now=NOW, days=14)
    qid = p.enroll(db, "benchmark")
    db.clock = lambda: instant("2027-01-15T12:00:00Z")
    official(fda(pma("P260077", "2027-01-06"), pma(), updated="2027-01-14")).fetch(FDA)
    db.clock = lambda: instant("2027-03-15T12:00:00Z")
    withdrawn = official(fda(pma(), updated="2027-03-11"))
    result = settlement.settle(db, qid, feeds=withdrawn)
    assert result["status"] == "review" and result["outcome"] is None


def test_outdated_and_moving_release_pages_do_not_establish_coverage(db):
    def stale(request):
        return httpx.Response(200, json=[release(1)], headers={"Date": format_datetime(NOW - DAY)})

    with pytest.raises(DataError):
        Feeds(db, settings=object(), transport=httpx.MockTransport(stale)).fetch(GH)
    first = [release(i) for i in range(1, 101)]
    pages = iter([first, [], [dict(first[0], prerelease=True), *first[1:]]])
    with pytest.raises(Conflict):
        client(db, lambda req: next(pages)).fetch(GH)


def test_merged_panel_uses_real_extension_contracts_and_mature_research_windows(db, official):
    from predictor.nextgen import discovery, events, research

    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    db.clock = lambda: NOW + DAY
    records = [pma(f"P26{i:04d}", decision=f"2026-{i:02d}-01") for i in range(4, 13)]
    for name, body in [
        (GH, [release(i) for i in range(1, 6)]),
        (FDA, fda(*records)),
        (FDIC, fdic(merger())),
        (CRUDE, oil()),
    ]:
        feeds = official(body)
        registered = discovery.panel_one(db, name, feeds=feeds)
        qid = registered["question_id"]
        assert discovery.panel_one(db, name, feeds=feeds)["question_id"] == qid
        q, rule, params = events.question(db, qid)
        assert params["panel"] == events.PANEL_PLAN["selection"]
        assert q["adapter"] == name and q["cohort"] == "benchmark"
        if name in (FDA, FDIC):
            feed = feeds.fetch(name)
            x = contracts.features(rule, feed, cutoff=db.clock())
            assert x["age_steps"] == 0 and x["horizon_steps"] == 14
            assert "statuses" in x
            examples = research.counterexamples(feed, rule, x)
            assert examples["miss_count"] + examples["hit_count"] == len(x["history"])
            assert all("10-Q" not in peer and "10-K" not in peer for peer in research.choices(feed))


def test_extra_github_pages_are_traceable_to_the_official_requests(db):
    first = [release(i) for i in range(1, 101)]
    feeds = client(
        db,
        lambda req: first if req.url.params["page"] == "1" else [release(101, at=NOW - 110 * DAY)],
    )
    feed = feeds.fetch(GH)
    with db.tx() as t:
        sources = t.all(
            "SELECT target_url FROM citations WHERE evidence_id=? AND relation='cites'",
            [feed.ids[0]],
        )
    assert sources == [
        {"target_url": "https://api.github.com/repos/duckdb/duckdb/releases?per_page=100&page=2"}
    ]


def test_registry_windows_crossing_the_holdout_remain_separate(official):
    years = [
        pma(f"P{i:06d}", decision=f"{i}-01-15", date_received=f"{i - 1}-08-01")
        for i in range(2018, 2026)
    ]
    feed = official(fda(*years)).fetch(FDA)
    series = list(
        expansion.replay(
            feed, start=instant("2023-10-01T00:00:00Z"), end=instant("2024-02-01T00:00:00Z")
        )
    )
    late = [s for s in series if "2023-12-01" < s["rule"]["window_end"] < "2024-01-01"]
    assert late and all(s["stage"] == "boundary" for s in late)
    assert {s["stage"] for s in series} == {"early", "boundary", "holdout"}


def test_frozen_subject_and_actual_coverage_cannot_be_substituted(db):
    feed = client(db, [release(1), release(2)]).fetch(GH)
    switched = replace(feed, entity=replace(feed.entity, external_id="rust-lang/rust"))
    with pytest.raises(Conflict):
        expansion.propose(switched, now=NOW)
    with pytest.raises(Conflict):
        list(expansion.replay(switched))
    with pytest.raises(DataError):
        list(expansion.replay(replace(feed, coverage_start=NOW - 500 * DAY)))


def test_untraceable_snapshot_cannot_create_a_live_contract(db):
    feed = client(db, [release(1), release(2)]).fetch(GH)
    with pytest.raises(DataError):
        expansion.propose(replace(feed, evidence=[]), now=NOW)
    with pytest.raises(DataError):
        expansion.propose(replace(feed, rows=feed.rows[:-1]), now=NOW)
