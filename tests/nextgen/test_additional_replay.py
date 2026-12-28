"""Isolated public responses and clock regressions. No live data or settings."""

import json
from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest
import test_compute as top500
import test_expansion as panel
import test_transport_feed as freight

from predictor.nextgen import additional_replay as ar
from predictor.nextgen import compute, engines, expansion, replay, series, sources, transport
from predictor.nextgen.common import Config, dumps, instant, iso, sha, write_json
from predictor.nextgen.evidence import object_path

NOW = instant("2026-12-27T09:00:00Z")
DAY = timedelta(days=1)
GH = expansion.GITHUB + "duckdb/duckdb"
URL = "https://api.github.com/repos/duckdb/duckdb/releases"


def forbidden(*args, **kwargs):
    pytest.fail("unexpected settings, database, network or publication")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "ROOT", tmp_path / "supplemental-replay")
    monkeypatch.setattr(Config, "__init__", forbidden)
    monkeypatch.setattr(Config, "dsn", forbidden)
    monkeypatch.setattr(sources.Settings, "__init__", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    db = ar._ledger()
    db.clock = lambda: NOW
    monkeypatch.setattr(ar, "_ledger", lambda: db)
    return db


def _response(data):
    body = data if isinstance(data, bytes) else dumps(data).encode()
    return httpx.Response(200, content=body, headers={"Date": format_datetime(NOW)})


def _serve(monkeypatch):
    files = {**freight._files(), **{url: text.encode() for url, text in top500.pages().items()}}
    oil = panel.oil()
    calls = []

    def serve(self, request):
        url = str(request.url)
        calls.append(url)
        assert request.method == "GET" and "Authorization" not in request.headers
        if request.url.host == "api.github.com":
            repo = request.url.path.split("/repos/")[1].removesuffix("/releases")
            releases = [panel.release(i, at=NOW - (41 - i) * 35 * DAY) for i in range(1, 41)]
            return _response(dumps(releases).replace("duckdb/duckdb", repo).encode())
        if request.url.host == "api.fda.gov":
            return _response(
                panel.fda(
                    *[
                        panel.pma(
                            f"P{i:06d}",
                            decision=(NOW - i * 32 * DAY).date().isoformat(),
                            date_received="2020-01-01",
                        )
                        for i in range(1, 42)
                    ]
                )
            )
        if request.url.host == "api.fdic.gov":
            deals = [
                panel.merger(
                    TRANSNUM=i,
                    EFFDATE=(NOW - i * 28 * DAY).date().isoformat(),
                    PROCDATE=(NOW - i * 28 * DAY + DAY).date().isoformat(),
                )
                for i in range(1, 47)
            ]
            deals[17]["PROCDATE"] = "2026-12-21"
            return _response(panel.fdic(*deals)(request))
        if "psw00." in url:
            return _response(oil(request))
        return _response(files[url])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    return calls


def _rows(report):
    data = ar._path("samples", report["samples_sha256"]).read_bytes()
    assert sha(data) == report["samples_sha256"]
    return [json.loads(line) for line in data.splitlines()]


def test_all_production_methods_roundtrip_and_same_question_scores(isolated, monkeypatch):
    calls = _serve(monkeypatch)
    config = isolated.config
    assert not isolated.pg and config.home == ar.ROOT / "scratch"
    assert config.provider == "none" and not config.model_enabled and not config.search_enabled
    assert config.daily_cny == config.monthly_cny == 0
    report = ar.run()
    assert report["status"] == "ok", report["errors"]
    assert report["github_attempts"] == 5 and len(calls) == 14
    assert set(report["series"]) == set(expansion.PANEL) | set(compute.PANEL) | set(transport.PANEL)
    assert (
        report["descriptive_only"] and not report["production_eligible"] and not report["can_claim"]
    )
    rows = _rows(report)
    assert len(rows) == len({r["sample_id"] for r in rows}) == report["samples"]
    assert rows == sorted(rows, key=lambda r: (r["cutoff_at"], r["series"]))
    assert all(r["cohort"] == "replay" and not r["production_eligible"] for r in rows)
    assert all(r["last_input_at"] <= r["cutoff_at"] < r["archive_fetched_at"] for r in rows)
    assert {r["stage"] for r in rows} == {"early", "boundary", "holdout"}
    assert report["totals"]["full"]["refused"] > 0
    assert report["resolutions"]["pending"] > 0
    archive = json.loads(ar._path("archive", report["archive_sha256"]).read_bytes())
    assert ar._digest(archive) == report["archive_sha256"]
    assert "untrusted" not in dumps(archive)
    for name, info in report["series"].items():
        batch = [r for r in rows if r["series"] == name]
        feed = ar._load_feed(name, archive["datasets"][name])
        module = next(m for m in (expansion, compute, transport) if name in m.PANEL)
        actual = module.replay(feed, start=replay.START, end=replay.END)
        for sample, original in zip(batch, actual, strict=True):
            assert original.items() <= sample.items()
        assert replay.summarize(batch) == info["full"]
        pre_split = {r["event_id"] for r in batch if r["stage"] != "holdout"}
        independent = [
            r for r in batch if r["stage"] == "holdout" and r["event_id"] not in pre_split
        ]
        assert replay.summarize(independent) == info["holdout_new_events"]
        assert info["full"]["paired"] + info["full"]["refused"] == info["full"]["labels"]
        assert info["full"]["gain"] == pytest.approx(
            info["full"]["baseline"]["brier"] - info["full"]["specialist"]["brier"]
        )
        assert info["full"]["gain_vs_half"] == pytest.approx(
            0.25 - info["full"]["specialist"]["brier"]
        )
        paired = next(r for r in batch if r["arms"])
        available = (
            [instant(t) for t in paired["available_at"]] if "available_at" in paired else None
        )
        assert (
            engines.predict(
                **paired["features"], cutoff_at=instant(paired["cutoff_at"]), available_at=available
            )
            == paired["arms"]
        )
        if name == transport.IMPORTS:
            assert paired["history_slice"] == [0, 104]
            assert paired["available_at"][-1] == paired["cutoff_at"] == iso("2025-12-30T05:00:00Z")
        if name == compute.TOP500:
            assert paired["history_count"] == 12 and paired["features"]["season_steps"] == 2
    with isolated.tx() as tx:
        for table in ("questions", "forecasts", "resolutions", "scores", "expenses", "model_calls"):
            assert tx.scalar(f"SELECT count(*) FROM {table}") == 0
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    assert ar._digest(ar._collect()) == report["archive_sha256"]
    monkeypatch.setattr(ar, "_ledger", forbidden)
    assert ar.run(archive_sha256=report["archive_sha256"]) == report
    monkeypatch.setattr(ar, "atomic", forbidden)
    monkeypatch.setattr(ar, "write_json", forbidden)
    assert ar.run(verify=True) == report


def test_target_change_cannot_alter_frozen_inputs_and_holdout_excludes_old_cycles(
    isolated, monkeypatch
):
    # Same observations before the split and a different last release after it.
    last = instant("2023-12-20T09:00:00Z")
    dates = [last - i * 48 * DAY for i in reversed(range(15))]
    records = [panel.release(i + 1, stamp) for i, stamp in enumerate(dates)]
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: _response(records))
    client = ar._Capture(isolated)
    feed = client.fetch(GH)
    before = ar._samples(feed)
    split = ar._analysis(feed, before)
    assert split["holdout"]["scheduled"] > split["holdout_new_events"]["scheduled"]
    target = next(r for r in before if r["stage"] == "holdout" and r["arms"])
    assert target["resolution"]["outcome"] == 0
    records.append(panel.release(100, instant(target["rule"]["window_start"])))
    after = ar._samples(client.fetch(GH))
    changed = next(r for r in after if r["sample_id"] == target["sample_id"])
    assert changed["resolution"]["outcome"] == 1
    for field in ("rule", "history", "features", "arms", "refusal"):
        assert target[field] == changed[field]


@pytest.mark.parametrize("case", ["single-arm", "future", "rule", "features", "unsorted"])
def test_malformed_adapter_output_never_enters_scores(isolated, monkeypatch, case):
    _serve(monkeypatch)
    feed = ar._Capture(isolated).fetch(compute.TOP500)
    records = list(compute.replay(feed))
    first = records[0]
    if case == "single-arm":
        del first["arms"]["baseline"]
    elif case == "future":
        first["last_input_at"] = iso(NOW)
    elif case == "rule":
        first["rule"]["claim"] = "changed"
    elif case == "features":
        first["features_sha256"] = "0" * 64
    else:
        records.reverse()
    monkeypatch.setattr(compute, "replay", lambda *args, **kwargs: iter(records))
    with pytest.raises(sources.DataError):
        ar._samples(feed)


def test_supplement_rejects_a_production_route_mismatch(isolated, monkeypatch):
    _serve(monkeypatch)
    feed = ar._Capture(isolated).fetch(compute.TOP500)
    monkeypatch.setattr(series, "specialist", lambda name: expansion)
    with pytest.raises(sources.DataError):
        ar._samples(feed)


@pytest.mark.parametrize(
    "case", ["input_clock", "target_slice", "stage", "probability", "outcome", "event_id", "shadow"]
)
def test_supplement_rechecks_the_target_and_production_outputs(isolated, monkeypatch, case):
    _serve(monkeypatch)
    feed = ar._Capture(isolated).fetch(compute.TOP500)
    records = list(compute.replay(feed))
    row = next(r for r in records if r["stage"] == "early" and r["arms"])
    if case == "input_clock":
        row["last_input_at"] = iso(replay.START - DAY)
    elif case == "target_slice":
        end = row["history_slice"][1]
        row["resolution"]["target_slice"] = [end - 1, end]
    elif case == "stage":
        row["stage"] = "boundary"
    elif case == "probability":
        row["arms"]["baseline"]["probability"] = 0.123456789
    elif case == "outcome":
        row["resolution"]["outcome"] ^= 1
    elif case == "shadow":
        row["archive_resolution"] = row["resolution"].copy()
        row["resolution"]["outcome"] ^= 1
    else:
        row["event_id"] = "other"
    monkeypatch.setattr(compute, "replay", lambda *args, **kwargs: iter(records))
    with pytest.raises(sources.DataError):
        ar._samples(feed)


def test_github_receipts_cannot_truncate_an_entire_page(isolated, monkeypatch):
    records = [panel.release(i, NOW - i * DAY) for i in range(1, 103)]

    def serve(self, request):
        page = int(request.url.params["page"])
        return _response(records[(page - 1) * 100 : page * 100])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    monkeypatch.setattr(ar, "ADAPTERS", (GH,))
    dataset = ar._collect()["datasets"][GH]
    assert len(dataset["receipts"]) == 3
    assert len(ar._load_feed(GH, dataset).rows) == 102
    dataset["receipts"] = dataset["receipts"][:1]
    with pytest.raises(sources.DataError):
        ar._load_feed(GH, dataset)


def test_supplemental_grace_does_not_extend_the_frozen_study_period(isolated, monkeypatch):
    _serve(monkeypatch)
    feed = ar._Capture(isolated).fetch(GH)
    row = next(row for row in ar._samples(feed) if row["arms"])
    monkeypatch.setattr(replay, "END", instant(row["rule"]["window_end"]) + DAY)
    last = ar._samples(feed)[-1]
    assert last["sample_id"] == row["sample_id"] and last["arms"] == row["arms"]
    assert last["resolution"]["status"] == "pending"
    assert replay.summarize([last])["labels"] == 0


@pytest.mark.parametrize("case", ["receipt_date", "server_date", "boolean_size", "extra_doc"])
def test_receipts_bind_the_individual_observations(isolated, monkeypatch, case):
    _serve(monkeypatch)
    name = GH if case == "extra_doc" else compute.TOP500
    monkeypatch.setattr(ar, "ADAPTERS", (name,))
    dataset = ar._collect()["datasets"][name]
    receipt = dataset["receipts"][0]
    if case == "receipt_date":
        receipt["fetched_at"] = iso(NOW - timedelta(seconds=1))
        dataset["feed"]["evidence"][1]["fetched_at"] = receipt["fetched_at"]
        dataset["feed"]["evidence"][1]["available_at"] = receipt["fetched_at"]
    elif case == "server_date":
        receipt["server_at"] = iso(NOW - timedelta(seconds=1))
    elif case == "boolean_size":
        receipt["bytes"] = True
    else:
        dataset["feed"]["evidence"] *= 2
    with pytest.raises(sources.DataError):
        ar._load_feed(name, dataset)


def test_no_undercounted_github_receipts_in_archive(isolated, monkeypatch):
    _serve(monkeypatch)
    monkeypatch.setattr(ar, "ADAPTERS", (GH,))
    archive = ar._collect()
    assert len(archive["datasets"][GH]["receipts"]) == 1
    archive["github_attempts"] = 0
    with pytest.raises(ValueError):
        ar._build(archive)


def test_independent_registry_clock_catches_consistent_but_premature_backfill(
    isolated, monkeypatch
):
    _serve(monkeypatch)
    feed = ar._Capture(isolated).fetch(expansion.FDIC)
    project = expansion._event_samples

    def premature(snapshot, dates, start, end):
        # Simulate an adapter regression in both the predictor and the reconstructed view.
        rows = json.loads(dumps(snapshot.rows))
        for item in rows:
            for deal in item["deals"]:
                deal["processed"] = instant(item["at"]).astimezone(sources.NY).date().isoformat()
        yield from project(replace(snapshot, rows=rows), dates, start, end)

    monkeypatch.setattr(expansion, "_event_samples", premature)
    with pytest.raises(sources.DataError):
        ar._samples(feed)


def test_registry_backfill_is_not_a_prefix_and_pending_is_not_a_miss(isolated, monkeypatch):
    _serve(monkeypatch)
    monkeypatch.setattr(ar, "ADAPTERS", (expansion.FDIC,))
    report = ar.run()
    rows = _rows(report)
    pending = [r for r in rows if r["resolution"]["status"] == "pending"]
    assert len(pending) == 4 and all(r["arms"] for r in pending)
    assert len(rows) - len(pending) == report["totals"]["full"]["labels"]
    delayed = iso(sources._day((NOW - 18 * 28 * DAY).date().isoformat()))
    newer = iso(sources._day((NOW - 17 * 28 * DAY).date().isoformat()))
    last = rows[-1]
    dates = [h["at"] for h in last["history"]]
    assert delayed not in dates and newer in dates
    assert ar._digest(last["history"]) == last["history_sha256"]
    assert last["features"]["age_steps"] == 0
    assert (
        last["history"][-1]["index_date"]
        == instant(last["cutoff_at"]).astimezone(sources.NY).date().isoformat()
    )
    assert any(r["stage"] == "boundary" and r["rule"]["window_end"] < "2024-01" for r in rows)


@pytest.mark.parametrize(
    ("target", "published", "cutoff"),
    [("2024-12-27", "2025-01-02", "2024-12-28"), ("2025-12-26", "2025-12-31", "2025-12-30")],
)
def test_delayed_inventory_waits_for_the_previous_issue(
    isolated, monkeypatch, target, published, cutoff
):
    oil = panel.oil(period=target, published=published)
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, req: _response(oil(req))
    )
    feed = ar._Capture(isolated).fetch(expansion.CRUDE)
    original = list(expansion.replay(feed))[-1]
    actual = ar._samples(feed)[-1]
    assert actual["cutoff_at"] == iso(sources._day(cutoff))
    assert actual["resolution"]["status"] == "verified"
    assert original.items() <= actual.items()
    assert replay.summarize([actual])["paired"] == 1


def test_concurrent_issue_preserves_adapter_exclusion_without_counting_a_refusal(
    isolated, monkeypatch
):
    oil = panel.oil(period="2023-11-10", published="2023-11-15")
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, req: _response(oil(req))
    )
    feed = ar._Capture(isolated).fetch(expansion.CRUDE)
    original = list(expansion.replay(feed))[-1]
    rows = ar._samples(feed)
    excluded = rows[-1]
    assert original.items() <= excluded.items()
    assert excluded["rule"]["period"] == "2023-11-10"
    assert excluded["resolution"]["status"] == "excluded"
    assert "archive_resolution" not in excluded
    assert excluded["arms"] == {} and excluded["refusal"]
    assert ar._digest(excluded["features"]) == excluded["features_sha256"]
    stats = ar._analysis(feed, rows)
    assert stats["adapter_paired"] == stats["full"]["paired"] == len(rows) - 1
    assert stats["full"]["refused"] == 0 and not stats["full"]["refusals"]
    only = replay.summarize([excluded])
    assert only["status"] == {"excluded": 1}
    assert only["paired"] == only["labels"] == only["refused"] == 0
    assert all(only[arm]["service_brier"] is None for arm in replay.ARMS)


@pytest.mark.parametrize(
    ("target", "published", "input_issue"),
    [
        ("2023-11-10", "2023-11-15", "2023-11-15"),
        ("2024-12-27", "2025-01-02", "2024-12-27"),
        ("2025-12-26", "2025-12-31", "2025-12-29"),
    ],
)
def test_late_inventory_input_kept_but_never_scored(
    isolated, monkeypatch, target, published, input_issue
):
    oil = panel.oil(period=target, published=published)
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, req: _response(oil(req))
    )
    feed = ar._Capture(isolated).fetch(expansion.CRUDE)
    weekly = expansion._weekly_samples

    def legacy_friday_origin(snapshot):
        # Restore the old clock and disable the adapter's concurrent-issue
        # guard. Both actual arms and adjudication must reach the second check.
        for cutoff, prefix, rule, stop in weekly(snapshot):
            if rule.period == target:
                cutoff = sources._day(target)
                prefix = replace(prefix, fetched_at=cutoff)
            yield cutoff, prefix, rule, stop

    monkeypatch.setattr(expansion, "_weekly_samples", legacy_friday_origin)
    monkeypatch.setattr(expansion, "_concurrent_issue", lambda rule: False)
    original = list(expansion.replay(feed))[-1]
    assert original["cutoff_at"] == iso(sources._day(target))
    assert original["arms"] and original["resolution"]["status"] == "verified"
    rows = ar._samples(feed)
    excluded = rows[-1]
    assert excluded["arms"] == original["arms"]
    assert excluded["rule"] == original["rule"]
    assert excluded["archive_resolution"] == original["resolution"]
    assert excluded["resolution"]["status"] == "excluded"
    assert excluded["resolution"]["input_issue"] == input_issue
    stats = ar._analysis(feed, rows)
    assert stats["adapter_paired"] == len(rows)
    assert stats["full"]["paired"] == stats["full"]["labels"] == len(rows) - 1
    only = replay.summarize([excluded])
    assert only["scheduled"] == 1 and only["paired"] == only["labels"] == only["refused"] == 0
    for arm in replay.ARMS:
        assert stats["full"][arm] == replay.summarize(rows[:-1])[arm]
        assert only[arm]["brier"] is only[arm]["service_brier"] is None
        assert only[arm]["log_loss"] is only[arm]["service_log_loss"] is None


@pytest.mark.parametrize(
    "case", ["missing", "duplicate", "order", "future", "stale", "empty", "early"]
)
def test_imports_require_the_complete_issue_clock(isolated, monkeypatch, case):
    _serve(monkeypatch)
    monkeypatch.setattr(ar, "ADAPTERS", (transport.IMPORTS,))
    saved = ar._collect()["datasets"][transport.IMPORTS]
    receipts = saved["receipts"]
    clock = receipts[1]
    assert clock["url"] == transport.CLOCK
    if case == "missing":
        del receipts[1]
    elif case == "duplicate":
        receipts.append(clock)
    elif case == "order":
        receipts.reverse()
    elif case == "future":
        clock["server_at"] = iso(NOW + timedelta(seconds=4))
    elif case == "stale":
        clock["server_at"] = iso(NOW - timedelta(minutes=16))
    elif case == "empty":
        del clock["server_at"]
    else:
        issued = instant(saved["feed"]["evidence"][0]["published_at"])
        saved["feed"]["fetched_at"] = iso(issued + timedelta(minutes=1))
        for receipt in receipts:
            receipt["server_at"] = receipt["fetched_at"] = iso(issued)
        clock["server_at"] = iso(issued - timedelta(seconds=1))
    with pytest.raises(sources.DataError):
        ar._load_feed(transport.IMPORTS, saved)


@pytest.mark.parametrize("status", [403, 429, 200])
def test_public_budget_pauses_across_restarts_and_hosts_are_independent(
    isolated, monkeypatch, status
):
    calls = []
    reset = NOW + timedelta(minutes=8)

    def serve(self, request):
        calls.append(request.url.host)
        if request.url.host != "api.github.com" or len(calls) > 1:
            return _response([])
        headers = {"x-ratelimit-reset": str(int(reset.timestamp()))}
        if status == 429:
            headers["retry-after"] = "600"
        if status == 200:
            headers["x-ratelimit-remaining"] = "0"
        return httpx.Response(status, headers=headers, content=b"[]")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    if status == 200:
        ar._Capture(isolated).request(URL)
    else:
        with pytest.raises(sources.RateLimited):
            ar._Capture(isolated).request(URL)
    isolated.clock = lambda: reset if status != 429 else NOW + timedelta(seconds=599)
    fresh = ar.Ledger(isolated.config, clock=isolated.clock)
    with pytest.raises(sources.RateLimited):
        ar._Capture(fresh).request(URL)
    ar._Capture(fresh).request(transport.CLOCK)
    assert calls == ["api.github.com", "ir.eia.gov"]
    fresh.clock = lambda: NOW + timedelta(minutes=11)
    ar._Capture(fresh).request(URL)
    assert calls.count("api.github.com") == 2


def test_public_budget_counts_redirects_and_does_not_reset_on_reopen(isolated, monkeypatch):
    calls = []

    def serve(self, request):
        calls.append(request.url)
        if len(calls) == 1:
            return httpx.Response(302, headers={"location": URL + "?page=1"})
        return _response([])

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    client = ar._Capture(isolated)
    for _ in range(19):
        client.request(URL)
    with pytest.raises(sources.DataError, match="预算"):
        ar._Capture(ar.Ledger(isolated.config)).request(URL)
    assert len(calls) == ar.GITHUB_LIMIT == 20


def test_replay_verification_fails_closed_and_cannot_repair(isolated, monkeypatch):
    _serve(monkeypatch)
    monkeypatch.setattr(ar, "ADAPTERS", (compute.TOP500,))
    report = ar.run()
    assert ar.main(["--verify"]) == 0
    archive = ar._path("archive", report["archive_sha256"])
    dataset = json.loads(archive.read_bytes())["datasets"][compute.TOP500]
    monkeypatch.setattr(ar, "_ledger", forbidden)
    for path in (
        ar._path("samples", report["samples_sha256"]),
        object_path(isolated.home, dataset["feed"]["evidence"][1]["digest"]),
        ar.ROOT / "summary.json",
        archive,
    ):
        original = path.read_bytes()
        damaged = (
            original.replace(b'"paired":', b'"modified":', 1)
            if path.name == "summary.json"
            else original + b"!"
        )
        path.write_bytes(damaged)
        assert ar.main(["--verify"]) == 1
        assert path.read_bytes() == damaged
        path.write_bytes(original)
    assert ar.main(["--archive", "../other"]) == 1
    with pytest.raises(ValueError):
        ar.run(archive_sha256=report["archive_sha256"], verify=True)
    dataset["feed"]["rows"][-1]["value"] = "200"
    with pytest.raises(sources.DataError):
        ar._load_feed(compute.TOP500, dataset)


def test_unavailable_sources_never_overwrite_success_or_disclose_text(
    isolated, monkeypatch, capsys
):
    def offline(*args, **kwargs):
        raise ConnectionError("sensitive response data")

    monkeypatch.setattr(ar._Capture, "fetch", offline)
    assert ar.main([]) == 2
    first = ar.read_summary()
    assert first["status"] == "no_sample" and set(first["errors"]) == set(ar.ADAPTERS)
    assert "sensitive" not in dumps(first) + capsys.readouterr().out
    write_json(ar.ROOT / "summary.json", {"status": "ok", "sentinel": True})
    assert ar.run()["previous_preserved"]
    assert ar.read_summary()["sentinel"]


def test_partial_snapshot_cached_only_for_complete_sources(isolated, monkeypatch):
    calls = _serve(monkeypatch)
    monkeypatch.setattr(ar, "ADAPTERS", (GH, compute.TOP500))
    original = ar._Capture.fetch

    def fetch(self, name):
        if name == compute.TOP500:
            raise sources.DataError("response")
        return original(self, name)

    monkeypatch.setattr(ar._Capture, "fetch", fetch)
    assert ar.main([]) == 1
    report = ar.read_summary()
    assert report["status"] == "partial" and set(report["errors"]) == {compute.TOP500}
    assert report["paired"] > 0
    monkeypatch.setattr(ar._Capture, "fetch", original)
    assert ar.main([]) == 0
    assert len(calls) == 3
    assert ar.main(["--archive", report["archive_sha256"]]) == 1
    assert ar.read_summary()["status"] == "ok"
