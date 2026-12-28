"""Offline reconstruction of public SEC fields, with isolated SQLite receipts only."""

import json
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from email.utils import format_datetime

import httpx
import pytest

from predictor.nextgen import commitments as c
from predictor.nextgen import engines, events, forecasting, replay, settlement
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.events import Identity
from predictor.nextgen.research import Study
from predictor.nextgen.sources import Conflict, DataError, Feed, Feeds

NOW = instant("2026-12-27T10:00:00Z")
DAY = timedelta(days=1)

# Accepted, accession suffix, filing day, GrossProfit, Revenues (USD millions).
# Q4 columns in these inputs are the 10-K totals, deliberately not quarterly.
REPORTS = [
    ("2023-05-26T20:17:32Z", "23-000093", "2023-05-26", 4648, 7192),
    ("2023-08-25T23:36:34Z", "23-000175", "2023-08-28", 9462, 13507),
    ("2023-11-21T21:36:29Z", "23-000227", "2023-11-21", 13400, 18120),
    ("2024-02-21T21:36:57Z", "24-000029", "2024-02-21", 44301, 60922),
    ("2024-05-29T20:36:32Z", "24-000124", "2024-05-29", 20406, 26044),
    ("2024-08-28T21:05:08Z", "24-000264", "2024-08-28", 22574, 30040),
    ("2024-11-20T21:31:22Z", "24-000316", "2024-11-20", 26156, 35082),
    ("2025-02-26T21:48:33Z", "25-000023", "2025-02-26", 97858, 130497),
    ("2025-05-28T20:32:57Z", "25-000116", "2025-05-28", 26668, 44062),
    ("2025-08-27T20:52:07Z", "25-000209", "2025-08-27", 33853, 46743),
    ("2025-11-19T21:36:17Z", "25-000230", "2025-11-19", 41849, 57006),
    ("2026-02-25T21:42:19Z", "26-000021", "2026-02-25", 153463, 215938),
    ("2026-05-20T20:35:52Z", "26-000052", "2026-05-20", 61157, 81615),
    ("2026-08-26T20:36:00Z", "26-000075", "2026-08-26", 72142, 96221),
    ("2026-12-09T21:41:29Z", "26-000101", "2026-12-09", 86676, 115844),
]
NINE_MONTHS = [(27510, 38819), (69135, 91166), (102370, 147811), (219976, 293681)]
# One-decimal GAAP summary column in the 15 following company releases.
ACTUAL_BP = [
    6460,
    7010,
    7400,
    7600,
    7840,
    7510,
    7460,
    7300,
    6050,
    7240,
    7340,
    7500,
    7490,
    7500,
    7480,
]


class LocalConfig(Config):
    def dsn(self):
        return None


def ledger(path, now=NOW):
    db = Ledger(
        LocalConfig.model_construct(
            home=path, provider="none", model_enabled=False, search_enabled=False
        ),
        clock=lambda: now,
    )
    assert not db.pg and db.home == path.resolve()
    db.init()
    return db


@pytest.fixture
def db(tmp_path):
    return ledger(tmp_path)


def pages(count=16, *, future_profit=None):
    recent = {}
    data = {
        c.SUBMISSIONS: {
            "cik": "0001045810",
            "name": "NVIDIA CORP",
            "fiscalYearEnd": "0131",
            "filings": {"recent": recent},
        },
    }
    for url, tag in ((c.PROFIT, "GrossProfit"), (c.REVENUE, "Revenues")):
        data[url] = {
            "entityName": "NVIDIA CORP",
            "cik": 1045810,
            "tag": tag,
            "taxonomy": "us-gaap",
            "units": {"USD": []},
        }

    def filing(form, accession, at, filed, period):
        for k, v in dict(
            form=form,
            accessionNumber=accession,
            acceptanceDateTime=at,
            reportDate=period,
            filingDate=filed,
            primaryDocument=f"nvda-{period.replace('-', '')}.htm",
            items="2.02,9.01" if form == "8-K" else "",
            isInlineXBRL=1,
        ).items():
            recent.setdefault(k, []).insert(0, v)

    for i in range(count):
        g = c._guide(i)
        filing(
            "8-K", g["accession"], g["accepted_at"], g["accepted_at"][:10], g["accepted_at"][:10]
        )
    reports = REPORTS[: count - 1]
    if future_profit is not None:
        # Hypothetical FY27 totals for boundary and anti-leakage tests only.
        reports.append(
            ("2027-02-26T20:00:00Z", "27-999999", "2027-02-26", 219976 + future_profit, 393681)
        )
    for i, (stamp, suffix, filed, gp, rev) in enumerate(reports):
        g = c._guide(i)
        year, q = 2024 + i // 4, i % 4 + 1
        form = "10-K" if q == 4 else "10-Q"
        accession = "0001045810-" + suffix
        filing(form, accession, stamp, filed, g["end"])
        first = c._guide(i - i % 4)["start"]
        values = [(first if q == 4 else g["start"], gp, rev)]
        if q == 3:
            values.append((first, *NINE_MONTHS[i // 4]))
        for start, profit, revenue in values:
            for url, n in ((c.PROFIT, profit), (c.REVENUE, revenue)):
                data[url]["units"]["USD"].append(
                    dict(
                        start=start,
                        end=g["end"],
                        val=n * 10**6,
                        accn=accession,
                        fy=year,
                        fp="FY" if q == 4 else f"Q{q}",
                        form=form,
                        filed=filed,
                    )
                )
    return data


def client(db, data, *, lag=timedelta()):
    def serve(request):
        assert (
            request.method == "GET" and request.url.host == "data.sec.gov" and not request.url.query
        )
        return httpx.Response(
            200, json=data[str(request.url)], headers={"Date": format_datetime(db.clock() - lag)}
        )

    return Feeds(db, settings=object(), transport=httpx.MockTransport(serve))


def fetch(db, data=None):
    return c.fetch(client(db, data or pages()), c.MARGIN)


def test_real_public_projections_and_exact_periods(db):
    assert c.supports(c.MARGIN) and not c.supports("corporate:0001045810:2.02")
    feeds = client(db, pages())
    feed = c.fetch(feeds, c.MARGIN, end=instant("2025-01-01T00:00:00Z"))
    # Match all three real SEC projections observed 2026-12-27, including the live target.
    assert [r["digest"] for r in feed.evidence] == [
        "0f58d622d9758a6e81c4916d76ff9eb8f766f3387998345e259c467b5fdb596b",
        "2f7f1642d3093cf92427c1669e11efc29b1555f73635a35255c0be0c29446ee8",
        "0d2bfc348400f8e0fbf5ed8d93318397ffb69c4016a50cafa3c49a9bc61c15fd",
    ]
    assert [r["actual"]["margin_bp"] for r in feed.rows[:-1]] == ACTUAL_BP
    assert feed.rows[7]["actual"]["GrossProfit"] == (97858 - 69135) * 10**6
    assert feed.rows[11]["actual"]["Revenues"] == 68127 * 10**6
    assert feed.rows[1]["actual"]["at"] == iso("2023-08-30T04:00:00Z")
    assert feed.last["actual"] is None and feed.last["period"] == "FY2027Q4"
    assert feed.last["accepted_at"] == iso("2026-11-17T21:20:51Z")
    assert feed.last["exhibit"].endswith("/000104581026000088/q3fy27pr.htm")
    assert feed.last["start"] == "2026-10-26" and feed.last["end"] == "2027-01-31"
    for doc_id in feed.ids:
        doc = feeds.store.read(doc_id, as_of=NOW, strict=True)
        c.verify_document(feed, doc)
        assert doc["available_at"] == doc["fetched_at"] == iso(NOW)
        with pytest.raises(Conflict):
            c.verify_document(feed, dict(doc, content="[]"))
        with pytest.raises(ValueError):
            feeds.store.read(doc_id, as_of=NOW - DAY, strict=True)
    db.clock = lambda: NOW + DAY
    second = c.fetch(feeds, c.MARGIN)
    assert second.ids == feed.ids and second.fetched_at == NOW + DAY
    assert c.propose(second, now=db.clock()).rule == c.propose(feed, now=NOW).rule


def test_live_target_boundaries_model_and_refusals(db):
    feed = fetch(db)
    p = c.propose(feed, now=NOW, **c.PANEL[c.MARGIN])
    assert p.deadline == instant("2027-01-03T00:00:00Z")
    assert p.rule.window_end == instant("2027-02-01T08:00:00Z")
    assert p.rule.window_start == instant("2026-10-26T07:00:00Z")
    assert "71.0%" in p.rule.claim and "72.0%" in p.rule.claim
    assert (p.rule.operator, p.rule.threshold, p.rule.unit) == ("le", Decimal(50), "基点")
    assert p.enroll(db) == p.enroll(db)
    x = c.features(p.rule, feed, cutoff=NOW)
    assert x["history"] == [50, 150, 250, 150, 210, 30, 20, 0, 1010, 60, 10, 20, 0, 10, 80]
    arms = c.predict(**x, cutoff_at=NOW, available_at=[feed.fetched_at] * 15)
    assert arms["baseline"]["probability"] == pytest.approx(9 / 17)
    assert arms["specialist"]["probability"] == pytest.approx(0.57412193181)
    examples = c.examples(feed, p.rule, x)
    assert examples["hit_count"] == 8 and examples["miss_count"] == 7
    with pytest.raises(DataError):
        c.reported(p.rule, feed, feed.evidence[0])
    with pytest.raises(Conflict):
        c.features(p.rule.model_copy(update={"threshold": Decimal(51)}), feed, cutoff=NOW)
    for opts in (
        dict(operator="gt"),
        dict(days=30),
        dict(steps=2),
        dict(threshold=50),
        dict(measurement="event"),
        dict(until=NOW + DAY),
    ):
        with pytest.raises(ValueError):
            c.propose(feed, now=NOW, **opts)
    for when in (NOW - DAY, NOW + timedelta(minutes=21)):
        with pytest.raises(DataError):
            c.propose(feed, now=when)
        with pytest.raises(DataError):
            c.features(p.rule, feed, cutoff=when)
    for change in (
        dict(available_at=[NOW + DAY] * 15),
        dict(history_at=[iso(NOW + DAY)] * 15),
        dict(guide_at=iso(NOW + DAY)),
        dict(history=[False] * 15),
        dict(threshold=60),
    ):
        with pytest.raises(engines.Abstain):
            c.predict(**{**x, **change}, cutoff_at=NOW)
    db.clock = lambda: p.deadline
    closed = fetch(db)
    with pytest.raises(DataError):
        c.propose(closed, now=db.clock())
    with pytest.raises(DataError):
        c.features(p.rule, closed, cutoff=db.clock())


def test_replay_never_uses_a_target_as_an_input(db, monkeypatch):
    raw = json.loads(dumps(asdict(fetch(db))))
    raw["entity"] = Identity(**raw["entity"])
    raw["fetched_at"] = instant(raw["fetched_at"])
    feed = Feed(**raw)
    monkeypatch.setattr(Feeds, "request", lambda *a, **kw: pytest.fail("unexpected HTTP"))
    samples = list(c.replay(feed))
    assert len(samples) == 15 and len({s["event_id"] for s in samples}) == 15
    assert [s["resolution"]["outcome"] for s in samples] == [
        1,
        0,
        0,
        0,
        0,
        1,
        1,
        1,
        0,
        0,
        1,
        1,
        1,
        1,
        0,
    ]
    assert samples[0]["resolution"]["actual_bp"] == samples[0]["guidance"]["high_bp"]
    assert samples[8]["resolution"]["direction"] == "below"
    assert samples[-1]["resolution"]["direction"] == "above"
    for i, s in enumerate(samples):
        assert not s["production_eligible"] and s["cohort"] == "replay"
        assert s["rule"]["version"] == "retrieved_snapshot"
        assert s["history_slice"] == [0, i] and s["resolution"]["target_slice"] == [i, i + 1]
        assert s["last_input_at"] <= s["cutoff_at"] < s["rule"]["window_end"]
        assert instant(s["resolution"]["observation"]["retrieved_at"]) == NOW
        assert "actual" not in s["guidance"]
        assert bool(s["arms"]) == (i >= 4)
    report = replay.summarize(samples)
    assert (report["labels"], report["paired"], report["refused"]) == (15, 11, 4)
    assert report["baseline"]["brier"] == pytest.approx(0.29014512475)
    assert report["specialist"]["brier"] == pytest.approx(0.28823096942)
    assert list(c.replay(feed, end=instant("2026-12-11T04:59:59Z"))) == samples[:-1]
    assert not list(c.replay(feed, start=NOW))
    assert db.integrity()["questions"] == db.integrity()["forecasts"] == 0


def test_only_the_resolver_sees_the_future_annual_totals(tmp_path):
    observed = instant("2027-03-04T18:00:00Z")
    left = fetch(ledger(tmp_path / "left", observed), pages(future_profit=71000))
    right = fetch(ledger(tmp_path / "right", observed), pages(future_profit=72060))
    a = list(c.replay(left))[-1]
    b = list(c.replay(right))[-1]
    assert a["resolution"]["outcome"] == 1 and b["resolution"]["outcome"] == 0
    assert a["resolution"]["actual_bp"] == 7100 and b["resolution"]["actual_bp"] == 7210
    assert a["resolution"]["direction"] == "inside" and b["resolution"]["direction"] == "above"
    assert {k: v for k, v in a.items() if k != "resolution"} == {
        k: v for k, v in b.items() if k != "resolution"
    }
    with pytest.raises(DataError):
        c.propose(left, now=observed)
    with pytest.raises(Conflict, match="舍入"):
        fetch(ledger(tmp_path / "tie", observed), pages(future_profit=72050))


def test_isolated_enrollment_freeze_wait_verify_and_score(db, monkeypatch):
    # Exercise the adapter directly, without depending on the shared routing table.
    db.clock = lambda: instant("2026-09-20T12:00:00Z")
    initial = client(db, pages(15))
    feed = c.fetch(initial, c.MARGIN)
    p = c.propose(feed, now=db.clock())
    assert p.rule.period == "FY2027Q3"
    qid = p.enroll(db, "benchmark")
    q, rule, _ = events.question(db, qid)
    x = c.features(rule, feed, cutoff=db.clock())
    study = Study(q, rule, db.clock(), "quarterly guidance", cutoff=db.clock(), decision="forecast")
    for eid in feed.ids:
        c.verify_document(feed, initial.store.read(eid, as_of=db.clock(), strict=True))
        study.readings[eid, "specialist"] = x
    study.arms = c.predict(**x, cutoff_at=db.clock(), available_at=[db.clock()] * 14)
    issued = forecasting.freeze(db, study, "commitment-test")
    assert set(issued["evidence_ids"]) == set(feed.ids)
    monkeypatch.setattr(Feeds, "fetch", c.fetch)
    monkeypatch.setattr(settlement, "_reported", c.reported)
    db.clock = lambda: p.rule.window_end + DAY
    assert settlement.settle(db, qid, feeds=initial)["status"] == "pending"
    assert db.integrity()["scores"] == 0
    db.clock = lambda: NOW
    live = client(db, pages())
    final = live.fetch(c.MARGIN)
    saved = live.store.read(final.ids[0], as_of=NOW, strict=True)
    assert c.reported(rule, final, saved) == (Decimal(80), rule.window_end, rule.window_end, None)
    for doc in (final.evidence[1], dict(saved, content="[]"), dict(saved, trust="secondary")):
        with pytest.raises(Conflict):
            c.reported(rule, final, doc)
    with pytest.raises(Conflict):
        c.reported(rule.model_copy(update={"version": "retrieved_snapshot"}), final, saved)
    with pytest.raises(Conflict):
        c.features(rule, final, cutoff=NOW)
    result = settlement.settle(db, qid, feeds=live)
    assert result["status"] == "verified" and result["outcome"] == 0
    assert result["scored"] == db.integrity()["scores"] > 0
    assert len(result["evidence_ids"]) == 3
    assert settlement.settle(db, qid, feeds=live)["reused"]


def test_all_evidence_rebound_after_serialization(db):
    feed = fetch(db)
    rule = c.propose(feed, now=NOW).rule
    doc, gp, rev = feed.evidence
    for bad in (
        replace(feed, revised=True),
        replace(feed, source=c.PROFIT),
        replace(feed, metric="SEC 8-K Item 2.02"),
        replace(feed, entity=replace(feed.entity, name="Other")),
        replace(feed, rows=feed.rows[:-1]),
        replace(feed, rows=list(reversed(feed.rows))),
        replace(feed, rows=feed.rows[:-1] + [dict(feed.last, low_bp=7000)]),
        replace(feed, evidence=[doc, gp, dict(rev, isolation="screened")]),
        replace(feed, evidence=[doc, gp, dict(rev, digest="wrong")]),
        replace(feed, evidence=[doc, rev, gp]),
        replace(feed, evidence=[doc, gp, gp]),
        replace(feed, evidence=[dict(doc, available_at=iso(NOW - DAY)), gp, rev]),
        replace(feed, evidence=[dict(doc, server_at=iso(NOW - DAY)), gp, rev]),
        replace(feed, fetched_at=NOW + DAY),
    ):
        with pytest.raises(DataError):
            c.features(rule, bad, cutoff=NOW)
        with pytest.raises(DataError):
            list(c.replay(bad))
        with pytest.raises(DataError):
            c.reported(rule, bad, bad.evidence[0])


@pytest.mark.parametrize(
    "case",
    [
        "cik",
        "tag",
        "currency",
        "truncated",
        "rollback",
        "amend",
        "nonreliance",
        "additional",
        "substitute",
        "changed_date",
        "wrong_item",
        "future",
        "report_time",
        "wrong_period",
        "wrong_form",
        "wrong_fy",
        "filed",
        "missing_original",
        "duplicate",
        "comparison",
        "bool",
        "precision",
        "missing_9m",
        "9m",
        "changed_cold",
        "negative",
        "earlier_disclosure",
    ],
)
def test_missing_ambiguous_and_revised_inputs_never_become_labels(db, case):
    data = pages()
    sec = data[c.SUBMISSIONS]
    rec = sec["filings"]["recent"]
    profit = data[c.PROFIT]["units"]["USD"]
    revenue = data[c.REVENUE]["units"]["USD"]
    idx = rec["form"].index("8-K")
    if case == "cik":
        sec["cik"] = "0000000000"
    elif case == "tag":
        data[c.PROFIT]["tag"] = "OperatingIncomeLoss"
    elif case == "currency":
        data[c.REVENUE]["units"] = {"EUR": revenue}
    elif case == "truncated":
        rec["form"].pop()
    elif case == "rollback":
        for col in rec.values():
            col.pop(idx)
    elif case == "amend":
        rec["form"][0] = "10-Q/A"
    elif case in ("nonreliance", "additional", "earlier_disclosure"):
        for col in rec.values():
            col.append(col[idx])
        rec["accessionNumber"][-1] = "0001045810-26-999999"
        rec["items"][-1] = {
            "nonreliance": "4.02",
            "additional": "2.02,9.01",
            "earlier_disclosure": "7.01",
        }[case]
        rec["acceptanceDateTime"][-1] = "2026-11-17T21:20:54Z"
    elif case == "substitute":
        rec["accessionNumber"][idx] = "0001045810-26-999999"
    elif case == "changed_date":
        rec["acceptanceDateTime"][idx] = "2026-11-17T21:20:54Z"
    elif case == "wrong_item":
        rec["items"][idx] = "9.01"
    elif case == "future":
        rec["acceptanceDateTime"][0] = iso(NOW + DAY)
    elif case == "report_time":
        rec["filingDate"][0] = "2026-09-01"
    elif case == "wrong_period":
        profit[0]["start"] = "2023-01-01"
    elif case == "wrong_form":
        profit[0]["form"] = "10-Q/A"
    elif case == "wrong_fy":
        profit[0]["fy"] = 2025
    elif case == "filed":
        revenue[0]["filed"] = "2024-05-29"
    elif case == "missing_original":
        revenue[0]["accn"] = "0001045810-24-000124"
    elif case == "duplicate":
        revenue.append(revenue[0])
    elif case == "comparison":
        revenue.append(dict(revenue[0], accn="0001045810-24-000124", val=7193000000))
    elif case == "bool":
        profit[0]["val"] = True
    elif case == "precision":
        profit[0]["val"] += 5
    elif case == "missing_9m":
        profit.pop()
    elif case == "9m":
        revenue[-1]["val"] += 1_000_000
    elif case == "changed_cold":
        revenue[4]["val"] += 1_000_000
    elif case == "negative":
        profit[0]["val"] = -1_000_000
    else:
        pytest.fail(case)
    with pytest.raises(DataError):
        fetch(db, data)
    assert db.integrity()["evidence"] == 0


def test_existing_later_comparison_does_not_replace_the_original(db):
    data = pages()
    profit = data[c.PROFIT]["units"]["USD"]
    profit.append(dict(profit[0], accn="0001045810-24-000124", fy=2025, filed="2024-05-29"))
    assert fetch(db, data).rows[0]["actual"]["filing"]["accession"] == "0001045810-23-000093"
    db.clock = lambda: instant("2027-03-01T00:00:00Z")
    fetch(db, pages(future_profit=71500))
    with pytest.raises(Conflict):
        fetch(db, pages(future_profit=71490))
    with pytest.raises(Conflict):
        fetch(db)


def test_stale_index_and_waiting_for_delayed_financials(db):
    with pytest.raises(DataError):
        c.fetch(client(db, {}), "corporate:0001045810:10-Q")
    with pytest.raises(DataError):
        c.fetch(client(db, pages(), lag=timedelta(minutes=16)), c.MARGIN)
    db.clock = lambda: instant("2026-12-11T04:59:59Z")
    with pytest.raises(DataError):
        fetch(db)
    db.clock = lambda: instant("2026-12-11T05:00:00Z")
    assert fetch(db).rows[-2]["actual"]["margin_bp"] == 7480


@pytest.mark.parametrize(
    "i, heading, previous, quarter, band",
    [
        (
            0,
            "February 22, 2023",
            "63.3",
            "first",
            "64.1% and 66.5%, respectively, plus or minus 50 basis points.",
        ),
        (14, "August 26, 2026", "75.0", "third", "74.0%, plus or minus 50 basis points."),
        (15, "November 17, 2026", "74.8", "fourth", "between 71.0% and 72.0%."),
    ],
)
def test_issuer_audit_distinguishes_gaap_and_outlook(db, i, heading, previous, quarter, band):
    feed = fetch(db)
    url = c.issuer_url(i)
    title = url.split("/")[-2].replace("-", " ")
    fy = 2024 + (i - 1) // 4
    q = (i - 1) % 4 + 1
    extra = ", which includes an additional week," if i == 15 else ""
    text = (
        f"<h3>{title}</h3>{heading} Q{q} Fiscal {fy} Summary GAAP "
        f"($ in millions, except earnings per share) Q{q} FY{fy % 100} Q/Q Revenue $1 Gross margin {previous}% "
        "Non-GAAP Gross margin 99.0% <b>Outlook</b> "
        f"NVIDIA’s outlook for the {quarter} quarter of fiscal {2024 + i // 4}{extra} is as follows: "
        f"<li>GAAP and non-GAAP gross margins are expected to be {band}</li>"
    )
    audit = c.audit_release(feed, i, url, text.encode())
    assert (audit["low_bp"], audit["high_bp"]) == (feed.rows[i]["low_bp"], feed.rows[i]["high_bp"])
    assert audit["prior_margin_bp"] == int(previous.replace(".", "")) * 10
    for changed in (
        text + text,
        text.replace("Summary GAAP", "Summary Non-GAAP"),
        text.replace(heading, "January 1, 2023"),
        text.replace("quarter of fiscal", "year of fiscal"),
        text.replace(band, "approximately 75%."),
        text.replace(band, "between 70.0% and 71.0%."),
        text.replace("GAAP and non-GAAP", "non-GAAP and GAAP"),
    ):
        with pytest.raises(DataError):
            c.audit_release(feed, i, url, changed.encode())
    if i:
        with pytest.raises(Conflict):
            c.audit_release(feed, i, url, text.replace(previous + "%", "60.0%").encode())
    with pytest.raises(Conflict):
        c.audit_release(feed, i, c.issuer_url(1), text.encode())


def test_newly_disclosed_quarter_and_subsequent_comparisons_are_not_silent_revisions(db):
    data = pages()
    statements = data[c.PROFIT]["units"]["USD"]
    statements.append(dict(statements[4], start="2023-10-30", val=16_793_000_000))
    with pytest.raises(Conflict, match="第四季"):
        fetch(db, data)
    seed = fetch(db)
    rule = c.propose(seed, now=NOW).rule
    db.clock = lambda: instant("2027-03-01T00:00:00Z")
    data = pages(future_profit=71500)
    recent = data[c.SUBMISSIONS]["filings"]["recent"]
    for k, v in dict(
        form="8-K",
        accessionNumber="0001045810-27-999998",
        acceptanceDateTime="2027-02-26T19:00:00Z",
        reportDate="2027-02-26",
        filingDate="2027-02-26",
        primaryDocument="nvda-20270226.htm",
        items="2.02,9.01",
        isInlineXBRL=1,
    ).items():
        recent[k].insert(0, v)
    # Same 2.02 and filing clock with no annual statement. Never grade the announcement.
    announcement = pages()
    for key, values in announcement[c.SUBMISSIONS]["filings"]["recent"].items():
        values.insert(0, recent[key][0])
    pending = fetch(db, announcement)
    assert pending.last["actual"] is None and pending.ids == seed.ids
    with pytest.raises(DataError, match="尚无目标期"):
        c.reported(rule, pending, pending.evidence[0])
    final = fetch(db, data)
    assert final.last["period"] == "FY2027Q4" and final.last["actual"]["margin_bp"] == 7150
    assert c.reported(rule, final, final.evidence[0])[0] == Decimal(0)
    with pytest.raises(DataError):
        c.propose(final, now=db.clock())


@pytest.mark.parametrize("case", ["orphan", "missing_profit", "future_comparison", "amendment"])
def test_unsynchronized_sources_cannot_settle_or_issue(db, case):
    data = pages()
    profit = data[c.PROFIT]["units"]["USD"]
    if case == "orphan":
        profit.append(dict(profit[-1], end="2027-01-31"))
    elif case == "missing_profit":
        profit.pop()
    else:
        comparison = dict(profit[0], accn="0001045810-24-000124", fy=2025, filed="2024-05-29")
        if case == "amendment":
            comparison["form"] = "10-Q/A"
        else:
            comparison["filed"] = "2027-05-29"
        profit.append(comparison)
    with pytest.raises(DataError):
        fetch(db, data)
    assert db.integrity()["evidence"] == 0


def test_no_silent_use_of_unrelated_evidence_version(db):
    feed = fetch(db)
    primary, profit, revenue = feed.evidence
    for changed in (
        dict(primary, id="other"),
        dict(primary, version=123),
        dict(primary, published_at=iso(NOW - DAY)),
    ):
        with pytest.raises(Conflict):
            list(c.replay(replace(feed, evidence=[changed, profit, revenue])))
