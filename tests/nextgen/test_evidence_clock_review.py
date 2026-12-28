"""Offline point-in-time regressions using an isolated ledger and synthetic observations."""

import json
import socket
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import xlrd

from predictor.nextgen import (
    backup,
    contracts,
    events,
    forecasting,
    models,
    reading,
    research,
    settlement,
)
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import EvidenceStore, Source, replay
from predictor.nextgen.sources import GAS, Feeds, Response

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
URL = "https://reports.example.invalid/release"


def _forbidden(*args, **kwargs):
    pytest.fail("This review requires an isolated ledger, offline inputs and no real model")


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "__init__", _forbidden)
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    monkeypatch.setattr(models.Settings, "__init__", _forbidden)
    monkeypatch.setattr(models.local, "key_path", _forbidden)
    monkeypatch.setattr(models.local, "headers", lambda config: {})
    monkeypatch.setattr(models.local, "ensure", _forbidden)
    monkeypatch.setattr(models.ResearchClient, "_paid", _forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    config = Config.model_construct(
        home=tmp_path,
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: NOW)
    assert not ledger.pg and ledger.home == tmp_path.resolve()
    assert ledger.init()
    yield ledger
    with ledger.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM expenses") == 0
        assert t.scalar("SELECT COUNT(*) FROM model_calls") == 0


def _report(**changes):
    return replace(
        Source(URL, "Monthly release", "First estimate", "Statistics office", NOW),
        **changes,
    )


def test_revision_with_earlier_publication_cannot_replace_the_version_actually_seen(db):
    store = EvidenceStore(db)
    first = _report(
        published_at=NOW - 5 * DAY, available_at=NOW - 4 * DAY, fetched_at=NOW - 3 * DAY
    )
    old = store.collect(first)
    repeated = store.collect(replace(first, fetched_at=NOW - 2 * DAY))
    revised = store.collect(replace(first, fetched_at=NOW, summary="Revised estimate"))
    assert repeated["id"] == old["id"] == revised["prior_id"]
    assert revised["version"] == 2
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM checks WHERE evidence_id=?", [old["id"]]) == 2
    assert store.as_of([URL], NOW - 4 * DAY) == []
    with pytest.raises(ValueError):
        store.read(revised["id"], as_of=NOW - SECOND)
    assert [d["content"] for d in store.as_of([URL], NOW - SECOND)] == ["First estimate"]
    assert [d["content"] for d in store.as_of([URL], NOW)] == ["Revised estimate"]


@pytest.mark.parametrize("late", [False, True], ids=["in-order", "delayed-write"])
def test_intermediate_revision_cannot_undo_a_newer_confirmed_recheck(db, late):
    store = EvidenceStore(db)
    original = _report(fetched_at=NOW - 2 * SECOND)
    intermediate = _report(fetched_at=NOW - SECOND, summary="Interim estimate")
    store.collect(original)
    if not late:
        store.collect(intermediate)
    confirmed = store.collect(_report())
    if late:
        try:
            store.collect(intermediate)
        except ValueError:
            pass  # Rejecting a delayed write is safe if the confirmed head is preserved.
    else:
        (prior,) = store.as_of([URL], NOW - SECOND)
        assert prior["content"] == "Interim estimate"
    with db.tx() as t:
        assert t.scalar(
            "SELECT MAX(checked_at) FROM checks WHERE evidence_id=?", [confirmed["id"]]
        ) == iso(NOW)
    (latest,) = store.as_of([URL], NOW)
    assert latest["content"] == "First estimate"


def test_later_confirmation_of_first_availability_survives_identical_content(db):
    store = EvidenceStore(db)
    first = _report(published_at=NOW - 5 * DAY, fetched_at=NOW - DAY)
    store.collect(first)  # At this point only our own fetch is known.
    actual = NOW - 3 * DAY
    store.collect(replace(first, available_at=actual, fetched_at=NOW))
    assert store.as_of([URL], actual) == []  # Never backdate our own first read.
    (before,) = store.as_of([URL], NOW - SECOND)
    (after,) = store.as_of([URL], NOW)
    assert before["available_at"] == iso(NOW - DAY)
    assert after["available_at"] == iso(actual)


def test_citation_check_does_not_hide_an_earlier_readable_snapshot(db):
    store = EvidenceStore(db)
    old = store.collect(_report(fetched_at=NOW - DAY))
    link = store.collect(
        _report(retention="metadata", summary="Monthly release", source="Citation index")
    )
    with pytest.raises(ValueError):
        store.read(link["id"], as_of=NOW)
    assert store.read(old["id"], as_of=NOW)["content"] == "First estimate"
    assert [d["id"] for d in store.as_of([URL], NOW)] == [old["id"]]


@pytest.mark.parametrize("retention", ["metadata", "summary"])
def test_only_permitted_text_survives_in_both_ledger_and_object(db, retention):
    store = EvidenceStore(db)
    source = _report(retention=retention, summary="Summary fragment", content="Full report text")
    try:
        doc = store.collect(source)
    except ValueError:
        # Rejecting an over-specified citation before retaining anything is also safe.
        assert retention == "metadata"
        with db.tx() as t:
            assert t.scalar("SELECT COUNT(*) FROM evidence") == 0
        assert not list((db.home / "objects").glob("*/*"))
        return
    with db.tx() as t:
        row = t.one("SELECT * FROM evidence WHERE id=?", [doc["id"]])
    body = store.body(row)
    assert source.content not in body + dumps(row)
    if retention == "metadata":
        assert source.title in body
        assert source.summary not in body + dumps(row)
    else:
        assert store.read(doc["id"], as_of=NOW)["content"] == source.summary


def test_unrecognized_retention_cannot_leave_an_unreferenced_full_copy(db):
    store = EvidenceStore(db)
    source = _report(retention="summmary", content="Body with no retention grant")
    with pytest.raises((ValueError, sqlite3.IntegrityError)):
        store.collect(source)
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM evidence") == 0
    for obj in (db.home / "objects").glob("*/*"):
        assert source.content.encode() not in obj.read_bytes()
    assert not list((db.home / "objects").glob("*/*"))


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [("-1.2", "1.2", 2), ("1.2", "12", 2), ("1.2", "1.2", 1)],
    ids=["sign", "decimal-point", "syndicated-copy"],
)
def test_numeric_disagreements_survive_duplicate_filtering(db, left, right, expected):
    store = EvidenceStore(db)
    urls = [URL, "https://mirror.example.invalid/release"]
    for url, value in zip(urls, (left, right), strict=True):
        store.collect(
            _report(url=url, retention="facts", trust="official", content=dumps({"change": value})),
            structured=True,
        )
    docs = store.as_of(urls, NOW, strict=True)
    assert {json.loads(d["content"])["change"] for d in docs} == {left, right}
    assert len(docs) == expected
    with db.tx() as t:
        copies = t.scalar("SELECT COUNT(*) FROM citations WHERE relation='same_content'")
    assert copies == (1 if expected == 1 else 0)


def test_full_reports_with_identical_abstracts_can_disagree(db):
    store = EvidenceStore(db)
    urls = [URL, "https://mirror.example.invalid/release"]
    texts = ["The board approved the plan.", "The board rejected the plan."]
    for url, text in zip(urls, texts, strict=True):
        store.collect(_report(url=url, retention="full", content=text))
    assert {r["content"] for r in store.as_of(urls, NOW)} == set(texts)


def test_rewording_an_abstract_cannot_make_a_full_reprint_independent(db):
    store = EvidenceStore(db)
    original = _report(retention="full", content="The board approved the plan.")
    reprint = replace(
        original, url="https://mirror.example.invalid/release", summary="Plan approved"
    )
    left, right = store.collect(original), store.collect(reprint)
    assert left["id"] != right["id"] and left["digest"] == right["digest"]
    docs = store.as_of([original.url, reprint.url], NOW)
    assert [doc["content"] for doc in docs] == [original.content]


def _packages(db, *, anchor=NOW, preview=None, delay=timedelta()):
    """Only the response boundary is replaced. Use the actual index and preview parsers."""
    feeds = Feeds(db, settings=object())

    def index(url, params=None):
        received = db.clock() + delay
        db.clock = lambda: received
        pkg = url.split("/")[-2]
        releases = {
            f"1.0.{i}": anchor - n * DAY for i, n in enumerate((59, 47, 39, 32, 24, 15, 8, 1))
        }
        if preview and preview <= received:
            releases["1.1.0rc1"] = preview
        files = {}
        for i, (version, at) in enumerate(releases.items()):
            filename = f"{pkg}-{version}.tar.gz"
            files[version] = [
                dict(
                    filename=filename,
                    url=f"https://files.pythonhosted.org/packages/{filename}",
                    digests={"sha256": f"{i + 1:064x}"},
                    packagetype="sdist",
                    size=100,
                    yanked=False,
                    upload_time_iso_8601=iso(at),
                )
            ]
        data = {"info": {"name": pkg}, "releases": files}
        return Response(url, dumps(data).encode(), received, received)

    feeds.request = index
    return feeds


def _client(db, *, supplement=False, fail_second_plan=False):
    """Exercise the normal request serialization and receipt ledger entirely in memory."""
    db.config.provider = "local"
    db.config.model_enabled = True

    def respond(request):
        context = json.loads(json.loads(request.content)["messages"][1]["content"])
        if "contract" in context:
            answer = dict(probability=0.4, reason="发行间隔")
        elif "options" in context:
            if fail_second_plan and context["round"] == 2:
                raise httpx.ConnectError("synthetic interruption")
            action = "document:previews" if supplement and context["round"] == 1 else "finish"
            answer = dict(next=action, question="发布节奏", unknown="交付日", rationale="核对发行")
        else:
            assert "candidate_drivers" in context
            answer = dict(
                support_id="A",
                support="正式发行间隔曾为七天",
                against_id="A",
                against="也出现过九天间隔",
                driver="preview",
                unknown="发布日期",
                h=0.4,
                yes_if_h=0.7,
                yes_other=0.3,
                reason="近期发行间隔存在差异",
                prior_check="uncertain",
                check_id="A",
                check_reason="仍需观察",
                data_quality="usable",
            )
        return httpx.Response(
            200,
            json=dict(
                model=models.local.MODEL,
                choices=[dict(finish_reason="stop", message={"content": dumps(answer)})],
            ),
        )

    return models.ResearchClient(db, settings=object(), transport=httpx.MockTransport(respond))


def _requests(db, qid, purpose):
    with db.tx() as t:
        calls = t.all(
            "SELECT request_json FROM local_calls WHERE question_id=? AND purpose=?",
            [qid, purpose],
        )
    return [json.loads(json.loads(c["request_json"])["messages"][1]["content"]) for c in calls]


def _enroll(db, feeds, package="toy", days=7):
    feed = feeds.fetch(f"tech:{package}")
    return contracts.propose(feed, now=db.clock(), days=days).enroll(db)


def test_second_plan_cannot_describe_a_new_upload_as_known_at_study_start(db):
    qid = _enroll(db, _packages(db))
    feeds = _packages(db, preview=NOW + 2 * SECOND, delay=SECOND)
    result = forecasting.issue(db, qid, feeds=feeds, client=_client(db, supplement=True))
    plans = sorted(_requests(db, qid, "plan"), key=lambda p: p["round"])
    first, second = plans
    assert "B" not in first["available"]
    upload = second["available"]["B"]["rows"][-1]
    assert upload == {"version": "1.1.0rc1", "at": iso(NOW + 2 * SECOND)}
    (synthesis,) = _requests(db, qid, "synthesis")
    assert synthesis["as_of"] == result["cutoff"] >= upload["at"]
    assert second["available"]["B"] == synthesis["evidence"]["B"]
    assert upload["at"] <= second["as_of"] <= result["cutoff"]


def test_failed_second_plan_only_preserves_previously_delivered_inputs(db):
    feeds = _packages(db, preview=NOW - 2 * DAY)
    qid = _enroll(db, feeds)
    client = _client(db, supplement=True, fail_second_plan=True)
    with pytest.raises(models.ModelError):
        forecasting.issue(db, qid, feeds=feeds, client=client)
    with db.tx() as t:
        study = t.one("SELECT * FROM research WHERE question_id=?", [qid])
        assert study["decision"] == "failed"
        assert t.scalar("SELECT COUNT(*) FROM freezes") == 0
        docs = t.all(
            """SELECT e.id, e.title, i.consumer FROM readings i JOIN evidence e
               ON i.evidence_id=e.id WHERE i.research_id=?""",
            [study["id"]],
        )
    assert {d["consumer"] for d in docs} == {"agent", "specialist"}
    assert {d["title"] for d in docs} == {"PyPI · toy 正式发行"}
    (delivery,) = json.loads(study["record"])["deliveries"]
    assert delivery["purpose"] == "plan"
    assert delivery["materials"]["A"]["ids"] == [docs[0]["id"]]


def _added(db, result):
    with db.tx() as t:
        raw = t.scalar(
            """SELECT u.evidence_ids FROM updates u JOIN forecasts f ON f.id=u.forecast_id
               WHERE f.freeze_id=? AND f.arm='official'""",
            [result["freeze_id"]],
        )
    return json.loads(raw)


def test_returning_to_the_same_supplement_is_a_reread_not_a_new_fact(db):
    feeds = _packages(db, preview=NOW - 2 * DAY)
    qid = _enroll(db, feeds)
    results = []
    for i, read_preview in enumerate((True, False, True)):
        db.clock = lambda i=i: NOW + i * SECOND
        results.append(
            forecasting.issue(
                db,
                qid,
                feeds=feeds,
                token=f"round-{i}",
                client=_client(db, supplement=read_preview),
            )
        )
    first, middle, last = results
    primary, preview = first["evidence_ids"]
    assert middle["evidence_ids"] == [primary]
    assert last["evidence_ids"] == [primary, preview]
    assert _added(db, first) == [primary, preview]
    assert _added(db, middle) == []
    assert _added(db, last) == []


def _prior_case(db):
    """An old, independently verified negative. No hand-written resolution or prediction."""
    anchor = NOW - 10 * DAY
    db.clock = lambda: anchor
    feeds = _packages(db, anchor=anchor)
    qid = _enroll(db, feeds, "archive")
    db.clock = lambda: NOW - DAY
    result = settlement.settle(db, qid, feeds=feeds)
    assert result["status"] == "verified" and result["outcome"] == 0
    assert result["scored"] == 0
    db.clock = lambda: NOW
    return events.question(db, qid)[0]


def _agent_primary(db, result):
    inputs = replay(db, result["freeze_id"])["inputs"]
    (primary,) = [r for r in inputs if r["consumer"] == "agent"]
    return primary["payload"]


@pytest.mark.parametrize("pending", [0, 5])
def test_unresolved_neighbours_do_not_displace_the_only_verified_case(db, pending):
    prior = _prior_case(db)
    feeds = _packages(db)
    qid = _enroll(db, feeds)
    for i in range(pending):
        _enroll(db, feeds, f"toy-{i}")
    result = forecasting.issue(db, qid, feeds=feeds, client=_client(db))
    (request,) = _requests(db, qid, "synthesis")
    primary = _agent_primary(db, result)
    assert primary == request["evidence"]["A"]
    cases = primary.get("historical_cases", [])
    assert [case["id"] for case in cases] == [prior["event_id"]]
    (outcome,) = cases[0]["results"]
    assert outcome["title"] == prior["title"] and outcome["outcome"] == 0
    assert outcome["verified_at"] == iso(NOW - DAY)


def test_later_exclusion_changes_new_research_but_not_earlier_memory_or_replay(db):
    prior = _prior_case(db)
    feeds = _packages(db)
    qid = _enroll(db, feeds)
    first = forecasting.issue(db, qid, feeds=feeds, client=_client(db), token="before")
    (request,) = _requests(db, qid, "synthesis")
    (case,) = request["evidence"]["A"]["historical_cases"]
    assert case["id"] == prior["event_id"]
    db.clock = lambda: NOW + SECOND
    with db.tx(write=True) as t:
        rid = t.scalar("SELECT id FROM resolutions WHERE question_id=?", [prior["id"]])
        t.insert(
            "exclusions",
            id="review",
            resolution_id=rid,
            reason="核验材料待复查",
            created_at=db.now(),
        )
    with db.tx() as t:
        for at, visible in ((NOW - DAY - SECOND, False), (NOW - DAY, True), (db.clock(), False)):
            matches = events.similar(t, prior["title"], as_of=at, domain="tech")
            (record,) = [m for m in matches if m["id"] == prior["event_id"]]
            assert bool(record["results"]) is visible
    second = forecasting.issue(db, qid, feeds=feeds, client=_client(db), token="after")
    assert not _agent_primary(db, second).get("historical_cases")
    assert _agent_primary(db, first) == request["evidence"]["A"]


def test_hypotheses_do_not_cross_questions_that_share_the_same_event(db):
    feeds = _packages(db)
    short = _enroll(db, feeds, days=7)
    long = _enroll(db, feeds, days=14)
    assert short != long
    assert events.question(db, short)[0]["event_id"] == events.question(db, long)[0]["event_id"]
    first = forecasting.issue(db, short, feeds=feeds, client=_client(db), token="short")
    db.clock = lambda: NOW + SECOND
    forecasting.issue(db, long, feeds=feeds, client=_client(db), token="long")
    db.clock = lambda: NOW + 2 * SECOND
    forecasting.issue(db, short, feeds=feeds, client=_client(db), token="again")
    (other,) = _requests(db, long, "synthesis")
    assert not other["previous_hypotheses"]
    originals = replay(db, first["freeze_id"])["study"]
    with db.tx() as t:
        ids = {
            h["id"]
            for h in t.all("SELECT id FROM hypotheses WHERE research_id=?", [originals["id"]])
        }
    (prior,) = [h for r in _requests(db, short, "synthesis") for h in r["previous_hypotheses"]]
    assert prior["id"] in ids


def test_gas_publication_clock_is_not_visible_before_the_csv_that_supplied_it(db, monkeypatch):
    feeds = Feeds(db, settings=object())
    week = "2026-12-04"
    series = dict(
        series_id="png.nw2_epg0_swo_r48_bcf.w",
        unitsshort="bcf",
        data=[[week, 3100]],
        revision_flag=["false"],
    )
    raw = dumps(dict(current_week=week, series=[series])).encode()
    csv = (
        b"Released: December 10, 2026 at 10:30 a.m. Week Ending December 4, 2026\n"
        b"Next Release: December 17, 2026\nTotal,3100\n"
    )
    receipts = {
        GAS + "wngsr.json": (NOW, raw),
        GAS + "wngsr.csv": (NOW + SECOND, csv),
        GAS + "ngshistory.xls": (NOW + 2 * SECOND, b"worksheet"),
    }

    def request(url, params=None):
        at, payload = receipts[url]
        db.clock = lambda: at
        return Response(url, payload, at, at)

    feeds.request = request
    serial = (date.fromisoformat(week) - date(1899, 12, 30)).days
    sheet = SimpleNamespace(nrows=1, cell_value=lambda i, j: {0: serial, 1: "EIA-912", 9: 3100}[j])
    book = SimpleNamespace(datemode=0, sheet_by_name=lambda name: sheet)
    monkeypatch.setattr(xlrd, "open_workbook", lambda *, file_contents: book)
    feed = feeds.fetch("supply:gas")
    published = "2026-12-10T15:30:00.000000Z"
    assert feed.last["value"] == 3100
    final = feeds.store.as_of(receipts, feed.fetched_at, strict=True)
    assert published in dumps(final)
    early = feeds.store.as_of(receipts, NOW, strict=True)
    assert published not in dumps(early), [(r["url"], r["published_at"]) for r in early]


@pytest.mark.parametrize("new_item", ["2.02", "1.01"], ids=["unrelated-filing", "new-match"])
def test_sec_revision_distinguishes_a_changed_directory_from_a_new_observation(db, new_item):
    feeds = Feeds(db, settings=object())
    filings = [(NOW - n * DAY, "1.01") for n in (59, 47, 39, 32, 24, 15, 8, 1)]

    def directory(url, params=None):
        recent = dict(
            form=["8-K"] * len(filings),
            items=[item for _, item in filings],
            acceptanceDateTime=[iso(at) for at, _ in filings],
            accessionNumber=[f"0000000123-26-{i:06d}" for i in range(1, len(filings) + 1)],
        )
        data = dict(cik=123, name="Example", filings={"recent": recent})
        return Response(url, dumps(data).encode(), db.clock(), db.clock())

    feeds.request = directory
    first = feeds.fetch("corporate:0000000123:1.01")
    qid = contracts.propose(first, now=NOW, days=7).enroll(db)
    initial = forecasting.issue(db, qid, token="original", feeds=feeds, feed=first)
    assert _added(db, initial) == first.ids
    # A filing arrives before the window opens one minute after enrollment.
    db.clock = lambda: NOW + 2 * SECOND
    filings.append((NOW + SECOND, new_item))
    latest = feeds.fetch(first.adapter)
    updated = forecasting.issue(db, qid, token="next", feeds=feeds, feed=latest)
    assert updated["evidence_ids"] == latest.ids
    assert replay(db, initial["freeze_id"])["inputs"][0]["document"]["id"] == first.ids[0]
    if new_item == "1.01":
        assert len(latest.rows) == len(first.rows) + 1
        assert _added(db, updated) == latest.ids
    else:
        assert latest.rows == first.rows
        assert latest.evidence[0]["summary"] == first.evidence[0]["summary"]
        assert _added(db, updated) == []


def test_shared_endpoint_recheck_cannot_replay_a_different_projection(db):
    feeds = _packages(db, preview=NOW - 2 * DAY)
    stable = feeds.fetch("tech:toy")
    db.clock = lambda: NOW + SECOND
    preview, _ = reading.document(feeds, stable, "document:previews")
    assert preview not in stable.ids
    db.clock = lambda: NOW + 2 * SECOND
    rechecked = feeds.fetch("tech:toy")
    assert rechecked.ids == stable.ids
    with db.tx() as t:
        assert (
            t.scalar("SELECT MAX(checked_at) FROM checks WHERE evidence_id=?", [stable.ids[0]])
            == db.now()
        )
    assert [d["id"] for d in feeds.store.as_of([stable.source], NOW, strict=True)] == stable.ids
    latest = feeds.store.as_of([stable.source], db.clock(), strict=True)
    assert stable.ids[0] in {d["id"] for d in latest}, [d["title"] for d in latest]


@pytest.mark.parametrize("package", ["toy", "other"], ids=["same-document", "other-question"])
def test_replay_must_not_invent_an_agent_read_from_a_late_ledger_entry(db, package):
    feeds = _packages(db)
    qid = _enroll(db, feeds)
    if package != "toy":
        _enroll(db, feeds, package)
    material = feeds.fetch(f"tech:{package}")
    result = forecasting.issue(db, qid, feeds=feeds)
    fid = result["freeze_id"]
    before = replay(db, fid)
    assert [r["consumer"] for r in before["inputs"]] == ["specialist"]
    assert not _requests(db, qid, "synthesis")
    # Simulate an out-of-order import into the disposable ledger. Even if the document
    # predates cutoff, this extra reading was never in the signed set of inputs.
    with db.tx(write=True) as t:
        backup._commitments(t)
        t.insert(
            "readings",
            id="late-reading",
            research_id=before["study"]["id"],
            evidence_id=material.ids[0],
            consumer="agent",
            payload=dumps(research.brief(material)),
        )
    with db.tx() as t, pytest.raises(InvalidLedger):
        backup._commitments(t)
    with pytest.raises(InvalidLedger):
        replay(db, fid)


@pytest.mark.parametrize(
    ("offset", "invalidated", "active"),
    [(1, False, False), (2, False, True), (3, True, True), (4, True, False)],
    ids=["before-link", "at-link", "before-withdrawal", "at-withdrawal"],
)
def test_related_question_signals_use_relationships_visible_at_the_signal_time(
    db, offset, invalidated, active
):
    feeds = _packages(db)
    origin = events.question(db, _enroll(db, feeds, "core"))[0]["event_id"]
    target = _enroll(db, feeds, "addon")
    destination = events.question(db, target)[0]["event_id"]
    proof = EvidenceStore(db).collect(_report())
    db.clock = lambda: NOW + 2 * SECOND
    with db.tx(write=True) as t:
        link = events.relate(
            t, db.now(), origin, destination, "hypothesis", "共同发行", "独立发行", proof["id"]
        )
    if invalidated:
        db.clock = lambda: NOW + 4 * SECOND
        update = EvidenceStore(db).collect(_report(fetched_at=db.clock(), summary="Independent"))
        with db.tx(write=True) as t:
            events.invalidate(t, db.now(), link, "已独立发行", update["id"])
    # A clock rollback must neither introduce a future link nor hide an active one.
    db.clock = lambda: NOW + offset * SECOND
    with db.tx(write=True) as t:
        routed = events.signal(
            t, db.now(), origin, "上游变化", proof["id"], unique="probe", include_source=False
        )
        assert routed == ([target] if active else [])
        assert t.scalar(
            "SELECT COUNT(*) FROM signals WHERE question_id=? AND evidence_id=?",
            [target, proof["id"]],
        ) == int(active)


@pytest.mark.parametrize("lag", [0, 1], ids=["at-receipt", "before-receipt"])
def test_signal_cannot_drive_a_frozen_study_before_its_trigger_was_observable(db, lag):
    feeds = _packages(db)
    qid = _enroll(db, feeds)
    event_id = events.question(db, qid)[0]["event_id"]
    db.clock = lambda: NOW + lag * SECOND
    doc = EvidenceStore(db).collect(
        _report(
            retention="facts",
            trust="official",
            content=dumps({"release": "notice"}),
            published_at=db.clock(),
            fetched_at=db.clock(),
        ),
        structured=True,
    )
    # The local clock rolls back between acquiring the notice and processing the signal.
    db.clock = lambda: NOW
    assert bool(feeds.store.as_of([URL], NOW, strict=True)) is (lag == 0)
    try:
        with db.tx(write=True) as t:
            events.signal(t, db.now(), event_id, "公告", doc["id"], unique="notice")
            sid = t.scalar("SELECT id FROM signals WHERE question_id=?", [qid])
        if sid:
            forecasting.issue(db, qid, signals=(sid,), feeds=feeds)
    except (ValueError, InvalidLedger):
        if not lag:
            raise
    with db.tx() as t:
        receipts = t.all(
            """SELECT e.published_at,e.fetched_at,s.created_at AS signal_at,
                      r.cutoff,r.strict_blind,f.frozen_at FROM signal_receipts c
               JOIN signals s ON s.id=c.signal_id JOIN evidence e ON e.id=s.evidence_id
               JOIN research r ON r.id=c.research_id JOIN freezes f ON f.research_id=r.id
               WHERE r.question_id=?""",
            [qid],
        )
        assert len(receipts) == (0 if lag else 1), receipts
        assert t.scalar("SELECT COUNT(*) FROM freezes") == (0 if lag else 1)
