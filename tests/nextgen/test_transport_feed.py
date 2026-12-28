"""EIA Table 1/2 aggregate facts, with small in-memory HTTP and spreadsheet fixtures."""

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from email.utils import format_datetime
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest

from predictor.nextgen import engines, replay, sources, transport
from predictor.nextgen.common import Config, dumps, instant, iso, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.rules import Observation, Rule, resolve
from predictor.nextgen.sources import Conflict, DataError, Feeds

NOW = instant("2026-12-27T08:00:00Z")
WEEK = timedelta(weeks=1)
FIRST = date(2023, 12, 29)
# U.S. Energy Information Administration, WPSR editions 2024-01-04 to 2026-12-23.
# Weekly gross imports including SPR, thousand barrels/day. No rounded summaries.
VOLUMES = list(
    map(
        int,
        """
6895 6241 7420 5580 5605 6907 6470 6654 6385 7222 5491 6278 6702
6618 6434 6461 6497 6772 6969 6744 6663 6769 7058 8304 7054 6611
6547 6760 7037 6871 6953 6224 6285 6652 6560 5792 6867 6322 6456
6628 6239 5529 6431 5975 6240 6509 7684 6083 7290 5984 6649 6471
6926 6428 6124 6745 6448 6915 6309 5820 5919 5813 5470 5385 6195
6466 6189 6001 5589 5498 6056 5841 6089 6351 6346 6176 5504 5944
6919 6013 6379 5976 6136 5962 6920 6497 6234 6742 6271 5692 6495
5833 6403 5525 5918 5051 5924 5222 5950 6436 5981 6589 6525 6086
4953 6339 7092 6447 5642 6201 6805 6524 6659 6324 6422 7194 6464
6454 6324 5291 6078 5750 5477 5901 6016 5212 6397 5888 5134 5570
5279 5629 5689 5806 5683 6198 7339 6593 6158 6770 6824 7058 5877
5698 6840 6049 5758 6374 6374 6698 5576 6250 5704 6444 5500 6453
""".split(),
    )
)
LABEL = "Weekly U.S. Imports of Crude Oil  (thousand barrels per day)"
HEADER = "Release_Date,Date,Description,Sourcekey,Frequency,Value,Units,Suppression_Flag"


@pytest.fixture
def db(tmp_path):
    config = Config.model_construct(
        home=tmp_path,
        database_url=None,
        provider="none",
        daily_cny=0,
        monthly_cny=0,
        model_enabled=False,
        search_enabled=False,
    )
    ledger = Ledger(config, clock=lambda: NOW)
    assert not ledger.pg and ledger.home == tmp_path.resolve()
    ledger.init()
    return ledger


def _book(values, *, edits=()):
    week = FIRST + (len(values) - 1) * WEEK
    release = week + timedelta(days=5)
    meta = {
        "B3": "U.S. Petroleum Balance Sheet",
        "B8": "Data 2",
        "C8": "Petroleum Supply",
        "E8": "Weekly",
        "F8": week.strftime("%m/%d/%Y"),
        "B11": "Release Date:",
        "C11": release.strftime("%m/%d/%Y"),
        "B12": "Next Release Date:",
        "C12": (release + WEEK).strftime("%m/%d/%Y"),
        "C16": "Energy Information Administration",
    }
    strings = []

    def row(text):
        parts = []
        for ref, value in text.items():
            parts.append(f'<c r="{ref}" t="s"><v>{len(strings)}</v></c>')
            strings.append(value)
        return "<row>" + "".join(parts) + "</row>"

    contents = row(meta)
    entries = [
        row({"B1": "Data 2: Petroleum Supply"}),
        row({"A2": "Sourcekey", "F2": "WCRIMUS2"}),
        row({"A3": "Date", "F3": LABEL}),
    ]
    origin = (FIRST - date(1899, 12, 30)).days
    for i, value in enumerate(values):
        n = i + 4
        entries.append(
            f'<row r="{n}"><c r="A{n}"><v>{origin + i * 7}</v></c>'
            f'<c r="F{n}"><v>{value}</v></c></row>'
        )
    xml = "<worksheet><sheetData>{}</sheetData></worksheet>"
    parts = {
        "sharedStrings": "<sst>" + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>",
        "worksheets/sheet1": xml.format(contents),
        "worksheets/sheet3": xml.format("".join(entries)),
    }
    out = BytesIO()
    with ZipFile(out, "w") as book:
        for name, body in parts.items():
            for old, new in edits:
                body = body.replace(old, new)
            book.writestr("xl/" + name + ".xml", body)
    return out.getvalue()


def _files(values=VOLUMES, *, edits=(), **meta):
    week = FIRST + (len(values) - 1) * WEEK
    released = (week + timedelta(days=5)).isoformat()
    prefix = f"{released},{week},{LABEL},WCRIMUS2,"
    table = "\n".join(
        [
            HEADER,
            prefix + "4-Week,6025.0,thousand barrels per day,",
            prefix + f"Weekly,{values[-1]}.0,thousand barrels per day,",
            prefix + "Change from Prior Week,953.0,thousand barrels per day,",
        ]
    )
    clock = {
        "source": "U.S. Energy Information Administration",
        "release_name": "Weekly Petroleum Status Report",
        "periodicity": "Weekly",
        "release_date": released,
        "release_time": "10:30 am",
        "time_period": {"end_date": week.isoformat()},
        **meta,
    }
    return {
        transport.WORKBOOK: _book(values, edits=edits),
        transport.TABLE: table.encode(),
        transport.CLOCK: dumps({"metadata": clock}).encode(),
    }


def _fetch(db, files=None, *, at=NOW, lag=timedelta(), end=None):
    db.clock = lambda: at
    files = files or _files()

    def serve(request):
        assert request.method == "GET" and not request.url.query
        headers = {"Date": format_datetime(at - lag)} if lag is not None else {}
        return httpx.Response(200, content=files[str(request.url)], headers=headers)

    feeds = Feeds(db, settings=object(), transport=httpx.MockTransport(serve))
    return transport.fetch(feeds, transport.IMPORTS, end=end)


def _read(db, feed):
    return Feeds(db, settings=object()).store.read(feed.ids[0], as_of=db.clock(), strict=True)


def test_official_issue_enrollment_and_supply_model(db):
    assert transport.PANEL == {"supply:eia:crude_imports": {}}
    assert transport.supports(transport.IMPORTS)
    assert not transport.supports("supply:eia:crude")
    with pytest.raises(DataError):
        transport.fetch(Feeds(db, settings=object()), "supply:eia:crude")
    feed = _fetch(db, lag=-timedelta(seconds=2))
    assert feed.domain == "supply" and feed.metric == "WCRIMUS2" and feed.unit == "千桶/日"
    assert feed.last == dict(
        period="2026-12-18", value=6453, at=iso("2026-12-18T12:00:00Z"), release_date="2026-12-23"
    )
    assert len(feed.rows) == 156 and json.loads(_read(db, feed)["content"]) == feed.rows
    assert feed.evidence[0]["published_at"] == iso("2026-12-23T15:30:00Z")
    assert feed.next_release == instant("2026-12-30T15:30:00Z")
    assert _fetch(db, at=NOW + timedelta(seconds=1)).ids == feed.ids
    proposal = transport.propose(feed, now=NOW)
    rule = proposal.rule
    assert rule.period == "2026-12-25" and rule.threshold == Decimal("6453")
    assert rule.window_end == feed.next_release and rule.window_start == instant(
        "2026-12-25T12:00:00Z"
    )
    assert proposal.deadline == instant("2026-12-30T05:00:00Z")
    assert rule.measurement == "value" and rule.revision_policy == "exact"
    assert proposal.enroll(db, "benchmark") == proposal.enroll(db, "benchmark")
    x = transport.features(rule, feed, cutoff=NOW)
    assert x["history"] == VOLUMES and x["horizon_steps"] == 1 and x["season_steps"] == 52
    arms = engines.predict(**x, cutoff_at=NOW, available_at=[feed.fetched_at] * len(VOLUMES))
    assert arms["specialist"]["method"] == "seasonal_change"
    assert arms["baseline"]["parameters"]["hits"] == 76
    with db.tx() as tx:
        assert tx.scalar("SELECT COUNT(*) FROM evidence") == 2
        assert tx.scalar("SELECT COUNT(*) FROM checks") == 4
        assert tx.scalar("SELECT COUNT(*) FROM questions") == 1


@pytest.mark.parametrize(
    "old,new",
    [
        ("Weekly,6453.0", "Weekly,6453.1"),
        ("Weekly,6453.0", "Weekly,NaN"),
        ("Weekly,6453.0", "Weekly,-1"),
        ("Weekly,6453.0", "Weekly,0"),
        ("Weekly,6453.0", "Weekly,6454.0"),
        ("6453.0,thousand", "6453.0,million"),
        ("Weekly,6453", "4-Week,6453"),
        ("4-Week,6025", "Weekly,6025"),
        ("WCRIMUS2,Weekly", "WCEIMUS2,Weekly"),
        ("U.S. Imports", "U.S. Net Imports"),
        ("Suppression_Flag", "Suppression_Flag,Revision"),
        ("per day,", "per day,W"),
        ("2026-12-23", "2026-12-24"),
        ("2026-12-18", "2026-12-17"),
    ],
)
def test_unavailable_conflicting_ambiguous_or_suppressed_csv(db, old, new):
    files = _files()
    files[transport.TABLE] = files[transport.TABLE].replace(old.encode(), new.encode())
    with pytest.raises(DataError):
        _fetch(db, files)
    with db.tx() as tx:
        assert tx.scalar("SELECT count(*) FROM evidence") == 0


@pytest.mark.parametrize(
    "old,new",
    [
        ("12/30/2026", "12/31/2026"),
        ("12/23/2026", "12/22/2026"),
        ("12/18/2026", "12/11/2026"),
        ("WCRIMUS2", "WCEIMUS2"),
        ("thousand barrels per day", "thousand barrels"),
        ("Weekly", "4-Week"),
        ("<v>6895</v>", "<v>6896</v>"),
        ("<v>6453</v>", "<v>6452</v>"),
        ("<v>46367</v>", "<v>46374</v>"),
        ('r="F4"', 'r="F5"'),
        ("<v>6453</v>", "<f>1+6452</f><v>6453</v>"),
    ],
)
def test_workbook_inconsistent_revised_or_shifted(db, old, new):
    with pytest.raises(DataError):
        _fetch(db, _files(edits=[(old, new)]))


@pytest.mark.parametrize(
    "url,body",
    [
        (transport.WORKBOOK, b"invalid file"),
        (transport.CLOCK, b'{"metadata": {}}'),
        (transport.TABLE, HEADER.encode()),
    ],
)
def test_invalid_or_truncated_files_cannot_produce_a_negative_label(db, url, body):
    with pytest.raises(DataError):
        _fetch(db, {**_files(), url: body})
    with db.tx() as tx:
        assert tx.scalar("SELECT count(*) FROM evidence") == 0
        assert tx.scalar("SELECT count(*) FROM resolutions") == 0


@pytest.mark.parametrize(
    "meta",
    [
        {"release_time": "10:29 am"},
        {"revision_flag": True},
        {"revised": "yes"},
        {"time_period": {"end_date": "2026-12-18", "revision_flag": "true"}},
        {"release_date": "2026-12-30"},
        {"periodicity": "Monthly"},
        {"time_period": {"end_date": "2026-12-11"}},
        {"source": "Other"},
    ],
)
def test_release_metadata_is_not_an_import_value(db, meta):
    with pytest.raises(Conflict):
        _fetch(db, _files(**meta))


def test_issue_revision_applies_even_when_the_single_row_has_no_flag(db):
    files = _files()
    files[transport.CLOCK] = dumps({**json.loads(files[transport.CLOCK]), "revised": True}).encode()
    with pytest.raises(Conflict):
        _fetch(db, files)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"lag": None},
        {"lag": timedelta(minutes=16)},
        {"lag": -timedelta(seconds=4)},
        {"at": instant("2026-12-23T15:29:59Z")},
        {"at": instant("2026-12-30T15:30:00Z")},
    ],
)
def test_future_missing_or_stale_receipt(db, kwargs):
    with pytest.raises(DataError):
        _fetch(db, **kwargs)


def test_live_clock_deadline_calendar_and_contract_options(db):
    feed = _fetch(db)
    rule = transport.propose(feed, now=NOW).rule
    for invalid in (
        dict(days=7),
        dict(steps=1),
        dict(until=NOW),
        dict(measurement="first_release"),
        dict(operator="occurs"),
        dict(threshold=True),
        dict(threshold="1.2"),
        dict(threshold=-1),
        dict(threshold="NaN"),
        dict(threshold=float("inf")),
    ):
        with pytest.raises(ValueError):
            transport.propose(feed, now=NOW, **invalid)
    for cutoff in (NOW - timedelta(microseconds=1), NOW + timedelta(minutes=21)):
        with pytest.raises(DataError):
            transport.propose(feed, now=cutoff)
        with pytest.raises(DataError):
            transport.features(rule, feed, cutoff=cutoff)
    deadline = instant("2026-12-30T05:00:00Z")
    final = _fetch(db, at=deadline)
    with pytest.raises(DataError):
        transport.propose(final, now=deadline)
    with pytest.raises(DataError):
        transport.features(rule, final, cutoff=deadline)
    assert transport._schedule(date(2027, 1, 15)) == instant("2027-01-21T17:00:00Z")
    assert transport._schedule(date(2027, 7, 2)) == instant("2027-07-08T16:00:00Z")
    assert transport._schedule(date(2027, 7, 9)) == instant("2027-07-14T14:30:00Z")
    with pytest.raises(DataError):
        transport._schedule(date(2031, 1, 3))


def test_two_real_closed_issues_and_rolled_week_are_distinct(db):
    first = _fetch(db, _files(VOLUMES[:-2]), at=instant("2026-12-10T05:00:00Z"))
    first_rule = transport.propose(first, now=db.clock()).rule
    with pytest.raises(DataError):
        transport.reported(first_rule, first, _read(db, first))
    second = _fetch(db, _files(VOLUMES[:-1]), at=instant("2026-12-17T05:00:00Z"))
    second_rule = transport.propose(second, now=db.clock()).rule
    assert transport.reported(first_rule, second, _read(db, second)) == (
        Decimal(5500),
        instant("2026-12-11T12:00:00Z"),
        instant("2026-12-16T15:30:00Z"),
        None,
    )
    third = _fetch(db, end=first_rule.window_end)
    saved = _read(db, third)
    with pytest.raises(DataError, match="滚动"):
        transport.reported(first_rule, third, saved)
    value, observed, known, stat = transport.reported(second_rule, third, saved)
    assert (observed, known, stat) == (second_rule.window_start, second_rule.window_end, None)
    assert value == 6453
    obs = Observation(
        **second_rule.model_dump(
            include=(Observation.model_fields.keys() & Rule.model_fields.keys()) - {"version"}
        ),
        version=second_rule.expected_version,
        evidence_id=saved["id"],
        observed_at=observed,
        published_at=known,
        available_at=third.fetched_at,
        retrieved_at=third.fetched_at,
        complete=True,
        exceptions_checked=True,
        value=value,
    )
    assert resolve(second_rule, [obs], now=NOW).outcome == 1
    with pytest.raises(DataError):
        transport.features(second_rule, third, cutoff=NOW)
    # Equal in published units is a genuine tie, not a hidden threshold rounding.
    equal = transport.propose(second, now=second.fetched_at, operator="eq", threshold="6453.0")
    assert resolve(equal.rule, [obs], now=NOW).outcome == 1


def test_rebind_evidence_and_frozen_rule_before_prediction_and_settlement(db):
    prior = _fetch(db, _files(VOLUMES[:-1]), at=instant("2026-12-17T05:00:00Z"))
    rule = transport.propose(prior, now=prior.fetched_at).rule
    current = _fetch(db)
    saved = _read(db, current)
    for change in (
        {"unit": "桶"},
        {"metric": "WCEIMUS2"},
        {"version": "latest"},
        {"region": "global"},
        {"source": transport.TABLE},
        {"event_id": "another"},
        {"window_start": rule.window_start + timedelta(hours=1)},
        {"measurement": "first_release"},
        {"revision_policy": "final"},
    ):
        changed = rule.model_copy(update=change)
        with pytest.raises(Conflict):
            transport.features(changed, prior, cutoff=prior.fetched_at)
        with pytest.raises(Conflict):
            transport.reported(changed, current, saved)
    for change in (
        {"id": "wrong"},
        {"content": "[]"},
        {"source": "other"},
        {"digest": "0" * 64},
        {"published_at": iso(NOW)},
        {"url": transport.TABLE},
        {"trust": "secondary"},
    ):
        with pytest.raises(Conflict):
            transport.reported(rule, current, {**saved, **change})
    for bad in (
        replace(current, revised=True),
        replace(current, unit="桶"),
        replace(current, next_release=NOW),
        replace(current, adapter="supply:eia:crude"),
        replace(current, rows=[*current.rows[:-1], dict(current.last, value=6452)]),
        replace(current, evidence=current.evidence[:1]),
        replace(current, evidence=[current.evidence[0], dict(current.evidence[1], digest="x")]),
    ):
        with pytest.raises(DataError):
            transport.propose(bad, now=NOW)
        with pytest.raises(DataError):
            transport.reported(rule, bad, saved)


def test_post_audit_corrections_and_missing_weeks_need_evidence(db, monkeypatch):
    # Hypothetical next issues exercise revision protection beyond the archived sample.
    first = instant("2026-12-31T06:00:00Z")
    next_week = instant("2027-01-07T06:00:00Z")
    _fetch(db, _files(VOLUMES + [6200]), at=first)
    with pytest.raises(Conflict, match="更改"):
        _fetch(db, _files(VOLUMES + [6201]), at=first + timedelta(minutes=1))
    with pytest.raises(Conflict, match="更改"):
        _fetch(db, _files(VOLUMES + [6201, 6100]), at=next_week)
    with db.tx() as tx:
        assert tx.scalar("SELECT count(*) FROM evidence") == 2
    # A skipped release must match the dated official edition. Only this test extends HOSTS.
    monkeypatch.setattr(sources, "HOSTS", sources.HOSTS | {"www.eia.gov"})
    missing_url = transport.ARCHIVE + "2027/2027_01_06/download/psw01.2.csv"
    files = _files(VOLUMES + [6200, 6100, 5900], edits=[("01/20/2027", "01/21/2027")])
    files[missing_url] = _files(VOLUMES + [6200, 6101])[transport.TABLE]
    with pytest.raises(Conflict, match="补查"):
        _fetch(db, files, at=next_week + WEEK)
    files[missing_url] = _files(VOLUMES + [6200, 6100])[transport.TABLE]
    assert _fetch(db, files, at=next_week + WEEK).last["value"] == 5900


def test_gap_requires_approved_archive_host_and_real_receipt_before_cutoff(db, monkeypatch):
    files = _files(VOLUMES + [6200, 6100])
    path = transport.ARCHIVE + "2026/2026_12_30/download/psw01.2.csv"
    files[path] = _files(VOLUMES + [6200])[transport.TABLE]
    at = instant("2027-01-07T06:00:00Z")
    monkeypatch.setattr(sources, "HOSTS", sources.HOSTS - {"www.eia.gov"})
    with pytest.raises(DataError, match="allowlist"):
        _fetch(db, files, at=at)
    monkeypatch.setattr(sources, "HOSTS", sources.HOSTS | {"www.eia.gov"})
    original = Feeds.request

    def future_archive(feeds, url):
        receipt = original(feeds, url)
        return replace(receipt, fetched_at=at + timedelta(seconds=1)) if url == path else receipt

    monkeypatch.setattr(Feeds, "request", future_archive)
    with pytest.raises(DataError, match="未来"):
        _fetch(db, files, at=at)
    with db.tx() as tx:
        assert tx.scalar("SELECT count(*) FROM evidence") == 0


def test_later_editions_do_not_change_prior_forecasts(db):
    prior = _fetch(db, _files(VOLUMES[:-2]), at=instant("2026-12-10T05:00:00Z"))
    initial = list(transport.replay(prior))
    extended = list(transport.replay(_fetch(db)))
    assert len(initial) == 50 and len(extended) == 52
    for original, later in zip(initial, extended[:-2], strict=True):
        assert original["archive_fetched_at"] < later["archive_fetched_at"]
        for name in ("sample_id", "cutoff_at", "history_sha256", "features_sha256", "rule", "arms"):
            assert original[name] == later[name]
        assert original["resolution"]["outcome"] == later["resolution"]["outcome"]


def test_walk_forward_uses_only_mature_weekly_inputs_and_real_issue_dates(db):
    feed = _fetch(db)
    samples = list(transport.replay(feed))
    assert len(samples) == 52
    assert samples[0]["cutoff_at"] == iso("2025-12-30T05:00:00Z")
    assert samples[0]["rule"]["period"] == "2025-12-26"
    assert samples[0]["rule"]["threshold"] == "6086"
    assert samples[-1]["rule"]["period"] == "2026-12-18"
    assert samples[-1]["resolution"]["issue_url"].endswith("/2026_12_23/download/psw01.2.csv")
    for i, record in enumerate(samples, 104):
        rule = record["rule"]
        assert record["cohort"] == "replay" and record["production_eligible"] is False
        assert record["history_count"] == i and record["history_slice"] == [0, i]
        assert record["history_sha256"] == sha(dumps(feed.rows[:i]).encode())
        assert record["last_input_at"] == record["cutoff_at"] < iso(rule["window_end"])
        assert record["resolution"]["target_slice"] == [i, i + 1]
        assert instant(record["resolution"]["observation"]["retrieved_at"]) == feed.fetched_at
        assert record["resolution"]["outcome"] == int(VOLUMES[i] > VOLUMES[i - 1])
        assert record["arms"]["specialist"]["parameters"]["availability_sha256"]
        assert record["arms"]["baseline"]["parameters"]["n_obs"] == i
        assert record["arms"]["baseline"]["parameters"]["hits"] == sum(
            b > a for a, b in zip(VOLUMES[: i - 1], VOLUMES[1:i], strict=True)
        )
    score = replay.summarize(samples)
    assert score["paired"] == score["labels"] == 52 and score["positive_rate"] == 0.5
    assert score["baseline"]["brier"] == pytest.approx(0.25209635260619806)
    assert score["specialist"]["brier"] == pytest.approx(0.3331994907752002)
    last = samples[-1]
    assert list(transport.replay(feed, start=instant(last["cutoff_at"]))) == [last]
    assert (
        list(transport.replay(feed, end=instant(last["rule"]["window_end"]) - timedelta(seconds=1)))
        == samples[:-1]
    )
    with db.tx() as tx:
        assert not tx.scalar("SELECT count(*) FROM questions")
        assert not tx.scalar("SELECT count(*) FROM resolutions")
