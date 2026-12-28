"""Synthetic public responses, temp-only SQLite and no model, live client or enrollment."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, localcontext
from email.utils import format_datetime

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import bls_changes as bc
from predictor.nextgen import calendars, engines, research
from predictor.nextgen.common import Config, dumps, instant, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore
from predictor.nextgen.rules import Observation, Rule, resolve
from predictor.nextgen.sources import FRED, Conflict, DataError, Feeds, Response, _day

NOW = instant("2026-12-27T08:00Z")
CPI_AT = instant("2027-01-13T13:30Z")
JOBS_AT = instant("2027-01-08T13:30Z")
TARGET = "2026-12-01"


class TempConfig(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path):
    cfg = TempConfig.model_construct(
        home=tmp_path,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(cfg, clock=lambda: NOW)
    assert not ledger.pg and ledger.init()
    yield ledger
    counts = ledger.integrity()
    assert not any(
        counts[k] for k in ("jobs", "model_calls", "expenses", "questions", "resolutions")
    )


class Replies:
    """One mutable mock publication, including benchmark revisions and missing cells."""

    def __init__(self, db, name=bc.PAYROLLS):
        self.db = db
        self.name = name
        self.cpi = name == bc.CPI
        self.series = "CPIAUCSL" if self.cpi else "PAYEMS"
        self.bls = "CUSR0000SA0" if self.cpi else "CES0000000001"
        self.release = 10 if self.cpi else 50
        self.at = CPI_AT if self.cpi else JOBS_AT
        self.calendar = calendars.CPI if self.cpi else calendars.EMPLOYMENT
        self.calls = []
        self.initial = {}
        self.matrix = {}
        self.actual = []
        self.override = {}
        self.dates = set()
        self.server = None
        self.feeds = Feeds(
            db,
            transport=httpx.MockTransport(self.respond),
            settings=Settings.model_construct(fred_api_key="test-only-marker"),
        )
        # Each tuple contains two levels from a *single* monthly release.
        for i in range(47):
            p = date(2023 + i // 12, i % 12 + 1, 1)
            v = (p + timedelta(days=32)).replace(day=10 if self.cpi else 4)
            if self.cpi:
                a, b = f"{300 + i % 2}.000", f"300.{i % 5}00"
            else:
                a, b = str(158000 + 100 * (i % 4)), "158000"
            self.add(p.isoformat(), v.isoformat(), a, b)

    def add(self, p, v, current, previous):
        prev = (date.fromisoformat(p) - timedelta(days=1)).replace(day=1).isoformat()
        col = self.series + "_" + v.replace("-", "")
        self.initial[p] = dict(date=p, realtime_start=v, value=current)
        self.matrix.setdefault(p, {"date": p})[col] = current
        self.matrix.setdefault(prev, {"date": prev})[col] = previous
        self.dates.add(v)
        self.actual = [
            dict(
                year=month[:4],
                period="M" + month[5:7],
                value=value,
                footnotes=[{}] if self.cpi else [{"code": "P", "text": "preliminary"}],
            )
            for month, value in ((p, current), (prev, previous))
        ]
        self.actual[0]["latest"] = "true"
        return col

    def publish(self, current=None, previous=None):
        self.db.clock = lambda: self.at + timedelta(minutes=5)
        return self.add(
            TARGET,
            self.at.date().isoformat(),
            current or ("300.600" if self.cpi else "159100"),
            previous or ("300.000" if self.cpi else "159000"),
        )

    def respond(self, request):
        url = str(request.url.copy_with(query=None))
        params = request.url.params
        self.calls.append(url)
        stamp = self.server or self.db.clock()
        if url == "https://api.bls.gov/publicAPI/v2/timeseries/data/" + self.bls:
            assert not params
            body = dict(
                status="REQUEST_SUCCEEDED",
                Results={"series": [dict(seriesID=self.bls, data=self.actual)]},
            )
            kind = "bls"
        else:
            assert params["api_key"] == "test-only-marker"
            end = params["realtime_end"]
            body = dict(realtime_start="2008-01-01", realtime_end=end, offset=0)
            if url == "https://api.stlouisfed.org/fred/release/dates":
                kind = "dates"
                assert int(params["release_id"]) == self.release
                rows = [
                    dict(date=d, release_id=self.release) for d in sorted(self.dates) if d <= end
                ]
                body["release_dates"] = rows
            else:
                assert url == FRED and params["series_id"] == self.series
                kind = int(params["output_type"])
                assert kind in (2, 4)
                if kind == 4:
                    rows = [
                        dict(obs, realtime_end=end)
                        for obs in self.initial.values()
                        if obs["realtime_start"] <= end
                    ]
                else:
                    rows = [
                        {
                            k: v
                            for k, v in obs.items()
                            if k == "date" or k[-8:] <= end.replace("-", "")
                        }
                        for p, obs in self.matrix.items()
                        if p <= end
                    ]
                body.update(
                    observation_start="2008-01-01",
                    observations=rows[::-1],
                    output_type=kind,
                    units="lin",
                    file_type="json",
                )
            body["count"] = len(rows)
        body.update(self.override.get(kind, {}))
        return httpx.Response(200, json=body, headers={"Date": format_datetime(stamp, usegmt=True)})

    def fetch(self, **kwargs):
        return bc.fetch(self.feeds, self.name, **kwargs)

    def propose(self, feed=None, **kwargs):
        return bc.propose(
            feed or self.fetch(),
            now=self.db.clock(),
            _calendar=(TARGET, self.at, self.calendar),
            **kwargs,
        )


@pytest.mark.parametrize("name,default,unit", [(bc.CPI, "0.2", "%"), (bc.PAYROLLS, "100000", "人")])
def test_independent_research_and_equal_threshold_settlement(db, name, default, unit):
    mock = Replies(db, name)
    assert bc.supports(name) and not bc.supports("macro:" + mock.series)
    feed = mock.fetch()
    proposal = mock.propose(feed)
    r = proposal.rule
    assert (r.operator, r.threshold, r.unit, r.period) == ("gt", Decimal(default), unit, TARGET)
    assert proposal.deadline == mock.at - timedelta(minutes=1)
    assert r.window_start == _day(TARGET) and r.window_end == mock.at
    x = bc.features(r, feed, cutoff=NOW)
    assert x["history"] == [row["value"] for row in feed.rows]
    study = research.Study({}, r, NOW, "test")
    study.read(db, feed, "specialist", x)
    assert study.ids == feed.ids
    arms = engines.predict(**x, cutoff_at=NOW, available_at=[NOW] * len(feed.rows))
    assert research.outside_view(r, x, arms["baseline"])["sample"] == len(feed.rows)
    cases = bc.examples(feed, r, x)
    assert cases["hit_count"] == sum(Decimal(v) > r.threshold for v in x["history"])
    assert cases["hit_count"] + cases["miss_count"] == len(feed.rows)
    with pytest.raises(Conflict):
        bc.examples(feed, r, dict(x, history=["0"]))
    with pytest.raises(DataError, match="尚未到达"):
        bc.reported(r, feed, feed.evidence[0])
    mock.publish()
    after = mock.fetch()
    saved = EvidenceStore(db).read(after.ids[0], as_of=db.clock(), strict=True)
    value, observed, known, stat = bc.reported(r, after, saved)
    assert (value, observed, known, stat) == (r.threshold, r.window_start, mock.at, None)
    obs = Observation(
        **r.model_dump(
            include=(set(Observation.model_fields) & set(Rule.model_fields)) - {"version"}
        ),
        version="first_release",
        evidence_id=saved["id"],
        value=value,
        observed_at=observed,
        published_at=known,
        available_at=after.fetched_at,
        retrieved_at=after.fetched_at,
        complete=True,
        exceptions_checked=True,
    )
    assert resolve(r, [obs], now=db.clock()).outcome == 0
    with db.tx() as t:
        retained = dumps([t.all("SELECT * FROM evidence"), t.all("SELECT * FROM citations"), saved])
    assert "test-only-marker" not in retained and "api_key" not in retained


def test_revisions_never_subtract_consecutive_initial_levels(db):
    mock = Replies(db)
    mock.matrix["2024-12-01"]["PAYEMS_20250104"] = "159536"
    mock.initial["2024-12-01"]["value"] = "159536"
    mock.matrix["2025-01-01"]["PAYEMS_20250204"] = "159069"
    mock.initial["2025-01-01"]["value"] = "159069"
    mock.matrix["2024-12-01"]["PAYEMS_20250204"] = "158926"
    mock.matrix["2024-12-01"]["PAYEMS_20250304"] = "158942"
    mock.matrix["2025-01-01"]["PAYEMS_20250304"] = "159067"
    row = next(x for x in mock.fetch().rows if x["period"] == "2025-01-01")
    assert (row["current"], row["previous"], row["value"]) == ("159069", "158926", "143000")
    assert row["previous_period"] == "2024-12-01"


@pytest.mark.parametrize(
    "current,previous,value",
    [
        ("319.086", "317.603", "0.5"),
        ("337.196", "337.476", "-0.1"),
        ("100.250", "100.000", "0.3"),
        ("99.750", "100.000", "-0.3"),
        ("99.999", "100.000", "0.0"),
    ],
)
def test_one_decimal_signed_cpi_isolated_from_decimal_context(db, current, previous, value):
    mock = Replies(db, bc.CPI)
    mock.publish(current, previous)
    with localcontext() as ctx:
        ctx.prec = 3
        assert mock.fetch().last["value"] == value


@pytest.mark.parametrize(
    "fault",
    [
        "missing_previous",
        "missing_current",
        "missing_initial",
        "missing_release",
        "stale_bls",
        "revised",
        "wrong_previous",
        "wrong_current",
        "no_latest",
        "not_preliminary",
        "bls_missing",
        "old_receipt",
        "later_vintage_only",
    ],
)
def test_uncertain_first_release_never_supplies_a_label(db, fault):
    mock = Replies(db)
    rule = mock.propose().rule
    col = mock.publish()
    if fault == "missing_previous":
        mock.matrix["2026-11-01"][col] = "."
    elif fault == "missing_current":
        mock.matrix[TARGET].pop(col)
    elif fault == "missing_initial":
        mock.initial[TARGET]["value"] = "."
    elif fault == "missing_release":
        mock.dates.remove("2027-01-08")
    elif fault == "stale_bls":
        mock.actual = mock.actual[1:]
    elif fault == "revised":
        mock.actual[0]["footnotes"] = [{"code": "R"}]
    elif fault == "wrong_previous":
        mock.actual[1]["value"] = "158999"
    elif fault == "wrong_current":
        mock.actual[0]["value"] = "159101"
    elif fault == "no_latest":
        mock.actual[0].pop("latest")
    elif fault == "not_preliminary":
        mock.actual[0]["footnotes"] = [{}]
    elif fault == "bls_missing":
        mock.override["bls"] = {"status": "REQUEST_FAILED"}
    elif fault == "old_receipt":
        mock.server = mock.at - timedelta(seconds=1)
    elif fault == "later_vintage_only":
        db.clock = lambda: mock.at + timedelta(days=2)
        for p in [TARGET, "2026-11-01"]:
            mock.matrix[p]["PAYEMS_20270109"] = mock.matrix[p].pop(col)
    feed = mock.fetch()
    with pytest.raises(DataError) as exc:
        bc.reported(rule, feed, feed.evidence[0])
    assert not isinstance(exc.value, Conflict)
    with pytest.raises(DataError):
        mock.propose(feed)


@pytest.mark.parametrize(
    "fault",
    [
        "bad_date",
        "identity",
        "wrong_column",
        "wrong_initial",
        "earlier_cell",
        "units",
        "future",
        "zero",
        "nonfinite",
        "fractional_jobs",
        "truncation",
        "duplicate_month",
        "wrong_output",
        "duplicate_bls",
        "wrong_release",
    ],
)
def test_malformed_or_conflicting_data_fails_closed_without_persisting(db, fault):
    mock = Replies(db)
    col = mock.publish()
    if fault == "bad_date":
        mock.initial[TARGET]["date"] = "2026-12-02"
    elif fault == "identity":
        mock.override["bls"] = {"Results": {"series": [{"seriesID": "CES0500000001"}]}}
    elif fault == "wrong_column":
        mock.matrix[TARGET]["UNRATE_20270108"] = mock.matrix[TARGET].pop(col)
    elif fault == "wrong_initial":
        mock.initial[TARGET]["value"] = "159101"
    elif fault == "earlier_cell":
        mock.matrix[TARGET]["PAYEMS_20270107"] = "159100"
    elif fault == "units":
        mock.override[2] = {"units": "pch"}
    elif fault == "future":
        mock.initial[TARGET]["realtime_start"] = "2027-01-09"
        mock.override[4] = {"realtime_end": "2027-01-09"}
    elif fault in ("zero", "nonfinite", "fractional_jobs"):
        mock.matrix["2026-11-01"][col] = {
            "zero": "0",
            "nonfinite": "NaN",
            "fractional_jobs": "159000.2",
        }[fault]
    elif fault == "truncation":
        mock.override[2] = {"count": 999}
    elif fault == "duplicate_month":
        mock.initial[TARGET]["date"] = "2026-11-01"
    elif fault == "wrong_output":
        mock.override[4] = {"output_type": 1}
    elif fault == "duplicate_bls":
        mock.actual.append(mock.actual[1])
    elif fault == "wrong_release":
        mock.override["dates"] = {
            "release_dates": [dict(release_id=10, date="2027-01-08")],
            "count": 1,
        }
    with pytest.raises(DataError):
        mock.fetch()
    assert db.integrity()["evidence"] == 0


def test_calendar_required_and_manual_guard_only_after_403(db):
    class Unavailable:
        def request(self, url):
            raise DataError("www.bls.gov HTTP 403")

    mock = Replies(db)
    feed = mock.fetch()
    with pytest.raises(DataError, match="日历"):
        bc.propose(feed, now=NOW)
    calendars.refresh(db, feeds=Unavailable())
    with pytest.raises(DataError, match="参考表"):
        bc.propose(feed, now=NOW, db=db)
    calendars.install_reference(db)
    item = bc.propose(feed, now=NOW, db=db)
    assert item.rule.window_end == JOBS_AT and item.deadline == _day("2027-01-08")
    assert item.params["calendar"] == calendars.EMPLOYMENT

    class Official:
        def request(self, url):
            if url != calendars.EMPLOYMENT:
                raise DataError("unavailable")
            page = b"""<h2>Schedule of Releases for the Employment Situation</h2>
                <table class="release-list"><tr><th>Reference Month</th><th>Release Date</th>
                <th>Release Time</th></tr><tr><td>December 2026</td><td>Jan. 08, 2027</td>
                <td>08:30 AM</td></tr></table>"""
            return Response(url, page, NOW, NOW)

    calendars.refresh(db, feeds=Official())
    assert bc.propose(feed, now=NOW, db=db).deadline == JOBS_AT - timedelta(minutes=1)


def test_clock_guards_endpoints_and_version_integrity(db):
    mock = Replies(db)
    feed = mock.fetch()
    rule = mock.propose(feed).rule
    for p, at, url in [
        ("2027-01-01", JOBS_AT, mock.calendar),
        (TARGET, JOBS_AT, calendars.CPI),
        (TARGET, JOBS_AT + timedelta(hours=1), mock.calendar),
    ]:
        with pytest.raises(DataError):
            bc.propose(feed, now=NOW, _calendar=(p, at, url))
    for kwargs in (
        dict(days=1),
        dict(measurement="value"),
        dict(threshold=1.2),
        dict(operator="occurs"),
    ):
        with pytest.raises(ValueError):
            mock.propose(feed, **kwargs)
    for cutoff in [NOW - timedelta(seconds=1), NOW + timedelta(minutes=21)]:
        with pytest.raises(DataError):
            bc.features(rule, feed, cutoff=cutoff)
    mock.publish()
    db.clock = lambda: JOBS_AT - timedelta(seconds=1)
    early = mock.fetch()
    with pytest.raises(DataError, match="尚未到达"):
        bc.reported(rule, early, early.evidence[0])
    assert early.last["period"] < TARGET and "bls" not in early.last
    db.clock = lambda: JOBS_AT
    after = mock.fetch()
    doc = after.evidence[0]
    assert bc.reported(rule, after, doc)[0] == 100000
    with pytest.raises(DataError):
        bc.features(rule, after, cutoff=JOBS_AT)
    with pytest.raises(DataError):
        bc.reported(rule, replace(after, revised=True), doc)
    with pytest.raises(Conflict):
        bc.reported(rule, after, dict(doc, content="[]"))
    with pytest.raises(Conflict):
        bc.reported(rule.model_copy(update={"unit": "千人"}), after, doc)
    with pytest.raises(Conflict):
        bc.reported(rule.model_copy(update={"window_end": JOBS_AT - timedelta(days=1)}), after, doc)
    with pytest.raises(DataError):
        bc.reported(
            rule.model_copy(update={"window_end": JOBS_AT - timedelta(minutes=30)}), after, doc
        )
    db.clock = lambda: JOBS_AT + timedelta(days=32)
    mock.add("2027-01-01", "2027-02-05", "159111", "159112")
    rolled = mock.fetch()
    with pytest.raises(DataError, match="滚动"):
        bc.reported(rule, rolled, rolled.evidence[0])


def test_no_network_without_authorization_or_for_unknown_name(db):
    mock = Replies(db)
    with pytest.raises(DataError):
        bc.fetch(mock.feeds, "macro:PAYEMS")
    mock.feeds.settings = Settings.model_construct(fred_api_key="")
    with pytest.raises(DataError):
        mock.fetch()
    assert not mock.calls


def test_transport_failure_cannot_leave_a_partial_projection_or_expose_auth(db):
    def broken(request):
        raise httpx.ConnectError(str(request.url), request=request)

    mock = Replies(db)
    mock.feeds.transport = httpx.MockTransport(broken)
    with pytest.raises(ConnectionError) as exc:
        mock.fetch()
    assert "api_key" not in str(exc.value) and "test-only-marker" not in str(exc.value)
    assert db.integrity()["evidence"] == 0


def test_same_day_correction_of_both_sources_is_a_conflict_even_if_delta_is_unchanged(db):
    mock = Replies(db)
    mock.publish()
    first = mock.fetch()
    assert mock.fetch().ids == first.ids
    mock.publish(current="159101", previous="159001")
    with pytest.raises(Conflict, match="同一观察月"):
        mock.fetch()
    assert db.integrity()["evidence"] == 1
    retained = EvidenceStore(db).read(first.ids[0], as_of=db.clock(), strict=True)
    assert retained["content"] == dumps(first.rows)


def test_stale_pair_cannot_hide_a_new_incomplete_month(db):
    mock = Replies(db)
    previous = mock.actual
    col = mock.publish()
    mock.actual = previous
    mock.matrix["2026-11-01"].pop(col)
    feed = mock.fetch()
    assert feed.last["period"] == "2026-11-01" and "bls" not in feed.last
    with pytest.raises(DataError, match="尚未核实"):
        mock.propose(feed)


def test_later_revision_preserves_history_but_blocks_rolling_certification(db):
    mock = Replies(db)
    rule = mock.propose().rule
    mock.publish()
    db.clock = lambda: JOBS_AT + timedelta(days=2)
    mock.matrix["2026-11-01"]["PAYEMS_20270109"] = "159001"
    revised = mock.fetch()
    assert revised.last["value"] == "100000"
    assert list(bc.replay(revised))[-1]["resolution"]["outcome"] == 0
    with pytest.raises(DataError, match="尚未核实"):
        bc.reported(rule, revised, revised.evidence[0])


def test_custom_comparison_and_summer_clock(db):
    mock = Replies(db, bc.CPI)
    feed = mock.fetch()
    r = mock.propose(feed, operator="le", threshold="-.1").rule
    assert bc.features(r, feed, cutoff=NOW)["threshold"] == "-0.1"
    mock.at = instant("2027-07-14T12:30Z")
    db.clock = lambda: instant("2027-06-20T10:00Z")
    mock.add("2027-05-01", "2027-06-10", "301.000", "300.000")
    feed = mock.fetch()
    calendar = ("2027-06-01", mock.at, calendars.CPI)
    assert bc.propose(feed, now=db.clock(), _calendar=calendar).rule.window_end == mock.at
    with pytest.raises(DataError):
        bc.propose(
            feed, now=db.clock(), _calendar=(calendar[0], mock.at + timedelta(hours=1), calendar[2])
        )


def test_missing_cpi_breaks_history_without_imputation_and_resume_is_adjacent(db):
    mock = Replies(db, bc.CPI)
    mock.initial["2025-10-01"]["value"] = "."
    mock.matrix["2025-10-01"]["CPIAUCSL_20251210"] = "."
    feed = mock.fetch()
    months = [r["period"] for r in feed.rows]
    assert "2025-10-01" not in months and "2025-11-01" not in months
    rule = mock.propose(feed).rule
    x = bc.features(rule, feed, cutoff=NOW)
    assert [len(s) for s in x["prior_segments"]] == [33]
    assert len(x["history"]) == 12
    assert engines.predict(**x)["baseline"]["parameters"]["excluded_gap_indices"] == [33]
    samples = {s["rule"]["period"]: s for s in bc.replay(feed)}
    assert samples["2025-10-01"]["resolution"]["status"] == "pending"
    assert "2025-11-01" not in samples and "2025-12-01" not in samples
    assert samples["2026-01-01"]["resolution"]["status"] == "verified"


def test_concurrent_release_is_not_an_observable_one_month_lag(db):
    mock = Replies(db)
    october = "2026-10-01"
    mock.initial[october].update(realtime_start="2026-12-04", value="158000")
    mock.matrix[october].pop("PAYEMS_20261104")
    mock.matrix["2026-09-01"]["PAYEMS_20261204"] = "158105"
    feed = mock.fetch()
    assert feed.rows[-2]["value"] == "-105000"
    assert feed.last["vintage"] == feed.rows[-2]["vintage"]
    x = bc.features(mock.propose(feed).rule, feed, cutoff=NOW)
    assert x["history"] == [feed.last["value"]] and x["prior_segments"][-1][-1] == "-105000"
    simultaneous = list(bc.replay(feed))[-1]
    assert simultaneous["rule"]["period"] == "2026-11-01"
    assert simultaneous["resolution"]["status"] == "excluded" and not simultaneous["arms"]


@pytest.mark.parametrize("name", [bc.CPI, bc.PAYROLLS])
def test_replay_target_and_later_revisions_cannot_affect_forecast_or_clock(db, name):
    mock = Replies(db, name)
    rule = mock.propose().rule
    mock.publish()
    db.clock = lambda: mock.at + timedelta(days=2)
    first = mock.fetch()
    assert list(bc.replay(first)) == list(bc.replay(first))
    sample = list(bc.replay(first))[-1]
    assert sample["rule"]["period"] == TARGET and sample["resolution"]["outcome"] == 0
    assert sample["resolution"]["observation"]["version"] == "first_release"
    assert not sample["production_eligible"] and set(sample["arms"]) == {"baseline", "specialist"}
    assert sample["history_slice"][1] == sample["resolution"]["target_slice"][0]
    assert sample["rule"]["threshold"] == ("0.2" if mock.cpi else "100000")
    revised = mock.publish(current="301.400" if mock.cpi else "159150")
    later = mock.series + "_" + (mock.at.date() + timedelta(days=1)).strftime("%Y%m%d")
    mock.matrix[TARGET][later] = "250.000" if mock.cpi else "140000"
    db.clock = lambda: mock.at + timedelta(days=2)
    second = mock.fetch()
    assert second.last["column"] == revised
    other = list(bc.replay(second))[-1]
    assert other["resolution"]["outcome"] == 1
    before = instant(mock.at.date().isoformat() + "T11:59Z") + timedelta(days=1)
    pending = list(bc.replay(first, end=before))[-1]
    assert pending["resolution"]["status"] == "pending"
    assert "observation" not in pending["resolution"]
    for field in ("cutoff_at", "rule_sha256", "history_sha256", "features_sha256", "arms"):
        assert sample[field] == other[field] == pending[field]
    n_calls = len(mock.calls)
    old = mock.fetch(end=before)
    assert len(mock.calls) == n_calls + 3 and old.last["period"] == "2026-11-01"
    assert "bls" not in old.last
    assert list(bc.replay(old, end=before))[-1]["arms"] == sample["arms"]
    known = mock.fetch(end=before + timedelta(minutes=1))
    assert known.last["period"] == TARGET and "bls" not in known.last
    with pytest.raises(DataError, match="尚未核实"):
        bc.reported(rule, known, known.evidence[0])


def test_tamper_detection_recomputes_the_two_levels_even_after_rehashing(db):
    mock = Replies(db)
    feed = mock.fetch()
    broken = deepcopy(feed)
    broken.rows[-2]["previous"] = "111111"
    with pytest.raises(Conflict, match="摘要"):
        list(bc.replay(broken))
    broken.evidence[0]["digest"] = sha(dumps(broken.rows).encode())
    with pytest.raises(Conflict, match="复算"):
        list(bc.replay(broken))
