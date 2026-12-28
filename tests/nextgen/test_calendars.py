"""No network, settings files, application home or paid services."""

import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import calendars as cal
from predictor.nextgen import events
from predictor.nextgen.common import Config, dumps, instant, iso, sha
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import EvidenceStore, replay
from predictor.nextgen.rules import Rule
from predictor.nextgen.sources import DataError, Feeds, Response, _day

NOW = datetime(2026, 12, 27, 8, tzinfo=UTC)
JAN = "2026-12-01"
JAN_AT = instant("2027-01-08T13:30Z")
FED_AT = instant("2027-01-27T19:00Z")
MINUTE = timedelta(minutes=1)


class TemporaryConfig(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path):
    cfg = TemporaryConfig.model_construct(
        home=tmp_path,
        model_enabled=False,
        search_enabled=False,
        provider="none",
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(cfg, clock=lambda: NOW)
    assert not ledger.pg and ledger.init()
    yield ledger
    counts = ledger.integrity()
    assert not any(counts[t] for t in ("expenses", "model_calls", "local_calls", "jobs", "signals"))


def bls(name="Employment Situation", first="Jan. 08, 2027", time="08:30 AM"):
    return f"""<table><tr><td><script>ignore me</script><h2>Schedule of Releases for the {name}</h2>
    <table class="release-list"><thead><tr><th>Reference Month</th><th>Release Date</th>
    <th>Release Time</th></tr></thead><tbody>
    <tr><td>December&nbsp;2026</td><td>{first}</td><td>{time}</td></tr>
    <tr><td>January 2027</td><td>Feb. 05, 2027</td><td>08:30 AM</td></tr>
    <tr><td>February 2027</td><td>Mar. 05, 2027</td><td>08:30 AM</td></tr>
    <tr><td>March 2027</td><td>Apr. 02, 2027</td><td>08:30 AM</td></tr>
    </tbody></table></td></tr></table>"""


def fed(year=2027):
    rows = [
        ("January", "26-27"),
        ("March", "16-17*"),
        ("April", "27-28"),
        ("June", "8-9*"),
        ("July", "27-28"),
        ("September", "14-15*"),
        ("October", "26-27"),
        ("November", "16-17*"),
    ]
    page = f"<h4><a>{year} FOMC Meetings</a></h4>"
    for month, days in rows:
        note = "Monetary Policy Strategy Meeting" if month == "October" else ""
        page += f"""<div class="row fomc-meeting" ">
        <div class="fomc-meeting__month col-xs-5"><strong>{month}</strong></div>
        <div class="fomc-meeting__date">{days}</div>
        <div class="fomc-meeting__minutes"><p>{note}</p></div></div>"""
    return page + '<div class="panel-footer">Other dates: December 7-8</div>'


class PublicPages:
    def __init__(self, db):
        self.db = db
        self.pages = {
            cal.EMPLOYMENT: bls(),
            cal.CPI: bls("Consumer Price Index", "Jan. 13, 2027"),
            cal.FOMC: fed(),
        }
        self.requested = []

    def request(self, url):
        self.requested.append(url)
        body = self.pages[url]
        if isinstance(body, Exception):
            raise body
        if isinstance(body, Response):
            return body
        return Response(url, body.encode(), self.db.clock(), self.db.clock())

    def refresh(self, at=NOW):
        self.db.clock = lambda: at
        return cal.refresh(self.db, feeds=self)


@pytest.fixture
def pages(db):
    return PublicPages(db)


def enroll(db, *, metric="UNRATE", period=JAN, scheduled=JAN_AT, threshold=4):
    fed_rate = metric == "DFEDTARU"
    rule = Rule(
        subject=metric,
        metric=metric,
        claim="初值是否超过阈值？",
        unit="%",
        threshold=threshold,
        measurement="first_release",
        operator="gt",
        period=period,
        revision_policy="first_release",
        source="https://api.stlouisfed.org/fred/series/observations?series_id=" + metric,
        window_start=scheduled if fed_rate else _day(period),
        window_end=_day(period) if fed_rate else scheduled,
        exceptions=("改期复核",),
    )
    with db.tx(write=True) as t:
        eid = events.event(
            t,
            db.now(),
            entity=events.Identity("fred", metric, metric),
            subject_key=period,
            title=metric,
            domain="macro",
            summary="初值",
            topics=[],
        )
        return events.register(
            db,
            eid,
            rule,
            deadline=scheduled - MINUTE,
            adapter="macro:" + metric,
            cohort="benchmark",
            params={"calendar": cal.SOURCES[metric]},
            tx=t,
        )


def test_narrow_evidence_next_decision_dst_and_as_of(db, pages):
    report = pages.refresh()
    assert report["alerts"] == report["errors"] == report["mismatches"] == 0
    assert pages.requested == [cal.EMPLOYMENT, cal.CPI, cal.FOMC]
    assert report["sources"][cal.FOMC]["future"] == 7
    with db.tx() as t:
        for m in ("UNRATE", "PAYEMS"):
            assert cal.lookup(t, m, JAN, NOW) == (JAN, JAN_AT, cal.EMPLOYMENT)
        assert cal.lookup(t, "CPIAUCSL", date(2026, 12, 1), NOW)[1] == instant("2027-01-13T13:30Z")
        assert cal.lookup(t, "PAYEMS", "2027-03-01", NOW)[1] == instant("2027-04-02T12:30Z")
        assert cal.lookup(t, "DFEDTARU", None, NOW) == ("2027-01-28", FED_AT, cal.FOMC)
        assert cal.lookup(t, "DFEDTARU", "2027-03-18", NOW)[1] == instant("2027-03-17T18:00Z")
        for m, p in (
            ("UNRATE", None),
            ("UNRATE", "2027-04-01"),
            ("PAYEMS", "2026-12"),
            ("UNKNOWN", JAN),
            ("DFEDTARU", "2027-10-28"),
            ("DFEDTARU", "2027-12-09"),
        ):
            with pytest.raises(DataError):
                cal.lookup(t, m, p, NOW)
        with pytest.raises(DataError):
            cal.lookup(t, "UNRATE", JAN, NOW - MINUTE)
    doc = EvidenceStore(db).read(
        report["sources"][cal.EMPLOYMENT]["evidence_id"], as_of=NOW, strict=True
    )
    assert doc["trust"] == "official" and doc["published_at"] is None
    assert json.loads(doc["content"]) == {
        JAN: iso(JAN_AT),
        "2027-01-01": iso("2027-02-05T13:30Z"),
        "2027-02-01": iso("2027-03-05T13:30Z"),
        "2027-03-01": iso("2027-04-02T12:30Z"),
    }
    assert "ignore me" not in dumps(doc)
    assert doc["digest"] == sha(doc["content"].encode())
    pages.refresh(JAN_AT)
    with db.tx() as t, pytest.raises(DataError):
        cal.lookup(t, "UNRATE", JAN, JAN_AT)
    autumn = instant("2027-10-01T00:00Z")
    pages.refresh(autumn)
    with db.tx() as t:
        assert cal.lookup(t, "DFEDTARU", None, autumn)[:2] == (
            "2027-11-18",
            instant("2027-11-17T19:00Z"),
        )


def test_rechecks_renew_freshness_without_rewriting_history(db, pages):
    pages.refresh()
    pages.refresh()
    later = NOW + cal.MAX_AGE + MINUTE
    with db.tx() as t, pytest.raises(DataError):
        cal.lookup(t, "UNRATE", JAN, later)
    pages.pages[cal.EMPLOYMENT] = bls().replace("ignore me", "unrelated change")
    repeated = pages.refresh(later)
    assert not any(r["changed"] for r in repeated["sources"].values())
    with db.tx() as t:
        assert cal.lookup(t, "UNRATE", JAN, later)[1] == JAN_AT
        assert (
            t.scalar("SELECT COUNT(*) FROM artifacts")
            == t.scalar("SELECT COUNT(*) FROM evidence")
            == 3
        )
        assert t.scalar("SELECT COUNT(*) FROM checks") == 6


def test_revise_and_revert_preserve_rules_timestamps_and_old_knowledge(db, pages):
    qids = [enroll(db), enroll(db, threshold=5), enroll(db, metric="PAYEMS")]
    before = [events.question(db, q) for q in qids]
    pages.refresh()
    pages.pages[cal.EMPLOYMENT] = bls(time="08:00 AM")
    revised = pages.refresh(NOW + MINUTE)
    assert revised["mismatches"] == revised["alerts"] == len(qids)
    assert pages.refresh(NOW + 2 * MINUTE)["alerts"] == 0
    pages.pages[cal.EMPLOYMENT] = bls()
    assert pages.refresh(NOW + 3 * MINUTE)["mismatches"] == 0
    with db.tx() as t:
        q = before[0][0]
        assert events.calendar_change(t, q, iso(NOW)) is None
        assert events.calendar_change(t, q, iso(NOW + MINUTE))["value"] == iso(JAN_AT - 30 * MINUTE)
        assert events.calendar_change(t, q, db.now()) is None
        past = events.calendar_change(t, q, db.now(), historical=True)
        assert past["evidence_id"] == revised["sources"][cal.EMPLOYMENT]["evidence_id"]
        assert cal.lookup(t, "UNRATE", JAN, NOW)[1] == JAN_AT
        assert cal.lookup(t, "UNRATE", JAN, NOW + MINUTE)[1] == JAN_AT - 30 * MINUTE
        assert cal.lookup(t, "UNRATE", JAN, NOW + 3 * MINUTE)[1] == JAN_AT
        alerts = t.all("SELECT * FROM alerts")
        assert {a["question_id"] for a in alerts} == set(qids)
        assert all("提前" in a["detail"] for a in alerts)
        assert (
            t.scalar(
                "SELECT COUNT(*) FROM timeline WHERE kind='calendar_change' AND evidence_id=?",
                [revised["sources"][cal.EMPLOYMENT]["evidence_id"]],
            )
            == 3
        )
        docs = t.all("SELECT * FROM evidence WHERE url=? ORDER BY version", [cal.EMPLOYMENT])
        assert [d["version"] for d in docs] == [1, 2, 3]
        assert docs[0]["digest"] == docs[2]["digest"] != docs[1]["digest"]
        assert docs[1]["prior_id"] == docs[0]["id"] and docs[2]["prior_id"] == docs[1]["id"]
    assert before == [events.question(db, q) for q in qids]


def test_unresolved_after_deadline_and_removed_or_pending_periods(db, pages):
    q = enroll(db)
    pages.refresh()
    pages.pages[cal.EMPLOYMENT] = bls(first="Jan. 11, 2027", time="12:00 PM")
    assert pages.refresh(JAN_AT)["mismatches"] == 1
    with db.tx() as t:
        assert cal.lookup(t, "UNRATE", JAN, JAN_AT)[1] == instant("2027-01-11T17:00Z")
        assert "推迟" in t.scalar("SELECT detail FROM alerts WHERE question_id=?", [q])
    pages.pages[cal.EMPLOYMENT] = bls(first="TBD", time="")
    assert pages.refresh(JAN_AT + MINUTE)["alerts"] == 1
    pages.pages[cal.EMPLOYMENT] = bls().replace(
        "<tr><td>December&nbsp;2026</td><td>Jan. 08, 2027</td><td>08:30 AM</td></tr>", ""
    )
    assert pages.refresh(JAN_AT + 2 * MINUTE)["alerts"] == 1
    with db.tx() as t:
        for now in (JAN_AT + MINUTE, JAN_AT + 2 * MINUTE):
            with pytest.raises(DataError):
                cal.lookup(t, "UNRATE", JAN, now)
        assert t.scalar("SELECT COUNT(*) FROM alerts WHERE question_id=?", [q]) == 3
        assert t.scalar("SELECT COUNT(*) FROM resolutions") == 0


def _calendar_seal(db, pages, *, complete):
    original = pages.refresh()["sources"][cal.EMPLOYMENT]["evidence_id"]
    qid = enroll(db)
    stamp = db.now()
    fields = dict(question_id=qid, scheduled=iso(JAN_AT), evidence_id=original)
    if complete:
        fields.update(
            question=qid,
            study="study",
            rule_hash=events.question(db, qid)[0]["rule_hash"],
            cutoff=stamp,
            frozen_at=stamp,
            record_sha256=sha(b"{}"),
            reads_sha256=sha(dumps([[original, "test", {}]]).encode()),
            evidence_ids=[original],
            arms={
                "baseline": dict(
                    probability=0.45, method="test", version=1, parameters={}, rationale="test"
                )
            },
        )
    manifest = dumps(fields)
    with db.tx(write=True) as t:
        t.insert(
            "research",
            id="study",
            question_id=qid,
            started_at=stamp,
            cutoff=stamp,
            finished_at=stamp,
            reason="test",
            decision="forecast",
            plan="{}",
            record="{}",
            strict_blind=1,
        )
        t.insert(
            "readings",
            id="read",
            research_id="study",
            evidence_id=original,
            consumer="test",
            payload="{}",
        )
        t.insert(
            "freezes",
            id="seal",
            question_id=qid,
            research_id="study",
            frozen_at=stamp,
            manifest=manifest,
            digest=sha(manifest.encode()),
            idempotency="once",
        )
        t.insert(
            "forecasts",
            id="prediction",
            freeze_id="seal",
            question_id=qid,
            arm="baseline",
            probability=0.45,
            method="test@1" if complete else "test",
            parameters="{}",
            created_at=stamp,
            cutoff=stamp,
            rationale="test",
            strict_blind=1,
            cost_micro=0,
        )
    return qid


def test_incomplete_calendar_example_is_not_a_replayable_seal(db, pages):
    _calendar_seal(db, pages, complete=False)
    with pytest.raises(InvalidLedger, match="冻结清单"):
        replay(db, "seal")


def test_early_release_does_not_change_a_sealed_forecast_or_replay(db, pages):
    qid = _calendar_seal(db, pages, complete=True)
    before = replay(db, "seal")
    assert before["forecasts"][0]["probability"] == 0.45
    assert before["inputs"][0]["consumer"] == "test"
    pages.pages[cal.EMPLOYMENT] = bls(first="Jan. 07, 2027")
    assert pages.refresh(NOW + MINUTE)["alerts"] == 1
    assert replay(db, "seal") == before
    assert events.question(db, qid)[0]["deadline"] == iso(JAN_AT - MINUTE)
    with db.tx() as t:
        assert not t.scalar("SELECT COUNT(*) FROM artifacts WHERE kind='forecast_exclusion'")
        assert not t.scalar("SELECT COUNT(*) FROM resolutions")


def test_fed_matches_decision_start_not_effective_day_and_never_reassigns(db, pages):
    normal = enroll(db, metric="DFEDTARU", period="2027-01-28", scheduled=FED_AT)
    strategy = enroll(db, metric="DFEDTARU", period="2027-10-28", scheduled=_day("2027-10-27", 14))
    assert pages.refresh()["mismatches"] == 1
    with db.tx() as t:
        assert t.scalar("SELECT question_id FROM alerts") == strategy
        assert "仅讨论" in t.scalar("SELECT detail FROM alerts")
    pages.pages[cal.FOMC] = fed().replace("January", "Jan/Feb").replace("26-27", "31-1", 1)
    assert pages.refresh(NOW + MINUTE)["mismatches"] == 2
    with db.tx() as t:
        assert cal.lookup(t, "DFEDTARU", None, NOW + MINUTE)[0] == "2027-02-02"
        assert "缺少" in t.scalar("SELECT detail FROM alerts WHERE question_id=?", [normal])
    assert events.question(db, normal)[1].period == "2027-01-28"


def test_resolved_questions_are_not_reopened(db, pages):
    q = enroll(db)
    with db.tx(write=True) as t:
        t.insert(
            "adjudications",
            id="a",
            question_id=q,
            status="void",
            reason="取消",
            rule_hash=t.scalar("SELECT rule_hash FROM questions WHERE id=?", [q]),
            evidence_ids="[]",
            observations="[]",
            created_at=db.now(),
        )
        t.insert(
            "resolutions",
            id="r",
            question_id=q,
            status="void",
            adjudication_id="a",
            observed_at=db.now(),
            verified_at=db.now(),
        )
    pages.pages[cal.EMPLOYMENT] = bls(first="TBD")
    assert pages.refresh()["mismatches"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        bls("Consumer Price Index"),
        bls().replace("Release Time", "Other Time"),
        bls().replace("January 2027", "December 2026"),
        bls().replace("</tbody></table>", ""),
        bls(first="Feb. 30, 2027"),
        bls(first="Dec. 31, 2026"),
        bls(time="13:05 PM"),
        bls(time="08:30 AM<script>irrelevant</script>"),
        bls() + bls(),
        "<p>Jan. 08, 2027</p>",
        Response(cal.CPI, bls().encode(), NOW, NOW),
        Response(cal.EMPLOYMENT, bls().encode(), NOW + 2 * MINUTE, NOW),
        Response(cal.EMPLOYMENT, bls().encode(), NOW, NOW - timedelta(days=2)),
        Response(cal.EMPLOYMENT, b"\xff", NOW, NOW),
        Response(cal.EMPLOYMENT, b" " * (2 * 1024**2 + 1), NOW, NOW),
        ConnectionError("https://example.com/?token=do-not-echo"),
    ],
    ids=lambda v: type(v).__name__,
)
def test_fail_closed_one_source_then_recover_with_same_evidence(db, pages, bad):
    initial = pages.refresh()
    pages.pages[cal.EMPLOYMENT] = bad
    report = pages.refresh(NOW + MINUTE)
    assert report["alerts"] == report["errors"] == 1
    assert pages.refresh(NOW + MINUTE)["alerts"] == 0
    assert "do-not-echo" not in dumps(report)
    with db.tx() as t:
        assert "do-not-echo" not in dumps(t.all("SELECT * FROM alerts"))
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 3
        assert cal.lookup(t, "CPIAUCSL", JAN, NOW + MINUTE)[2] == cal.CPI
        assert cal.lookup(t, "UNRATE", JAN, NOW)[1] == JAN_AT
        with pytest.raises(DataError):
            cal.lookup(t, "PAYEMS", JAN, NOW + MINUTE)
    pages.pages[cal.EMPLOYMENT] = bls()
    recovered = pages.refresh(NOW + 2 * MINUTE)
    assert (
        initial["sources"][cal.EMPLOYMENT]["evidence_id"]
        == recovered["sources"][cal.EMPLOYMENT]["evidence_id"]
    )
    with db.tx() as t:
        assert cal.lookup(t, "PAYEMS", JAN, NOW + 2 * MINUTE)[1] == JAN_AT
        with pytest.raises(DataError):
            cal.lookup(t, "PAYEMS", JAN, NOW + MINUTE)


@pytest.mark.parametrize(
    "bad",
    [
        fed().replace("16-17*", "17-19*", 1),
        fed().replace("16-17*", "TBA", 1),
        fed().replace("Monetary Policy Strategy Meeting", "Extraordinary session"),
        fed().replace("November", "March"),
        fed() + fed(),
        fed().split("<strong>July")[0],
        fed().replace("2027 FOMC Meetings", "Other events"),
    ],
)
def test_fed_structure_drift_is_not_a_decision(db, pages, bad):
    pages.pages[cal.FOMC] = bad
    assert pages.refresh()["errors"] == 1
    with db.tx() as t, pytest.raises(DataError):
        cal.lookup(t, "DFEDTARU", None, NOW)


def test_rolling_year_no_recurrence_inference(db, pages):
    next_year = instant("2027-12-25T12:00Z")
    pages.pages[cal.FOMC] = fed(2028) + fed()
    pages.pages[cal.CPI] = (
        bls("Consumer Price Index", first="Jan. 14, 2027")
        .replace("2027", "2028")
        .replace("2026", "2027")
    )
    assert pages.refresh(next_year)["errors"] == 0
    with db.tx() as t:
        assert cal.lookup(t, "CPIAUCSL", "2027-12-01", next_year)[1] == _day("2028-01-14", 8, 30)
        assert cal.lookup(t, "DFEDTARU", None, next_year)[1] == _day("2028-01-27", 14)
        with pytest.raises(DataError):
            cal.lookup(t, "UNRATE", "2027-12-01", next_year)


def test_offline_mode_no_network_or_settings(db, pages, monkeypatch):
    db.config.offline = True
    monkeypatch.setattr(Settings, "__init__", lambda *a, **kw: pytest.fail("read settings"))
    report = cal.refresh(db)
    assert report["errors"] == 3 and report["retryable_errors"] == 0
    assert pages.refresh()["alerts"] == 0
    assert pages.requested == []
    with db.tx() as t:
        assert not t.scalar("SELECT COUNT(*) FROM evidence")


def test_http_allowlist_and_forbidden_responses_are_isolated(db, pages):
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        if url == cal.EMPLOYMENT:
            return httpx.Response(302, headers={"Location": "https://example.org/login"})
        if url == cal.CPI:
            return httpx.Response(403, text="untrusted")
        return httpx.Response(200, text=pages.pages[url])

    feeds = Feeds(db, settings=Settings.model_construct(), transport=httpx.MockTransport(handler))
    report = cal.refresh(db, feeds=feeds)
    assert requested == [cal.EMPLOYMENT, cal.CPI, cal.FOMC]
    assert report["alerts"] == report["errors"] == 2
    assert "403" in report["sources"][cal.CPI]["error"]
    assert report["sources"][cal.CPI]["http_status"] == 403
    assert not report["retryable_errors"]
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 1
        assert cal.lookup(t, "DFEDTARU", None, NOW)[1] == FED_AT


def test_old_response_after_recheck_cannot_replace_current_schedule(db, pages):
    pages.refresh()
    pages.refresh(NOW + 5 * MINUTE)
    pages.pages[cal.EMPLOYMENT] = Response(
        cal.EMPLOYMENT, bls(time="07:30 AM").encode(), NOW + MINUTE, NOW + MINUTE
    )
    report = pages.refresh(NOW + 6 * MINUTE)
    assert report["errors"] == 1
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 3
        assert t.scalar("SELECT COUNT(*) FROM artifacts") == 3
        assert cal.lookup(t, "UNRATE", JAN, NOW + 6 * MINUTE)[1] == JAN_AT


def test_same_timestamp_revisions_and_recovery_are_deterministic(db, pages):
    pages.refresh()
    pages.pages[cal.EMPLOYMENT] = "blocked"
    pages.refresh()
    with db.tx() as t, pytest.raises(DataError):
        cal.lookup(t, "UNRATE", JAN, NOW)
    pages.pages[cal.EMPLOYMENT] = bls(time="09:00 AM")
    pages.refresh()
    pages.refresh()
    with db.tx() as t:
        assert cal.lookup(t, "UNRATE", JAN, NOW)[1] == JAN_AT + 30 * MINUTE
        assert t.scalar("SELECT COUNT(*) FROM artifacts") == 5
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 4


def test_a_late_old_success_does_not_clear_a_newer_failure(db, pages):
    pages.refresh()
    pages.pages[cal.CPI] = DataError("www.bls.gov HTTP 403")
    assert pages.refresh(NOW + 4 * MINUTE)["errors"] == 1
    pages.pages[cal.CPI] = Response(
        cal.CPI, bls("Consumer Price Index").encode(), NOW + MINUTE, NOW + MINUTE
    )
    late = pages.refresh(NOW + 5 * MINUTE)
    assert not late["sources"][cal.CPI]["changed"]
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence WHERE url=?", [cal.CPI]) == 1
        with pytest.raises(DataError):
            cal.lookup(t, "CPIAUCSL", JAN, NOW + 5 * MINUTE)


def test_unrelated_edits_do_not_repeat_an_alert_but_recurrence_does(db, pages):
    q = enroll(db)
    pages.pages[cal.EMPLOYMENT] = bls(time="09:00 AM")
    assert pages.refresh()["alerts"] == 1
    pages.pages[cal.EMPLOYMENT] = pages.pages[cal.EMPLOYMENT].replace("Apr. 02", "Apr. 01")
    assert pages.refresh()["alerts"] == 0
    pages.pages[cal.EMPLOYMENT] = bls()
    assert pages.refresh()["alerts"] == 0
    pages.pages[cal.EMPLOYMENT] = bls(time="09:00 AM")
    assert pages.refresh()["alerts"] == 1
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM alerts WHERE question_id=?", [q]) == 2
        assert t.scalar("SELECT COUNT(*) FROM timeline WHERE kind='calendar_restored'") == 1


def test_gap_is_reported_without_fabricating_new_dates(db, pages):
    pages.pages[cal.EMPLOYMENT] = bls().replace(
        "<tr><td>February 2027</td><td>Mar. 05, 2027</td><td>08:30 AM</td></tr>", ""
    )
    assert pages.refresh()["alerts"] == 1
    assert pages.refresh()["alerts"] == 0
    with db.tx() as t:
        assert cal.lookup(t, "UNRATE", JAN, NOW)[1] == JAN_AT
        with pytest.raises(DataError):
            cal.lookup(t, "UNRATE", "2027-02-01", NOW)


def test_retry_only_transient_errors(db, pages):
    pages.pages[cal.CPI] = DataError("www.bls.gov HTTP 429")
    pages.pages[cal.EMPLOYMENT] = DataError("www.bls.gov HTTP 403")
    pages.pages[cal.FOMC] = TimeoutError("untrusted")
    report = pages.refresh()
    assert report["errors"] == 3 and report["retryable_errors"] == 2
    assert not report["sources"][cal.EMPLOYMENT]["retryable"]
    assert report["sources"][cal.CPI]["retryable"]
    assert report["sources"][cal.FOMC]["http_status"] is None
    assert "untrusted" not in dumps(report)
