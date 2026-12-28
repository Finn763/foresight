"""Synthetic HTTP and isolated SQLite. No settings file, forecasts or live sources."""

import json
import logging
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import calendar_crosscheck as cc
from predictor.nextgen import calendars, events
from predictor.nextgen.common import Config, dumps, instant, iso, key
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import EvidenceStore
from predictor.nextgen.rules import Rule
from predictor.nextgen.sources import FRED, Feeds, _day

NOW = instant("2026-12-27T11:00Z")
PERIOD = "2026-12-01"
JAN = "2027-01-08"
CPI = "2027-01-13"
MINUTE = timedelta(minutes=1)
TOKEN = "fixture-credential-do-not-log"
IDS = {"UNRATE": 50, "PAYEMS": 50, "CPIAUCSL": 10}


class Isolated(Config):
    def dsn(self):
        return None


def test_scheduled_review_pins_conflict_without_rewriting_questions_or_scoring(tmp_path):
    from predictor.nextgen import forecasting, jobs, operations

    ledger = Ledger(
        Isolated.model_construct(home=tmp_path, provider="none", model_enabled=False),
        clock=lambda: NOW,
    )
    ledger.init()
    qid = register(ledger)
    q, rule, _ = events.question(ledger, qid)
    source = Fred(ledger)
    report = cc.reconcile(ledger, feeds=source.feeds)
    assert report["alerts"] == report["new_holds"] == 0 and report["unknown"] == 1
    source.days[50].append("2027-01-06")
    source.initial["UNRATE"][PERIOD] = ("2027-01-06", "4.0")
    ledger.clock = lambda: instant("2027-01-06T20:00:00Z")
    report = cc.reconcile(ledger, feeds=source.feeds)
    assert report["alerts"] == report["new_holds"] == report["mismatches"] == 1
    assert events.question(ledger, qid)[1] == rule
    assert cc.reconcile(ledger, feeds=source.feeds)["alerts"] == 0
    operations.schedule(ledger, new=False)
    with ledger.tx() as t:
        assert events.calendar_change(t, q, iso(NOW)) is None
        assert events.calendar_change(t, q, ledger.now(), historical=True)["reason"] == "earlier"
        assert t.scalar("SELECT count(*) FROM jobs WHERE kind='calendar_check'") == 1
        assert not t.scalar("SELECT count(*) FROM jobs WHERE kind IN ('research','refresh')")
        assert not t.scalar("SELECT count(*) FROM resolutions")
        assert not t.scalar("SELECT count(*) FROM scores")
        with pytest.raises(ValueError, match="暂停签发"):
            forecasting._check_open(t, q, ledger.now())
    assert jobs.progress(ledger)["details"]["calendar_holds"] == 1


@pytest.fixture
def db(tmp_path):
    cfg = Isolated.model_construct(
        home=tmp_path,
        model_enabled=False,
        provider="none",
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(cfg, clock=lambda: NOW)
    assert not ledger.pg and ledger.init()
    yield ledger
    counts = ledger.integrity()
    for table in ("forecasts", "scores", "model_calls", "expenses", "signals", "alerts", "jobs"):
        assert not counts[table]


def register(db, metric="UNRATE", day=JAN, period=PERIOD, at=None, *, source_series=None):
    at = at or _day(day, 8, 30)
    series = {"PAYEMS_CHANGE": "PAYEMS", "CPI_MOM": "CPIAUCSL"}.get(metric, metric)
    rule = Rule(
        subject=metric,
        metric=metric,
        period=period,
        measurement="first_release",
        claim="是否高于阈值？",
        operator="gt",
        threshold=1,
        unit="单位",
        window_start=_day(period),
        window_end=at,
        source=FRED + "?series_id=" + (source_series or series),
        exceptions=("改期复核",),
    )
    with db.tx(write=True) as t:
        event = events.event(
            t,
            db.now(),
            entity=events.Identity("fred", metric, metric),
            subject_key=period,
            domain="macro",
            title=metric,
            summary="初值",
            topics=[],
        )
        return events.register(
            db,
            event,
            rule,
            deadline=_day(day),
            adapter="macro:" + metric,
            cohort="user",
            params={"calendar": calendars.SOURCES[metric]},
            tx=t,
        )


class Fred:
    def __init__(self, db):
        self.db = db
        self.days = {50: ["2026-12-04"], 10: ["2026-12-10"]}
        self.initial = {s: {"2026-11-01": (self.days[r][0], "2")} for s, r in IDS.items()}
        self.calls = []
        self.change = lambda endpoint, target, body: None
        self.feeds = Feeds(
            db,
            transport=httpx.MockTransport(self.respond),
            settings=Settings.model_construct(fred_api_key=TOKEN),
        )

    def respond(self, request):
        assert request.url.host == "api.stlouisfed.org" and request.url.scheme == "https"
        params = request.url.params
        assert params["api_key"] == TOKEN
        path = request.url.path.removeprefix("/fred/")
        body = {k: params[k] for k in ("realtime_start", "realtime_end")}
        if path == "series/release":
            target = params["series_id"]
            release = IDS[target]
            name = "Employment Situation" if release == 50 else "Consumer Price Index"
            body["releases"] = [
                dict(**body, name=name, id=release, press_release=True, notes=TOKEN)
            ]
        else:
            if path == "release/dates":
                target = int(params["release_id"])
                assert params["include_release_dates_with_no_data"] == "true"
                assert params["realtime_end"] == "9999-12-31"
                field = "release_dates"
                rows = [dict(release_id=target, date=d) for d in self.days[target]]
            else:
                assert path == "series/observations" and params["output_type"] == "4"
                target = params["series_id"]
                field = "observations"
                rows = [
                    dict(date=p, realtime_start=v, realtime_end=body["realtime_end"], value=value)
                    for p, (v, value) in self.initial[target].items()
                ]
                body.update(
                    output_type=4,
                    units="lin",
                    file_type="json",
                    observation_start=params["observation_start"],
                )
            body.update(count=len(rows), offset=0, sort_order="asc")
            body[field] = rows
        self.calls.append((path, target))
        result = self.change(path, target, body)
        return result if result is not None else httpx.Response(200, json=body)

    def refresh(self, at=NOW):
        self.db.clock = lambda: at
        return cc.refresh(self.db, feeds=self.feeds)


@pytest.fixture
def fred(db):
    return Fred(db)


def test_403_is_unchanged_future_unknown_and_evidence_rereadable(db, fred, caplog):
    reference_id = calendars.install_reference(db)
    with db.tx(write=True) as t:
        for url in (calendars.EMPLOYMENT, calendars.CPI):
            t.insert(
                "artifacts",
                id=key("cal", url) + ".000000000001",
                kind="calendar_v2",
                created_at=db.now(),
                detail=dumps(dict(url=url, error="HTTP 403", http_status=403)),
            )
    qids = [
        register(db, m, CPI if m.startswith("CPI") else JAN)
        for m in ("UNRATE", "PAYEMS", "PAYEMS_CHANGE", "CPIAUCSL", "CPI_MOM")
    ]
    register(db, "DFEDTARU", "2027-01-27")
    before = [events.question(db, qid) for qid in qids]
    counts = db.integrity()
    initial = cc.status(db)
    assert initial["checked_at"] is None and initial["errors"] == 3
    assert initial["unknown"] == 5 and not fred.calls and counts == db.integrity()
    with caplog.at_level(logging.INFO, logger="httpx"):
        report = fred.refresh()
    assert TOKEN not in caplog.text and "series_id=" not in caplog.text
    assert len(fred.calls) == 8 and fred.calls.count(("release/dates", 50)) == 1
    assert report["reference_id"] == reference_id and report["precision"] == "date"
    assert report["reference_summary"] == dict(
        entries=24, checks=36, unknown=36, mismatches=0, review=0
    )
    assert report["errors"] == report["mismatches"] == 0
    assert report["unknown"] == 5 and set(report["questions"]) == set(qids)
    assert not report["review_questions"]
    for series, src in report["sources"].items():
        assert src["bls_http_status"] == 403
        assert src["observed_release_id"] == IDS[series] and not src["future_dates"]
        assert src["latest_date"] == fred.days[IDS[series]][0]
        assert len(report["reference"][series]) == 12
        assert all(
            row["match"] is None and row["reason"] == "unlisted"
            for row in report["reference"][series].values()
        )
        doc = EvidenceStore(db).read(src["evidence_id"], as_of=NOW, strict=True)
        facts = json.loads(doc["content"])
        assert facts["dates"] == fred.days[IDS[series]]
        assert facts["initial"] == {"2026-11-01": src["latest_date"]}
        assert "value" not in facts and TOKEN not in dumps(doc) and "?" not in dumps(doc)
    assert report["reference"]["UNRATE"]["2027-03-01"]["scheduled_at"] == iso("2027-04-02T12:30Z")
    assert TOKEN not in dumps(report) and "?" not in dumps(report)
    after = db.integrity()
    assert cc.status(db) == report and len(fred.calls) == 8
    assert fred.refresh() == report and after == db.integrity()
    assert before == [events.question(db, qid) for qid in qids]
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM artifacts WHERE kind='calendar_v2'") == 2
        assert t.scalar("SELECT COUNT(*) FROM artifacts WHERE kind='calendar_reference'") == 1
        assert not t.scalar("SELECT COUNT(*) FROM artifacts WHERE kind='calendar_review'")
        assert calendars.for_enrollment(t, "UNRATE", PERIOD, NOW)[1:] == (reference_id, True)
    assert {k for k in counts if counts[k] != after[k]} == {
        "artifacts",
        "evidence",
        "checks",
        "citations",
    }


@pytest.mark.parametrize(
    ("dates", "reason", "review"),
    [
        ([], "unlisted", False),
        ([JAN], "listed_only", False),
        (["2027-01-07"], "other_dates", True),
        ([JAN, "2027-01-11"], "other_dates", True),
    ],
)
def test_future_listings_are_only_candidates(db, fred, dates, reason, review):
    fred.days[50].extend(dates)
    fred.refresh()
    q = register(db)
    row = cc.status(db)["questions"][q]
    assert row["reason"] == reason and row["review"] is review
    assert row["candidate_dates"] == dates and row["actual_date"] is row["match"] is None


def test_registered_dates_against_period_specific_initials_even_after_deadline(db, fred):
    reference = calendars.install_reference(db)
    early = register(db, "PAYEMS_CHANGE")
    late = register(db, "CPI_MOM", CPI)
    same = register(db)
    shifted = register(db, "PAYEMS", "2027-01-07")
    before = [events.question(db, q) for q in (early, late, same, shifted)]
    fred.days[50].extend(["2027-01-07", JAN])
    fred.days[10].extend([CPI, "2027-02-02"])
    fred.initial["UNRATE"][PERIOD] = (JAN, "4.0")
    fred.initial["PAYEMS"][PERIOD] = ("2027-01-07", "100000")
    fred.initial["CPIAUCSL"][PERIOD] = ("2027-02-02", "321.12")
    report = fred.refresh(instant("2027-02-03T14:00Z"))
    assert report["reference_id"] == reference
    rows = report["questions"]
    assert rows[early]["reason"] == "earlier" and rows[early]["actual_date"] == "2027-01-07"
    assert rows[late]["reason"] == "later" and rows[late]["actual_date"] == "2027-02-02"
    assert rows[same]["match"] is None and rows[same]["reason"] == "employment_conflict"
    assert rows[same]["peer_vintage"] == "2027-01-07"
    assert rows[shifted]["reference_conflict"] and rows[shifted]["expected_date"] == "2027-01-07"
    assert report["mismatches"] == 2 and report["unknown"] == 2
    assert set(report["review_questions"]) == {early, late, same, shifted}
    assert before == [events.question(db, q) for q in (early, late, same, shifted)]
    assert cc.status(db) == report


@pytest.mark.parametrize(
    ("day", "value", "listed", "reason"),
    [
        (JAN, ".", True, "due_unverified"),
        (JAN, None, False, "due_unverified"),
        (JAN, "4.0", False, "unconfirmed_vintage"),
        ("2027-01-07", "4.0", False, "unconfirmed_vintage"),
    ],
)
def test_no_match_from_one_side_or_empty_observation(db, fred, day, value, listed, reason):
    q = register(db)
    fred.initial["UNRATE"][PERIOD] = (day, value)
    if listed:
        fred.days[50].append(JAN)
    report = fred.refresh(_day(JAN, 9))
    row = report["questions"][q]
    assert row["match"] is row["actual_date"] is None
    assert row["reason"] == reason and row["review"] and report["unknown"] == 1


def test_early_visibility_and_as_of_read_do_not_turn_into_proof_with_age(db, fred):
    q = register(db)
    fred.days[50].append(JAN)
    fred.initial["UNRATE"][PERIOD] = (JAN, "4.0")
    at = _day(JAN, 8, 30)
    old = fred.refresh(at - MINUTE)
    assert old["questions"][q]["reason"] == "early_visibility"
    db.clock = lambda: at + MINUTE
    assert cc.status(db)["questions"][q]["match"] is None
    latest = fred.refresh(at + MINUTE)
    assert latest["questions"][q]["reason"] == "early_visibility"
    assert latest["sources"]["UNRATE"]["first_seen_at"] == iso(at - MINUTE)
    assert latest["questions"][q]["evidence_id"] == old["questions"][q]["evidence_id"]
    fred.days[50].append("2027-02-05")
    revised = fred.refresh(at + 2 * MINUTE)
    assert revised["questions"][q]["reason"] == "early_visibility"
    db.clock = lambda: at - MINUTE
    assert cc.status(db) == old
    db.clock = lambda: at + cc.MAX_AGE + 3 * MINUTE
    stale = cc.status(db)["questions"][q]
    assert stale["match"] is None and stale["reason"] == "stale" and stale["review"]


def test_listing_disappears_across_a_failed_check_and_is_not_marked_cancelled(db, fred):
    q = register(db)
    fred.days[50].append(JAN)
    first = fred.refresh()["questions"][q]
    fred.change = lambda *args: httpx.Response(403, text=TOKEN)
    failed = fred.refresh(NOW + MINUTE)
    assert failed["errors"] == 3 and len(fred.calls) == 9
    assert failed["questions"][q]["reason"] == "http_error"
    assert failed["questions"][q]["evidence_id"] is None
    assert failed["sources"]["UNRATE"]["http_status"] == 403
    assert failed["sources"]["PAYEMS"]["stage"] == "skipped"
    fred.change = lambda *args: None
    fred.days[50] = ["2026-12-04"]
    for minute in (2, 3):
        row = fred.refresh(NOW + minute * MINUTE)["questions"][q]
        assert row["match"] is None and row["review"] and row["reason"] == "listing_removed"
        assert row["previous_evidence_id"] == first["evidence_id"] != row["evidence_id"]
    old = EvidenceStore(db).read(first["evidence_id"], as_of=NOW, strict=True)
    assert JAN in json.loads(old["content"])["dates"]
    fred.days[50].append(JAN)
    assert fred.refresh(NOW + 4 * MINUTE)["questions"][q]["reason"] == "listed_only"


def test_previous_corroborated_vintage_cannot_silently_turn_into_match(db, fred):
    q = register(db, "CPIAUCSL", CPI)
    fred.days[10].extend(["2027-01-12", CPI])
    fred.initial["CPIAUCSL"][PERIOD] = ("2027-01-12", "320.01")
    at = _day(CPI, 9)
    old = fred.refresh(at)["questions"][q]
    assert old["reason"] == "earlier"
    fred.initial["CPIAUCSL"][PERIOD] = (CPI, "320.01")
    row = fred.refresh(at + MINUTE)["questions"][q]
    assert row["reason"] == "vintage_changed" and row["match"] is None and row["review"]
    assert row["previous_evidence_id"] == old["evidence_id"]


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_id",
        "wrong_name",
        "duplicate_identity",
        "wrong_release",
        "duplicate_dates",
        "bad_date",
        "truncated",
        "wrong_output",
        "future_vintage",
        "duplicate_period",
        "bad_value",
    ],
)
def test_invalid_or_incomplete_official_responses_are_isolated(db, fred, fault):
    q = register(db, "CPI_MOM", CPI)
    fred.days[10].append(CPI)
    fred.initial["CPIAUCSL"][PERIOD] = (CPI, "320.01")

    def change(path, target, body):
        if target not in ("CPIAUCSL", 10):
            return
        if path == "series/release":
            if fault == "wrong_id":
                body["releases"][0]["id"] = 50
            if fault == "wrong_name":
                body["releases"][0]["name"] = TOKEN
            if fault == "duplicate_identity":
                body["releases"] *= 2
        elif path == "release/dates":
            if fault == "wrong_release":
                body["release_dates"][0]["release_id"] = 50
            if fault == "duplicate_dates":
                body["release_dates"][0]["date"] = CPI
            if fault == "bad_date":
                body["release_dates"][0]["date"] = "2026-12-32"
            if fault == "truncated":
                body["count"] += 1
        else:
            if fault == "wrong_output":
                body["output_type"] = 1
            if fault == "future_vintage":
                body["observations"][-1]["realtime_start"] = "2027-01-14"
            if fault == "duplicate_period":
                body["observations"][-1]["date"] = "2026-11-01"
            if fault == "bad_value":
                body["observations"][-1]["value"] = TOKEN

    fred.change = change
    report = fred.refresh(_day(CPI, 9))
    row = report["questions"][q]
    assert report["errors"] == 1 and not report["sources"]["UNRATE"]["error"]
    assert row["review"] and row["match"] is None and row["actual_date"] is None
    assert row["reason"] == (
        "identity_mismatch" if fault in ("wrong_id", "wrong_name") else "invalid_response"
    )
    assert TOKEN not in dumps(report)
    with db.tx() as t:
        assert TOKEN not in dumps(t.all("SELECT * FROM artifacts"))
        for doc in t.all("SELECT * FROM evidence"):
            assert TOKEN not in dumps(doc) + EvidenceStore(db).body(doc)


def test_no_network_without_authorization_or_offline_and_no_reuse_of_success(db, fred, monkeypatch):
    q = register(db)
    fred.days[50].append(JAN)
    fred.initial["UNRATE"][PERIOD] = (JAN, "4")
    assert fred.refresh(_day(JAN, 9))["questions"][q]["match"] is True
    fred.feeds.settings = Settings.model_construct(fred_api_key="")
    missing = fred.refresh(_day(JAN, 10))
    assert missing["questions"][q]["reason"] == "missing_key" and len(fred.calls) == 8
    assert missing["questions"][q]["match"] is None and missing["errors"] == 3
    db.config.offline = True
    monkeypatch.setattr(cc, "Feeds", lambda *_: pytest.fail("settings or network"))
    offline = cc.refresh(db)
    assert offline["questions"][q]["reason"] == "offline" and offline["errors"] == 3
    assert cc.status(db) == offline


def test_rate_limit_stops_batch_and_persists_across_refreshes(db, fred):
    fred.change = lambda *a: httpx.Response(429, headers={"Retry-After": "90"}, text=TOKEN)
    report = fred.refresh()
    assert report["errors"] == 3 and len(fred.calls) == 1
    retry = report["sources"]["UNRATE"]["retry_at"]
    fred.change = lambda *args: None
    assert fred.refresh(NOW + MINUTE)["errors"] == 3 and len(fred.calls) == 1
    assert fred.refresh(instant(retry))["errors"] == 0 and len(fred.calls) == 9


def test_strict_body_check_and_no_reference_installation(db, fred, monkeypatch):
    report = fred.refresh()
    assert report["reference_id"] is None and not any(report["reference"].values())
    doc_id = report["sources"]["UNRATE"]["evidence_id"]
    original = EvidenceStore.body

    def broken(store, doc):
        if doc["id"] == doc_id:
            raise InvalidLedger("object checksum mismatch")
        return original(store, doc)

    monkeypatch.setattr(EvidenceStore, "body", broken)
    with pytest.raises(InvalidLedger, match="checksum"):
        cc.status(db)


def test_resolved_question_leaves_view_only_when_resolution_is_visible(db, fred):
    q = register(db)
    old = fred.refresh()
    resolved = NOW + MINUTE
    with db.tx(write=True) as t:
        t.insert(
            "adjudications",
            id="check",
            question_id=q,
            rule_hash=old["questions"][q]["rule_hash"],
            status="void",
            reason="测试用撤销",
            evidence_ids="[]",
            observations="[]",
            created_at=iso(resolved),
        )
        t.insert(
            "resolutions",
            id="void",
            question_id=q,
            adjudication_id="check",
            outcome=None,
            status="void",
            observed_at=iso(resolved),
            verified_at=iso(resolved),
        )
    assert cc.status(db) == old
    db.clock = lambda: resolved
    assert not cc.status(db)["questions"]


def test_response_from_before_failed_refresh_cannot_restore_a_match(db, fred, monkeypatch):
    q = register(db)
    fred.days[50].append(JAN)
    fred.initial["UNRATE"][PERIOD] = (JAN, "4")
    at = _day(JAN, 9)
    assert fred.refresh(at)["questions"][q]["match"] is True
    fred.change = lambda *args: httpx.Response(403)
    assert fred.refresh(at + MINUTE)["errors"] == 3
    fred.change = lambda *args: None
    request = fred.feeds.request

    def replay(*args):
        return replace(request(*args), fetched_at=at)

    monkeypatch.setattr(fred.feeds, "request", replay)
    result = fred.refresh(at + 2 * MINUTE)
    assert result["errors"] == 3 and result["questions"][q]["match"] is None
    assert not result["questions"][q]["evidence_id"]


def test_frozen_source_and_calendar_day_are_checked_in_new_york(db, fred):
    # Just past UTC midnight is still the preceding release day in New York.
    at = instant("2027-01-09T00:05Z")
    correct = register(db, at=at)
    wrong = register(db, "PAYEMS", at=at, source_series="CPIAUCSL")
    fred.days[50].append(JAN)
    for s in ("PAYEMS", "UNRATE"):
        fred.initial[s][PERIOD] = (JAN, "4")
    result = fred.refresh(at + MINUTE)
    assert result["questions"][correct]["match"] is True
    assert result["questions"][correct]["expected_date"] == JAN
    item = result["questions"][wrong]
    assert item["match"] is None and item["review"] and item["reason"] == "binding_conflict"


def test_equal_timestamp_new_versions_and_concurrent_refresh(db, fred):
    q = register(db)
    fred.refresh()
    fred.days[50].append(JAN)
    assert fred.refresh()["questions"][q]["reason"] == "listed_only"
    inner = Fred(db)
    inner.days[50].append("2027-01-05")

    def competing_request(*args):
        fred.change = lambda *args: None
        inner.refresh(NOW + MINUTE)

    fred.change = competing_request
    report = fred.refresh()
    assert report == cc.status(db)
    assert report["questions"][q]["candidate_dates"] == ["2027-01-05"]
    assert report["questions"][q]["review"]


def test_read_as_of_is_allowed_but_clock_rollback_cannot_publish_a_check(db, fred):
    old = fred.refresh()
    fred.refresh(NOW + MINUTE)
    calls = len(fred.calls)
    with pytest.raises(InvalidLedger, match="时钟"):
        fred.refresh(NOW)
    assert len(fred.calls) == calls and cc.status(db) == old


def test_due_without_new_fetch_and_no_month_inference(db, fred):
    q = register(db)
    fred.days[50].append(JAN)
    at = _day(JAN, 8, 30)
    assert fred.refresh(at - MINUTE)["questions"][q]["reason"] == "listed_only"
    db.clock = lambda: at
    assert cc.status(db)["questions"][q]["reason"] == "due_unverified"
    assert len(fred.calls) == 8
    # The previous month's delayed publication must never fill the target month.
    fred.initial["UNRATE"]["2026-11-01"] = (JAN, "4.1")
    row = fred.refresh(at + MINUTE)["questions"][q]
    assert row["reason"] == "due_unverified" and row["match"] is None


@pytest.mark.parametrize("empty", [False, True])
def test_missing_or_invalid_shared_history_never_means_agreement(db, fred, empty):
    calendars.install_reference(db)
    if empty:
        fred.days[50] = []
    else:
        fred.days[50].append("2026-12-04")
    result = fred.refresh()
    assert not result["questions"] and result["errors"] == 2
    assert result["reference_summary"]["review"] == 24
    assert result["reference_summary"]["unknown"] == 36
    assert fred.calls.count(("release/dates", 50)) == 1
    for series in ("UNRATE", "PAYEMS"):
        src = result["sources"][series]
        assert src["identity_verified"] and src["stage"] == "dates"
        assert src["error"] == ("empty_history" if empty else "invalid_response")
    assert result["sources"]["CPIAUCSL"]["error"] is None


def test_partial_failure_has_no_untrusted_text_and_no_invented_status(db, fred):
    def fail(path, target, body):
        if path == "series/observations" and target == "UNRATE":
            raise ConnectionError(TOKEN)
        if target == "PAYEMS":
            return httpx.Response(403, text=TOKEN)

    fred.change = fail
    report = fred.refresh()
    assert report["errors"] == 3 and TOKEN not in dumps(report)
    source = report["sources"]["UNRATE"]
    assert source["error"] == "unavailable" and source["identity_verified"]
    assert source["stage"] == "initial" and source["latest_date"] == "2026-12-04"
    assert report["sources"]["PAYEMS"]["http_status"] == 403
    skipped = report["sources"]["CPIAUCSL"]
    assert skipped["error"] == "skipped" and skipped["blocked_by"] == "PAYEMS"
    assert "http_status" not in skipped and "evidence_id" not in skipped


def test_missing_receipt_stops_read_without_disclosing_paths(db, fred, monkeypatch):
    fred.refresh()

    def missing(*args):
        raise FileNotFoundError(TOKEN)

    monkeypatch.setattr(EvidenceStore, "body", missing)
    with pytest.raises(InvalidLedger, match="凭据缺失") as exc:
        cc.status(db)
    assert TOKEN not in str(exc.value)


@pytest.mark.parametrize("fault", ["wrong_url", "clock_skew", "old_cache", "duplicate_key"])
def test_query_binding_and_clocks(db, fred, monkeypatch, fault):
    request = fred.feeds.request

    def substituted(*args):
        r = request(*args)
        if fault == "wrong_url":
            return replace(r, url=r.url + "&unexpected=" + TOKEN)
        if fault == "clock_skew":
            return replace(r, server_at=NOW + 4 * MINUTE)
        if fault == "old_cache":
            return replace(r, server_at=NOW - cc.MAX_AGE - MINUTE)
        return replace(r, data=b'{"releases":[],' + r.data[1:])

    monkeypatch.setattr(fred.feeds, "request", substituted)
    report = fred.refresh()
    assert report["errors"] == 3 and TOKEN not in dumps(report)
    assert db.integrity()["evidence"] == 0
