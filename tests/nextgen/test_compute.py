"""TOP500 protocol tests. Only the two public HTTP responses are substituted."""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime

import httpx
import pytest

from predictor.nextgen import compute, contracts, engines, forecasting, replay, research, settlement
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.events import Identity
from predictor.nextgen.sources import Conflict, DataError, Feed, Feeds

NOW = datetime(2026, 12, 27, 8, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def db(tmp_path):
    config = Config.model_construct(
        home=tmp_path, database_url=None, provider="none", model_enabled=False, search_enabled=False
    )
    ledger = Ledger(config, clock=lambda: NOW)
    assert not ledger.pg and ledger.home == tmp_path.resolve()
    ledger.init()
    return ledger


# Aggregate facts only, from TOP500 Performance Development and its edition index.
# 1993-06 through 2026-11, in edition order. Day of publication, Sum, #1 and #500 in GFlop/s.
FACTS = """\
30 1128.57 59.70 0.42
15 1493.35 124.00 0.47
30 2317.01 143.40 0.84
13 2732.24 170.00 1.16
30 3927.00 170.00 1.96
4 4784.34 170.00 2.49
30 5892.24 220.40 3.31
17 7981.24 368.20 4.62
30 12844.19 1068.00 7.67
15 16898.12 1338.00 9.51
30 22625.14 1338.00 13.39
7 29367.60 1338.00 17.12
30 39062.57 2121.00 24.70
13 50938.56 2379.00 33.09
30 64230.11 2379.00 43.82
4 88082.45 4938.00 55.30
30 108276.78 7226.00 67.78
10 134977.51 7226.00 94.30
30 222263.77 35860.00 134.30
16 291814.16 35860.00 195.80
30 370049.26 35860.00 241.40
15 526740.41 35860.00 378.60
22 812313.21 35860.00 606.90
8 1128834.52 70720.00 840.02
22 1694886.64 136800.00 1166.00
16 2299341.68 280600.00 1645.70
27 2789465.47 280600.00 2026.00
15 3527867.61 280600.00 2736.90
27 4950600.48 280600.00 4031.00
20 6977593.51 478200.00 5937.33
18 12152691.08 1026000.00 8996.78
18 17373520.05 1105000.00 12593.50
23 22640789.57 1105000.00 17110.00
16 28006450.09 1759000.00 20070.00
1 32434684.56 1759000.00 24670.00
16 43786881.73 2566000.00 31124.36
20 58930025.84 8162000.00 40187.29
13 74069633.68 10510000.00 50941.40
18 123417786.71 16324751.00 60824.40
13 162139386.75 17590000.00 76411.00
17 228566576.13 33862700.00 96646.00
17 254971492.87 33862700.00 117992.00
23 278638938.09 33862700.00 134248.88
18 313022095.99 33862700.00 153357.90
14 364140347.36 33862700.00 164790.72
17 422609596.60 33862700.00 206400.00
20 572075795.81 93014593.88 286239.70
13 676771901.49 93014593.88 350400.00
20 753276958.81 93014593.88 433300.00
14 849580689.67 93014593.88 548672.00
25 1210914864.08 122300000.00 715551.00
13 1414955581.78 143500000.00 874800.00
18 1559575379.78 148600000.00 1021000.00
18 1646887142.78 148600000.00 1142000.00
22 2206134393.77 415530000.00 1228000.00
16 2428761851.77 442010000.00 1316840.00
28 2786058799.77 442010000.00 1511000.00
16 3036861783.77 442010000.00 1649110.00
1 4403083213.77 1102000000.00 1649110.00
15 4864384415.77 1102000000.00 1729000.00
1 5239024665.77 1194000000.00 1872000.00
14 7012215925.77 1194000000.00 2014460.00
1 8213336855.77 1206000000.00 2129920.00
19 11723130435.77 1742000000.00 2310230.00
14 13837531485.77 1742000000.00 2435000.00
18 14993513261.77 1809000000.00 2574020.00
22 18732742161.77 2198400000.00 2661460.00
17 19710576813.87 2198400000.00 2867640.00
""".splitlines()


def pages(count=68, *, last_sum=None):
    """Recreate only the two table grammars from the 68 published aggregate observations."""
    items, chart = [], []
    for i in range(count):
        number = i + 1
        year = 1993 + i // 2
        month, title, pub = (11, "November", "Nov.") if i % 2 else (6, "June", "June")
        path = f"{year}/{month:02}"
        if i == 5:
            path, pub = "1995/12", "Dec."
        day, total, top, bottom = FACTS[i].split()
        if last_sum is not None and i == count - 1:
            total = last_sum
        suffix = (
            "th" if 11 <= number % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
        )
        items.append(
            f'<li><a href="{path}"><h3>{title} {year}</h3>'
            f"<p>The {number}{suffix} TOP500 List was published {pub} {day}, {year} in X.</p></a></li>"
        )
        cells = []
        for label, n in zip(("Sum", "#1", "#500"), (total, top, bottom), strict=True):
            value = Decimal(n)
            for u in "GTPE":
                if value < 1000:
                    break
                value /= 1000
            cells.append(f'{n}, "{month:02}/{year}: {label} = {value:.1f} {u}Flop/s"')
        chart.append(f"[ new Date({year}, {month - 1}, 1), {', '.join(cells)}],")
    header = "dataTable.addColumn('date', 'List');"
    for name in ("Sum", "#1", "#500"):
        header += f"dataTable.addColumn('number', '{name}');"
        header += "dataTable.addColumn({type: 'string', role: 'tooltip'});"
    return {
        compute.LISTS: '<ul id="squarelist">' + "".join(reversed(items)) + "</ul>",
        compute.CHART: f'<a title="Current List" href="/lists/top500/{path}">untrusted</a>'
        + header
        + "dataTable.addRows(["
        + "".join(chart)
        + "]);{v: 1, f:'1 GFlop/s'}",
    }


def client(db, bodies, *, lag=timedelta()):
    def serve(request):
        assert request.method == "GET" and not request.url.query
        return httpx.Response(
            200, text=bodies[str(request.url)], headers={"Date": format_datetime(db.clock() - lag)}
        )

    return Feeds(db, settings=object(), transport=httpx.MockTransport(serve))


def fetch(db, count=68, **kwargs):
    return compute.fetch(client(db, pages(count, **kwargs)), compute.TOP500)


def test_archived_totals_index_and_blind_receipts(db):
    assert compute.supports("tech:top500:hpl")
    feeds = client(db, pages())
    feed = compute.fetch(feeds, compute.TOP500)
    assert feed.domain == "tech" and feed.unit == "EFlop/s" and feed.precision == 11
    assert len(feed.rows) == 68
    assert feed.last == {
        "period": "2026-11-01",
        "value": "19.71057681387",
        "published": "2026-11-17",
        "at": "2026-11-19T00:00:00.000000Z",
    }
    assert feed.rows[-2]["value"] == "18.73274216177"
    chart, dates = [feeds.store.read(doc_id, as_of=NOW, strict=True) for doc_id in feed.ids]
    assert json.loads(chart["content"]) == feed.rows
    # SHA-256 of the two actual projections collected on 2026-12-27, before any replay.
    assert chart["digest"] == "e15c33f1ef61fbd577d11819161c8958bea74c258f4cb781f245c115b5f13cf0"
    assert dates["digest"] == "750b32229ae4ce51111506a7c41777d8e676b5f8c789c02eebc8344104f5dab1"
    assert "untrusted" not in chart["content"] and "value" not in dates["content"]
    assert json.loads(dates["content"]) == [
        {k: v for k, v in row.items() if k != "value"} for row in feed.rows
    ]
    assert chart["url"] == compute.CHART and dates["url"] == compute.LISTS
    assert json.loads(dates["content"])[-1]["published"] == "2026-11-17"
    assert fetch(db).ids == feed.ids


def test_next_edition_rule_supply_features_examples_and_enrollment(db):
    feed = fetch(db)
    p = compute.propose(feed, now=NOW)
    rule = p.rule
    assert p.deadline == instant("2027-04-01T00:00:00Z")
    assert rule.window_start == instant("2027-05-01T00:00:00Z")
    assert rule.window_end == instant("2027-07-03T00:00:00Z")
    assert rule.period == "2027-06-01" and rule.operator == "gt"
    assert rule.threshold == Decimal("22.66716333595")
    assert rule.measurement == "value" and rule.revision_policy == "exact"
    assert rule.source == compute.CHART and "算力供应" in p.topics
    x = compute.features(rule, feed, cutoff=NOW)
    assert x["history"] == [r["value"] for r in feed.rows[-12:]]
    assert x["season_steps"] == 2 and x["domain"] == "supply" and x["horizon_steps"] == 1
    arms = engines.predict(**x, cutoff_at=NOW, available_at=[NOW] * len(x["history"]))
    assert set(arms) == {"baseline", "specialist"}
    assert arms["specialist"]["method"] == "seasonal_change"
    examples = compute.examples(feed, rule, x)
    assert examples["hit_count"] == arms["baseline"]["parameters"]["hits"]
    assert examples["hit_count"] + examples["miss_count"] == 11
    assert examples["hit_examples"] and examples["miss_examples"]
    with pytest.raises(Conflict):
        compute.examples(feed, rule, dict(x, history=x["history"][:-1]))
    assert p.enroll(db, "benchmark") == p.enroll(db, "benchmark")


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(days=30),
        dict(steps=2),
        dict(until=NOW + DAY),
        dict(measurement="first_release"),
        dict(operator="occurs"),
        dict(threshold=False),
        dict(threshold=-1),
        dict(threshold="NaN"),
        dict(threshold="12.123456789012"),
        dict(threshold=float("inf")),
    ],
)
def test_no_arbitrary_windows_and_invalid_values(db, kwargs):
    with pytest.raises(ValueError):
        compute.propose(fetch(db), now=NOW, **kwargs)


def test_stop_before_possible_early_publication_and_on_missing_list(db):
    feed = fetch(db)
    p = compute.propose(feed, now=NOW, operator="ge", threshold="20.1")
    assert p.rule.threshold == Decimal("20.1")
    for at in (NOW - DAY, NOW + timedelta(minutes=21)):
        with pytest.raises(DataError):
            compute.features(p.rule, feed, cutoff=at)
        with pytest.raises(DataError):
            compute.propose(feed, now=at)
    db.clock = lambda: p.deadline
    fresh = fetch(db)
    with pytest.raises(DataError):
        compute.propose(fresh, now=db.clock())
    with pytest.raises(DataError):
        compute.features(p.rule, fresh, cutoff=db.clock())
    db.clock = lambda: p.rule.window_end + DAY
    missing = fetch(db)
    with pytest.raises(DataError):
        compute.reported(p.rule, missing, missing.evidence[0])


def test_replay_is_offline_prequential_and_never_writes_a_question(db, monkeypatch):
    raw = json.loads(dumps(asdict(fetch(db))))
    monkeypatch.setattr(Feeds, "request", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    raw["entity"] = Identity(**raw["entity"])
    raw["fetched_at"] = instant(raw["fetched_at"])
    archive = Feed(**raw)
    samples = list(compute.replay(archive))
    assert len(samples) == 20
    assert len({s["event_id"] for s in samples}) == 20
    assert sum(s["stage"] == "holdout" for s in samples) == 6
    for sample in samples:
        stamp = instant(sample["cutoff_at"])
        assert sample["cohort"] == "replay" and sample["production_eligible"] is False
        assert sample["archive_fetched_at"] == iso(NOW)
        assert instant(sample["last_input_at"]) < stamp < instant(sample["rule"]["window_start"])
        assert sample["rule"]["version"] == "retrieved_snapshot"
        assert sample["resolution"]["status"] == "verified" and sample["arms"]
        lo, hi = sample["history_slice"]
        assert 34 <= lo and hi - lo == sample["history_count"] == 12
        assert sample["resolution"]["target_slice"] == [hi, hi + 1]
        assert sample["resolution"]["observation"]["value"] == archive.rows[hi]["value"]
        assert sample["resolution"]["outcome"] == int(
            Decimal(archive.rows[hi]["value"]) > Decimal(sample["rule"]["threshold"])
        )
        assert instant(sample["resolution"]["observation"]["retrieved_at"]) == NOW
    assert samples[0]["rule"]["period"] == "2017-06-01"
    assert samples[-1]["resolution"]["outcome"] == 0
    assert samples[-2]["resolution"]["outcome"] == 1
    assert samples[-1]["resolution"]["observation"]["value"] == "19.71057681387"
    report = replay.summarize(samples)
    assert report["paired"] == 20 and report["positive_rate"] == 9 / 20
    assert not list(compute.replay(archive, start=NOW))
    assert list(compute.replay(archive, end=instant("2026-12-02T23:59:59Z"))) == samples[:-1]
    with db.tx() as t:
        assert (
            t.scalar("SELECT count(*) FROM questions")
            == t.scalar("SELECT count(*) FROM forecasts")
            == 0
        )


def test_changing_a_target_cannot_change_prediction_inputs_or_arms(db, tmp_path):
    original = list(compute.replay(fetch(db)))[-1]
    other = Ledger(
        Config.model_construct(home=tmp_path / "alternative", database_url=None, provider="none"),
        clock=lambda: NOW,
    )
    assert not other.pg
    other.init()
    changed = list(compute.replay(fetch(other, last_sum="23000000000.00")))[-1]
    assert original["resolution"]["outcome"] == 0 and changed["resolution"]["outcome"] == 1
    for key in (
        "sample_id",
        "event_id",
        "rule",
        "rule_sha256",
        "history_sha256",
        "features_sha256",
        "arms",
    ):
        assert original[key] == changed[key]


def test_settlement_only_after_close_exact_target_and_immutable_history(db):
    db.clock = lambda: instant("2025-12-27T12:00:00Z")
    seed = fetch(db, 66)
    p = compute.propose(seed, now=db.clock())
    assert p.rule.period == "2026-06-01"
    with pytest.raises(DataError):
        compute.reported(p.rule, seed, seed.evidence[0])
    db.clock = lambda: instant("2026-06-26T12:00:00Z")
    seen = fetch(db, 67)
    with pytest.raises(DataError):
        compute.features(p.rule, seen, cutoff=db.clock())
    with pytest.raises(DataError):
        compute.reported(p.rule, seen, seen.evidence[0])
    db.clock = lambda: p.rule.window_end + DAY
    current = fetch(db, 67)
    assert current.ids == seen.ids
    assert compute.reported(p.rule, current, current.evidence[0]) == (
        Decimal("18.73274216177"),
        instant("2026-06-24T00:00:00Z"),
        p.rule.window_start,
        None,
    )
    with pytest.raises(Conflict):
        compute.reported(p.rule, current, current.evidence[1])
    with pytest.raises(Conflict):
        compute.reported(
            p.rule.model_copy(update={"version": "retrieved_snapshot"}),
            current,
            current.evidence[0],
        )
    with pytest.raises(Conflict):
        compute.reported(
            p.rule.model_copy(update={"unit": "PFlop/s"}), current, current.evidence[0]
        )
    with pytest.raises(Conflict):
        fetch(db, 67, last_sum="18732742161.78")
    with pytest.raises(Conflict):
        fetch(db, 66)
    db.clock = lambda: NOW
    rolled = fetch(db)
    with pytest.raises(DataError):
        compute.reported(p.rule, rolled, rolled.evidence[0])


@pytest.mark.parametrize(
    "url,before,after",
    [
        (compute.LISTS, "68th TOP500", "67th TOP500"),
        (compute.LISTS, "Nov. 17, 2026", "Dec. 17, 2026"),
        (compute.LISTS, "Nov. 17, 2026", "Nov. 31, 2026"),
        (compute.LISTS, '<a href="2026/11">', '<a href="2026/06">'),
        (compute.CHART, "'number', 'Sum'", "'number', 'Rpeak'"),
        (compute.CHART, "1 GFlop/s", "1 TFlop/s"),
        (compute.CHART, "2026/11", "2026/06"),
        (compute.CHART, "new Date(2026, 10, 1)", "new Date(2026, 5, 1)"),
        (compute.CHART, "11/2026: Sum", "06/2026: Sum"),
        (compute.CHART, "19.7 EFlop/s", "19.7 PFlop/s"),
        (compute.CHART, "19.7 EFlop/s", "19.6 EFlop/s"),
        (compute.CHART, "#500 = 2.9", "#500 = 3.0"),
        (compute.CHART, "19710576813.87", "NaN"),
        (compute.CHART, "19710576813.87", "true"),
        (compute.CHART, "19710576813.87", "0.00"),
        (compute.CHART, "19710576813.87", "19710576813.870"),
        (compute.CHART, "2867640.00", "2198400000.00"),
        (compute.CHART, "dataTable.addRows(", "dataTable.addRows([]);dataTable.addRows("),
        (compute.CHART, "]);{v:", "{v:"),
    ],
)
def test_unusable_source_never_commits_partial_facts(db, url, before, after):
    bodies = pages()
    assert before in bodies[url]
    bodies[url] = bodies[url].replace(before, after)
    with pytest.raises(DataError):
        compute.fetch(client(db, bodies), compute.TOP500)
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM evidence") == 0


def test_unknown_name_http_clock_and_index_lag(db):
    with pytest.raises(DataError):
        compute.fetch(client(db, {}), "tech:top500:peak")
    with pytest.raises(DataError):
        compute.fetch(client(db, pages(), lag=timedelta(minutes=16)), compute.TOP500)
    with pytest.raises(DataError):
        compute.fetch(
            client(db, {**pages(), compute.LISTS: pages(67)[compute.LISTS]}), compute.TOP500
        )
    with pytest.raises(DataError):
        compute.fetch(
            client(db, {**pages(), compute.CHART: pages(67)[compute.CHART]}), compute.TOP500
        )
    db.clock = lambda: instant("2026-11-18T23:59:59Z")
    with pytest.raises(DataError):
        fetch(db)
    db.clock = lambda: instant("2026-11-19T00:00:00Z")
    assert fetch(db).last["value"] == "19.71057681387"


def test_no_borrowed_or_modified_evidence_for_predictions_or_replay(db):
    feed = fetch(db)
    rule = compute.propose(feed, now=NOW).rule
    chart, index = feed.evidence
    for altered in (
        replace(feed, adapter="tech:other"),
        replace(feed, domain="supply"),
        replace(feed, source=compute.LISTS),
        replace(feed, unit="PFlop/s"),
        replace(feed, revised=True),
        replace(feed, precision=3),
        replace(feed, rows=feed.rows[:-1]),
        replace(feed, rows=feed.rows[::-1]),
        replace(feed, fetched_at=NOW - timedelta(seconds=2)),
        replace(feed, evidence=[]),
        replace(feed, evidence=[chart, chart]),
        replace(feed, evidence=[index, chart]),
        replace(feed, evidence=[dict(chart, trust="secondary"), index]),
        replace(feed, evidence=[chart, dict(index, isolation="screened")]),
        replace(feed, evidence=[chart, dict(index, digest="wrong")]),
        replace(feed, evidence=[dict(chart, available_at=iso(NOW + DAY)), index]),
    ):
        with pytest.raises(DataError):
            compute.propose(altered, now=NOW)
        with pytest.raises(DataError):
            compute.features(rule, altered, cutoff=NOW)
        with pytest.raises(DataError):
            list(compute.replay(altered))


@pytest.mark.parametrize(
    "operator,threshold,outcome",
    [
        ("gt", None, 0),
        ("gt", "19.71057681387", 0),
        ("ge", "19.71057681387", 1),
    ],
)
def test_actual_dispatch_research_freeze_and_independent_settlement(
    db, operator, threshold, outcome
):
    db.clock = lambda: instant("2026-07-15T12:00:00Z")
    initial = client(db, pages(67))
    prior = initial.fetch(compute.TOP500)
    p = contracts.propose(prior, now=db.clock(), operator=operator, threshold=threshold)
    assert p.deadline == instant("2026-09-01T00:00:00Z")
    qid = p.enroll(db, "benchmark")
    x = contracts.features(p.rule, prior, cutoff=db.clock())
    assert research.counterexamples(prior, p.rule, x) == compute.examples(prior, p.rule, x)
    issued = forecasting.issue(db, qid, feeds=initial)
    assert {"baseline", "specialist", "official"} <= issued["arms"].keys()
    live = client(db, pages())
    assert settlement.settle(db, qid, feeds=live)["status"] == "pending"
    db.clock = lambda: p.rule.window_end
    unavailable = settlement.settle(db, qid, feeds=initial)
    assert unavailable["status"] == "pending" and unavailable["outcome"] is None
    pending = settlement.settle(db, qid, feeds=client(db, pages(), lag=timedelta(minutes=1)))
    assert pending["status"] == "pending" and pending["outcome"] is None
    assert db.integrity()["scores"] == 0
    db.clock = lambda: NOW
    result = settlement.settle(db, qid, feeds=live)
    assert result["status"] == "verified" and result["outcome"] == outcome
    assert len(result["evidence_ids"]) == 2 and result["scored"] > 0
    assert db.integrity()["scores"] == result["scored"]
    assert settlement.settle(db, qid, feeds=live)["reused"]


def test_conflicting_edition_goes_to_review_and_cannot_score(db):
    db.clock = lambda: instant("2026-07-15T12:00:00Z")
    proposal = contracts.propose(fetch(db, 67), now=db.clock())
    qid = proposal.enroll(db, "benchmark")
    db.clock = lambda: instant("2026-11-25T12:00:00Z")
    fetch(db)
    db.clock = lambda: NOW
    result = settlement.settle(db, qid, feeds=client(db, pages(last_sum="19710576813.88")))
    assert result["status"] == "review" and result["outcome"] is None
    assert db.integrity()["resolutions"] == db.integrity()["scores"] == 0
    assert settlement.settle(db, qid, feeds=client(db, pages()))["status"] == "review"
