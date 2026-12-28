"""Exercise strict, append-only verification on a temporary ledger and official wire formats."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from predictor.nextgen import contracts, events, research
from predictor.nextgen.common import Config, dumps, instant, iso, sha
from predictor.nextgen.db import Ledger, Tx
from predictor.nextgen.evidence import EvidenceStore
from predictor.nextgen.sources import FRED, Feed, Feeds, Response

START = datetime(2026, 12, 16, 18, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


class TemporaryConfig(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path):
    ledger = Ledger(
        TemporaryConfig.model_construct(home=tmp_path, offline=True, provider="none"),
        clock=lambda: START,
    )
    assert not ledger.pg and ledger.init()
    return ledger


class Official(Feeds):
    """Only the HTTP boundary is simulated. All parsing and archival is real."""

    def __init__(self, db):
        super().__init__(db, settings=SimpleNamespace(fred_api_key="fixture"))
        self.responses = {}
        self.calls = []

    def request(self, url, params=None):
        self.calls.append((url, params))
        data = self.responses[url]
        if callable(data):
            data = data(params)
        if not isinstance(data, bytes):
            data = dumps(data).encode()
        public = url + ("?" + urlencode(params) if params else "")
        return Response(public, data, self.db.clock(), self.db.clock())


def register(db, proposal, driver, *, prior=None, strict=True, title=None):
    qid = proposal.enroll(db)
    q, rule, _ = events.question(db, qid)
    study = research.Study(q, rule, db.clock(), "测试", strict=strict, decision="forecast")
    study.cutoff = db.clock()
    condition = title or research.drivers(study)[driver]
    negated = f"未满足条件「{condition}」"
    for h, yes, no in ((0.2, condition, negated), (0.8, negated, condition)):
        study.hypotheses.append(
            dict(title=yes, falsifier=no, scenario=dict(driver=driver, alternative=no, h=h))
        )
    for feed in [proposal.feed, *(prior or [])]:
        for eid in feed.ids:
            study.readings[eid, "agent"] = {}
    stamp = db.now()
    with db.tx(write=True) as t:
        study.save(t, stamp)
        # No arm, model request or forecast is necessary to evaluate a condition.
        manifest = dumps(dict(evidence_ids=study.ids))
        t.insert(
            "freezes",
            id="f-" + study.id,
            research_id=study.id,
            question_id=qid,
            frozen_at=stamp,
            idempotency=study.id,
            manifest=manifest,
            digest=sha(manifest.encode()),
        )
        rows = t.all("SELECT id, title FROM hypotheses WHERE research_id=?", [study.id])
        ids = {r["title"]: r["id"] for r in rows}
        t.insert(
            "hypothesis_checks",
            id="c-" + study.id,
            hypothesis_id=ids[condition],
            research_id=study.id,
            evidence_id=study.ids[0],
            status="refuted",
            reason="模型说不成立",
            created_at=stamp,
        )
    return ids[condition], ids[negated]


def macro(db, feeds, metric, driver, **kwargs):
    value = {"UNRATE": "4.2", "PAYEMS": "159100", "CPIAUCSL": "320.132"}[metric]
    feeds.responses[FRED] = observations([("2026-11-01", "2026-12-04", value)])
    primary = feeds.fetch("macro:" + metric)
    return register(db, contracts.propose(primary, now=db.clock()), driver, **kwargs)


def observations(values):
    return dict(
        output_type=4,
        units="lin",
        observations=[dict(date=d, realtime_start=vintage, value=v) for d, vintage, v in values],
    )


def status(db, hid, at=None):
    from predictor.nextgen.hypothesis_review import verified_status

    with db.tx() as t:
        return verified_status(t, hid, at or db.clock())


@pytest.mark.parametrize(
    "target,driver,metric,old,new,release,want",
    [
        ("UNRATE", "labor", "PAYEMS", "159110", "159111", "2027-01-08", "supported"),
        ("PAYEMS", "jobs", "UNRATE", "4.2", "4.1", "2027-01-08", "supported"),
        ("UNRATE", "prices", "CPIAUCSL", "320.132", "320.132", "2027-01-13", "refuted"),
        ("PAYEMS", "prices", "CPIAUCSL", "320.132", "320.133", "2027-01-13", "supported"),
    ],
)
def test_two_adjacent_initial_releases_across_freeze_not_latest_or_model(
    db, monkeypatch, target, driver, metric, old, new, release, want
):
    from predictor.nextgen import hypothesis_review as review

    feeds = Official(db)
    yes, no = macro(db, feeds, target, driver)
    before = db.integrity()
    data = observations(
        [
            ("2026-11-01", "2026-12-04", old),
            ("2026-12-01", release, new),
            ("2027-01-01", "2027-02-11", old),
        ]
    )
    feeds.responses[FRED] = data
    feeds.calls.clear()
    db.clock = lambda: instant("2027-02-14T12:00:00Z")
    original = Tx.execute

    def blind(self, sql, params=()):
        for table in (
            "market_checks",
            "quotes",
            "forecasts",
            "model_calls",
            "local_calls",
            "hypothesis_checks",
            "resolutions",
            "adjudications",
            "scores",
            "attributions",
            "manifest",
            "s.record",
            "s.plan",
            "r.payload",
        ):
            assert table not in sql.lower()
        return original(self, sql, params)

    with monkeypatch.context() as m:
        m.setattr(Tx, "execute", blind)
        assert status(db, yes) is None
        outcome = review.review(db, feeds=feeds)
        assert (outcome["supported"], outcome["refuted"], outcome["uncertain"]) == (1, 1, 0)
        assert status(db, yes, db.clock() - DAY) is None
        actual = status(db, yes, db.now())
        assert actual["status"] == want
        assert status(db, no)["status"] != want
        assert status(db, no)["evidence_ids"] == actual["evidence_ids"]
        assert actual["observations"]["metric"] == metric
        assert actual["observations"]["current"]["period"] == "2026-12-01"
        assert actual["observations"]["previous"]["value"] == old
        assert actual["reason"] and actual["driver"] == driver
        assert review.review(db, feeds=feeds)["checked"] == 0
    assert len(feeds.calls) == 1 and feeds.calls[0][1]["series_id"] == metric
    doc = EvidenceStore(db).read(actual["evidence_ids"][0], as_of=db.clock(), strict=True)
    assert doc["url"] == f"{FRED}?series_id={metric}&output_type=4"
    assert "fixture" not in dumps(actual)
    after = db.integrity()
    for table in set(before) - {"artifacts", "evidence", "checks", "citations"}:
        assert before[table] == after[table]
    assert after["artifacts"] == before["artifacts"] + 2


@pytest.mark.parametrize(
    "defect",
    [
        "gap",
        "missing",
        "same_day",
        "future",
        "before_0830",
        "revised",
        "wrong_source",
        "payload",
        "self",
        "unknown_text",
        "wrong_unit",
        "clock",
        "corrupt",
        "wrong_release",
    ],
)
def test_uncertain_is_not_a_negative_even_for_the_inverse(db, defect):
    from dataclasses import replace

    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, no = macro(
        db,
        feeds,
        "PAYEMS" if defect == "self" else "UNRATE",
        "labor",
        title="下一期非农可能更高" if defect == "unknown_text" else None,
    )
    first = ("2026-11-01", "2026-12-16" if defect == "same_day" else "2026-12-04", "150100")
    second = (
        ("2027-01-01", "2027-02-05", "150200")
        if defect == "gap"
        else ("2026-12-01", "2027-01-07" if defect == "wrong_release" else "2027-01-08", "150200")
    )
    feeds.responses[FRED] = observations([first] if defect == "missing" else [first, second])
    clock = {"future": "2027-01-07T19:00Z", "before_0830": "2027-01-08T12:45Z"}.get(
        defect, "2027-02-09T13:00Z"
    )
    db.clock = lambda: instant(clock)
    fetch = feeds.fetch

    def altered(*args, **kwargs):
        feed = fetch(*args, **kwargs)
        if defect == "payload":
            feed.last["value"] = "150000"
        if defect == "corrupt":
            from predictor.nextgen.evidence import object_path

            object_path(db.home, feed.evidence[0]["digest"]).write_bytes(b"[]")
        return replace(
            feed,
            **{
                "revised": dict(revised=True),
                "wrong_unit": dict(unit="%"),
                "wrong_source": dict(source="https://example.org/"),
                "clock": dict(fetched_at=db.clock() + DAY),
            }.get(defect, {}),
        )

    feeds.fetch = altered
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"
    assert status(db, no)["reason"]
    assert db.integrity()["scores"] == 0


def test_no_work_for_unsafe_or_excluded_freezes_and_as_of_withdrawal(db):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, no = macro(db, feeds, "UNRATE", "labor")
    hidden = macro(db, feeds, "PAYEMS", "jobs", strict=False)
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-04", "159100"), ("2026-12-01", "2027-01-08", "159101")]
    )
    feeds.calls.clear()
    checked = instant("2027-01-10T12:00Z")
    db.clock = lambda: checked
    assert review(db, feeds=feeds, limit=0)["checked"] == 0
    with pytest.raises(ValueError):
        review(db, feeds=feeds, limit=-1)
    assert not feeds.calls
    assert review(db, feeds=feeds, limit=1)["checked"] == 1
    assert [status(db, h) for h in hidden] == [None, None]
    # A page boundary must not give opposite hypotheses two different proofs.
    feeds.responses.clear()
    assert review(db, feeds=feeds, limit=1)["checked"] == 1
    assert {status(db, h)["status"] for h in (yes, no)} == {"supported", "refuted"}
    assert len(feeds.calls) == 1
    verification = status(db, yes)
    assert verification["attribution"]["condition_met"] is True
    assert verification["attribution"]["scope"] == "driver_only"
    assert verification["evidence"][0]["id"] == verification["evidence_ids"][0]
    assert verification["evidence"][0]["checked_at"] == iso(checked)
    assert verification["evidence"][0]["source_date"] == iso(checked)
    db.clock = lambda: checked + HOUR
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id="withdrawn",
            kind="blind_exclusion",
            detail=dumps({"freeze_id": verification["freeze_id"]}),
            created_at=db.now(),
        )
    assert status(db, yes) is None
    assert status(db, yes, checked)["status"] == "supported"
    assert review(db, feeds=feeds)["checked"] == 0


def test_lease_loss_before_io_or_during_verification_cannot_publish(db):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, _ = macro(db, feeds, "UNRATE", "labor")
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-04", "159000"), ("2026-12-01", "2027-01-08", "159100")]
    )
    feeds.calls.clear()
    db.clock = lambda: instant("2027-01-09T18:00Z")

    def lost(t):
        raise RuntimeError("lost")

    with pytest.raises(RuntimeError, match="lost"):
        review(db, feeds=feeds, lease=lost)
    assert not feeds.calls
    assert status(db, yes) is None

    def lose_after_fetch(t):
        if feeds.calls:
            lost(t)

    with pytest.raises(RuntimeError, match="lost"):
        review(db, feeds=feeds, lease=lose_after_fetch)
    assert status(db, yes) is None


def test_ambiguous_conditions_do_not_starve_retry_and_duplicated_attempts(db):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, _ = macro(db, feeds, "UNRATE", "labor", title="下一次就业数据良好")
    assert review(db, feeds=feeds, limit=2)["uncertain"] == 2
    assert review(db, feeds=feeds, limit=2)["checked"] == 0
    assert status(db, yes)["status"] == "uncertain"
    other, _ = macro(db, feeds, "PAYEMS", "jobs")
    db.clock = lambda: instant("2027-01-09T18:00Z")
    feeds.responses.clear()
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert review(db, feeds=feeds)["written"] == 0
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-04", "4.2"), ("2026-12-01", "2027-01-08", "4.0")]
    )
    db.clock = lambda: instant("2027-01-10T18:00Z")
    assert review(db, feeds=feeds)["supported"] == 1
    assert status(db, other)["status"] == "supported"


def test_future_http_date_cannot_enter_a_frozen_clock(db):
    from dataclasses import replace

    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, _ = macro(db, feeds, "UNRATE", "labor")
    db.clock = lambda: instant("2027-01-10T18:00Z")
    feeds.responses[FRED] = observations(
        [("2026-11-01", "2026-12-04", "150101"), ("2026-12-01", "2027-01-08", "150102")]
    )
    request = feeds.request
    feeds.request = lambda *args, **kw: replace(
        request(*args, **kw), server_at=db.clock() + timedelta(seconds=1)
    )
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == "uncertain"
    assert db.integrity()["scores"] == 0


@pytest.mark.parametrize("defect", ["prior_value", "prior_date", "earlier_response", "clean"])
def test_first_vintage_must_agree_with_preexisting_official_facts_and_source_time(db, defect):
    from dataclasses import replace

    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    feeds.responses[FRED] = observations([("2026-11-01", "2026-12-04", "150101")])
    archived = feeds.fetch("macro:PAYEMS")
    yes, _ = macro(db, feeds, "UNRATE", "labor", prior=[archived])
    feeds.responses[FRED] = observations(
        [
            (
                "2026-11-01",
                "2026-12-05" if defect == "prior_date" else "2026-12-04",
                "150103" if defect == "prior_value" else "150101",
            ),
            ("2026-12-01", "2027-01-08", "150102"),
        ]
    )
    db.clock = lambda: instant("2027-01-08T15:00Z")
    if defect == "earlier_response":
        request = feeds.request
        feeds.request = lambda *args, **kw: replace(
            request(*args, **kw), server_at=instant("2027-01-08T12:45Z")
        )
    review(db, feeds=feeds)
    record = status(db, yes)
    if defect == "clean":
        assert record["status"] == "supported"
        assert archived.ids[0] in record["evidence_ids"]
    else:
        assert record["status"] == "uncertain"


@pytest.mark.parametrize("joint", ["older", "previous", "current"])
def test_joint_publications_matter_only_at_the_selected_pair(db, joint):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    target, driver = ("PAYEMS", "prices") if joint == "current" else ("UNRATE", "labor")
    yes, no = macro(db, feeds, target, driver)
    data = [
        ("2026-09-01", "2026-11-12", "149000"),
        ("2026-10-01", "2026-12-04" if joint == "previous" else "2026-11-12", "149200"),
        ("2026-11-01", "2026-12-04", "150000"),
        ("2026-12-01", "2027-01-08", "150100"),
    ]
    if joint == "current":
        # A joint first release must be later than both reference months.
        data[-2] = ("2026-11-01", "2026-12-04", "320.003")
        data[-1] = ("2026-12-01", "2027-02-11", "320.004")
        data.append(("2027-01-01", "2027-02-11", "320.005"))
    feeds.responses[FRED] = observations(data)
    db.clock = lambda: instant("2027-02-12T22:00Z")
    review(db, feeds=feeds)
    expected = ("supported", "refuted") if joint == "older" else ("uncertain", "uncertain")
    assert (status(db, yes)["status"], status(db, no)["status"]) == expected


def candles(pair):
    return f"https://api.exchange.coinbase.com/products/{pair}/candles"


ORIGIN = START.replace(minute=0)


def bars(end, *, first=11, close=101, gap=None, edit=None):
    result = []
    for i in range(-24, 5):
        at = ORIGIN + i * HOUR
        if at > end or i == gap:
            continue
        high = 100 + (first if i == 2 else max(2 - i, 1))
        value = close if i == 4 else 100
        if i == edit:
            high += 2
        result.append([int((at - HOUR).timestamp()), 100, high, 100, value, 10])
    return result


def price(db, feeds, driver, peers=(), measurement="touch"):
    feeds.responses[candles("BTC-USD")] = bars(ORIGIN)
    main = feeds.fetch("price:BTC-USD:3600")
    prior = []
    for peer in peers:
        feeds.responses[candles(peer)] = bars(ORIGIN)
        prior.append(feeds.fetch(f"price:{peer}:3600"))
    proposal = contracts.propose(
        main, now=db.clock(), threshold=300, steps=4, measurement=measurement
    )
    feeds.calls.clear()
    return register(db, proposal, driver, prior=prior)


@pytest.mark.parametrize("width,want", [(10.5, "refuted"), (10.51, "supported")])
def test_first_complete_bar_and_exact_twenty_bar_median_not_window_end(db, width, want):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, no = price(db, feeds, "volatility")
    first = ORIGIN + 2 * HOUR
    db.clock = lambda: first + timedelta(seconds=119)
    assert review(db, feeds=feeds)["uncertain"] == 2 and not feeds.calls
    assert status(db, no)["status"] == "uncertain"
    db.clock = lambda: first + timedelta(seconds=120)
    feeds.responses[candles("BTC-USD")] = bars(first, first=width)
    outcome = review(db, feeds=feeds)
    assert outcome["uncertain"] == 0
    assert status(db, yes)["status"] == want
    facts = status(db, yes)["observations"]
    assert facts["current"]["at"] == "2026-12-16T20:00:00.000000Z"
    assert facts["previous"]["value"] == "10.5"
    assert len(facts["ranges"]) == 20
    assert feeds.calls[0][1]["end"] == iso(first)
    assert status(db, yes, first + timedelta(seconds=119))["status"] == "uncertain"


@pytest.mark.parametrize("defect", ["missing", "changed", "late", "bad_price"])
def test_no_shortened_or_changed_volatility_history(db, defect):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, _ = price(db, feeds, "volatility")
    end = ORIGIN + 2 * HOUR
    db.clock = lambda: end + HOUR
    data = bars(
        end, gap=-7 if defect == "missing" else None, edit=-3 if defect == "changed" else None
    )
    if defect == "bad_price":
        data[-1][1] = 1000
    if defect == "late":
        data.pop()
    feeds.responses[candles("BTC-USD")] = data
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == "uncertain"


@pytest.mark.parametrize(
    "peers,close,want",
    [
        ([], 101, "uncertain"),
        (["ETH-USD", "SOL-USD"], 101, "uncertain"),
        (["ETH-USD"], 101, "supported"),
        (["ETH-USD"], 100, "refuted"),
    ],
)
def test_peer_needs_a_unique_retained_anchor_from_that_research(db, peers, close, want):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, no = price(db, feeds, "peer", peers)
    end = ORIGIN + 4 * HOUR
    db.clock = lambda: end + HOUR
    feeds.responses[candles("ETH-USD")] = bars(end, close=close)
    review(db, feeds=feeds)
    result = status(db, yes)
    assert result["status"] == want
    if want == "uncertain":
        assert not feeds.calls
        assert status(db, no)["status"] == "uncertain"
    else:
        assert len(result["evidence_ids"]) == 2
        assert result["observations"]["previous"]["at"] == iso(ORIGIN)
        assert result["observations"]["current"]["at"] == iso(end)
        assert feeds.calls[0][0] == candles("ETH-USD")


def oil(feeds, *, prior=False, edit=False, revised=False):
    from predictor.nextgen import expansion

    ending = instant("2026-12-11T00:00Z" if prior else "2026-12-18T00:00Z")
    issue = (ending + 5 * DAY).date().isoformat()
    values = [410000, 411000] if prior else [411001 if edit else 411000, 405000]
    rows = [
        dict(date=(ending - (1 - i) * 7 * DAY).date().isoformat(), value=v, suppression_flag=None)
        for i, v in enumerate(values)
    ]
    header = dict(
        source="U.S. Energy Information Administration",
        release_name="Weekly Petroleum Status Report",
        data_description="Commercial Crude Oil Stocks (Excluding SPR)",
        periodicity="Weekly",
        release_date=issue,
        release_time="10:30 am",
        revised=revised,
        time_period=dict(start_date=rows[0]["date"], end_date=rows[1]["date"]),
    )
    series = dict(units="thousand barrels", sourcekey="WCESTUS1", time_series=rows)
    feeds.responses["https://ir.eia.gov/wpsr/psw00.json"] = {
        "metadata": header,
        "data": {"U.S.": series},
    }
    csv = "Release_Date,Date,Region,Sourcekey,Value,Suppression_Flag\n" + "".join(
        f"{issue},{r['date']},U.S.,WCESTUS1,{r['value']},\n" for r in rows
    )
    feeds.responses["https://ir.eia.gov/wpsr/psw00.csv"] = csv.encode()
    if prior:
        return feeds.fetch(expansion.CRUDE)


def imported(db, feeds, prior, *, issuer=register):
    from predictor.nextgen import transport

    rows = [
        transport._row((START - 5 * DAY - i * 7 * DAY).date(), 5100) for i in reversed(range(104))
    ]
    rule = transport._rule(rows)
    doc = feeds.facts(
        Response(transport.WORKBOOK, b"", START, START),
        title="EIA",
        summary="已登记原油进口量",
        payload=rows,
    )
    table = feeds.facts(
        Response(transport.TABLE, b"", START, START),
        title="EIA 表 2",
        summary="本期原油进口量",
        payload=rows[-1],
    )
    feed = Feed(
        transport.IMPORTS,
        "supply",
        events.Identity("eia", rule.metric, rule.subject),
        rule.subject,
        rule.metric,
        rule.unit,
        rule.source,
        rows,
        [doc, table],
        START,
    )
    proposal = contracts.Proposal(feed, rule, rule.window_end - HOUR, rule.event_id, [], {})
    return issuer(db, proposal, "inventory", prior=prior)


@pytest.mark.parametrize(
    "case", ["valid", "revised", "prior_flag", "changed", "missing_prior", "rolled", "csv"]
)
def test_crude_inventory_needs_same_week_and_unrevised_previous_issue(db, case):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    prior = [] if case == "missing_prior" else [oil(feeds, prior=True)]
    yes, no = imported(db, feeds, prior)
    oil(feeds, edit=case == "changed", revised=case == "revised")
    if case == "prior_flag":
        raw = feeds.responses["https://ir.eia.gov/wpsr/psw00.json"]
        raw["data"]["U.S."]["time_series"][-2]["revision_flag"] = "true"
    if case == "csv":
        url = "https://ir.eia.gov/wpsr/psw00.csv"
        feeds.responses[url] = feeds.responses[url].replace(b"405000", b"415000")
    db.clock = lambda: START + (14 if case == "rolled" else 7) * DAY
    review(db, feeds=feeds)
    if case == "valid":
        actual = status(db, yes)
        assert actual["status"] == "supported" and status(db, no)["status"] == "refuted"
        assert len(actual["evidence_ids"]) == 4
        assert actual["observations"]["metric"] == "WCESTUS1"
    else:
        assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def event_case(db, feeds, kind, defect, *, issuer=register):
    from predictor.nextgen import expansion

    package = "transformers"
    repo = "duckdb/duckdb"
    cik = "0001045810"

    def listing(at, *, future):
        event = iso(at)
        fresh = future and defect != "reused"
        if kind == "github":
            tag = "v1.0.0-rc1" if future else "v1.0.0"
            root = "https://api.github.com/repos/" + repo
            rid = 43 if fresh else 42
            return [
                dict(
                    url=f"{root}/releases/{rid}",
                    id=rid,
                    tag_name=tag,
                    draft=False,
                    prerelease=future,
                    published_at=event,
                    updated_at=event,
                    html_url=f"https://github.com/{repo}/releases/tag/{tag}",
                    zipball_url=root + "/zipball/" + tag,
                )
            ]
        if kind == "pypi":
            version = "2.0.0rc1" if future else "1.0.0"
            filename = f"transformers-{version}.tar.gz"
            asset = dict(
                url="https://files.pythonhosted.org/packages/" + filename,
                filename=filename,
                size=123,
                packagetype="sdist",
                digests={"sha256": ("2" if fresh else "1") * 64},
                yanked=False,
                upload_time_iso_8601=event,
            )
            return dict(info=dict(name=package), releases={version: [asset]})
        recent = dict(
            form=["10-Q" if future else "8-K"],
            items=["" if future else "2.02"],
            acceptanceDateTime=[event],
            accessionNumber=["0001045810-26-000124" if fresh else "0001045810-26-000123"],
        )
        return dict(cik=int(cik), name="Example Inc", filings=dict(recent=recent))

    adapter, url, driver = {
        "github": (
            expansion.GITHUB + repo,
            f"https://api.github.com/repos/{repo}/releases",
            "preview",
        ),
        "pypi": ("tech:" + package, f"https://pypi.org/pypi/{package}/json", "preview"),
        "sec": (
            "corporate:" + cik + ":2.02",
            f"https://data.sec.gov/submissions/CIK{cik}.json",
            "filing",
        ),
    }[kind]
    feeds.responses[url] = listing(START - DAY, future=False)
    proposal = contracts.propose(feeds.fetch(adapter), now=START, days=10)
    ids = issuer(db, proposal, driver)
    start = proposal.rule.window_start
    when = start + {"middle": 5, "early": -1, "future": 9}.get(defect, 0) * DAY
    data = listing(when, future=True)
    if defect == "wrong":
        if kind == "github":
            data[0]["url"] = "https://api.github.com/repos/other/project/releases/42"
        elif kind == "pypi":
            data["info"]["name"] = "other"
        else:
            data["cik"] += 1
    if defect == "ambiguous":
        if kind == "github":
            data[0]["prerelease"] = False
        elif kind == "pypi":
            data["releases"]["2.0.0"] = data["releases"].pop("2.0.0rc1")
        else:
            data["filings"]["recent"]["form"] = ["8-K"]
    if defect == "revised":
        if kind == "github":
            data[0]["updated_at"] = iso(when + HOUR)
        elif kind == "pypi":
            data["releases"]["2.0.0rc1"][0]["yanked"] = True
        else:
            data["filings"]["recent"]["form"] = ["10-Q/A"]
    feeds.responses[url] = data
    db.clock = lambda: start + 7 * DAY
    return ids


@pytest.mark.parametrize("kind", ["github", "pypi", "sec"])
@pytest.mark.parametrize(
    "defect", ["valid", "wrong", "ambiguous", "middle", "early", "future", "revised", "reused"]
)
def test_only_affirmative_first_half_publications_prove_an_event(db, kind, defect):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, no = event_case(db, feeds, kind, defect)
    review(db, feeds=feeds)
    actual = status(db, yes)
    if defect == "valid":
        assert actual["status"] == "supported" and status(db, no)["status"] == "refuted"
        assert len(actual["evidence_ids"]) == 2
        body = EvidenceStore(db).read(actual["evidence_ids"][0], as_of=db.clock(), strict=True)
        assert json.loads(body["content"]) == actual["observations"]["event"]
    else:
        assert actual["status"] == status(db, no)["status"] == "uncertain"


def test_close_contract_uses_only_the_frozen_last_candle(db):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, _ = price(db, feeds, "volatility", measurement="close")
    end = ORIGIN + 4 * HOUR
    db.clock = lambda: end + HOUR
    feeds.responses[candles("BTC-USD")] = bars(end, first=30)
    review(db, feeds=feeds)
    record = status(db, yes)
    assert record["status"] == "refuted"
    assert record["observations"]["current"]["at"] == iso(end)


def test_unusable_pypi_filename_does_not_certify_a_release(db):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, _ = event_case(db, feeds, "pypi", "valid")
    asset = feeds.responses["https://pypi.org/pypi/transformers/json"]["releases"]["2.0.0rc1"][0]
    asset["filename"] += ".txt"
    asset["url"] += ".txt"
    assert review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == "uncertain"


def gas(db, feeds, *, case, issuer=register):
    from predictor.nextgen.sources import FR, GAS

    feeds.responses[FR] = dict(
        results=[
            dict(
                type="Rule",
                agencies=[dict(slug="industry-and-security-bureau")],
                publication_date="2026-12-10",
                document_number="2026-11111",
            )
        ]
    )
    # The Dec 17 report must already have appeared for Dec 23 to be "next".
    db.clock = lambda: START + 2 * DAY
    question = contracts.propose(feeds.fetch("supply:bis"), now=db.clock())
    ids = issuer(db, question, "inventory")
    series = dict(
        series_id="png.nw2_epg0_swo_r48_bcf.w",
        name="total lower 48 states",
        unitsshort="bcf",
        units="billion cubic feet",
        source="U.S. Energy Information Administration",
        data=[["2026-12-18", 3655], ["2026-12-11", 3756]],
        revision_flag=["false", "true" if case == "revised" else "false"],
        reclassification_flag=["false", "false"],
    )
    feeds.responses[GAS + "wngsr.json"] = dict(
        release_name="Weekly Natural Gas Storage Report",
        periodicity="weekly",
        series=[series],
        current_week="2026-12-18",
        week_ago="2026-12-11",
        release_date="2026-Dec-23 00:00:00",
    )
    csv = (
        'Energy Information Administration\n"Working Gas in Underground Storage, Lower 48"\n'
        '"Released: December 23, 2026 at 12:00 p.m. (eastern time) for the Week Ending December 18, 2026"\n'
        '"Next Release: December 31, 2026"\nRegion,Stocks in billion (Bcf),,,\n'
        ",,,,,,,,,,,,,Year Ago\n,18-Dec-26,,,11-Dec-26,,,net change (Bcf),\n"
        'Total,"3,655","","","3,756","",,"-101"\n'
    )
    feeds.responses[GAS + "wngsr.csv"] = (
        csv.replace("3,756", "3,755") if case == "csv" else csv
    ).encode()
    return ids


@pytest.mark.parametrize("case", ["valid", "revised", "csv", "early", "rolled"])
def test_national_gas_report_has_its_own_release_clock_and_two_revision_flags(db, case):
    from predictor.nextgen.hypothesis_review import review

    feeds = Official(db)
    yes, no = gas(db, feeds, case=case)
    db.clock = lambda: START + {"early": 6, "rolled": 16}.get(case, 7) * DAY
    review(db, feeds=feeds)
    if case == "valid":
        actual = status(db, yes)
        assert actual["status"] == "supported" and status(db, no)["status"] == "refuted"
        assert actual["observations"]["unit"] == "Bcf"
        assert len(actual["evidence_ids"]) == 2
    else:
        assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"
