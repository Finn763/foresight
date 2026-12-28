"""Offline counterexamples for independent verification. No settings or live ledger."""

import sqlite3
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import product
from operator import ge, gt, le, lt
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import pytest

from predictor.nextgen import bls_changes, contracts, expansion, rules, settlement, transport
from predictor.nextgen.sources import (
    FRED,
    Conflict,
    DataError,
    Feeds,
    Response,
    dumps,
    instant,
    iso,
)

START = datetime(2026, 12, 7, 14, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
PACKAGE = "tech:audit-dist"
EDGAR = "corporate:0001234567:2.01"
PAYEMS = "macro:PAYEMS"
BLS = "https://api.bls.gov/publicAPI/v2/timeseries/data/CES0000000001"


class Offline(Feeds):
    """Run real parsers, proof queries and resolution against only the supplied bytes."""

    def __init__(self):
        self.at = START
        self.db = self.store = self
        self.settings = SimpleNamespace(fred_api_key="offline")
        self.replies = {}
        self.docs = {}
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE evidence(id, digest, url, title, fetched_at, trust, isolation, retention);
            CREATE TABLE checks(evidence_id, checked_at, source_date);
        """)

    def clock(self):
        return self.at

    def tx(self):
        return nullcontext(self)

    def one(self, sql, args):
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql, args):
        return self.conn.execute(sql, args).fetchall()

    def request(self, url, params=None):
        public = {k: v for k, v in (params or {}).items() if k != "api_key"}
        key = (url, public["output_type"]) if url == FRED else url
        data = self.replies[key]
        if not isinstance(data, bytes):
            data = dumps(data).encode()
        return Response(url + ("?" + urlencode(public) if public else ""), data, self.at, self.at)

    def facts(self, r, *, payload, title, url=None, published_at=None, **kwargs):
        content = dumps(payload)
        ident = f"receipt-{len(self.docs)}"
        doc = dict(
            id=ident,
            digest=sha256(content.encode()).hexdigest(),
            url=url or r.url,
            title=title,
            fetched_at=iso(r.fetched_at),
            trust="official",
            isolation="structured",
            retention="facts",
        )
        self.conn.execute(
            """INSERT INTO evidence VALUES
               (:id,:digest,:url,:title,:fetched_at,:trust,:isolation,:retention)""",
            doc,
        )
        self.conn.execute(
            "INSERT INTO checks VALUES (?,?,?)", (ident, iso(self.at), iso(r.server_at))
        )
        doc.update(
            published_at=iso(published_at) if published_at else None,
            available_at=iso(r.fetched_at),
            source=urlsplit(r.url).hostname,
        )
        self.docs[ident] = dict(doc, content=content)
        return doc

    def read(self, ident, *, as_of, strict):
        doc = self.docs[ident]
        assert strict and instant(doc["fetched_at"]) <= as_of
        assert sha256(doc["content"].encode()).hexdigest() == doc["digest"]
        return doc

    def body(self, row):
        return self.docs[row["id"]]["content"]

    def propose_at_start(self, name):
        return contracts.propose(self.fetch(name), now=self.at, days=1).rule

    def verify(self, name, rule):
        """Only DataError blocks proof. Let unexpected exceptions fail the test."""
        try:
            feed = self.fetch(name)
            obs, _, _ = settlement._proof(self, feed, rule, feeds=self)
        except Conflict:
            return "review", None
        except DataError:
            return "insufficient", None
        result = rules.resolve(rule, [obs], now=self.at)
        return result.status, result.outcome


@pytest.fixture
def offline(monkeypatch):
    source = Offline()
    monkeypatch.setattr(settlement, "EvidenceStore", lambda db: db.store)
    try:
        yield source
    finally:
        source.conn.close()


def _asset(version, at, *, wheel=False):
    suffix = "-py3-none-any.whl" if wheel else ".tar.gz"
    filename = f"audit_dist-{version}{suffix}"
    return dict(
        filename=filename,
        packagetype="bdist_wheel" if wheel else "sdist",
        url=f"https://files.pythonhosted.org/packages/ab/cd/{'e' * 56}/{filename}",
        size=12000,
        digests={"sha256": sha256(filename.encode()).hexdigest()},
        upload_time_iso_8601=iso(at),
        yanked=False,
    )


def _pypi(offline):
    releases = {"1.0.0": [_asset("1.0.0", START - DAY)]}
    for alias in ("audit-dist", "audit_dist"):
        offline.replies[f"https://pypi.org/pypi/{alias}/json"] = dict(
            info={"name": "audit-dist"}, releases=releases
        )
    return offline.propose_at_start(PACKAGE), releases


def test_pypi_first_upload_retained_under_normalized_alias(offline):
    rule, releases = _pypi(offline)
    offline.at = START + timedelta(seconds=45)
    releases["2.0.0"] = [_asset("2.0.0", START + timedelta(seconds=30))]
    earlier = offline.fetch("tech:audit_dist")
    assert instant(earlier.last["at"]) < rule.window_start
    # The original sdist has disappeared, leaving only a new wheel of that same version.
    releases["2.0.0"] = [_asset("2.0.0", START + HOUR, wheel=True)]
    offline.at = rule.window_end + 2 * HOUR
    assert offline.verify(PACKAGE, rule)[1] != 1


@pytest.mark.parametrize("defect", ["none", "wrong_download", "unknown_first_file"])
def test_pypi_file_identity_and_earliest_eligible_upload(offline, defect):
    rule, releases = _pypi(offline)
    wheel = _asset("2.0.0", START + HOUR, wheel=True)
    releases["2.0.0"] = [wheel]
    if defect == "wrong_download":
        wheel["url"] = wheel["url"].replace("2.0.0", "1.0.0")
    if defect == "unknown_first_file":
        first = _asset("2.0.0", START + timedelta(seconds=30))
        first.pop("packagetype")
        releases["2.0.0"].append(first)
    offline.at = rule.window_end + 2 * HOUR
    result = offline.verify(PACKAGE, rule)
    if defect == "none":
        assert result == ("verified", 1)
    else:
        assert result[1] is None, result


def _filings(offline, *rows):
    recent = dict(
        zip(
            ("form", "items", "acceptanceDateTime", "accessionNumber"),
            zip(*rows, strict=True),
            strict=True,
        )
    )
    offline.replies["https://data.sec.gov/submissions/CIK0001234567.json"] = dict(
        cik="0001234567", name="Audit Corp", tickers=["AUDT"], filings={"recent": recent}
    )


OLD = ("8-K", "2.01,9.01", iso(START - 3 * DAY), "0001234567-26-000010")


@pytest.mark.parametrize(
    ("form", "items", "expected"),
    [
        ("4", "", 0),
        ("8-K", "3.02,9.01", 0),
        ("8-K/A", "2.01,9.01", 0),
        ("8-K", "1.01,2.01,9.01", 1),
        ("8-K", "", None),
        ("8-K", "1.01, 2.01,9.01", "parse_or_hold"),
    ],
)
def test_edgar_transaction_disclosure_requires_decidable_item_list(offline, form, items, expected):
    _filings(offline, OLD)
    rule = offline.propose_at_start(EDGAR)
    _filings(offline, (form, items, iso(START + HOUR), "0001234567-26-000013"), OLD)
    offline.at = rule.window_end + 3 * DAY
    result = offline.verify(EDGAR, rule)
    if expected == "parse_or_hold":
        assert result[1] != 0, result
    else:
        assert result[1] == expected, result


def test_edgar_same_accession_cannot_move_across_the_frozen_start(offline):
    _filings(offline, OLD)
    rule = offline.propose_at_start(EDGAR)
    _filings(offline, (OLD[0], OLD[1], iso(START + HOUR), OLD[3]))
    offline.at = rule.window_end + 3 * DAY
    assert offline.verify(EDGAR, rule) == ("review", None)


def test_edgar_prior_match_aged_out_but_recent_still_covers_whole_window(offline):
    older = ("4", "", iso(START - 3 * DAY), "0001234567-26-000011")
    oldest = ("8-K", "2.01,9.01", "2024-12-04T15:00:00Z", "0001234567-24-000010")
    _filings(offline, older, oldest)
    rule = offline.propose_at_start(EDGAR)
    # Only the out-of-window item 2.01 accession falls off the back of 'recent'.
    _filings(offline, ("8-K", "3.02,9.01", iso(START + HOUR), "0001234567-26-000013"), older)
    offline.at = rule.window_end + 3 * DAY
    assert offline.verify(EDGAR, rule) == ("verified", 0)


NOVEMBER = {"date": "2026-11-01", "realtime_start": "2026-12-04", "value": "159000"}
DECEMBER = {"date": "2026-12-01", "realtime_start": "2027-01-08", "value": "159100"}


def _levels(offline, *rows):
    offline.replies[FRED, 4] = dict(output_type=4, units="lin", observations=rows)


def _bls(offline, value):
    row = dict(year="2026", period="M12", latest="true", value=value, footnotes=[{"code": "P"}])
    offline.replies[BLS] = {
        "status": "REQUEST_SUCCEEDED",
        "Results": {"series": [{"seriesID": "CES0000000001", "data": [row]}]},
    }


def _payroll_rule(offline):
    _levels(offline, NOVEMBER)
    rule = contracts.propose(offline.fetch(PAYEMS), now=START, threshold=159000).rule
    assert rule.period == DECEMBER["date"]
    offline.at = rule.window_end + HOUR
    return rule


def test_initial_level_correction_cannot_erase_a_prior_print(offline):
    rule = _payroll_rule(offline)
    _levels(offline, DECEMBER, NOVEMBER)
    old = offline.fetch(PAYEMS)
    assert int(old.last["value"]) > rule.threshold
    offline.at += HOUR
    _levels(offline, dict(DECEMBER, value="158900"), NOVEMBER)
    _bls(offline, "158900")
    assert offline.verify(PAYEMS, rule) == ("review", None)


@pytest.mark.parametrize("missing", ["absent", "placeholder"])
def test_bls_unavailable_month_does_not_abort_proof(offline, missing):
    rule = _payroll_rule(offline)
    _levels(offline, DECEMBER, NOVEMBER)
    _bls(offline, "-")
    if missing == "absent":
        offline.replies[BLS]["Results"]["series"][0]["data"] = []
    assert offline.verify(PAYEMS, rule)[1] is None


def _joint_result(offline, first, matrix, dates, stamp):
    """Probe the release verifier directly, without registering a retrospective forecast."""
    scheduled = datetime(2027, 1, 8, 13, 30, tzinfo=UTC)
    offline.at = scheduled + HOUR
    shared = dict(realtime_start="2008-01-01", realtime_end=stamp, offset=0)
    for mode, rows in ((4, first), (2, matrix)):
        offline.replies[FRED, mode] = dict(
            **shared,
            count=len(rows),
            file_type="json",
            units="lin",
            observation_start="2008-01-01",
            output_type=mode,
            observations=rows,
        )
    offline.replies["https://api.stlouisfed.org/fred/release/dates"] = dict(
        **shared, count=len(dates), release_dates=dates
    )
    _bls(offline, "159100")
    offline.replies[BLS]["Results"]["series"][0]["data"].append(
        dict(year="2026", period="M11", value="159100", footnotes=[{"code": "P"}])
    )
    feed = offline.fetch(bls_changes.PAYROLLS)
    rule = bls_changes._rule(feed, "2026-12-01", scheduled)
    return offline.verify(bls_changes.PAYROLLS, rule)


@pytest.mark.parametrize(
    ("october", "november"),
    [("159000", "158900"), (".", "159100"), (".", "158900")],
    ids=["conflict_no_gap", "agreement_with_gap", "conflict_with_gap"],
)
def test_joint_initial_conflict_survives_a_missing_earlier_month(offline, october, november):
    # Two reference months were first published together. November's own change
    # may be unavailable, but its initial level is still contradicted in that column.
    stamp = "2027-01-08"
    first = [
        dict(NOVEMBER, realtime_start=stamp, realtime_end=stamp, value=november),
        dict(DECEMBER, realtime_end=stamp),
    ]
    matrix = [
        {"date": "2026-10-01", "PAYEMS_20270108": october},
        {"date": "2026-11-01", "PAYEMS_20270108": "159100"},
        {"date": "2026-12-01", "PAYEMS_20270108": "159100"},
    ]
    spec = bls_changes._SPECS[bls_changes.PAYROLLS]
    dates = [{"release_id": 50, "date": stamp}]
    try:
        rows, current = bls_changes._archive(spec, first, matrix, dates, stamp)
    except Conflict:
        assert november != matrix[1]["PAYEMS_20270108"]
        return
    result = _joint_result(offline, first, matrix, dates, stamp)
    if november == matrix[1]["PAYEMS_20270108"]:
        assert current and result == ("verified", 0)
        return
    assert not current, (rows, result)
    assert result[1] is None, result


MIDNIGHT = datetime(2026, 12, 9, tzinfo=UTC)
BTC = "https://api.exchange.coinbase.com/products/BTC-USD/candles"


def _candle(at, price):
    # Exchange candle layout: opening second, low, high, open, close, volume.
    return [int(at.timestamp()), price - 1, price + 1, price, price, 2]


def _price(offline, start, prices, operator, step=DAY):
    name = f"price:BTC-USD:{int(step.total_seconds())}"
    end = start + len(prices) * step
    last = start - step
    offline.at = last + timedelta(minutes=5)
    offline.replies[BTC] = [_candle(last - step, 95)]
    rule = contracts.propose(
        offline.fetch(name),
        now=offline.at,
        measurement="touch" if step == DAY else "close",
        operator=operator,
        threshold=100,
        until=end,
    ).rule
    assert (rule.window_start, rule.window_end) == (start, end)
    offline.at = end + timedelta(minutes=3)
    offline.replies[BTC] = [_candle(start + i * step, p) for i, p in enumerate(prices)]
    feed = offline.fetch(name, end=end)
    obs, _, _ = settlement._proof(offline, feed, rule, feeds=offline)
    result = rules.resolve(rule, [obs], now=offline.at)
    assert result.status == "verified"
    return rule, result.outcome, obs


def _alert(a, b):
    rule, y, obs = a
    other, z, prior = b
    return rules.check_pair(rule, y, other, z) or settlement._inconsistent_values(
        [obs], dumps([prior.model_dump(mode="json")])
    )


def _pair_errors(left, right):
    """Enumerate trades, independently of rules._possible, for the two overlapping layouts."""
    ops = {"ge": ge, "gt": gt, "le": le, "lt": lt}
    assert left.threshold == right.threshold == 100
    errors = []
    for i, j in product(ops, repeat=2):
        a = rules.Rule.model_validate(dict(left.model_dump(), operator=i, claim=f"{i} 100"))
        b = rules.Rule.model_validate(dict(right.model_dump(), operator=j, claim=f"{j} 100"))
        # y is the shared day's trade or the hourly closing trade. x and z are
        # other trades. The three prices span all orderings against the common threshold.
        possible = {
            (
                ops[i](x, 100) or ops[i](y, 100),
                ops[j](y, 100) or (b.measurement == "touch" and ops[j](z, 100)),
            )
            for x, y, z in product((99, 100, 101), repeat=3)
        }
        for m, n in product((0, 1), repeat=2):
            conflict = (m, n) not in possible
            if any(
                bool(reason) != conflict
                for reason in (rules.check_pair(a, m, b, n), rules.check_pair(b, n, a, m))
            ):
                errors.append((i, m, j, n, "missed" if conflict else "spurious"))
    return errors


@pytest.mark.parametrize("offset", [1, 2], ids=["one_shared_day", "adjacent_only"])
def test_complementary_daily_misses_need_a_feasible_shared_price(offline, offset):
    left = _price(offline, MIDNIGHT, [95, 95], "ge")
    right = _price(offline, MIDNIGHT + offset * DAY, [105, 105], "lt")
    assert (left[1], right[1]) == (0, 0)
    errors = _pair_errors(left[0], right[0]) if offset == 1 else []
    assert bool(_alert(left, right)) == (offset == 1), errors
    assert bool(_alert(right, left)) == (offset == 1)
    assert not errors


@pytest.mark.parametrize("hour", [12, 24], ids=["inside_day", "next_day"])
def test_hourly_close_is_a_trade_only_inside_that_daily_touch_window(offline, hour):
    daily = _price(offline, MIDNIGHT, [95], "ge")
    hourly = _price(offline, MIDNIGHT + hour * HOUR, [105], "ge", step=HOUR)
    assert (daily[1], hourly[1]) == (0, 1)
    errors = _pair_errors(daily[0], hourly[0]) if hour < 24 else []
    assert bool(_alert(daily, hourly)) == (hour < 24), errors
    assert bool(_alert(hourly, daily)) == (hour < 24)
    assert not errors


def _wpsr(offline, friday, published):
    meta = dict(
        source="U.S. Energy Information Administration",
        release_name="Weekly Petroleum Status Report",
        data_description="Commercial Crude Oil Stocks (Excluding SPR)",
        periodicity="Weekly",
        release_date=published,
        release_time="10:30 AM",
        time_period={"start_date": "2026-11-27", "end_date": friday},
    )
    dates = sorted({"2026-11-27", friday})
    points = [dict(date=d, value=425000, suppression_flag=None) for d in dates]
    series = dict(units="thousand barrels", sourcekey="WCESTUS1", time_series=points)
    doc = {"metadata": meta, "data": {"U.S.": series}}
    offline.replies[transport.CLOCK] = doc
    offline.replies["https://ir.eia.gov/wpsr/psw00.csv"] = (
        "Region,Sourcekey,Release_Date,Suppression_Flag,Date,Value\n"
        + "".join(f"U.S.,WCESTUS1,{published},,{d},425000\n" for d in dates)
    ).encode()
    return doc


@pytest.mark.parametrize("flag", ["none", "document", "period"])
def test_wpsr_common_revision_notice_also_governs_stocks(offline, flag):
    _wpsr(offline, "2026-11-27", "2026-12-02")
    rule = contracts.propose(offline.fetch(expansion.CRUDE), now=START, threshold=424000).rule
    offline.at = rule.window_end + HOUR
    issue = _wpsr(offline, "2026-12-04", "2026-12-09")
    if flag == "document":
        issue["revised"] = True
    if flag == "period":
        issue["metadata"]["time_period"]["revision_flag"] = True
    header = offline.request(transport.CLOCK)
    row = {"period": "2026-12-04", "release_date": "2026-12-09"}
    if flag == "none":
        assert transport._published(header, row) == rule.window_end
        assert offline.verify(expansion.CRUDE, rule) == ("verified", 1)
    else:
        with pytest.raises(Conflict):
            transport._published(header, row)
        assert offline.verify(expansion.CRUDE, rule) == ("review", None)
