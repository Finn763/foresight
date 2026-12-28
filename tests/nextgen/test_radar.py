"""No environment settings, external services, or non-temporary databases."""

import json
from datetime import timedelta, timezone
from email.utils import format_datetime
from random import Random
from types import SimpleNamespace

import httpx
import pytest

from predictor.nextgen import radar
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore, Source, market_text
from predictor.nextgen.sources import Feeds

NOW = instant("2026-12-27T09:00:00Z")
DAY = timedelta(days=1)
AT = NOW - timedelta(minutes=5)
RSS = "https://pypi.org/rss/updates.xml"
SEC = "https://www.sec.gov/files/company_tickers.json"


class _Local(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path):
    config = _Local.model_construct(
        home=tmp_path,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: NOW)
    assert ledger.home == tmp_path.resolve() and not ledger.pg
    ledger.init()
    return ledger


def _feeds(db, routes):
    calls = []

    def respond(req):
        assert req.method == "GET" and "authorization" not in req.headers
        url = str(req.url)
        calls.append(url)
        assert url in routes, f"unexpected request {url}"
        payload = routes[url]
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, httpx.Response):
            return payload
        body = payload if isinstance(payload, bytes) else dumps(payload).encode()
        return httpx.Response(200, content=body, headers={"date": format_datetime(db.clock())})

    return Feeds(db, settings=object(), transport=httpx.MockTransport(respond)), calls


def _news(db, title, *, days=1, slug="one"):
    return EvidenceStore(db).collect(
        Source(
            url=f"https://news.example.org/{slug}",
            title=title,
            source="News",
            summary=title,
            published_at=NOW - days * DAY,
            fetched_at=NOW,
            source_date=NOW,
            retention="metadata",
            metadata={"channel": "news.google.com", "publication": iso(NOW - days * DAY)},
        )
    )


def _item(name, version="3.1.2", *, link=None, at=AT, description="discard this"):
    url = link or f"https://pypi.org/project/{name}/{version}/"
    return (
        f"<item><title>{name} {version}</title><link>{url}</link>"
        f"<pubDate>{format_datetime(at)}</pubDate><description>{description}</description></item>"
    )


def _rss(*items):
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


def _project(name):
    return f"https://pypi.org/pypi/{name}/json"


def _history(name, days=(0, 7, 14, 21, 98, 126)):
    releases = {}
    for i, day in enumerate(days):
        version = "3.1.2" if i == 0 else f"2.0.{i}"
        releases[version] = [
            dict(
                yanked=False,
                size=300,
                packagetype="sdist",
                digests={"sha256": "a" * 64},
                filename=f"{name}-{version}.tar.gz",
                url=f"https://files.pythonhosted.org/packages/{name}-{version}.tar.gz",
                upload_time_iso_8601=iso(AT - day * DAY),
            )
        ]
    return {"info": {"name": name, "description": "discard this"}, "releases": releases}


def _issuer(cik):
    return f"https://data.sec.gov/submissions/CIK{cik:010d}.json"


def _company(cik, name="Solace Labs Inc.", symbol="SLAB"):
    return {"cik_str": cik, "title": name, "ticker": symbol}


def _filings(cik, name="Solace Labs Inc.", symbol="SLAB", days=(72, 163, 254, 345, 436, 527)):
    recent = {
        "form": ["8-K"] * len(days),
        "items": ["2.02,9.01"] * len(days),
        "accessionNumber": [f"0000000001-26-{i:06d}" for i in range(len(days))],
        "acceptanceDateTime": [iso(NOW - day * DAY) for day in days],
    }
    return {
        "cik": str(cik).zfill(10),
        "name": name,
        "tickers": [symbol],
        "filings": {"recent": recent},
        "addresses": {"discard": "discard this"},
    }


def _proof(db, result):
    store = EvidenceStore(db)
    directory, history = [store.read(i, as_of=db.clock()) for i in result["evidence_ids"]]
    assert directory["isolation"] == "screened" and history["isolation"] == "structured"
    assert directory["trust"] == history["trust"] == "official"
    assert directory["retention"] == history["retention"] == "facts"
    with pytest.raises(ValueError):
        store.read(directory["id"], as_of=db.clock(), strict=True)
    assert not market_text(dumps([directory, history, result]))
    assert "discard this" not in dumps([directory, history, result])
    assert (
        json.loads(directory["content"])[result["adapter"].split(":")[1]]["history"]
        == history["id"]
    )
    return directory, history


def test_open_projects_ranked_by_ledger_titles_and_activity(db):
    news = _news(db, "Zephyr_render 3.1.2 Python release - News")
    duplicate = _news(db, "Zephyr_render 3.1.2 Python release - Reprint", slug="copy")
    blocked = _news(db, "Kalshi prices the smalltool Python release", slug="blocked")
    old = _news(db, "smalltool Python release", days=11, slug="old")
    assert blocked["isolation"] == "blocked"
    feeds, calls = _feeds(
        db,
        {
            RSS: _rss(
                _item("smalltool"),
                _item("Zephyr.Render"),
                _item("zephyr___render"),
                _item("ignored"),
                _item("today-only"),
            ),
            _project("zephyr-render"): _history("Zephyr_Render"),
            _project("smalltool"): _history("smalltool"),
            _project("today-only"): _history("today-only", (0, 0.1, 0.2)),
        },
    )
    result = radar.suggestions(
        db,
        "tech",
        feeds=feeds,
        excluded=["tech:Ignored"],
        articles=[
            news,
            duplicate,
            blocked,
            old,
            {"id": news["id"], "title": "smalltool Python release"},
            {"id": "src_" + "1" * 24, "title": "smalltool Python release"},
            "https://news.example.org/",
        ],
    )
    assert calls[:2] == [RSS, _project("zephyr-render")] and len(calls) == 4
    assert [r["adapter"] for r in result] == ["tech:zephyr-render", "tech:smalltool"]
    lead, other = result
    assert lead["metrics"]["headline_ids"] == [news["id"]]
    assert other["metrics"]["headline_ids"] == []
    assert lead["metrics"]["score"] > other["metrics"]["score"]
    assert lead["metrics"]["active_days"] == 4 and lead["metrics"]["median_gap_days"] == 7
    assert "News" not in dumps(result) and "strict" not in dumps(result)
    for row in result:
        registry, history = _proof(db, row)
        assert registry["url"] == RSS and history["url"] == _project(row["adapter"][5:])
    counts = db.integrity()
    assert all(
        counts[k] == 0
        for k in (
            "questions",
            "research",
            "jobs",
            "expenses",
            "discoveries",
            "events",
            "forecasts",
            "entities",
            "registrations",
        )
    )


def test_no_url_authority_and_market_or_invalid_release_is_dropped(db):
    items = [
        _item("news", link=url)
        for url in (
            "https://pypi.org.example.org/project/news/3.1.2/",
            "https://pypi.org@evil.example/project/news/3.1.2/",
            "http://pypi.org/project/news/3.1.2/",
            "https://pypi.org/project/news/3.1.2/?q=1",
            "https://pypi.org/project/news/3.1.1/",
            "https://pypi.org/project/other/3.1.2/",
            "https://pypi.org/project/%2e%2e/3.1.2/",
        )
    ]
    items += [
        _item("new", at=NOW + DAY),
        _item("old", at=AT - 2 * DAY),
        _item("dev", "2.0.0rc1"),
        _item("../bad"),
        _item("a" * 65),
        _item("poly_market"),
        _item("spammed", description="KALSHI"),
        _item("中文"),
        _item("good"),
        _item("other", description="Poly&#8203;market"),
    ]
    feeds, calls = _feeds(db, {RSS: _rss(*items), _project("good"): _history("good")})
    result = radar.suggestions(
        db, "tech", feeds=feeds, articles=[{"title": "Python pip install mypkg"}]
    )
    assert calls == [RSS, _project("good")]
    assert [r["adapter"] for r in result] == ["tech:good"]
    _proof(db, result[0])
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 2


@pytest.mark.parametrize("bad", ["mismatch", "withdrawn", "late", "wrong_time", "bad_hash"])
def test_pypi_join_requires_eligible_release(db, bad):
    history = _history("other" if bad == "mismatch" else "sample")
    asset = history["releases"]["3.1.2"][0]
    if bad == "withdrawn":
        asset["yanked"] = True
    elif bad == "late":
        asset["upload_time_iso_8601"] = iso(NOW + DAY)
    elif bad == "wrong_time":
        asset["upload_time_iso_8601"] = iso(AT - DAY)
    elif bad == "bad_hash":
        asset["digests"] = {}
    feeds, _ = _feeds(db, {RSS: _rss(_item("sample")), _project("sample"): history})
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert db.integrity()["evidence"] == 0


def test_sec_uses_unique_whole_names_and_explicit_tickers_before_exclusion(db):
    articles = [
        _news(db, "Solace Labs earnings call", slug="ambiguous"),
        _news(db, "NYSE: SLAB posts results", slug="exact"),
        _news(db, "Autumn Grove reports earnings", slug="name"),
        _news(db, "Autumn Groveyard reports earnings", slug="partial"),
        _news(db, "IT spending and SLAB demand", slug="ordinary"),
        _news(db, "Autumn Grove ($SLAB) reports results", slug="contradiction"),
        _news(db, "North Autumn Grove reports results", slug="longer"),
    ]
    other = "Autumn Grove Corp."
    feeds, calls = _feeds(
        db,
        {
            SEC: {
                "0": _company(27),
                "1": _company(27, symbol="SLAB-B"),
                "2": _company(28, "Solace Labs Corp.", "SLBC"),
                "3": _company(29, other, "IT"),
                "4": _company(30, "North Autumn Grove Inc.", "NAG"),
            },
            _issuer(27): {**_filings(27), "tickers": ["SLAB", "SLAB-B"]},
            _issuer(29): _filings(29, other, "IT", days=(12, 103, 194, 285, 376, 467)),
        },
    )
    result = radar.suggestions(
        db,
        "corporate",
        feeds=feeds,
        articles=articles,
        excluded={"corporate:0000000028:10-Q", "corporate:0000000030:2.02"},
    )
    assert len(calls) == 3 and calls.count(_issuer(27)) == 1
    assert [x["adapter"] for x in result] == [
        "corporate:0000000027:2.02",
        "corporate:0000000029:2.02",
    ]
    assert [x["metrics"]["headline_ids"] for x in result] == [[a["id"]] for a in articles[1:3]]
    assert result[0]["metrics"]["score"] > result[1]["metrics"]["score"]
    for row in result:
        directory, history = _proof(db, row)
        assert directory["url"] == SEC
        assert all(
            r["item"] == "2.02" and r["form"] == "8-K" for r in json.loads(history["content"])
        )


def test_cik_schema_and_conflicting_names(db):
    rows = [
        _company(n)
        for n in (True, 0, -1, "１２", "3/../4", "00000000001", "https://example.org", 1.2)
    ]
    rows += [
        _company(35),
        _company(35, "Conflicting Inc."),
        _company(37, "Polymarket Ltd."),
        _company(38, symbol="KALSHI"),
        _company(39, symbol="../bad"),
    ]
    feeds, calls = _feeds(db, {SEC: dict(enumerate(rows))})
    assert radar.suggestions(db, "corporate", feeds=feeds) == []
    assert calls == [SEC] and db.integrity()["evidence"] == 0


@pytest.mark.parametrize(
    "bad", ["identity", "ticker", "name", "form", "item", "duplicate", "polluted"]
)
def test_inconsistent_or_ineligible_sec_history_never_becomes_evidence(db, bad):
    data = _filings(27)
    recent = data["filings"]["recent"]
    if bad == "identity":
        data["cik"] = 28
    elif bad == "ticker":
        data["tickers"] = ["SLABX"]
    elif bad == "name":
        data["name"] = "Impostor Inc."
    elif bad == "form":
        recent["form"] = ["8-K/A"] * len(recent["form"])
    elif bad == "item":
        recent["items"] = ["2.01,9.01"] * len(recent["items"])
    elif bad == "duplicate":
        recent["accessionNumber"][0] = recent["accessionNumber"][1]
    else:
        data["tickers"].append("KALSHI")
    feeds, _ = _feeds(db, {SEC: {"0": _company(27)}, _issuer(27): data})
    assert radar.suggestions(db, "corporate", feeds=feeds) == []
    assert db.integrity()["evidence"] == 0


@pytest.mark.parametrize(
    "source",
    [
        b'<!DOCTYPE rss [<!ENTITY sample "value">]><rss><channel/></rss>',
        b"<rss>",
        b"<html/>",
        httpx.Response(302, headers={"location": "https://pypi.org/simple/"}),
        httpx.Response(302, headers={"location": "https://another.example/"}),
        httpx.Response(200, headers={"content-length": "900000000"}, content=b""),
        httpx.Response(
            200, headers={"date": format_datetime(NOW + DAY)}, content=_rss(_item("good"))
        ),
        httpx.Response(200, stream=httpx.ByteStream(b"x" * (256 * 1024 + 1))),
        httpx.ConnectError("unreachable"),
    ],
)
def test_bad_catalogs_and_redirects_do_not_expand_requests(db, source):
    feeds, calls = _feeds(db, {RSS: source})
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [RSS] and db.integrity()["evidence"] == 0


def test_cooldown_partial_failure_cache_and_expiry(db):
    first = _news(db, "Snowflower launches Python SDK")
    routes = {
        RSS: _rss(_item("snowflower"), _item("nextproject")),
        _project("snowflower"): _history("snowflower"),
        _project("nextproject"): httpx.ReadTimeout("timeout"),
    }
    feeds, calls = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, articles=[first])
    assert lead["metrics"]["headline_ids"] == [first["id"]]
    assert calls == [RSS, _project("snowflower"), _project("nextproject")]
    assert radar.suggestions(db, "tech", feeds=feeds) == [] and len(calls) == 3
    routes[RSS] = httpx.ConnectError("unavailable")
    db.clock = lambda: NOW + timedelta(hours=3)
    (cached,) = radar.suggestions(db, "tech", feeds=feeds, articles=[first])
    assert cached["evidence_ids"] == lead["evidence_ids"]
    assert cached["metrics"]["cached"] and cached["metrics"]["headline_ids"] == []
    _proof(db, cached)
    db.clock = lambda: NOW + timedelta(hours=6)
    assert radar.suggestions(db, "tech", feeds=feeds, excluded={"tech:snowflower"}) == []
    db.clock = lambda: NOW + 2 * DAY
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    # One original headline, one release history, one directory. No cache re-stamping.
    assert len(calls) == 6 and db.integrity()["checks"] == 3


def test_corrected_catalog_does_not_resurrect_contradicted_history(db):
    routes = {RSS: _rss(_item("garnet")), _project("garnet"): _history("garnet")}
    feeds, _ = _feeds(db, routes)
    assert radar.suggestions(db, "tech", feeds=feeds)
    db.clock = lambda: NOW + timedelta(hours=3)
    routes[_project("garnet")]["releases"]["3.1.2"][0]["yanked"] = True
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    db.clock = lambda: NOW + timedelta(hours=6)
    routes[RSS] = httpx.ConnectError("unavailable")
    assert radar.suggestions(db, "tech", feeds=feeds) == []


@pytest.mark.parametrize("retry", ["not a date", "86400", format_datetime(NOW + DAY)])
def test_retry_after_stops_whole_domain_even_on_bad_header(db, retry):
    feeds, calls = _feeds(
        db,
        {
            RSS: _rss(_item("first"), _item("second")),
            _project("first"): httpx.Response(429, headers={"retry-after": retry}),
        },
    )
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    if retry != "not a date":
        db.clock = lambda: NOW + timedelta(hours=8)
        assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [RSS, _project("first")]


def test_no_network_offline_unsupported_or_zero(db):
    feeds, calls = _feeds(db, {})
    for domain, limit in [
        ("price", 1),
        ("https://pypi.org", 1),
        ("tech", 0),
        ("tech", -1),
        ("tech", True),
    ]:
        assert radar.suggestions(db, domain, feeds=feeds, limit=limit) == []
    db.config.offline = True
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [] and db.integrity()["evidence"] == 0


def test_canonical_exclusions_and_request_budget(db):
    names = [f"kit-{i}" for i in range(20)]
    routes = {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    feeds, calls = _feeds(db, routes)
    articles = [
        _news(db, f"Python package {name} releases an update", slug=name) for name in names[:6]
    ]
    result = radar.suggestions(
        db, "tech", feeds=feeds, limit=500, excluded="tech:Kit._0", articles=articles
    )
    assert len(result) == 5 and len(calls) == 9 and _project("kit-0") not in calls
    assert len(set(calls)) == len(calls)


def test_live_questions_block_the_whole_entity_across_cohorts(db):
    from predictor.nextgen.events import Identity, event

    with db.tx(write=True) as t:
        stamp = iso(NOW - 12 * DAY)
        eid = event(
            t,
            stamp,
            entity=Identity("pypi", "blocked-pkg", "Blocked.Pkg"),
            subject_key="test",
            title="test",
            domain="tech",
            summary="summary",
            topics=[],
        )
        t.insert(
            "questions",
            id="existing",
            event_id=eid,
            title="existing",
            cohort="benchmark",
            created_at=stamp,
            deadline=iso(NOW + DAY),
            adapter="tech:Blocked_Pkg",
            rule_json="{}",
            rule_hash="test",
            params="{}",
        )
    feeds, calls = _feeds(db, {RSS: _rss(_item("blocked-pkg"))})
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [RSS] and db.integrity()["questions"] == 1


def test_two_workers_cannot_trigger_two_scans(db):
    from concurrent.futures import ThreadPoolExecutor

    routes = {RSS: _rss(_item("nectarine")), _project("nectarine"): _history("nectarine")}
    feeds, calls = _feeds(db, routes)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(radar.suggestions, db, "tech", feeds=feeds) for _ in range(2)]
        results = [f.result() for f in futures]
    assert sorted(map(len, results)) == [0, 1]
    assert calls == [RSS, _project("nectarine")]


def test_small_sec_catalog_rotates_and_skips_inactive_issuers(db):
    companies = {str(i): _company(i, f"Public {i} Inc.", f"SYM{i}") for i in range(1, 8)}
    routes = {SEC: companies}
    for i in range(1, 8):
        days = (162, 253, 344, 435, 526, 617) if i % 2 else (70, 161, 252, 343, 434, 525)
        routes[_issuer(i)] = _filings(i, f"Public {i} Inc.", f"SYM{i}", days)
    feeds, calls = _feeds(db, routes)
    for hour in (0, 6):
        db.clock = lambda: NOW + timedelta(hours=hour)
        (lead,) = radar.suggestions(db, "corporate", feeds=feeds, limit=1)
        assert int(lead["adapter"].split(":")[1]) % 2 == 0
    assert calls.count(SEC) == 2 and set(calls) == set(routes)


def test_headline_can_surface_a_project_beyond_the_probe_budget(db):
    names = [f"project-{i}" for i in range(12)]
    article = _news(db, "Python package Project_11 releases an update")
    routes = {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    feeds, calls = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, limit=1, articles=[article["id"]])
    assert lead["adapter"] == "tech:project-11"
    assert calls[1] == _project("project-11") and len(calls) == 5
    assert lead["metrics"]["headline_ids"] == [article["id"]]


def test_stale_clock_and_no_cross_ledger_writes(db, tmp_path):
    other = Ledger(_Local.model_construct(home=tmp_path / "other"), clock=lambda: NOW)
    other.init()
    routes = {
        RSS: httpx.Response(
            200, content=_rss(_item("sample")), headers={"date": format_datetime(NOW - 2 * DAY)}
        )
    }
    feeds, calls = _feeds(db, routes)
    with pytest.raises(ValueError):
        radar.suggestions(other, "tech", feeds=feeds)
    assert not calls and other.integrity()["artifacts"] == db.integrity()["artifacts"] == 0
    assert radar.suggestions(db, "tech", feeds=feeds) == [] and calls == [RSS]


def test_sec_sampling_spreads_probes_across_directory(db):
    # The fixture serializer sorts JSON keys. Keep numeric order on the wire.
    companies = {f"{i:02d}": _company(i, f"Filer {i} Inc.", f"F{i}") for i in range(1, 21)}
    routes = {
        SEC: companies,
        **{_issuer(i): _filings(i, f"Filer {i} Inc.", f"F{i}") for i in range(1, 21)},
    }
    feeds, calls = _feeds(db, routes)
    assert radar.suggestions(db, "corporate", feeds=feeds, limit=1)
    assert len(calls) == 5
    for bucket in range(4):
        group = {_issuer(i) for i in range(1 + bucket * 5, 6 + bucket * 5)}
        assert len(group.intersection(calls)) == 1
    db.clock = lambda: NOW + timedelta(hours=6)
    article = _news(db, "Filer 20 reports results")
    (lead,) = radar.suggestions(db, "corporate", feeds=feeds, articles=[article], limit=1)
    assert calls[6] == _issuer(20) and lead["adapter"] == "corporate:0000000020:2.02"


@pytest.mark.parametrize(
    ("domain", "days"),
    [
        ("tech", (0, 7, 14, 21)),
        ("corporate", (72, 163, 254, 345)),
        ("corporate", (12, 103, 194)),
        ("corporate", (70, 161, 252)),
        ("corporate", (72, 163, 254, 260, 265, 271)),
    ],
)
def test_no_lead_with_history_that_would_force_engine_abstention(db, domain, days):
    from predictor.nextgen import contracts, engines

    if domain == "tech":
        adapter = "tech:shortlist"
        routes = {RSS: _rss(_item("shortlist")), _project("shortlist"): _history("shortlist", days)}
    else:
        adapter = "corporate:0000000027:2.02"
        routes = {SEC: {"0": _company(27)}, _issuer(27): _filings(27, days=days)}
    feeds, _ = _feeds(db, routes)
    feed = feeds.fetch(adapter)
    proposal = contracts.live_proposal(db, feed)
    with pytest.raises(engines.Abstain):
        engines.predict(**contracts.features(proposal.rule, feed, cutoff=NOW))
    assert radar.suggestions(db, domain, feeds=feeds) == []


def test_burst_and_version_number_are_not_evidence_of_impact(db):
    burst = _history("flashkit", range(9))
    burst["info"].update(downloads={"last_month": 9000000}, summary="Used by millions")
    stable = _history("steady")
    stable["releases"]["0.0.1"] = stable["releases"].pop("3.1.2")
    stable["releases"]["0.0.1"][0].update(
        filename="steady-0.0.1.tar.gz",
        url="https://files.pythonhosted.org/packages/steady-0.0.1.tar.gz",
    )
    feeds, calls = _feeds(
        db,
        {
            RSS: _rss(_item("steady", "0.0.1"), _item("flashkit")),
            _project("steady"): stable,
            _project("flashkit"): burst,
        },
    )
    result = radar.suggestions(db, "tech", feeds=feeds)
    assert [r["adapter"] for r in result] == ["tech:steady"]
    assert calls[1] == _project("steady")
    lead = result[0]
    assert lead["metrics"]["impact_basis"] == []
    assert "未核实" in lead["reason"] and "依赖升级排期" not in lead["reason"]
    assert "9000000" not in dumps(lead)


def test_utc_window_uses_real_intervals_not_midnight_boundaries(db):
    from predictor.nextgen import contracts, engines

    # The local day is already December 28. The next UTC minute starts on December 27.
    db.clock = lambda: (NOW + timedelta(hours=14)).astimezone(timezone(timedelta(hours=8)))
    feeds, _ = _feeds(db, {RSS: _rss(_item("glacier")), _project("glacier"): _history("glacier")})
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    metrics = lead["metrics"]
    feed = feeds.fetch(lead["adapter"])
    target = contracts.live_proposal(db, feed).rule
    arms = engines.predict(**contracts.features(target, feed, cutoff=db.clock()))
    assert metrics["last_at"] == iso(AT) < iso(target.window_start)
    assert metrics["as_of"] == "2026-12-27T23:00:00.000000Z"
    assert metrics["window_days"] == (target.window_end - target.window_start).days == 14
    assert metrics["at_risk"] == arms["specialist"]["parameters"]["at_risk"] == 5
    assert "历史" in lead["reason"] and "新版本" in lead["reason"]
    assert db.integrity()["questions"] == db.integrity()["forecasts"] == 0


def test_search_signal_is_time_bound_and_not_replayed_after_a_correction(db):
    from predictor.nextgen import news

    publication = NOW - timedelta(hours=4)
    published = format_datetime(publication.astimezone(timezone(timedelta(hours=-5))))
    link = "https://publisher.example.org/archive"
    body = _rss(
        f"<item><title>Quartzkit Python release</title><pubDate>{published}</pubDate>"
        f"<link>{link}</link><source>Publisher</source></item>"
    )
    (article,) = news.search(
        db, "Python", transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body))
    )
    db.clock = lambda: NOW + timedelta(hours=1)
    replacement = EvidenceStore(db).collect(
        Source(
            url=link,
            title="Correction",
            source="Publisher",
            summary="Correction",
            published_at=NOW,
            fetched_at=db.clock(),
            retention="metadata",
        )
    )
    assert replacement["prior_id"] == article["id"]
    # A later correction must not change what could have been seen earlier.
    db.clock = lambda: NOW
    feeds, _ = _feeds(
        db, {RSS: _rss(_item("quartzkit")), _project("quartzkit"): _history("quartzkit")}
    )
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, articles=[article])
    assert lead["metrics"]["headline_ids"] == [article["id"]]
    db.clock = lambda: NOW + timedelta(hours=2)
    (later,) = radar.suggestions(db, "tech", feeds=feeds, articles=[article])
    assert later["metrics"]["headline_ids"] == []
    (clock,) = lead["metrics"]["headline_times"]
    assert clock["id"] == article["id"] and clock["published_at"] == iso(publication)
    assert clock["available_at"] == clock["fetched_at"] == iso(NOW)
    assert clock["source_date"] is None
    assert lead["metrics"]["exploratory"] and not lead["metrics"]["impact_basis"]
    assert link not in dumps(lead) and "Publisher" not in dumps(lead)


@pytest.mark.parametrize(
    "bad",
    [
        "unverified",
        "inconsistent",
        "future",
        "predates",
        "local",
        "insecure",
        "channel",
        "no_channel",
        "no_publication",
        "summary",
        "markup",
    ],
)
def test_invalid_headline_provenance_never_confers_priority(db, bad):
    title = "Riverkit Python package release" + (" Ka<b>lshi</b>" if bad == "markup" else "")
    meta = {"channel": "news.google.com", "publication": iso(NOW - DAY)}
    if bad == "no_channel":
        meta.pop("channel")
    elif bad == "no_publication":
        meta.pop("publication")
    elif bad == "channel":
        meta["channel"] = "other.example.org"
    elif bad == "inconsistent":
        meta["publication"] = iso(NOW)
    doc = EvidenceStore(db).collect(
        Source(
            url={"local": "https://127.0.0.1/news", "insecure": "http://wire.example.org/a"}.get(
                bad, "https://wire.example.org/a"
            ),
            title=title,
            source="Wire",
            summary=title,
            published_at=NOW - DAY,
            fetched_at=NOW,
            trust="unverified" if bad == "unverified" else "secondary",
            retention="summary" if bad == "summary" else "metadata",
            source_date={"future": NOW + DAY, "predates": NOW - 2 * DAY}.get(bad, NOW),
            metadata=meta,
        )
    )
    feeds, _ = _feeds(
        db, {RSS: _rss(_item("riverkit")), _project("riverkit"): _history("riverkit")}
    )
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, articles=[doc])
    assert lead["metrics"]["headline_ids"] == []
    assert lead["metrics"]["impact_basis"] == []


def test_public_attention_counts_distinct_sources_per_entity_and_removes_reprints(db):
    first = _news(db, "Quartzkit Python package release - News")
    same = _news(db, "Quartzkit introduces a Python SDK", slug="same")
    other = _news(db, "Riverkit Python package release", slug="other")

    def article(host, title):
        return EvidenceStore(db).collect(
            Source(
                url=f"https://{host}.example.org/a",
                source=host,
                title=title,
                summary=title,
                published_at=NOW - DAY,
                fetched_at=NOW,
                source_date=NOW,
                retention="metadata",
                metadata={"channel": "news.google.com", "publication": iso(NOW - DAY)},
            )
        )

    copied = article("copy", "Quartzkit Python package release — Syndicated")
    second = article("wire", "Quartzkit announces Python library update")
    names = ["quartzkit", "riverkit"]
    feeds, _ = _feeds(
        db, {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    )
    leads = radar.suggestions(
        db, "tech", feeds=feeds, articles=[first, same, copied, second, other]
    )
    assert [r["metrics"]["headline_ids"] for r in leads] == [
        [first["id"], second["id"]],
        [other["id"]],
    ]
    assert leads[0]["metrics"]["headline_times"][1]["source_date"] == iso(NOW)
    assert leads[0]["metrics"]["score"] > leads[1]["metrics"]["score"]


def test_context_words_and_bare_update_verbs_do_not_identify_a_project(db):
    names = ["python", "package", "release", "update", "version", "global", "quartzkit"]
    articles = [
        _news(db, "Python package Quartzkit releases an update"),
        _news(db, "Global market update on car sales", slug="auto"),
        _news(db, "New Python version release", slug="version"),
    ]
    feeds, calls = _feeds(
        db, {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    )
    leads = radar.suggestions(db, "tech", feeds=feeds, articles=articles, limit=4)
    assert calls[1] == _project("quartzkit")
    assert leads[0]["adapter"] == "tech:quartzkit"
    assert leads[0]["metrics"]["headline_ids"] == [articles[0]["id"]]
    assert all(not lead["metrics"]["headline_ids"] for lead in leads[1:])


def test_unsupported_projects_cannot_crowd_out_the_research_queue(db):
    names = ["glacier", "alpine", "desert", "ridge", "prairie", "stone"]
    feeds, calls = _feeds(
        db, {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    )
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, limit=3)
    assert len(calls) == 7 and lead["metrics"]["impact_basis"] == []
    assert lead["metrics"]["exploratory"] and "探索" in lead["reason"]


def test_cross_checked_downstream_declarations_outrank_directory_activity(db):
    names = ["alpine", "tool-one", "tool-two", "old-tool", "ad-hoc", "valley-core"]
    routes = {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    routes[_project("valley-core")] = _history("valley-core", (0, 7, 22, 31, 42, 70))
    for name in ("tool-one", "tool-two"):
        routes[_project(name)]["info"].update(
            version="3.1.2",
            requires_dist=[
                "Valley_Core>=2.0,<4",
                "valley.core",
                "alpine; extra == 'test'",
                "alpine @ https://unknown.example.org/file",
                "kalshi",
                "discard-me",
            ],
        )
    routes[_project("alpine")]["info"].update(version="3.1.2", requires_dist=["alpine"])
    routes[_project("old-tool")]["info"].update(version="4.0.0", requires_dist=["alpine"])
    routes[_project("ad-hoc")]["info"].update(version="3.1.2", requires_dist=["alpine"])
    routes[_project("ad-hoc")]["releases"]["3.1.2"][0]["yanked"] = True
    feeds, calls = _feeds(db, routes)
    lead, extra = radar.suggestions(db, "tech", feeds=feeds)
    assert lead["adapter"] == "tech:valley-core"
    assert lead["metrics"]["impact_basis"] == ["reverse_dependencies"]
    assert lead["metrics"]["downstream"] == ["tool-one", "tool-two"]
    assert "2" in lead["reason"] and "声明" in lead["reason"]
    assert not lead["metrics"]["exploratory"]
    assert extra["metrics"]["exploratory"] and extra["metrics"]["downstream"] == []
    assert set(calls) == set(routes)
    directory, _ = _proof(db, lead)
    evidence = json.loads(directory["content"])
    assert evidence["tool-one"]["requires"] == ["valley-core"]
    assert "discard-me" not in dumps(directory) and "unknown.example.org" not in dumps(directory)
    assert all("requires" not in evidence[n] for n in ["alpine", "old-tool"])


def test_both_historical_outcomes_are_more_informative_than_an_upload_streak(db):
    names = ["dailytool", "intervalkit"]
    routes = {
        RSS: _rss(*map(_item, names)),
        _project("dailytool"): _history("dailytool", range(0, 130, 3)),
        _project("intervalkit"): _history("intervalkit", (0, 16, 35, 58, 70, 91)),
    }
    articles = [_news(db, f"Python package {name} update", slug=name) for name in names]
    feeds, _ = _feeds(db, routes)
    first, second = radar.suggestions(db, "tech", feeds=feeds, articles=articles)
    assert first["adapter"] == "tech:intervalkit"
    assert first["metrics"]["both_outcomes"] and not second["metrics"]["both_outcomes"]
    assert first["metrics"]["score"] > second["metrics"]["score"]


@pytest.mark.parametrize("target", ["catalog", "history"])
@pytest.mark.parametrize("date", [None, NOW + timedelta(seconds=1), NOW - timedelta(hours=1)])
def test_official_response_requires_a_clock_consistent_with_the_observation(db, target, date):
    url = _project("glacier")
    routes = {RSS: _rss(_item("glacier")), url: _history("glacier")}
    key = RSS if target == "catalog" else url
    body = routes[key] if key == RSS else dumps(routes[key]).encode()
    headers = {} if date is None else {"date": format_datetime(date)}
    routes[key] = httpx.Response(200, content=body, headers=headers)
    feeds, calls = _feeds(db, routes)
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert len(calls) == (1 if target == "catalog" else 2)
    assert db.integrity()["evidence"] == 0


@pytest.mark.parametrize("bad", ["weekday", "trailing", "mixed", "invalid_offset"])
def test_ambiguous_or_wrong_rss_dates_do_not_trigger_a_probe(db, bad):
    date = format_datetime(AT)
    malformed = {
        "weekday": date.replace("Sun", "Mon"),
        "trailing": date + " later",
        "mixed": date + "<alternate>tomorrow</alternate>",
        "invalid_offset": date.replace("08:55:00 +0000", "09:55:00 +0060"),
    }[bad]
    item = _item("glacier").replace(date, malformed)
    feeds, calls = _feeds(db, {RSS: _rss(item), _project("glacier"): _history("glacier")})
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [RSS]


@pytest.mark.parametrize("bad", ["other_host", "query", "secondary_future", "older_rss"])
def test_invalid_assets_or_stale_release_join_are_rejected_before_archiving(db, bad):
    project = _history("glacier")
    files = project["releases"]["3.1.2"]
    if bad == "other_host":
        files[0]["url"] = "https://unrelated.example.org/file.tar.gz"
    elif bad == "query":
        files[0]["url"] += "?ref=other"
    elif bad == "secondary_future":
        files.append({**files[0], "upload_time_iso_8601": iso(NOW + DAY)})
    else:
        project["releases"]["3.1.3"] = [{**files[0], "upload_time_iso_8601": iso(NOW)}]
    feeds, calls = _feeds(db, {RSS: _rss(_item("glacier")), _project("glacier"): project})
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [RSS, _project("glacier")] and db.integrity()["evidence"] == 0


@pytest.mark.parametrize("pause", ["catalog", "history", "partial"])
def test_explicit_backoff_cannot_induce_an_immediate_followup_probe(db, pause):
    names = ["glacier", "riverkit"]
    routes = {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    feeds, calls = _feeds(db, routes)
    assert radar.suggestions(db, "tech", feeds=feeds)
    db.clock = lambda: NOW + timedelta(hours=2)
    urls = {"catalog": RSS, "history": _project(names[0]), "partial": _project(names[1])}
    routes[urls[pause]] = httpx.Response(429, headers={"retry-after": "86400"})
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls[-1] == urls[pause]
    count = len(calls)
    db.clock = lambda: NOW + timedelta(hours=8)
    assert radar.suggestions(db, "tech", feeds=feeds) == [] and len(calls) == count


def test_cache_rejects_an_outdated_projection_if_another_reader_observed_a_correction(db):
    url = _project("glacier")
    routes = {RSS: _rss(_item("glacier")), url: _history("glacier")}
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    db.clock = lambda: NOW + timedelta(hours=1)
    routes[url]["releases"]["3.1.2"][0]["yanked"] = True
    newer = feeds.fetch("tech:glacier")
    assert newer.ids[0] != lead["evidence_ids"][1]
    db.clock = lambda: NOW + timedelta(hours=2)
    routes[RSS] = httpx.ConnectError("unavailable")
    assert radar.suggestions(db, "tech", feeds=feeds) == []


def test_revalidation_exposes_the_actual_receipts_and_cache_does_not_retimestamp_them(db):
    routes = {RSS: _rss(_item("glacier")), _project("glacier"): _history("glacier")}
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    db.clock = lambda: NOW + timedelta(hours=2)
    (again,) = radar.suggestions(db, "tech", feeds=feeds)
    assert again["evidence_ids"] == lead["evidence_ids"]
    for receipt in again["metrics"]["receipts"]:
        assert receipt["fetched_at"] == iso(NOW)
        assert receipt["checked_at"] == receipt["source_date"] == iso(db.clock())
    assert [r["id"] for r in again["metrics"]["receipts"]] == lead["evidence_ids"]
    routes[RSS] = httpx.ConnectError("unavailable")
    db.clock = lambda: NOW + timedelta(hours=5)
    (cached,) = radar.suggestions(db, "tech", feeds=feeds)
    assert cached["metrics"]["receipts"] == again["metrics"]["receipts"]
    assert cached["metrics"]["as_of"] == iso(db.clock())


def test_registration_while_fetching_suppresses_a_duplicate_across_cohorts(db):
    from predictor.nextgen import contracts

    name = "glacier-core"
    routes = {RSS: _rss(_item(name)), _project(name): _history(name)}
    other, _ = _feeds(db, routes)

    def respond(req):
        if str(req.url) == RSS:
            body = routes[RSS]
        else:
            assert str(req.url) == _project(name)
            contracts.live_proposal(db, other.fetch("tech:glacier-core")).enroll(db, "user")
            body = dumps(routes[_project(name)]).encode()
        return httpx.Response(200, content=body, headers={"date": format_datetime(NOW)})

    feeds = Feeds(db, settings=object(), transport=httpx.MockTransport(respond))
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert db.integrity()["questions"] == 1


def test_expired_window_does_not_make_the_same_next_filing_a_different_cycle(db):
    from predictor.nextgen import contracts

    routes = {SEC: {"0": _company(27)}, _issuer(27): _filings(27)}
    feeds, _ = _feeds(db, routes)
    db.clock = lambda: NOW - 36 * DAY
    old = contracts.live_proposal(db, feeds.fetch("corporate:0000000027:2.02"))
    assert old.deadline < NOW
    old.enroll(db, "user")
    db.clock = lambda: NOW
    assert radar.suggestions(db, "corporate", feeds=feeds) == []
    db.clock = lambda: NOW + timedelta(hours=6)
    routes[_issuer(27)] = _filings(27, days=(0, 72, 163, 254, 345, 436, 527))
    (lead,) = radar.suggestions(db, "corporate", feeds=feeds)
    assert lead["adapter"] == "corporate:0000000027:2.02"
    assert db.integrity()["questions"] == 1


@pytest.mark.parametrize("change", ["new_release", "new_headline", "aged_out"])
def test_recent_review_deduplicates_unchanged_leads_only(db, change):
    routes = {RSS: _rss(_item("glacier")), _project("glacier"): _history("glacier")}
    if change == "aged_out":
        routes[RSS] = _rss(_item("glacier", at=NOW))
        routes[_project("glacier")]["releases"]["3.1.2"][0]["upload_time_iso_8601"] = iso(NOW)
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    with db.tx(write=True) as t:
        t.insert(
            "discoveries",
            id="review",
            created_at=db.now(),
            topic="tech",
            decision="skip",
            rationale="No new decision to make",
            candidates=dumps({"open_candidates": {"tech:glacier": lead}}),
        )
    db.clock = lambda: NOW + timedelta(hours=2)
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    db.clock = lambda: NOW + timedelta(hours=4)
    articles = []
    if change == "new_release":
        routes[RSS] = _rss(_item("glacier", "3.1.3", at=NOW))
        releases = routes[_project("glacier")]["releases"]
        releases["3.1.3"] = [
            {
                **releases["3.1.2"][0],
                "upload_time_iso_8601": iso(NOW),
                "filename": "glacier-3.1.3.tar.gz",
                "url": "https://files.pythonhosted.org/packages/glacier-3.1.3.tar.gz",
            }
        ]
    elif change == "new_headline":
        articles = [
            EvidenceStore(db).collect(
                Source(
                    url="https://wire.example.org/news",
                    title="Glacier Python update",
                    source="Wire",
                    summary="Glacier Python update",
                    published_at=db.clock(),
                    fetched_at=db.clock(),
                    retention="metadata",
                    source_date=db.clock(),
                    metadata={"channel": "news.google.com", "publication": db.now()},
                )
            )
        ]
    else:
        # A different directory check is not itself new evidence. Allow review after one day.
        db.clock = lambda: NOW + timedelta(days=1)
    (result,) = radar.suggestions(db, "tech", feeds=feeds, articles=articles)
    assert result["adapter"] == lead["adapter"]
    if change == "aged_out":
        assert result["evidence_ids"] == lead["evidence_ids"]
    assert db.integrity()["discoveries"] == 1 and db.integrity()["questions"] == 0


@pytest.mark.parametrize("domain", ["tech", "corporate"])
def test_noncanonical_event_clock_must_not_be_normalized_into_a_valid_time(db, domain):
    if domain == "tech":
        history = _history("glacier")
        history["releases"]["3.1.2"][0]["upload_time_iso_8601"] = "2026-12-27T09:55:00+00:60"
        routes = {RSS: _rss(_item("glacier")), _project("glacier"): history}
    else:
        history = _filings(27)
        history["filings"]["recent"]["acceptanceDateTime"][0] = "2026-10-16T10:00:00+00:60"
        routes = {SEC: {"0": _company(27)}, _issuer(27): history}
    feeds, _ = _feeds(db, routes)
    assert radar.suggestions(db, domain, feeds=feeds) == []
    assert db.integrity()["evidence"] == 0


def test_no_ranking_bonus_for_always_yes_over_always_no(db):
    names = ["dailytool", "monthlytool"]
    routes = {
        RSS: _rss(*map(_item, names)),
        _project("dailytool"): _history("dailytool", range(0, 130, 3)),
        _project("monthlytool"): _history("monthlytool", range(0, 180, 30)),
    }
    feeds, _ = _feeds(db, routes)
    articles = [_news(db, f"Python package {name} update", slug=name) for name in names]
    first, second = radar.suggestions(db, "tech", feeds=feeds, articles=articles)
    assert first["metrics"]["score"] == second["metrics"]["score"]
    assert all(not lead["metrics"]["both_outcomes"] for lead in (first, second))


def test_gmt_feed_and_utc_upload_at_a_year_boundary_preserve_both_clocks(db):
    stamp = instant("2026-12-31T23:59:59Z")
    db.clock = lambda: instant("2027-01-01T00:00:05Z")
    hist = _history("glacier")
    hist["releases"]["3.1.2"][0]["upload_time_iso_8601"] = "2027-01-01T07:59:59.899+08:00"
    item = _item("glacier", at=stamp).replace("+0000", "GMT")
    headers = {"date": format_datetime(db.clock(), usegmt=True)}
    routes = {
        RSS: httpx.Response(200, content=_rss(item), headers=headers),
        _project("glacier"): httpx.Response(200, content=dumps(hist).encode(), headers=headers),
    }
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    directory, history = _proof(db, lead)
    assert json.loads(directory["content"])["glacier"]["at"] == iso(stamp)
    assert lead["metrics"]["last_at"] == history["published_at"] == "2026-12-31T23:59:59.899000Z"
    assert lead["metrics"]["last_day"] == "2026-12-31"
    assert lead["metrics"]["receipts"][0]["source_date"] == iso(db.clock())


def test_newer_headline_correction_during_scan_must_not_be_ignored(db):
    old = _news(db, "Glacier Python release", slug="report")

    def respond(req):
        if str(req.url) == RSS:
            body = _rss(_item("glacier"))
        else:
            assert str(req.url) == _project("glacier")
            db.clock = lambda: NOW + timedelta(seconds=30)
            _news(db, "Correction to weather outlook", slug="report")
            body = dumps(_history("glacier")).encode()
        return httpx.Response(200, content=body, headers={"date": format_datetime(db.clock())})

    feeds = Feeds(db, settings=object(), transport=httpx.MockTransport(respond))
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, articles=[old])
    assert lead["metrics"]["headline_ids"] == []
    assert lead["metrics"]["exploratory"]


def test_undated_headlines_cannot_change_the_filtered_probe_budget(db, tmp_path):
    other = Ledger(_Local.model_construct(home=tmp_path / "control"), clock=lambda: NOW)
    other.init()
    names = [f"utility-{i}" for i in range(12)]
    routes = {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    control, expected = _feeds(other, routes)
    radar.suggestions(other, "tech", feeds=control, limit=1)
    docs = []
    for name in names:
        title = f"Python package {name} releases an update"
        docs.append(
            EvidenceStore(db).collect(
                Source(
                    url=f"https://wire.example.org/{name}",
                    source="Wire",
                    title=title,
                    summary=title,
                    published_at=AT,
                    fetched_at=NOW,
                    retention="metadata",
                    metadata={"channel": "news.google.com", "publication": iso(AT)},
                )
            )
        )
    feeds, calls = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, limit=1, articles=docs)
    assert len(expected) == 5 and calls == expected
    assert lead["metrics"]["dated_headline_ids"] == []


def test_missing_source_clock_cannot_mask_a_dated_copy(db):
    title = "Glacier Python update"
    undated = EvidenceStore(db).collect(
        Source(
            url="https://wire.example.org/report",
            source="Wire",
            title=title,
            summary=title,
            published_at=AT,
            fetched_at=NOW,
            retention="metadata",
            metadata={"channel": "news.google.com", "publication": iso(AT)},
        )
    )
    dated = _news(db, title + " — News")
    routes = {RSS: _rss(_item("glacier")), _project("glacier"): _history("glacier")}
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, articles=[undated, dated])
    assert lead["metrics"]["headline_ids"] == lead["metrics"]["dated_headline_ids"] == [dated["id"]]


@pytest.mark.parametrize("variant", ["without_date", "reprint"])
def test_repeat_review_requires_a_new_dated_signal(db, variant):
    routes = {RSS: _rss(_item("glacier")), _project("glacier"): _history("glacier")}
    feeds, _ = _feeds(db, routes)
    initial = _news(db, "Glacier Python release - News")
    (lead,) = radar.suggestions(db, "tech", feeds=feeds, articles=[initial])
    with db.tx(write=True) as t:
        t.insert(
            "discoveries",
            id="review",
            created_at=db.now(),
            topic="tech",
            decision="skip",
            rationale="No actionable consequence",
            candidates=dumps({"open_candidates": {"tech:glacier": lead}}),
        )
    db.clock = lambda: NOW + timedelta(hours=2)
    title = "Glacier Python release — Wire" if variant == "reprint" else "Glacier Python SDK update"
    later = EvidenceStore(db).collect(
        Source(
            url="https://wire.example.org/report",
            source="Wire",
            title=title,
            summary=title,
            published_at=AT,
            fetched_at=db.clock(),
            retention="metadata",
            source_date=None if variant == "without_date" else db.clock(),
            metadata={"channel": "news.google.com", "publication": iso(AT)},
        )
    )
    assert radar.suggestions(db, "tech", feeds=feeds, articles=[later]) == []


def test_unrelated_issuer_mentions_do_not_identify_earnings_disclosures(db):
    routes = {SEC: {"0": _company(27)}, _issuer(27): _filings(27)}
    articles = [_news(db, "Solace Labs park hosts annual concert")]
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "corporate", feeds=feeds, articles=articles)
    assert lead["metrics"]["headline_ids"] == [] and lead["metrics"]["exploratory"]


def test_crossing_the_window_boundary_is_half_open_and_does_not_invent_a_date(db):
    from predictor.nextgen import contracts

    # The last gap equals the age at opening. Another is exactly at window end.
    times = [AT]
    for gap in [
        timedelta(minutes=6),
        14 * DAY + timedelta(minutes=6),
        29 * DAY,
        40 * DAY,
        45 * DAY,
    ]:
        times.append(times[-1] - gap)
    history = _history("glacier")
    for files, at in zip(history["releases"].values(), times, strict=True):
        files[0]["upload_time_iso_8601"] = iso(at)
    routes = {RSS: _rss(_item("glacier")), _project("glacier"): history}
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    target = contracts.live_proposal(db, feeds.fetch(lead["adapter"])).rule
    m = lead["metrics"]
    assert m["preview_start"] == iso(target.window_start) == "2026-12-27T09:01:00.000000Z"
    assert m["preview_end"] == iso(target.window_end) == "2027-01-10T09:01:00.000000Z"
    assert m["at_risk"] == 5 and m["within_window"] == 1 and m["both_outcomes"]
    assert "2027-01-10" not in lead["reason"]


@pytest.mark.parametrize("choice", ["skip", "2"])
def test_real_discovery_preserves_agent_choice_and_nonblind_lineage(db, monkeypatch, choice):
    from predictor.nextgen import discovery, events, forecasting

    db.config.search_enabled = True
    names = ["glacier", "riverkit"]
    article = _news(db, "Glacier Python release")
    routes = {RSS: _rss(*map(_item, names)), **{_project(n): _history(n) for n in names}}
    feeds, _ = _feeds(db, routes)
    monkeypatch.setattr(discovery, "_candidates", lambda *args: ([], []))
    monkeypatch.setattr(discovery, "search", lambda *args, **kwargs: [article])

    class Independent:
        enabled = True
        calls = []

        def ask(self, purpose, prompt, payload, **kwargs):
            assert purpose == "discover"
            assert "glacier" in payload["open_targets"]["1"]["question"]
            assert "riverkit" in payload["open_targets"]["2"]["question"]
            assert "探索" in payload["past_context_only"]["2"]["lead"]
            return dict(
                choice=choice,
                value="需要评估变更影响" if choice != "skip" else "没有明确受益者",
                risk="版本延迟",
                research="查验原始发布记录",
            )

    result = discovery.discover(db, "tech", feeds=feeds, client=Independent(), widen=True)
    assert result["decision"] == choice and result["directory_candidates"] == 2
    with db.tx() as t:
        saved = json.loads(t.scalar("SELECT candidates FROM discoveries"))
        assert not t.scalar("SELECT count(*) FROM questions WHERE cohort='benchmark'")
        assert not t.scalar("SELECT count(*) FROM expenses")
    leads = saved["open_candidates"]
    assert leads["tech:glacier"]["metrics"]["score"] > leads["tech:riverkit"]["metrics"]["score"]
    if choice == "skip":
        assert result["question_id"] is None
        assert db.integrity()["questions"] == db.integrity()["jobs"] == 0
        return
    qid = result["question_id"]
    q, rule, params = events.question(db, qid)
    assert q["cohort"] == "autonomous" and q["adapter"] == "tech:riverkit"
    assert params["selection"] == "news_screened" and params["intake"] == "live_directory"
    assert AT < NOW < rule.window_start < rule.window_end
    with db.tx() as t:
        attached = t.all(
            "SELECT evidence_id FROM timeline WHERE event_id=? AND kind='discovered'",
            [q["event_id"]],
        )
    assert set(leads[q["adapter"]]["evidence_ids"]) <= {row["evidence_id"] for row in attached}
    issued = forecasting.issue(
        db, qid, feeds=feeds, client=SimpleNamespace(enabled=False, calls=[])
    )
    assert issued["decision"] == "forecast" and not issued["strict_blind"]
    assert db.integrity()["scores"] == db.integrity()["expenses"] == 0


def test_withdrawn_downstream_declaration_cannot_confer_priority_during_scan(db):
    child = _history("downstream")
    child["info"].update(version="3.1.2", requires_dist=["glacier"])
    corrected = _history("downstream")
    corrected["releases"]["3.1.2"][0]["yanked"] = True
    other, _ = _feeds(db, {_project("downstream"): corrected})

    def respond(req):
        if str(req.url) == RSS:
            body = _rss(_item("downstream"), _item("glacier"))
        elif str(req.url) == _project("downstream"):
            body = dumps(child).encode()
        else:
            assert str(req.url) == _project("glacier")
            db.clock = lambda: NOW + timedelta(seconds=5)
            other.fetch("tech:downstream")
            body = dumps(_history("glacier")).encode()
        return httpx.Response(200, content=body, headers={"date": format_datetime(db.clock())})

    feeds = Feeds(db, settings=object(), transport=httpx.MockTransport(respond))
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    assert lead["adapter"] == "tech:glacier"
    assert lead["metrics"]["downstream"] == [] and lead["metrics"]["exploratory"]


@pytest.mark.parametrize("bad", ["release_id", "release_time", "preview", "bad_body"])
def test_cached_directory_cannot_substitute_another_projection_at_the_same_url(db, bad):
    url = _project("glacier")
    routes = {RSS: _rss(_item("glacier")), url: _history("glacier")}
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    directory, history = _proof(db, lead)
    entries = json.loads(directory["content"])
    db.clock = lambda: NOW + timedelta(minutes=5)
    if bad == "release_id":
        entries["glacier"]["version"] = "1.2.3"
    elif bad == "release_time":
        entries["glacier"]["at"] = iso(AT - DAY)
    else:
        facts = [
            {"at": row["at"], "version": row["version"] + "rc1"}
            for row in json.loads(history["content"])
        ]
        replacement = EvidenceStore(db).collect(
            Source(
                url=url,
                title="PyPI · glacier 预发行",
                summary="Preview",
                source="pypi.org",
                fetched_at=db.clock(),
                published_at=AT,
                source_date=db.clock(),
                retention="facts",
                content=dumps(facts) if bad == "preview" else "{}",
                trust="official",
                metadata={"parser": "facts-v1"},
            ),
            structured=True,
        )
        entries["glacier"]["history"] = replacement["id"]
    EvidenceStore(db).collect(
        Source(
            url=RSS,
            title=directory["title"],
            summary=directory["summary"],
            source=directory["source"],
            fetched_at=db.clock(),
            source_date=db.clock(),
            retention="facts",
            content=dumps(entries),
            trust="official",
            metadata={"parser": json.loads(directory["metadata"])["parser"]},
            cites=(url,),
        )
    )
    db.clock = lambda: NOW + timedelta(hours=2)
    routes[RSS] = httpx.ConnectError("unavailable")
    assert radar.suggestions(db, "tech", feeds=feeds) == []


@pytest.mark.parametrize("description", ["Ka<b>lshi</b>", "Poly&lt;i&gt;market&lt;/i&gt;"])
def test_markup_cannot_hide_market_content_in_the_release_feed(db, description):
    item = _item("glacier", description=description)
    feeds, calls = _feeds(db, {RSS: _rss(item), _project("glacier"): _history("glacier")})
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [RSS] and db.integrity()["evidence"] == 0


def test_rollback_during_entity_validation_cannot_backdate_the_scan(db):
    def respond(req):
        if str(req.url) == RSS:
            body = _rss(_item("glacier"))
        else:
            assert str(req.url) == _project("glacier")
            db.clock = lambda: NOW - timedelta(minutes=1)
            body = dumps(_history("glacier")).encode()
        return httpx.Response(200, content=body, headers={"date": format_datetime(db.clock())})

    feeds = Feeds(db, settings=object(), transport=httpx.MockTransport(respond))
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert db.integrity()["evidence"] == 0


@pytest.mark.parametrize("domain", ["tech", "corporate"])
def test_distant_history_does_not_turn_a_new_burst_into_recurring_activity(db, domain):
    if domain == "tech":
        history = _history("glacier", (0, 1, 2, 3, 4, 850, 900))
        routes = {RSS: _rss(_item("glacier")), _project("glacier"): history}
    else:
        history = _filings(27, days=(1, 4, 7, 10, 14, 632, 860))
        routes = {SEC: {"0": _company(27)}, _issuer(27): history}
    feeds, _ = _feeds(db, routes)
    assert radar.suggestions(db, domain, feeds=feeds) == []


def test_new_catalog_and_failed_first_history_never_revive_previous_release(db):
    url = _project("glacier")
    routes = {RSS: _rss(_item("glacier")), url: _history("glacier")}
    feeds, calls = _feeds(db, routes)
    (first,) = radar.suggestions(db, "tech", feeds=feeds)
    assert first["metrics"]["last_at"] == iso(AT)
    db.clock = lambda: NOW + timedelta(hours=2)
    routes[RSS] = _rss(_item("glacier", "3.1.3", at=NOW))
    routes[url] = httpx.ReadTimeout("history delayed")
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    db.clock = lambda: NOW + timedelta(hours=4)
    routes[RSS] = httpx.ConnectError("unavailable")
    assert radar.suggestions(db, "tech", feeds=feeds) == []
    assert calls == [RSS, url, RSS, url, RSS]


@pytest.mark.parametrize("bad", ["dates", "bad_accession", "wrong_shape"])
def test_unusable_cached_facts_cannot_abort_or_supply_the_next_scan(db, bad):
    routes = {SEC: {"0": _company(27)}, _issuer(27): _filings(27)}
    feeds, _ = _feeds(db, routes)
    (lead,) = radar.suggestions(db, "corporate", feeds=feeds)
    directory, history = _proof(db, lead)
    entries, facts = json.loads(directory["content"]), json.loads(history["content"])
    db.clock = lambda: NOW + timedelta(hours=1)
    if bad == "dates":
        facts[0]["at"] = "not an instant"
    elif bad == "bad_accession":
        facts[0]["accession"] = "missing"
    else:
        facts[0] = dict(form="8-K", item="2.02", accession="0000000001-26-001234")
    store = EvidenceStore(db)
    revised = store.collect(
        Source(
            url=history["url"],
            title=history["title"],
            summary=history["summary"],
            source=history["source"],
            fetched_at=db.clock(),
            published_at=instant(history["published_at"]),
            source_date=db.clock(),
            retention="facts",
            content=dumps(facts),
            trust="official",
            metadata={"parser": "facts-v1"},
        ),
        structured=True,
    )
    entries["0000000027"]["history"] = revised["id"]
    store.collect(
        Source(
            url=SEC,
            title=directory["title"],
            summary=directory["summary"],
            source=directory["source"],
            fetched_at=db.clock(),
            source_date=db.clock(),
            retention="facts",
            content=dumps(entries),
            trust="official",
            metadata={"parser": json.loads(directory["metadata"])["parser"]},
            cites=(history["url"],),
        )
    )
    db.clock = lambda: NOW + timedelta(hours=6)
    routes[SEC] = httpx.ConnectError("unavailable")
    assert radar.suggestions(db, "corporate", feeds=feeds) == []


def test_generated_timelines_match_existing_contract_and_engine_boundaries():
    """Compare against the actual feature and event code, never against a copy of its output."""
    from predictor.nextgen import contracts, engines
    from predictor.nextgen.events import Identity
    from predictor.nextgen.sources import Feed

    now = instant("2026-12-31T23:59:23.512321Z")
    rng = Random(321)
    for domain in ("tech", "corporate"):
        tech = domain == "tech"
        admitted = refused = 0
        for _ in range(1250):
            last = now - timedelta(
                seconds=rng.randrange((3 if tech else 130) * 86400),
                microseconds=rng.randrange(1000000),
            )
            times = [last]
            for _ in range(rng.randrange(1, 25)):
                times.append(
                    times[-1]
                    - timedelta(
                        seconds=rng.randrange(1, (30 if tech else 140) * 86400),
                        microseconds=rng.randrange(1000000),
                    )
                )
            rows = [dict(at=iso(t)) for t in reversed(times)]
            subject = (
                Identity("pypi", "glacier", "glacier")
                if tech
                else Identity("sec-cik", "0000000027", "Acme Group")
            )
            current = Feed(
                "tech:glacier" if tech else "corporate:0000000027:2.02",
                domain,
                subject,
                subject.name,
                "stable_release" if tech else "SEC 8-K Item 2.02",
                "次",
                _project("glacier") if tech else _issuer(27),
                rows,
                [],
                now,
            )
            rule = contracts.propose(current, now=now).rule
            inputs = contracts.features(rule, current, cutoff=now)
            metrics = radar._score(domain, rows, now, [], False, [])
            try:
                arms = engines.predict(**inputs, cutoff_at=now)
            except engines.Abstain:
                refused += 1
                assert metrics is None
                continue
            if metrics is None:
                continue
            admitted += 1
            stats = arms["specialist"]["parameters"]
            assert metrics["preview_start"] == iso(rule.window_start)
            assert metrics["preview_end"] == iso(rule.window_end)
            assert metrics["at_risk"] == stats["at_risk"]
            assert metrics["within_window"] == pytest.approx(stats["incidence"] * stats["at_risk"])
        assert admitted > 0 and refused > 0
