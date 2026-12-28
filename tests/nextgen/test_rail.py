"""Offline EP 787 adapter tests. Only temporary SQLite and a synthetic HTTP transport."""

import csv
import json
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from io import StringIO

import httpx
import pytest

from predictor.nextgen import engines, rail
from predictor.nextgen.common import Config, dumps, instant, iso, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.events import Identity, question
from predictor.nextgen.rules import Rule
from predictor.nextgen.sources import Conflict, DataError, Feed, Feeds, IndexPending

NOW = datetime(2026, 12, 27, 18, 43, 12, tzinfo=UTC)
FIRST = date(2026, 7, 3)
HEAD = date(2026, 12, 18)
TARGET = date(2027, 1, 15)
END = datetime(2027, 1, 16, 5, tzinfo=UTC)
WEEK = timedelta(days=7)
WHERE = (
    "railroad_aar_reporting_mark='BNSF' AND "
    "measure_name_analytics='percentage_manifest_delivered_24_hours'"
)
# 25 weekly public aggregates in ascending order, sourced from the 27 Dec 2026 projection.
# The remaining reports, HTTP envelope and all prospective outcomes are test fixtures.
RATIOS = (
    "75174 80145 80471 77217 77116 76626 77077 77044 78021 76057 81154 86079 81587 "
    "78793 77888 78237 77917 77612 75708 76021 77099 74604 83411 83374 80577"
).split()


class _SQLite(Config):
    def dsn(self):
        return None


def _db(home, clock):
    config = _SQLite.model_construct(
        home=home,
        database_url=None,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    db = Ledger(config, clock=clock)
    assert not db.pg and db.home == home.resolve()
    db.init()
    return db


def _wire(day, ratio, amended):
    # The exact 26-column STB public layout. No unofficial unit, count or dimension fields.
    start = (day - timedelta(days=6)).isoformat()
    return dict(
        railroad_aar_reporting_mark="BNSF",
        railroad_name="BNSF RAILWAY",
        measure_name_full="Percentage of Shipments in Manifest Service, Delivered within 24 hrs of OETA",
        measure_name_analytics="percentage_manifest_delivered_24_hours",
        sub_measure="System",
        sub_measure_analytics="SYSTEM",
        fact_value=float(ratio),
        fact_value_analytics=float(ratio),
        report_period_start_date_analytics=start,
        report_period_start_date=start,
        report_period_end_date_analytics=day.isoformat(),
        report_period_end_date=day.isoformat(),
        report_line_number=1,
        agency_name_abbreviation="STB",
        omb_control_number="2140-0046",
        report_regulation="49_CFR_1251",
        report_office_abbreviation="OE",
        report_name_full="WEEKLY RAILROAD SERVICE DATA REPORTING",
        report_name_abbreviation="wkly_railroad_service_data_reporting",
        report_collection_frequency="weekly",
        measure_name_abbreviation="percentage_manifest_delivered_24_hours",
        measure_confidentiality="Public",
        measure_scale=1,
        measure_units=None,
        measure_data_type="decimal(18,5)",
        report_amended_boolean=amended,
    )


class _Reports:
    def __init__(self, tmp_path):
        self.now = NOW
        self.head = HEAD
        self.requests = []
        self.db = _db(tmp_path, lambda: self.now)
        self.feeds = Feeds(self.db, settings=object(), transport=httpx.MockTransport(self.serve))
        self.edit = {}
        self.delay = timedelta()
        self.elapsed = timedelta()
        self.values = {}
        self.amended = {date(2026, 8, 21)}

    def serve(self, request):
        assert request.method == "GET" and not request.content and not request.url.userinfo
        assert not {"authorization", "cookie", "proxy-authorization"} & set(request.headers)
        url = str(request.url.copy_with(query=None))
        assert url in (rail.RECORDS, rail.CSV)
        params = dict(request.url.params)
        head = self.head
        where = params.pop("where")
        if where != WHERE:
            prefix = WHERE + " AND report_period_end_date_analytics <= date'"
            assert where.startswith(prefix) and where.endswith("'")
            cap = date.fromisoformat(where[len(prefix) : -1])
            head = min(cap, head)
        if url == rail.CSV:
            assert params.pop("delimiter") == ","
        assert params == dict(order_by="report_period_end_date_analytics DESC", limit="100")
        self.requests.append(str(request.url))
        count = (head - FIRST) // WEEK + 1
        items = []
        for i in range(min(count, 100)):
            day = head - i * WEEK
            n = (day - FIRST) // WEEK
            ratio = "0." + RATIOS[n] if n < len(RATIOS) else "0.80000"
            items.append(_wire(day, self.values.get(day, ratio), int(day in self.amended)))
        body = self.edit[url](items) if url in self.edit else None
        if body is None and url == rail.RECORDS:
            body = dumps(dict(total_count=count, results=items))
        if body is None:
            output = StringIO()
            writer = csv.DictWriter(output, fieldnames=list(items[0]))
            writer.writeheader()
            writer.writerows(items)
            body = "\ufeff" + output.getvalue()
        self.now += self.elapsed
        headers = {"date": format_datetime(self.now - self.delay)} if self.delay is not None else {}
        return httpx.Response(200, headers=headers, content=body)

    def fetch(self, end=None):
        return rail.fetch(self.feeds, rail.BNSF, end=end)

    def saved(self, feed, index=0):
        return self.feeds.store.read(feed.ids[index], as_of=self.now, strict=True)


@pytest.fixture
def reports(tmp_path, monkeypatch):
    # Never consult a system proxy or certificate environment, even with the in-memory transport.
    client = httpx.Client

    def isolated(**kwargs):
        assert isinstance(kwargs["transport"], httpx.MockTransport)
        return client(**{**kwargs, "trust_env": False})

    monkeypatch.setattr(httpx, "Client", isolated)
    return _Reports(tmp_path)


def test_public_projection_and_real_calendar_horizon(reports):
    assert rail.supports("supply:stb:bnsf_oeta")
    for name in ("supply:stb:BNSF", "supply:stb:up_oeta", rail.BNSF + ":all"):
        assert not rail.supports(name)
        with pytest.raises(DataError):
            rail.fetch(reports.feeds, name)
    assert not reports.requests
    feed = reports.fetch()
    assert reports.requests == [rail.CSV_URL, rail.RECORDS_URL]
    assert rail.fact_urls() == (rail.RECORDS_URL, rail.CSV_URL)
    assert feed.source == "https://opendata.stb.gov/explore/assets/ep-787-rail-service-data-public/"
    assert feed.unit == "%" and feed.precision == 3
    assert len(feed.rows) == 25 and feed.rows[0]["period"] == "2026-07-03"
    assert [r["period"] for r in feed.rows if r["amended"]] == ["2026-08-21"]
    assert feed.last == dict(
        start="2026-12-12",
        period="2026-12-18",
        value="80.577",
        amended=0,
        at="2026-12-19T05:00:00.000000Z",
    )
    assert not feed.revised and feed.next_release is None
    for i, doc in enumerate(feed.evidence):
        saved = reports.saved(feed, i)
        rail.verify_document(feed, saved)
        assert doc["source"] == "opendata.stb.gov" and doc["published_at"] is None
        assert doc["url"] == rail.fact_urls()[i]
        assert saved["content"] == dumps(feed.rows)
        assert doc["digest"] == sha(saved["content"].encode())
        assert "同一" in doc["summary"] and doc["isolation"] == "structured"
        assert all(set(row) == {"start", "period", "value", "at", "amended"} for row in feed.rows)
    assert feed.ids[0] != feed.ids[1]
    proposal = rail.propose(feed, now=NOW)
    rule = proposal.rule
    assert rule.period == "2027-01-15" and rule.window_end == END
    assert rule.window_start == datetime(2027, 1, 9, 5, tzinfo=UTC)
    assert proposal.deadline == datetime(2027, 1, 8, 5, tzinfo=UTC)
    assert rule.timezone == "America/New_York" and rule.region == "US"
    assert rule.source == rail.SOURCE and rule.revision_policy == "exact"
    assert rule.operator == "gt" and rule.threshold == 80
    assert not rule.meets_threshold(Decimal("80.000"))
    assert rule.meets_threshold(Decimal("80.001"))
    assert rule == Rule.model_validate_json(rule.model_dump_json())
    x = rail.features(rule, feed, cutoff=NOW)
    assert x["domain"] == "supply" and x["measurement"] == "value"
    assert x["season_steps"] is None and x["horizon_steps"] == 4 and x["precision"] == 3
    assert x["history"] == [v[:2] + "." + v[2:] for v in RATIOS]
    arms = engines.predict(**x, cutoff_at=NOW, available_at=[feed.fetched_at] * 25)
    assert set(arms) == {"baseline", "specialist"}
    assert arms["specialist"]["parameters"]["n_errors"] == 11
    assert arms["baseline"]["method"] == "historical_change_replay"
    assert arms["specialist"]["method"] == "conditional_change"
    assert all(a["parameters"]["horizon_steps"] == 4 for a in arms.values())
    assert arms["baseline"]["parameters"]["draws"] == 21
    assert arms["baseline"]["parameters"]["hits"] == 11
    assert arms["specialist"]["parameters"]["hits"] == 6
    assert (
        sha(dumps(feed.rows).encode())
        == "597417364c87e38ac869ccf966e6b6ea71f117b4d859fdba5440c46133b24fb5"
    )


@pytest.mark.parametrize(("ratio", "outcome"), [("0.79999", 0), ("0.80000", 0), ("0.80001", 1)])
def test_research_and_resolution_share_the_registered_projection(
    reports, monkeypatch, ratio, outcome
):
    from predictor.nextgen import contracts, research, settlement

    calls = []
    verify = rail.verify_document

    def audit(feed, doc):
        verify(feed, doc)
        calls.append(doc["id"])

    monkeypatch.setattr(rail, "verify_document", audit)
    feeds = reports.feeds
    feed = feeds.fetch(rail.BNSF)
    proposal = contracts.propose(feed, now=NOW)
    qid = proposal.enroll(reports.db)
    q, rule, _ = question(reports.db, qid)
    study = research.Study(q, rule, NOW, "核对铁路时效")
    study.read(reports.db, feed, "specialist", contracts.features(rule, feed, cutoff=NOW))
    assert study.ids == calls == feed.ids
    reports.requests.clear()
    assert settlement.settle(reports.db, qid, feeds=feeds)["status"] == "pending"
    assert reports.requests == []
    reports.now, reports.head = END + timedelta(days=1), TARGET - WEEK
    pending = settlement.settle(reports.db, qid, feeds=feeds)
    assert pending["status"] == "pending" and pending["outcome"] is None
    assert reports.requests == list(reversed(rail.fact_urls(end=END)))
    reports.now, reports.head = END + timedelta(days=13), TARGET + WEEK
    reports.values[TARGET] = ratio
    reports.values[TARGET + WEEK] = "0.10000" if outcome else "0.99000"
    final = reports.fetch(END)
    calls.clear()
    obs, known, ids = settlement._proof(reports.db, final, rule, feeds=feeds)
    assert calls == [*ids, ids[0]] and ids == final.ids
    assert obs.value == Decimal(ratio) * 100 and obs.complete
    assert obs.observed_at == known == rule.window_end
    assert obs.retrieved_at == obs.available_at == reports.now
    settled = settlement.settle(reports.db, qid, feeds=feeds)
    assert settled["status"] == "verified" and settled["outcome"] == outcome
    assert settled["scored"] == 0 and settled["evidence_ids"] == ids
    reports.requests.clear()
    reopened = _db(reports.db.home, lambda: reports.now)
    replay = settlement.settle(reopened, qid, feeds=feeds)
    assert replay["reused"] and replay["outcome"] == outcome and not reports.requests


def test_amended_target_goes_to_review_without_a_label(reports):
    from predictor.nextgen import settlement

    qid = rail.propose(reports.fetch(), now=NOW).enroll(reports.db)
    reports.now, reports.head = END + timedelta(days=4), TARGET
    reports.amended.add(TARGET)
    result = settlement.settle(reports.db, qid, feeds=reports.feeds)
    assert result["status"] == "review" and result["outcome"] is None and result["scored"] == 0
    assert len(result["evidence_ids"]) == 2


def test_missing_week_remains_unresolved_when_publication_is_overdue(reports):
    from predictor.nextgen import settlement

    qid = rail.propose(reports.fetch(), now=NOW).enroll(reports.db)
    reports.head = TARGET - WEEK
    for elapsed, state in ((timedelta(days=1), "waiting"), (2 * WEEK, "unavailable")):
        reports.now = END + elapsed
        result = settlement.settle(reports.db, qid, feeds=reports.feeds)
        assert result["status"] == "pending" and result["outcome"] is None
        with reports.db.tx() as t:
            receipt = t.scalar(
                "SELECT detail FROM artifacts WHERE kind='verification_attempt' "
                "ORDER BY created_at DESC LIMIT 1"
            )
            assert json.loads(receipt)["state"] == state
            assert t.scalar("SELECT COUNT(*) FROM resolutions") == 0
    reports.head = TARGET
    reports.now += timedelta(hours=1)
    result = settlement.settle(reports.db, qid, feeds=reports.feeds)
    assert result["status"] == "verified" and result["outcome"] == 0


def test_different_target_cap_is_not_a_receipt_for_this_rule(reports):
    rule = rail.propose(reports.fetch(), now=NOW).rule
    reports.now, reports.head = END + 2 * WEEK, TARGET + WEEK
    for cap in (rule.window_start, rule.window_end + WEEK):
        other = reports.fetch(cap)
        with pytest.raises(Conflict, match="指定报告周"):
            rail.reported(rule, other, reports.saved(other))


def test_frozen_week_survives_new_readings_and_recovery(reports):
    feed = reports.fetch()
    proposal = rail.propose(feed, now=NOW)
    qid = proposal.enroll(reports.db)
    reopened = _db(reports.db.home, lambda: reports.now)
    q, rule, params = question(reopened, qid)
    assert rule == proposal.rule and q["deadline"] == iso(proposal.deadline)
    assert params["instrument"] == rail.BNSF
    snapshot = json.loads(dumps(asdict(feed)))
    snapshot["entity"] = Identity(**snapshot["entity"])
    snapshot["fetched_at"] = instant(snapshot["fetched_at"])
    restored = Feed(**snapshot)
    with reopened.tx() as t:
        for eid in feed.ids:
            assert t.scalar("SELECT COUNT(*) FROM checks WHERE evidence_id=?", [eid]) == 1
    store = Feeds(reopened, settings=object()).store
    for eid in restored.ids:
        rail.verify_document(restored, store.read(eid, as_of=NOW, strict=True))
    assert rail.features(rule, restored, cutoff=NOW)["horizon_steps"] == 4
    reports.now += WEEK
    reports.head += WEEK
    later = reports.fetch()
    assert rail.features(rule, later, cutoff=reports.now)["horizon_steps"] == 3
    assert rail.propose(later, now=reports.now).rule.period == "2027-01-22"
    reports.now = proposal.deadline
    reports.head += WEEK
    with pytest.raises(DataError, match="截止"):
        rail.features(rule, reports.fetch(), cutoff=reports.now)
    assert rule.period == "2027-01-15"


@pytest.mark.parametrize("friday", [date(2027, 3, 19), date(2027, 11, 12), date(2028, 1, 7)])
def test_exact_lead_in_elapsed_hours_across_dst_and_year_end(friday):
    deadline = datetime.combine(friday - WEEK, datetime.min.time(), rail.NY).astimezone(UTC)
    boundary = deadline - timedelta(hours=170)
    assert rail._target(boundary) == friday
    assert rail._target(boundary + timedelta(microseconds=1)) == friday + WEEK
    rule = rail._rule(friday, "gt", 80)
    assert rule.window_start.astimezone(rail.NY).date() == friday - timedelta(days=6)
    assert rule.window_end.astimezone(rail.NY).date() == friday + timedelta(days=1)
    hours = {3: 167, 11: 169, 1: 168}[friday.month]
    assert rule.window_end - rule.window_start == timedelta(hours=hours)


def test_receipts_keep_their_own_clocks_on_identical_rechecks(reports):
    reports.elapsed = timedelta(seconds=2)
    feed = reports.fetch()
    reports.now += timedelta(minutes=50)
    again = reports.fetch()
    assert feed.ids == again.ids
    assert again.fetched_at == reports.now
    for i, doc in enumerate(again.evidence):
        assert doc["fetched_at"] == feed.evidence[i]["fetched_at"] < doc["checked_at"]
        assert doc["checked_at"] == iso(again.fetched_at - i * reports.elapsed)
        rail.verify_document(again, reports.saved(again, i))
    with pytest.raises(DataError):
        rail.propose(feed, now=reports.now)
    assert rail.propose(again, now=reports.now).rule.period == TARGET.isoformat()


def test_reject_foreign_measures_and_changed_rule(reports):
    feed = reports.fetch()
    for args in (
        *({"measurement": m} for m in ("event", "first_release", "close", "settlement")),
        *({"threshold": x} for x in (True, -1, 100.001, "80.0001", "1e1", "NaN", "80%")),
        {"operator": "occurs"},
        {"steps": 4},
        {"days": 7},
        {"until": END},
    ):
        with pytest.raises(ValueError):
            rail.propose(feed, now=NOW, **args)
    rule = rail.propose(feed, now=NOW, operator="ge", threshold="75.19").rule
    assert rule.threshold == Decimal("75.190")
    for field, value in (
        ("metric", "dwell"),
        ("subject", "UP"),
        ("unit", "ratio"),
        ("precision", 5),
        ("measurement", "close"),
        ("version", "revised"),
        ("source", rail.RECORDS),
        ("window_end", END + WEEK),
        ("operator", "lt"),
        ("threshold", Decimal(80)),
        ("region", "CA"),
        ("timezone", "UTC"),
        ("period", "2027-01-16"),
        ("exceptions", ()),
        ("event_id", "other"),
    ):
        with pytest.raises(Conflict):
            rail.features(rule.model_copy(update={field: value}), feed, cutoff=NOW)


def test_pending_then_equal_at_boundary_then_archive_recheck(reports):
    rule = rail.propose(reports.fetch(), now=NOW).rule
    reports.requests.clear()
    for invalid in (END, END - timedelta(hours=1), NOW, NOW.replace(tzinfo=None)):
        with pytest.raises(DataError):
            reports.fetch(end=invalid)
    assert not reports.requests
    reports.now, reports.head = END + timedelta(days=2), TARGET - WEEK
    pending = reports.fetch(END)
    with pytest.raises(IndexPending):
        rail.reported(rule, pending, reports.saved(pending))
    reports.now, reports.head = END + timedelta(days=5), TARGET
    feed = reports.fetch(END)
    assert tuple(d["url"] for d in feed.evidence) == rail.fact_urls(end=END)
    assert rail.fact_urls(end=END) != rail.fact_urls()
    assert feed.last["period"] == rule.period
    assert rail.reported(rule, feed, reports.saved(feed)) == (Decimal("80.000"), END, END, None)
    with pytest.raises(Conflict):
        rail.reported(rule, feed, reports.saved(feed, 1))
    with pytest.raises(DataError, match="核验快照"):
        rail.propose(feed, now=reports.now)
    reports.now += 120 * WEEK
    reports.head += 120 * WEEK
    rolling = reports.fetch()
    assert len(rolling.rows) == 100 and rolling.last["period"] == reports.head.isoformat()
    assert (
        rail.features(rail.propose(rolling, now=reports.now).rule, rolling, cutoff=reports.now)[
            "horizon_steps"
        ]
        > 0
    )
    with pytest.raises(DataError, match="未覆盖"):
        rail.reported(rule, rolling, reports.saved(rolling))
    archived = reports.fetch(END)
    assert archived.ids == feed.ids and archived.rows == feed.rows
    assert rail.reported(rule, archived, reports.saved(archived)) == (Decimal(80), END, END, None)


def test_target_amendment_withdrawal_and_silent_change(reports):
    rule = rail.propose(reports.fetch(), now=NOW).rule
    reports.now, reports.head = END + timedelta(days=6), TARGET
    reports.amended.add(TARGET)
    feed = reports.fetch(END)
    with pytest.raises(Conflict, match="修订"):
        rail.reported(rule, feed, reports.saved(feed))
    reports.amended.remove(TARGET)
    with pytest.raises(Conflict):
        reports.fetch(END)
    reports.head -= WEEK
    with pytest.raises(Conflict, match="消失"):
        reports.fetch(END)


def test_rolling_and_capped_queries_share_history_even_after_100_weeks(reports):
    reports.now, reports.head = END + timedelta(days=4), TARGET
    live = reports.fetch()
    capped = reports.fetch(END)
    assert live.ids != capped.ids and live.rows == capped.rows
    reports.head -= WEEK
    with pytest.raises(Conflict, match="消失"):
        reports.fetch(END)
    reports.now += 120 * WEEK
    reports.head += 121 * WEEK
    newest = reports.fetch()
    assert newest.rows[0]["period"] > TARGET.isoformat()
    # A later capped URL had a different last week but contained this same historical fact.
    reports.values[TARGET - WEEK] = "0.79999"
    with pytest.raises(Conflict, match="冲突"):
        reports.fetch(END - WEEK)


def test_earlier_capped_observation_cannot_be_changed_in_live_history(reports):
    reports.now, reports.head = END + timedelta(days=5), TARGET
    reports.fetch(END)
    reports.values[TARGET] = "0.90001"
    with pytest.raises(Conflict, match="冲突"):
        reports.fetch()


def test_history_can_include_declared_corrections_but_not_unmarked_changes(reports):
    feed = reports.fetch()
    reports.now += timedelta(minutes=1)
    reports.values[HEAD - WEEK] = "0.79999"
    with pytest.raises(Conflict, match="冲突"):
        reports.fetch()
    reports.amended.add(HEAD - WEEK)
    revised = reports.fetch()
    assert feed.ids != revised.ids
    assert (
        rail.features(rail.propose(revised, now=reports.now).rule, revised, cutoff=reports.now)[
            "history"
        ][-2]
        == "79.999"
    )
    assert reports.saved(feed)["content"] == dumps(feed.rows)


def test_point_in_time_rejects_future_stale_missing_and_incomplete_receipts(reports):
    feed = reports.fetch()
    for offset in (timedelta(microseconds=-1), timedelta(minutes=20, seconds=1)):
        with pytest.raises(DataError):
            rail.propose(feed, now=NOW + offset)
    for delay in (None, timedelta(minutes=16), timedelta(seconds=-4)):
        reports.delay = delay
        with pytest.raises(DataError):
            reports.fetch()
    reports.delay = timedelta()
    reports.head = HEAD + 2 * WEEK
    with pytest.raises(DataError, match="尚未结束"):
        reports.fetch()
    reports.head = HEAD
    reports.now = NOW + 2 * WEEK
    with pytest.raises(DataError, match="过期"):
        rail.propose(reports.fetch(), now=reports.now)


def test_each_view_must_be_fresh_at_the_actual_cutoff(reports):
    reports.elapsed = timedelta(minutes=5)
    feed = reports.fetch()
    rule = rail.propose(feed, now=reports.now).rule
    # The older CSV is exactly 20 minutes old, then one microsecond too old.
    cutoff = reports.now + timedelta(minutes=15)
    assert rail.features(rule, feed, cutoff=cutoff)["horizon_steps"] == 4
    with pytest.raises(DataError, match="20 分钟"):
        rail.features(rule, feed, cutoff=cutoff + timedelta(microseconds=1))


def test_raw_and_capped_queries_never_admit_the_wrong_response_url(reports, monkeypatch):
    request = reports.feeds.request

    def wrong_filter(url, params):
        response = request(url, params)
        return replace(response, url=response.url.replace("BNSF", "UP"))

    monkeypatch.setattr(reports.feeds, "request", wrong_filter)
    with pytest.raises(Conflict, match="筛选"):
        reports.fetch()
    with pytest.raises(Conflict, match="筛选"):
        reports.fetch(rail._close(HEAD))
    with reports.db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM checks") == 0


def test_secondary_read_cannot_precede_the_target_boundary(reports):
    reports.now, reports.head = END, TARGET
    reports.delay = timedelta(seconds=1)
    reports.elapsed = timedelta(milliseconds=600)
    with pytest.raises(DataError, match="HTTP 日期"):
        reports.fetch(END)
    with reports.db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 0


def test_evidence_and_feed_must_round_trip_without_substitution(reports):
    feed = reports.fetch()
    rule = rail.propose(feed, now=NOW).rule
    saved = reports.saved(feed)
    for invalid in (
        replace(feed, evidence=feed.evidence[:1]),
        replace(feed, evidence=feed.evidence[::-1]),
        replace(feed, evidence=feed.evidence[:1] * 2),
        replace(feed, domain="price"),
        replace(feed, metric="other"),
        replace(feed, unit="ratio"),
        replace(feed, precision=True),
        replace(feed, source=rail.CSV),
        replace(feed, revised=True),
        replace(feed, next_release=END),
        replace(feed, entity=replace(feed.entity, external_id="UP")),
        replace(feed, rows=feed.rows[1:]),
        replace(feed, rows=[*feed.rows[:-1], dict(feed.last, value="80.578")]),
        replace(feed, rows=[*feed.rows[:-1], dict(feed.last, amended=False)]),
        replace(feed, rows=[*feed.rows[:-1], dict(feed.last, note="arbitrary")]),
    ):
        with pytest.raises(DataError):
            rail.features(rule, invalid, cutoff=NOW)
        with pytest.raises(DataError):
            rail.verify_document(invalid, saved)
    for i in (0, 1):
        doc = reports.saved(feed, i)
        for field, value in (
            ("content", "[]"),
            ("summary", "different"),
            ("digest", "0" * 64),
            ("title", "different"),
            ("url", rail.SOURCE),
            ("published_at", iso(NOW)),
            ("available_at", iso(END)),
            ("id", feed.ids[1 - i]),
            ("version", 80),
            ("isolation", "screened"),
            ("trust", "primary"),
            ("retention", "full"),
            ("source", "www.stb.gov"),
            ("metadata", "{}"),
        ):
            with pytest.raises(Conflict):
                rail.verify_document(feed, {**doc, field: value})
        for field, value in (
            ("server_at", None),
            ("checked_at", iso(END)),
            ("through", "2027-01-15"),
            ("summary", "different"),
        ):
            evidence = feed.evidence.copy()
            evidence[i] = {**evidence[i], field: value}
            with pytest.raises(DataError):
                rail.verify_document(replace(feed, evidence=evidence), saved)


def test_views_must_be_complete_unique_and_identical(reports):
    for endpoint, edit in (
        (rail.CSV, lambda rows: "column,column\na,b\n"),
        (rail.CSV, lambda rows: "abc,xyz\na,b,c\n"),
        (rail.RECORDS, lambda rows: '{"total_count":1,"total_count":0,"results":[]}'),
        (rail.RECORDS, lambda rows: dumps(dict(total_count=True, results=rows))),
        (rail.RECORDS, lambda rows: dumps(dict(total_count=24, results=rows))),
        (rail.RECORDS, lambda rows: dumps(dict(total_count=25, results=rows[1:]))),
        (rail.CSV, lambda rows: rows.reverse()),
        (rail.CSV, lambda rows: rows.__delitem__(3)),
    ):
        reports.edit = {endpoint: edit}
        with pytest.raises(DataError):
            reports.fetch()
    for edit in (
        lambda rows: rows.__setitem__(4, rows[5]),
        lambda rows: rows.reverse(),
        lambda rows: rows.__delitem__(2),
    ):
        reports.edit = {rail.RECORDS: edit, rail.CSV: edit}
        with pytest.raises(DataError):
            reports.fetch()
    with reports.db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 0


@pytest.mark.parametrize("endpoint", [rail.RECORDS, rail.CSV])
def test_official_schema_cannot_be_replaced_or_reinterpreted(reports, endpoint):
    wrong = {
        "railroad_aar_reporting_mark": "UP",
        "railroad_name": "OTHER RAILWAY",
        "measure_name_full": "Percentage of shipments in intermodal service",
        "measure_name_abbreviation": "percentage_manifest_delivered_48_hours",
        "measure_name_analytics": "percentage_manifest_delivered_48_hours",
        "sub_measure": "Chicago",
        "sub_measure_analytics": "CHICAGO",
        "agency_name_abbreviation": "OTHER",
        "report_regulation": "49_CFR_1250",
        "report_name_abbreviation": "other",
        "report_name_full": "OTHER",
        "report_line_number": 2,
        "report_office_abbreviation": "OP",
        "report_collection_frequency": "monthly",
        "omb_control_number": "2140-0000",
        "measure_scale": 100,
        "measure_units": "percent",
        "measure_data_type": "decimal(18,3)",
        "measure_confidentiality": "Restricted",
        "report_amended_boolean": 2,
        "fact_value": 0.80578,
        "fact_value_analytics": 0.80578,
        "report_period_start_date": "2026-12-11",
        "report_period_start_date_analytics": "2026-12-13",
        "report_period_end_date": "2026-12-17",
        "report_period_end_date_analytics": "2026-12-19",
    }
    assert set(wrong) == set(_wire(HEAD, "0.80577", 0))
    for field, value in wrong.items():
        reports.edit = {endpoint: lambda rows, k=field, v=value: rows[0].update({k: v})}
        with pytest.raises(DataError):
            reports.fetch()
    for key in ("fact_value", "measure_units", "report_amended_boolean", "sub_measure"):

        def missing(rows, field=key):
            for row in rows:
                del row[field]

        reports.edit = {endpoint: missing}
        with pytest.raises(Conflict):
            reports.fetch()
    for extra in ({"numerator": 8, "denominator": 10}, {"dimension": "SYSTEM"}):

        def added(rows, fields=extra):
            for row in rows:
                row.update(fields)

        reports.edit = {endpoint: added}
        with pytest.raises(Conflict):
            reports.fetch()


def test_reject_legacy_wire_untyped_flags_and_non_numeric_ratios(reports):
    legacy = dict(
        railroad_aar_reporting_mark="BNSF",
        measure_name_analytics="percentage_manifest_delivered_24_hours",
        report_period_start_date_analytics="2026-12-12",
        report_period_end_date_analytics="2026-12-18",
        measure_value_analytics=0.80577,
        amended=0,
        unit_of_measure="Percentage",
        dimension=None,
        numerator=None,
        denominator=None,
    )
    with pytest.raises(Conflict):
        rail._project(legacy, exported=False)
    for changes in (
        {"report_amended_boolean": False},
        {"report_amended_boolean": "0"},
        {"measure_scale": True},
        {"report_line_number": True},
        {"measure_units": ""},
        *(
            {"fact_value": v, "fact_value_analytics": v}
            for v in ("0.80577", -0.01, 1.01, 0.805771, 80.577, None, True)
        ),
    ):
        reports.edit = {rail.RECORDS: lambda rows, fields=changes: rows[0].update(fields)}
        with pytest.raises(DataError):
            reports.fetch()


def test_disagreeing_but_well_formed_reports_cannot_settle(reports):
    from predictor.nextgen import settlement

    qid = rail.propose(reports.fetch(), now=NOW).enroll(reports.db)
    reports.now, reports.head = END + timedelta(days=5), TARGET
    reports.edit[rail.CSV] = lambda rows: rows[0].update(
        fact_value=0.80001, fact_value_analytics=0.80001
    )
    result = settlement.settle(reports.db, qid, feeds=reports.feeds)
    assert result["status"] == "review" and result["outcome"] is None
    assert result["scored"] == 0 and "CSV" in result["reason"]
    with reports.db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM resolutions") == 0


@pytest.mark.parametrize(
    ("raw", "pct"),
    [
        ("0", "0.000"),
        ("0.1", "10.000"),
        ("0.00001", "0.001"),
        ("0.899990", "89.999"),
        ("1.0", "100.000"),
    ],
)
def test_exact_percentage_grid(raw, pct):
    assert rail._week("2026-12-12", "2026-12-18", raw, 0)["value"] == pct


def test_same_invalid_calendar_cannot_pass_both_views(reports):
    for start, end in (
        ("2026-12-13", "2026-12-18"),
        ("2026-12-11", "2026-12-17"),
        ("20261212", "20261218"),
        ("12/12/2026", "12/18/2026"),
    ):

        def changed(rows, start=start, end=end):
            rows[0].update(
                report_period_start_date=start,
                report_period_start_date_analytics=start,
                report_period_end_date=end,
                report_period_end_date_analytics=end,
            )

        reports.edit = {rail.RECORDS: changed, rail.CSV: changed}
        with pytest.raises(DataError):
            reports.fetch()
