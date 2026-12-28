"""SHFE public settlements. Pytest uses synthetic reports and a temporary SQLite ledger only."""

import json
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from predictor.nextgen import engines, sources
from predictor.nextgen import settlement_price as sp
from predictor.nextgen.common import Config, dumps, instant, iso, sha, utcnow
from predictor.nextgen.db import Ledger
from predictor.nextgen.events import Identity
from predictor.nextgen.rules import Observation, Rule, resolve
from predictor.nextgen.sources import Conflict, DataError, Feed, Feeds

NOW = datetime(2026, 12, 27, 10, tzinfo=UTC)
TARGET = datetime(2026, 12, 29, 7, tzinfo=UTC)
HEAD = date(2026, 12, 25)


class _SQLite(Config):
    def dsn(self):
        return None


def _ledger(home, clock):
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


def _price(day):
    return 10_000 + day.toordinal() ** 2 % 377


def _report(day, bulletin):
    """Synthetic grid-aligned settlements with deliberately different close, index and extremes."""
    value = _price(day)
    stamp = day.strftime("%Y%m%d")
    if not bulletin:
        return dict(
            report_date=stamp,
            update_date=stamp + " 16:30:00",
            Settlement=[
                dict(INSTRUMENTID="ag2705", TRADINGDAY=stamp, SETTLEMENTPRICE="5555"),
                dict(
                    INSTRUMENTID="ag2706",
                    TRADINGDAY=stamp,
                    SETTLEMENTPRICE=str(value),
                    CLOSEPRICE=99999,
                    INDEXPRICE=98765,
                    text="discard me",
                ),
            ],
        )
    prior = day - timedelta(days=1)
    while prior.weekday() >= 5 or prior in sp._CLOSED:
        prior -= timedelta(days=1)
    previous = _price(prior)
    delta = sp._SESSIONS.index(day) - sp._SESSIONS.index(HEAD)
    return dict(
        report_date=stamp,
        update_date=stamp + " 15:56:26",
        o_code="0000",
        o_total_num=str(8302 + delta),
        o_year_num=str(238 + delta if day.year == 2026 else delta - 4),
        o_trade_day=str(8310 + delta),
        o_year=str(day.year),
        o_month=f"{day:%m}",
        o_day=f"{day:%d}",
        o_curinstrument=[
            dict(PRODUCTID="au_f", DELIVERYMONTH="2706", SETTLEMENTPRICE=777),
            dict(
                PRODUCTID="ag_f",
                PRODUCTGROUPID="ag",
                PRODUCTNAME="白银",
                PRODUCTCLASS="1",
                DELIVERYMONTH="2706",
                PRESETTLEMENTPRICE=previous,
                SETTLEMENTPRICE=value,
                ZD2_CHG=value - previous,
                CLOSEPRICE=value - 55,
                HIGHESTPRICE=value + 100,
                LOWESTPRICE=value - 100,
            ),
        ],
        o_curmetalindex=[dict(SETTLEMENTPRICE=65432)],
    )


class _Reports:
    def __init__(self, tmp_path):
        self.now = NOW
        self.urls = []
        self.edit = {}
        self.delay = timedelta()
        self.missing = None
        self.db = _ledger(tmp_path, lambda: self.now)
        self.feeds = Feeds(self.db, settings=object(), transport=httpx.MockTransport(self.serve))

    def serve(self, request):
        assert request.method == "GET" and not request.content
        assert not request.url.userinfo and not request.url.query
        assert "authorization" not in request.headers and "cookie" not in request.headers
        url = str(request.url)
        day = date.fromisoformat(url[-12:-4])
        assert url in (sp._url(day), sp._url(day, sp.DAILY))
        self.urls.append(url)
        if url == self.missing:
            return httpx.Response(404)
        data = _report(day, url.startswith(sp.DAILY))
        body = self.edit[url](data) if url in self.edit else None
        return httpx.Response(
            200,
            content=body or dumps(data),
            headers={"date": format_datetime(self.now - self.delay)},
        )

    def fetch(self, **kwargs):
        return sp.fetch(self.feeds, sp.AG2706, **kwargs)

    def saved(self, feed):
        return self.feeds.store.read(feed.ids[0], as_of=self.now, strict=True)


@pytest.fixture
def reports(tmp_path, monkeypatch):
    # Only the in-memory transport sees this isolated test registration.
    monkeypatch.setattr(sources, "HOSTS", {sp.HOST})
    return _Reports(tmp_path)


def test_only_registered_reports_and_no_fallback_or_global_registration(reports, monkeypatch):
    assert sp.AG2706.startswith("price:") and sp.supports(sp.AG2706)
    for name in ("price:BTC-USD:86400", sp.AG2706 + ":close", "price:shfe:ag2705:settlement"):
        assert not sp.supports(name)
        with pytest.raises(DataError):
            sp.fetch(reports.feeds, name)
    monkeypatch.setattr(sources, "HOSTS", set())
    with pytest.raises(DataError, match="allowlist"):
        reports.fetch()
    assert not sources.HOSTS and not reports.urls


def test_public_facts_precision_and_paired_price_engines(reports):
    feed = reports.fetch()
    assert len(set(reports.urls)) == len(reports.urls) == 41
    assert reports.urls[0] == sp._url(HEAD, sp.DAILY)
    assert reports.urls[-1] == sp._url(HEAD)
    assert len(feed.rows) == 40 and feed.rows[0]["period"] == "2026-11-02"
    assert feed.last == dict(
        at="2026-12-25T07:00:00.000000Z",
        period="2026-12-25",
        contract="ag2706",
        measurement="settlement",
        updated_at="2026-12-25T08:30:00.000000Z",
        value=_price(HEAD),
    )
    saved = reports.saved(feed)
    assert json.loads(saved["content"]) == feed.rows
    assert saved["digest"] == sha(dumps(feed.rows).encode())
    for doc in feed.evidence:
        assert (doc["retention"], doc["isolation"], doc["trust"]) == (
            "facts",
            "structured",
            "official",
        )
        body = reports.feeds.store.read(doc["id"], as_of=NOW, strict=True)["content"]
        for text in ("close", "high", "low", "index", "discard me", "ag2705"):
            assert text not in body.lower()
    p = sp.propose(feed, now=NOW, **sp.PANEL[sp.AG2706])
    rule = p.rule
    assert rule.threshold == _price(HEAD)
    assert rule.precision == feed.precision == 0
    assert rule.window_end == TARGET and rule.period == "2026-12-29"
    assert p.deadline == datetime(2026, 12, 28, 6, 55, tzinfo=UTC)
    assert rule.window_start == datetime(2026, 12, 28, 12, 55, tzinfo=UTC)
    assert rule.timezone == "Asia/Shanghai" and rule.region == "CN"
    assert rule.revision_policy == "exact" and rule.measurement == "settlement"
    assert p.params["instrument"] == feed.adapter and "ag2706" in rule.claim
    x = sp.features(rule, feed, cutoff=NOW)
    assert x["measurement"] == x["history_measurement"] == "settlement"
    assert x["horizon_steps"] == 2 and x["precision"] == 0 and x["domain"] == "price"
    assert x["history"] == [_price(date.fromisoformat(r["period"])) for r in feed.rows[-25:]]
    assert "highs" not in x and "lows" not in x
    arms = engines.predict(**x, cutoff_at=NOW, available_at=[NOW] * 25)
    assert set(arms) == {"baseline", "specialist"}
    for arm in arms.values():
        assert arm["parameters"]["measurement"] == "settlement"
        assert arm["parameters"]["precision"] == 0
    with pytest.raises(engines.Abstain):
        engines.predict(**{**x, "history_measurement": "close"})


def test_each_strict_ledger_document_binds_only_to_its_own_projection(reports):
    initial = reports.fetch()
    reports.now += timedelta(hours=1)
    feed = reports.fetch()
    assert initial.ids == feed.ids
    saved = [reports.feeds.store.read(eid, as_of=reports.now, strict=True) for eid in feed.ids]
    assert json.loads(saved[0]["content"]) == feed.rows
    assert json.loads(saved[1]["content"]) == feed.evidence[1]["proof"]
    for index, doc in enumerate(saved):
        assert not {"checked_at", "server_at", "proof"}.intersection(doc)
        assert doc["fetched_at"] == iso(NOW) < feed.evidence[index]["checked_at"]
        assert sp.verify_document(feed, doc) is None
        other = saved[1 - index]
        for invalid in (
            feed.evidence[index],
            {**doc, "id": other["id"]},
            {**doc, "url": other["url"]},
            {**doc, "title": "other"},
            {**doc, "source": "other"},
            {**doc, "isolation": "screened"},
            {**doc, "summary": "changed"},
            {**doc, "content": other["content"]},
            {**doc, "content": doc["content"] + " "},
            {**doc, "metadata": "{}"},
            {**doc, "available_at": iso(reports.now)},
            {k: v for k, v in doc.items() if k != "published_at"},
        ):
            with pytest.raises(Conflict):
                sp.verify_document(feed, invalid)
    wrong = replace(feed, evidence=[feed.evidence[0], {**feed.evidence[1], "id": "src_changed"}])
    with pytest.raises(Conflict):
        sp.verify_document(wrong, saved[0])
    with pytest.raises(Conflict):
        sp.reported(sp.propose(feed, now=reports.now).rule, feed, saved[1])


def test_research_update_keeps_original_target_and_never_admits_mature_outcome(reports):
    feed = reports.fetch()
    proposal = sp.propose(feed, now=NOW, operator="le", threshold="9987")
    rule = Rule.model_validate_json(proposal.rule.model_dump_json())
    original = sp.features(rule, feed, cutoff=NOW)
    assert rule.window_end == TARGET
    assert original["threshold"] == "9987"
    # The first trading day has begun. Its daily settlement is still unknown.
    reports.now = proposal.deadline - timedelta(seconds=1)
    during = reports.fetch()
    assert during.last == feed.last
    assert sp.features(rule, during, cutoff=reports.now) == original
    assert original["horizon_steps"] == 2
    with pytest.raises(DataError, match="截止"):
        sp.features(rule, during, cutoff=proposal.deadline)
    # By the first settled report, the 14:55 cutoff is already past. A fresh snapshot
    # must not reset the deadline, change the threshold or turn this into a new question.
    for offset in (-1, 0, 1):
        reports.now = TARGET + timedelta(days=offset, hours=2)
        updated = reports.fetch()
        assert updated.last["period"] == reports.now.date().isoformat()
        with pytest.raises(DataError, match="截止"):
            sp.features(rule, updated, cutoff=reports.now)
        with pytest.raises(DataError):
            sp.features(rule, updated, cutoff=proposal.deadline - timedelta(seconds=1))
        if offset == -1:
            assert sp._inputs(rule, updated.rows)["horizon_steps"] == 1
        else:
            with pytest.raises(DataError, match="目标结算已知"):
                sp._inputs(rule, updated.rows)
    assert rule == proposal.rule


def test_research_and_independent_resolution_verify_both_stored_bodies(reports, monkeypatch):
    from predictor.nextgen import contracts, research, settlement

    calls = []
    verify = sp.verify_document

    def check(feed, doc):
        verify(feed, doc)
        calls.append(doc["id"])

    monkeypatch.setattr(sp, "verify_document", check)
    feeds = reports.feeds
    start = feeds.fetch(sp.AG2706)
    rule = contracts.propose(start, now=NOW, **sp.PANEL[sp.AG2706]).rule
    study = research.Study(dict(adapter=sp.AG2706), rule, NOW, "test")
    x = contracts.features(rule, start, cutoff=NOW)
    study.read(reports.db, start, "specialist", x)
    assert calls == study.ids == start.ids
    calls.clear()
    reports.now = TARGET + timedelta(hours=2)
    end = feeds.fetch(sp.AG2706, end=rule.window_end)
    obs, known, ids = settlement._proof(reports.db, end, rule, feeds=feeds)
    assert calls == ids == end.ids
    assert known == obs.observed_at == TARGET and obs.statistic is None
    assert obs.measurement == "settlement" and obs.value == _price(TARGET.date())
    assert resolve(rule, [obs], now=reports.now).status == "verified"


def test_contract_refuses_other_measures_off_grid_and_fabricated_windows(reports):
    feed = reports.fetch()
    for args in (
        *({"measurement": m} for m in ("close", "touch", "value", "first_release", "event")),
        *({"threshold": t} for t in (0, -1, True, 1.1, "1e2", "12.00001", "NaN", "Infinity")),
        {"operator": "occurs"},
        {"steps": True},
        {"steps": 2.0},
        {"steps": 1},
        {"days": 2},
        {"until": TARGET},
    ):
        with pytest.raises(ValueError):
            sp.propose(feed, now=NOW, **args)
    rule = sp.propose(feed, now=NOW, operator="eq", threshold="10500.00").rule
    assert rule.threshold == Decimal(10500)
    for field, value in (
        ("measurement", "close"),
        ("metric", "index"),
        ("source", sp.DAILY),
        ("unit", "元/克"),
        ("precision", 2),
        ("window_end", TARGET + timedelta(seconds=1)),
        ("period", "2026-12-28"),
        ("version", "wrong"),
        ("event_id", "changed"),
    ):
        with pytest.raises(Conflict):
            sp.features(rule.model_copy(update={field: value}), feed, cutoff=NOW)
    for delta in (timedelta(microseconds=-1), timedelta(minutes=20, seconds=1)):
        with pytest.raises(DataError):
            sp.features(rule, feed, cutoff=NOW + delta)


@pytest.mark.parametrize(
    "value", [None, False, 0, -1, "-", "0", "9999.9", "NaN", "1e4", " 123", "１２３", []]
)
def test_invalid_or_unsettled_values_never_use_last_or_index(reports, value):
    reports.edit[sp._url(HEAD)] = lambda d: d["Settlement"][1].update(SETTLEMENTPRICE=value)
    with pytest.raises(DataError):
        reports.fetch()
    assert not reports.feeds.store.as_of(reports.urls, NOW)


@pytest.mark.parametrize(
    "change,exception",
    [
        (lambda d: d.update(report_date="20261224"), Conflict),
        (lambda d: d.update(revision_flag=True), Conflict),
        (lambda d: d.update(status="corrected"), Conflict),
        (lambda d: d.update(status="pending"), DataError),
        (lambda d: d["Settlement"][1].update(is_final=False), DataError),
        (lambda d: d["Settlement"][1].update(settled=False), DataError),
        (lambda d: d["Settlement"][1].__delitem__("SETTLEMENTPRICE"), DataError),
        (lambda d: d.update(update_date="20261225 15:00:00"), DataError),
        (lambda d: d.update(update_date="20261226 16:00:00"), DataError),
        (lambda d: d["Settlement"].append(d["Settlement"][1]), Conflict),
        (lambda d: d["Settlement"][1].update(INSTRUMENTID="ag2705"), DataError),
        (lambda d: d["Settlement"][1].update(TRADINGDAY="20261224"), Conflict),
        (lambda d: d["Settlement"][1].update(SETTLEMENTPRICE="99999"), Conflict),
        (lambda d: d["Settlement"][1].update(revised=True), Conflict),
        (
            lambda d: dumps(d).replace(
                '"SETTLEMENTPRICE":"5555"', '"SETTLEMENTPRICE":"1","SETTLEMENTPRICE":"5555"'
            ),
            Conflict,
        ),
    ],
)
def test_report_date_revision_wrong_contract_and_duplicate(reports, change, exception):
    reports.edit[sp._url(HEAD)] = change
    with pytest.raises(exception):
        reports.fetch()
    assert not reports.feeds.store.as_of(reports.urls, NOW)


@pytest.mark.parametrize(
    "change,exception",
    [
        (lambda d: d.update(o_year_num=""), DataError),
        (lambda d: d.update(o_total_num=0), DataError),
        (lambda d: d.update(o_total_num="8301"), Conflict),
        (lambda d: d.update(o_trade_day="8311"), Conflict),
        (lambda d: d.update(o_year_num="239"), Conflict),
        (lambda d: d.update(o_code="error"), DataError),
        (lambda d: d.update(o_day="24"), Conflict),
        (lambda d: d["o_curinstrument"].append(d["o_curinstrument"][1]), Conflict),
        (lambda d: d["o_curinstrument"][1].update(PRODUCTCLASS="2"), Conflict),
        (lambda d: d["o_curinstrument"][1].update(PRESETTLEMENTPRICE=11111), Conflict),
        (lambda d: d["o_curinstrument"][1].update(ZD2_CHG=300000), Conflict),
        (lambda d: d["o_curinstrument"][1].update(SETTLEMENTPRICE=None), DataError),
    ],
)
def test_bulletin_cannot_certify_preliminary_or_misaligned_results(reports, change, exception):
    reports.edit[sp._url(HEAD, sp.DAILY)] = change
    with pytest.raises(exception):
        reports.fetch()
    assert not reports.feeds.store.as_of(reports.urls, NOW)


def test_missing_day_stale_http_and_bad_end_fail_closed(reports):
    for bad in (TARGET, TARGET.replace(day=26), TARGET.replace(day=25, minute=1)):
        with pytest.raises(DataError):
            reports.fetch(end=bad)
    assert reports.urls == []
    reports.delay = timedelta(minutes=15, seconds=1)
    with pytest.raises(DataError, match="时钟"):
        reports.fetch()
    reports.delay = timedelta()
    reports.missing = sp._url(date(2026, 12, 7))
    with pytest.raises(DataError, match="404"):
        reports.fetch()
    assert not reports.feeds.store.as_of(reports.urls, NOW)


def test_trade_day_boundaries_and_buffer(reports):
    reports.now = NOW.replace(day=28, hour=6, minute=52)
    feed = reports.fetch()
    p = sp.propose(feed, now=reports.now)
    with pytest.raises(DataError, match="建题"):
        sp.propose(feed, now=p.deadline - timedelta(minutes=2))
    with pytest.raises(DataError, match="截止"):
        sp.features(p.rule, feed, cutoff=p.deadline)
    assert sp.features(p.rule, feed, cutoff=p.deadline - timedelta(microseconds=1))
    reports.now = TARGET + timedelta(hours=1, minutes=31, seconds=59)
    with pytest.raises(DataError, match="未稳定"):
        reports.fetch(end=TARGET)
    reports.now += timedelta(seconds=1)
    assert reports.fetch(end=TARGET).last["period"] == "2026-12-29"


@pytest.mark.parametrize(
    "last,target",
    [
        ("2026-12-30", "2027-01-04"),
        ("2027-02-03", "2027-02-15"),
        ("2027-04-01", "2027-04-06"),
        ("2027-04-29", "2027-05-06"),
    ],
)
def test_calendar_skips_market_holidays(reports, last, target):
    reports.now = instant(last + "T10:00:00Z")
    p = sp.propose(reports.fetch(), now=reports.now)
    assert p.rule.period == target and p.deadline < p.rule.window_start < p.rule.window_end


def test_stop_before_delivery_month(reports):
    reports.now = instant("2027-05-27T11:00:00Z")
    rule = sp.propose(reports.fetch(), now=reports.now).rule
    assert rule.window_end == instant("2027-05-31T07:00:00Z")
    reports.now = instant("2027-05-31T11:00:00Z")
    with pytest.raises(DataError, match="交割月"):
        sp.propose(reports.fetch(), now=reports.now)
    reports.now += timedelta(days=1)
    with pytest.raises(DataError, match="交割月"):
        reports.fetch()
    dated = reports.fetch(end=rule.window_end)
    assert sp.reported(rule, dated, reports.saved(dated))[0] == _price(date(2027, 5, 31))
    with pytest.raises(DataError, match="交割月"):
        sp.features(rule, dated, cutoff=reports.now)


def test_repeat_receipt_warm_cache_and_historical_revision(reports):
    first = reports.fetch()
    reports.urls.clear()
    reports.now += timedelta(minutes=30)
    second = reports.fetch()
    assert reports.urls == [sp._url(HEAD, sp.DAILY), sp._url(date(2026, 12, 24)), sp._url(HEAD)]
    assert first.ids == second.ids and first.fetched_at < second.fetched_at
    assert second.evidence[0]["fetched_at"] == iso(NOW)
    assert second.evidence[0]["checked_at"] == iso(reports.now)
    assert sp.propose(second, now=reports.now).rule == sp.propose(first, now=NOW).rule
    reports.now = TARGET + timedelta(hours=2)
    reports.edit[sp._url(date(2026, 12, 3))] = lambda d: d["Settlement"][1].update(
        SETTLEMENTPRICE="6000"
    )
    with pytest.raises(Conflict, match="修订"):
        reports.fetch(end=TARGET)
    assert not reports.feeds.store.as_of([sp._url(TARGET.date())], reports.now, strict=True)
    assert reports.saved(first)["content"] == dumps(first.rows)


def test_repeated_latest_and_bulletin_corrections_are_conflicts(reports):
    reports.fetch()
    reports.edit[sp._url(HEAD)] = lambda d: d["Settlement"][1].update(SETTLEMENTPRICE="22222")
    with pytest.raises(Conflict, match="修订"):
        reports.fetch()
    reports.edit.clear()
    reports.edit[sp._url(HEAD, sp.DAILY)] = lambda d: d.update(update_date="20261225 16:09:00")
    with pytest.raises(Conflict, match="修订"):
        reports.fetch()


def test_new_issue_rechecks_older_overlapping_records(reports):
    reports.fetch()
    reports.now = NOW + timedelta(days=1)
    reports.edit[sp._url(date(2026, 11, 18))] = lambda d: d["Settlement"][1].update(
        SETTLEMENTPRICE="5555"
    )
    with pytest.raises(Conflict, match="修订"):
        reports.fetch()


@pytest.mark.parametrize("op,truth", [("eq", 1), ("gt", 0), ("lt", 0), ("ge", 1), ("le", 1)])
def test_resolve_exact_target_with_original_observation_including_late_reads(reports, op, truth):
    # The close is below the threshold and the intraday high is above it, settlement equals it.
    start = reports.fetch()
    value = _price(TARGET.date())
    rule = sp.propose(start, now=NOW, threshold=value, operator=op).rule
    with pytest.raises(DataError):
        sp.reported(rule, start, reports.saved(start))
    reports.now = TARGET + timedelta(days=1, hours=2)
    later = reports.fetch()
    assert later.last["period"] != rule.period
    with pytest.raises(DataError):
        sp.reported(rule, later, reports.saved(later))
    correct = reports.fetch(end=rule.window_end)
    with pytest.raises(DataError, match="倒推"):
        sp.propose(correct, now=reports.now)
    doc = reports.saved(correct)
    for eid in correct.ids:
        sp.verify_document(correct, reports.feeds.store.read(eid, as_of=reports.now, strict=True))
    result = sp.reported(rule, correct, doc)
    assert result == (Decimal(value), TARGET, TARGET, None)
    for fake in ({**doc, "content": "[]"}, {**doc, "id": "x"}, reports.saved(later)):
        with pytest.raises(Conflict):
            sp.reported(rule, correct, fake)
    for measurement in ("close", "touch", "value"):
        with pytest.raises(Conflict):
            sp.reported(rule.model_copy(update={"measurement": measurement}), correct, doc)
    target = rule.model_dump(include=set(Observation.model_fields) & set(Rule.model_fields))
    obs = Observation(
        **target,
        value=result[0],
        observed_at=result[1],
        published_at=reports.now,
        available_at=reports.now,
        retrieved_at=reports.now,
        evidence_id=correct.ids[0],
        exceptions_checked=True,
        complete=True,
    )
    assert resolve(rule, [obs], now=TARGET).status == "pending"
    assert resolve(rule, [obs], now=reports.now).outcome == truth


def test_rule_retains_its_history_even_with_a_new_ledger(reports, tmp_path):
    rule = sp.propose(reports.fetch(), now=NOW).rule
    other = _Reports(tmp_path / "separate")
    other.now = TARGET + timedelta(hours=2)
    other.edit[sp._url(HEAD)] = lambda d: d["Settlement"][1].update(SETTLEMENTPRICE="3000")
    changed = other.fetch(end=TARGET)
    with pytest.raises(Conflict, match="历史版本"):
        sp.reported(rule, changed, other.saved(changed))


def test_archive_identity_digest_gaps_and_precision_are_rechecked(reports):
    feed = reports.fetch()
    rule = sp.propose(feed, now=NOW).rule
    for bad in (
        replace(feed, revised=True),
        replace(feed, domain="supply"),
        replace(feed, precision=False),
        replace(feed, granularity=86400),
        replace(feed, entity=Identity("shfe", "ag2705", "白银")),
        replace(feed, source=sp.DAILY),
        replace(feed, evidence=feed.evidence[:1]),
        replace(feed, evidence=[feed.evidence[0], {**feed.evidence[1], "trust": "secondary"}]),
        replace(feed, evidence=[{**feed.evidence[0], "digest": "0" * 64}, feed.evidence[1]]),
        replace(
            feed,
            evidence=[
                {**feed.evidence[0], "server_at": iso(NOW - timedelta(days=5))},
                feed.evidence[1],
            ],
        ),
    ):
        with pytest.raises(DataError):
            sp.features(rule, bad, cutoff=NOW)
    for changed in (
        feed.rows[1:],
        [feed.rows[1], *feed.rows[1:]],
        *(
            [{**feed.rows[0], **edit}, *feed.rows[1:]]
            for edit in (
                {"measurement": "close"},
                {"contract": "ag2705"},
                {"value": 1.2},
                {"high": 23333},
                {"updated_at": iso(NOW)},
                {"at": iso(instant(feed.rows[0]["at"]) + timedelta(seconds=1))},
            )
        ),
    ):
        docs = [{**feed.evidence[0], "digest": sha(dumps(changed).encode())}, feed.evidence[1]]
        with pytest.raises(DataError):
            list(sp.replay(replace(feed, rows=changed, evidence=docs)))


def test_walk_forward_replay_excludes_intervening_and_target_settlements(
    reports, monkeypatch, tmp_path
):
    feed = reports.fetch()
    raw = json.loads(dumps(asdict(feed)))
    raw["entity"] = Identity(**raw["entity"])
    raw["fetched_at"] = instant(raw["fetched_at"])
    archived = Feed(**raw)
    # Independent snapshot with only the intermediate day and target changed.
    other = _Reports(tmp_path / "counterfactual")
    for day in (date(2026, 12, 7), date(2026, 12, 8)):
        other.edit[sp._url(day)] = lambda d: d["Settlement"][1].update(SETTLEMENTPRICE="5000")
    changed = other.fetch()
    monkeypatch.setattr(
        Feeds, "request", lambda *a, **kw: pytest.fail("replay made an HTTP request")
    )
    samples = list(sp.replay(archived))
    assert len(samples) == 14
    first = samples[0]
    assert first["history_slice"] == [0, 25] and first["resolution"]["target_slice"] == [26, 27]
    assert first["rule"]["period"] == "2026-12-08"
    assert first["cutoff_at"] == "2026-12-04T16:00:00.000000Z"
    assert samples[-1]["rule"]["period"] == "2026-12-25"
    for sample in samples:
        assert sample["cohort"] == "replay" and sample["production_eligible"] is False
        assert sample["stage"] == "holdout"
        assert sample["resolution"]["status"] == "verified"
        rule = Rule.model_validate(sample["rule"])
        obs = Observation.model_validate(sample["resolution"]["observation"])
        assert obs.observed_at == rule.window_end and obs.statistic is None
        assert obs.value == _price(date.fromisoformat(rule.period))
        begin, stop = sample["history_slice"]
        assert sample["history_sha256"] == sha(dumps(feed.rows[begin:stop]).encode())
        assert sample["features"]["history"] == [r["value"] for r in feed.rows[begin:stop]]
        assert sample["features"]["history_measurement"] == "settlement"
        assert sample["features_sha256"] == sha(dumps(sample["features"]).encode())
        assert sample["rule_sha256"] == sha(dumps(sample["rule"]).encode())
        assert sample["last_input_at"] == max(sample["available_at"]) == sample["cutoff_at"]
        assert instant(sample["cutoff_at"]) < rule.window_start
        for arm in sample["arms"].values():
            assert arm["parameters"]["measurement"] == "settlement"
            assert arm["parameters"]["availability_sha256"]
            assert arm["parameters"]["precision"] == 0
    alternate = next(sp.replay(changed))
    for field in ("arms", "rule", "sample_id", "history_sha256", "features_sha256", "cutoff_at"):
        assert first[field] == alternate[field]
    assert (
        alternate["resolution"]["observation"]["value"]
        != first["resolution"]["observation"]["value"]
    )
    tick = instant(feed.rows[26]["updated_at"]) + timedelta(minutes=2)
    assert not list(sp.replay(feed, end=tick - timedelta(microseconds=1)))
    assert list(sp.replay(feed, start=instant(first["cutoff_at"]), end=tick)) == [first]
    assert not list(
        sp.replay(feed, start=instant(first["cutoff_at"]) + timedelta(seconds=1), end=tick)
    )
    with pytest.raises(Conflict):
        sp.reported(Rule.model_validate(samples[-1]["rule"]), feed, reports.saved(feed))


def test_replay_records_model_abstention(reports, monkeypatch):
    feed = reports.fetch()

    def decline(**kwargs):
        raise engines.Abstain("no variance")

    monkeypatch.setattr(engines, "predict", decline)
    sample = next(sp.replay(feed))
    assert sample["refusal"] == "no variance" and sample["arms"] == {}
    assert sample["resolution"]["status"] == "verified"


def _live():
    """Opt in with a direct invocation. Repeat the dated check even after the contract expires."""
    with TemporaryDirectory() as home:
        db = _ledger(Path(home), utcnow)
        feeds = Feeds(db, settings=object())
        feed = feeds.fetch(sp.AG2706, end=datetime(2026, 12, 25, 7, tzinfo=UTC))
        docs = [feeds.store.read(eid, as_of=db.clock(), strict=True) for eid in feed.ids]
        for doc in docs:
            sp.verify_document(feed, doc)
        if docs[0]["digest"] != "04f42b8c579084a5a0e95589eada364b48564b18a69d039a7d0379e64bd74739":
            raise Conflict("已核验的 40 个交易日结算档案发生变化，需复核")
        samples = list(sp.replay(feed))
        assert len(samples) == 14 and all(
            s["resolution"]["status"] == "verified" and s["arms"] for s in samples
        )
        print(
            dumps(
                dict(
                    rows=len(feed.rows),
                    fetched=feed.fetched_at,
                    latest=feed.last,
                    digest=docs[0]["digest"],
                    bulletin=feed.evidence[1]["proof"],
                    replay=len(samples),
                    paired=sum(bool(s["arms"]) for s in samples),
                )
            )
        )


if __name__ == "__main__":
    _live()
