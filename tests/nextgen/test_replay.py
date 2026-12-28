"""纯内存回放和专用 SQLite。逻辑样例不写入任何业务实例。"""

import json
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import xlrd

from predictor.nextgen import additional_replay, contracts, engines, rules, series, sources
from predictor.nextgen import replay as r
from predictor.nextgen.common import dumps, instant, iso, sha, write_json
from predictor.nextgen.events import Identity
from predictor.nextgen.evidence import object_path
from predictor.nextgen.sources import GAS, DataError, Feed

DAY = timedelta(days=1)
T = datetime(2024, 1, 1, tzinfo=UTC)


def events(stamps, *, end=T + 60 * DAY, name="tech:transformers"):
    return Feed(
        name,
        name.split(":")[0],
        Identity("pypi", "transformers", "transformers"),
        "合成发行",
        "stable_release",
        "次",
        "https://pypi.org/pypi/transformers/json",
        [{"at": iso(t)} for t in stamps],
        [{"id": "record"}],
        end,
        coverage_start=stamps[0],
    )


def macro(rows):
    records = [
        dict(at=iso(r._ny(date.fromisoformat(p))), period=p, vintage=v, value=x) for p, v, x in rows
    ]
    return Feed(
        "macro:PAYEMS",
        "macro",
        Identity("fred", "PAYEMS", "非农就业"),
        "就业",
        "PAYEMS",
        "千人",
        "https://api.stlouisfed.org/fred/series/observations?series_id=PAYEMS&output_type=4",
        records,
        [{"id": "record"}],
        datetime(2026, 12, 27, tzinfo=UTC),
    )


def prices():
    start = r.START - (r.PRICE_HISTORY - 1) * DAY
    rows = [
        dict(at=iso(start + i * DAY), value=str(100 + (i % 5)), high="105", low="95")
        for i in range(r.PRICE_HISTORY + 8)
    ]
    rows[r.PRICE_HISTORY - 1]["value"] = "105"
    rows[r.PRICE_HISTORY]["high"] = "200"
    return Feed(
        r.PRICE,
        "price",
        Identity("coinbase", "BTC-USD", "BTC-USD"),
        "行情",
        "BTC-USD 86400s",
        "USD",
        "https://api.exchange.coinbase.com/products/BTC-USD/candles",
        rows,
        [{"id": "page"}],
        r.START + 9 * DAY,
        precision=2,
        granularity=86400,
        coverage_start=start - DAY,
    )


def test_event_schedule_is_independent_of_next_event(monkeypatch):
    monkeypatch.setattr(r, "START", T - 14 * DAY)
    stamps = [T - i * DAY for i in (80, 70, 55, 40, 30, 15, 8)]
    left = next(r.replay(events([*stamps, T])))
    right = next(r.replay(events([*stamps, T + 14 * DAY])))
    assert left["rule"] == right["rule"]
    assert left["history_slice"] == [0, 7]
    assert left["arms"] == right["arms"]
    assert left["resolution"]["outcome"] == 1
    assert right["resolution"]["outcome"] == 0
    assert instant(left["cutoff_at"]) < T < instant(left["archive_fetched_at"])
    assert left["cohort"] == "replay" and not left["production_eligible"]
    assert left["rule_sha256"] == sha(dumps(left["rule"]).encode())
    assert left["arms"]["specialist"]["version"] == engines.VERSION
    obs = rules.Observation.model_validate(left["resolution"]["observation"])
    assert (
        rules.resolve(rules.Rule.model_validate(left["rule"]), [obs], now=T + 20 * DAY).status
        == "pending"
    )


def test_waiting_cycles_and_declines_stay_in_denominator(monkeypatch):
    monkeypatch.setattr(r, "START", T - 14 * DAY)
    rows = list(r.replay(events([T - 25 * DAY])))
    assert len(rows) == 4 and len({x["event_id"] for x in rows}) == 1
    summary = r.summarize(rows)
    assert summary["paired"] == 0 and summary["labels"] == summary["refused"] == 4
    assert summary["gain"] is None and summary["coverage"] == 0
    assert summary["specialist"]["brier"] is None
    assert summary["specialist"]["service_brier"] == 0.25
    with pytest.raises(ValueError, match="重复"):
        r.summarize([rows[0], *rows])


def test_no_future_snapshot_metadata_reaches_forecast(monkeypatch):
    monkeypatch.setattr(r, "START", T - 14 * DAY)
    f = events([T - i * DAY for i in (90, 75, 62, 40, 28, 20, 10, 0)])
    f.evidence[0]["summary"] = "未来的结果"
    original = contracts.features
    seen = []

    def inspect(rule, feed, *, cutoff):
        assert not feed.evidence and not feed.revised and not feed.next_release
        assert all(instant(x["at"]) <= cutoff for x in feed.rows)
        seen.append(cutoff)
        return original(rule, feed, cutoff=cutoff)

    monkeypatch.setattr(contracts, "features", inspect)
    row = next(r.replay(replace(f, revised=True, next_release=T + 10 * DAY)))
    assert seen == [instant(row["cutoff_at"])]


def test_bis_local_days_follow_dst(monkeypatch):
    monkeypatch.setattr(r, "START", datetime(2024, 3, 6, tzinfo=UTC))
    rows = list(r.replay(events([T - 12 * DAY, T], end=T + 110 * DAY, name="supply:bis")))
    first, second = [r.Rule.model_validate(x["rule"]) for x in rows[:2]]
    assert first.window_end == second.window_start
    assert first.window_end - first.window_start == 10 * DAY - timedelta(hours=1)


def test_vintage_not_period_controls_visibility_and_gaps_reset_history():
    data = [
        ("2025-08-01", "2025-09-05", 110),
        ("2025-09-01", "2025-11-20", 112),
        ("2025-11-01", "2025-12-16", 115),
        ("2025-12-01", "2026-01-09", 116),
    ]
    rows = list(r.replay(macro(data)))
    assert rows[0]["cutoff_at"] == "2025-09-06T12:00:00.000000Z"
    assert rows[0]["resolution"]["vintage"] == "2025-11-20"
    assert rows[1]["rule"]["period"] == "2025-10-01"
    assert rows[1]["resolution"]["status"] == "pending"
    assert rows[2]["history_slice"] == [2, 3]
    assert r.summarize(rows)["labels"] == 2


def test_simultaneous_releases_never_generate_scored_fictitious_leads():
    data = [
        ("2025-10-01", "2025-12-16", 100),
        ("2025-11-01", "2025-12-16", 102),
        ("2025-12-01", "2026-01-09", 98),
    ]
    rows = list(r.replay(macro(data)))
    assert rows[0]["cutoff_at"] == rows[1]["cutoff_at"]
    assert rows[0]["sample_id"] != rows[1]["sample_id"]
    assert rows[0]["resolution"]["status"] == "excluded" and not rows[0]["arms"]
    assert rows[1]["resolution"]["outcome"] == 0
    assert r.summarize(rows)["labels"] == 1


def test_macro_uses_previous_vintage_level_and_expanding_production_model():
    d = date(2021, 1, 1)
    data = []
    for i in range(26):
        data.append((d.isoformat(), (r._month(d) + 7 * DAY).isoformat(), str(100 + i % 9)))
        d = r._month(d)
    before = list(r.replay(macro(data)))[-2]
    data[-1] = (*data[-1][:2], "500")
    after = list(r.replay(macro(data)))[-2]
    assert before["arms"] == after["arms"]
    for arm, part in before["arms"].items():
        prod = engines.predict(
            "macro",
            "PAYEMS",
            "gt",
            data[-2][2],
            "first_release",
            [x[2] for x in data[:-1]],
            1,
            precision=0,
            cutoff_at=instant(before["cutoff_at"]),
        )
        assert part == prod[arm]


def test_original_gas_required_and_revision_side_table_cannot_change_label():
    start = date(2015, 11, 6)
    rows = [
        dict(
            at=iso(r._ny(start + i * 7 * DAY)),
            period=(start + i * 7 * DAY).isoformat(),
            value=2000 + i % 17,
        )
        for i in range(262)
    ]
    feed = Feed(
        "supply:gas",
        "supply",
        Identity("eia", "lower48", "美国库存"),
        "库存",
        "working_gas_lower48",
        "Bcf",
        GAS + "revisions.xls",
        rows,
        [{"id": "first"}],
        T,
    )
    sample = next(r.replay(feed))
    assert sample["history_slice"] == [0, 261]
    assert sample["resolution"]["target_slice"] == [261, 262]
    assert sample["arms"]["specialist"]["parameters"]["season_steps"] == 52
    prior = sample["resolution"]["outcome"]
    latest = {x["period"]: x["value"] for x in rows}
    latest[rows[-1]["period"]] = 1000 if prior else 3000
    result = r._analysis([sample], feed, latest)
    assert result["revision_audit"]["flipped_targets"] == 1
    assert sample["resolution"]["outcome"] == prior
    with pytest.raises(DataError, match="初版"):
        next(r.replay(replace(feed, source=GAS + "ngshistory.xls")))


def test_price_window_closes_and_delayed_touch_are_distinct():
    feed = prices()
    close, touch = list(r.replay(feed))
    assert close["event_id"] == touch["event_id"] and close["sample_id"] != touch["sample_id"]
    assert close["resolution"]["target_slice"] == [r.PRICE_HISTORY + 7, r.PRICE_HISTORY + 8]
    assert touch["resolution"]["target_slice"] == [r.PRICE_HISTORY + 1, r.PRICE_HISTORY + 8]
    assert touch["resolution"]["outcome"] == 0
    assert touch["arms"]["specialist"]["parameters"]["start_offset_steps"] == 1
    feed.rows[-2]["high"] = "200"
    new_close, new_touch = list(r.replay(feed))
    assert new_close == close and new_touch["arms"] == touch["arms"]
    assert new_touch["resolution"]["outcome"] == 1
    missing = replace(feed, rows=feed.rows[:-1])
    assert all(x["resolution"]["status"] == "pending" for x in r.replay(missing))


def test_malformed_history_and_time_fail_closed():
    f = prices()
    with pytest.raises(DataError, match="连续"):
        list(r.replay(replace(f, rows=f.rows[:10] + f.rows[11:])))
    with pytest.raises(ValueError, match="UTC"):
        list(r.replay(replace(f, fetched_at=T.replace(tzinfo=None))))
    with pytest.raises(DataError, match="重复"):
        list(r.replay(events([T, T])))
    with pytest.raises(DataError, match="首版"):
        list(r.replay(macro([("2024-10-01", "2024-10-02", 100)])))


def test_block_interval_clusters_cycles_and_does_not_double_count_thresholds():
    records = []
    for i in range(16):
        records.append(
            dict(
                sample_id=str(i),
                event_id=str(i // 2),
                cutoff_at=iso(T + (i // 2) * 95 * DAY),
                arms={"baseline": {"probability": 0.7}, "specialist": {"probability": 0.9}},
                resolution={"status": "verified", "outcome": 1},
                refusal=None,
            )
        )
    result = r.summarize(records)
    assert result == r.summarize(records[::-1])
    assert result["paired"] == 16 and result["events"] == result["quarters"] == 8
    assert result["quarter_bootstrap95"] == pytest.approx([0.08, 0.08])
    assert r.summarize(records[:-2])["quarter_bootstrap95"] is None


def test_fred_revised_or_different_series_cannot_be_relabelled():
    feed = macro([("2023-12-01", "2024-01-05", 100)])
    for url in (feed.source.replace("=4", "=1"), feed.source.replace("PAYEMS", "UNRATE")):
        with pytest.raises(DataError, match="ALFRED"):
            list(r.replay(replace(feed, source=url)))


def test_ledger_is_isolated_even_if_production_settings_are_present(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "ROOT", tmp_path / "isolated")
    monkeypatch.setenv("FORESIGHT_DATABASE_URL", "postgresql://invalid.example/test")
    monkeypatch.setenv("FORESIGHT_HOME", str(tmp_path / "must-not-exist"))
    monkeypatch.setattr(r.Config, "dsn", lambda self: pytest.fail("不应查询外部数据库配置"))
    db = r._ledger()
    assert db.home == r.ROOT / "scratch" and not db.pg
    assert not db.config.model_enabled and not db.config.search_enabled
    with db.tx() as t:
        for table in ("forecasts", "resolutions", "scores"):
            assert t.scalar(f"SELECT count(*) FROM {table}") == 0
    assert not (tmp_path / "must-not-exist").exists()
    # Simulate a non-dedicated workspace without opening any configuration path.
    original = Path.iterdir
    monkeypatch.setattr(
        Path, "iterdir", lambda p: iter([p / "private"]) if p == db.home else original(p)
    )
    with pytest.raises(ValueError, match="SQLite"):
        r._ledger()


def _event_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "START", T - 14 * DAY)
    f = events([T - i * DAY for i in (87, 74, 59, 46, 31, 14, 5, -3)])
    db = r._ledger()
    db.clock = lambda: f.fetched_at
    f.evidence[0] = sources.Feeds(db, settings=object()).facts(
        sources.Response(f.source, b"raw response", f.fetched_at, f.fetched_at),
        title=f.title,
        summary="合成目录",
        payload=f.rows,
        published_at=instant(f.last["at"]),
    )
    monkeypatch.setattr(r, "_ledger", lambda: pytest.fail("离线复算不能打开账本"))
    body = dumps(f.rows).encode()
    path = object_path(tmp_path / "scratch", sha(body))
    assert path.read_bytes() == body
    receipt = dict(
        url=f.source,
        sha256=sha(b"raw response"),
        bytes=12,
        fetched_at=iso(f.fetched_at),
        server_at=iso(f.fetched_at),
    )
    archive = dict(
        version=r.VERSION,
        datasets={f.adapter: {"feed": asdict(f), "receipts": [receipt]}},
        errors={k: "测试缺源" for k in r.ADAPTERS if k != f.adapter},
    )
    handle = r._digest(archive)
    source = r._path("archive", handle)
    write_json(source, archive)
    return f, archive, handle, source, path, body


def test_offline_reproduction_checks_evidence_report_and_samples(tmp_path, monkeypatch):
    f, archive, handle, source, path, body = _event_archive(tmp_path, monkeypatch)
    monkeypatch.setattr(r, "_collect", lambda: pytest.fail("离线验证不能发网络请求"))
    assert r.main(["--archive", handle]) == 1
    report = r.read_summary()
    assert report["status"] == "partial" and not report["can_claim"]
    assert r.run(verify=True) == report
    target = r._path("samples", report["samples_sha256"])
    saved = target.read_bytes()
    assert len(saved.splitlines()) == report["samples"]
    assert json.loads(saved.splitlines()[0])["production_eligible"] is False
    target.write_bytes(saved + b"x")
    with pytest.raises(ValueError, match="复算"):
        r.run(verify=True)
    target.write_bytes(saved)
    path.write_bytes(body + b"x")
    with pytest.raises(ValueError, match="留存"):
        r.run(verify=True)
    path.write_bytes(body)
    archive["datasets"][f.adapter]["feed"]["rows"].pop()
    with pytest.raises(ValueError, match="不一致"):
        r._build(archive)
    write_json(source, archive)
    with pytest.raises(ValueError, match="指纹"):
        r.run(verify=True)
    write_json(tmp_path / "summary.json", {})
    assert r.main(["--verify"]) == 1
    assert r.main(["--archive", "../other"]) == 1


@pytest.mark.parametrize("module", [r, additional_replay])
def test_verify_detects_dispatch_drift_even_without_any_samples(
    tmp_path, monkeypatch, module, capsys
):
    monkeypatch.setattr(module, "ROOT", tmp_path)
    archive = dict(
        version=module.VERSION, datasets={}, errors=dict.fromkeys(module.ADAPTERS, "缺源")
    )
    if module is additional_replay:
        archive.update(design=module._design(), github_attempts=0)
    handle = sha256(dumps(archive).encode()).hexdigest()
    write_json(module._path("archive", handle), archive)
    report = module.run(archive_sha256=handle)
    assert report["status"] == "no_sample"
    paths = {
        "replay.py",
        "engines.py",
        "rules.py",
        "contracts.py",
        "metrics.py",
        "common.py",
        "sources.py",
        "events.py",
        "evidence.py",
        "series.py",
        "commitments.py",
        "settlement_price.py",
        "compute.py",
        "expansion.py",
        "transport.py",
        "bls_changes.py",
        "research.py",
        "calendars.py",
        Path(module.__file__).name,
    }
    for name in sorted(paths):
        path = Path(r.__file__).with_name(name)
        assert report["code_sha256"].get(name) == sha256(path.read_bytes()).hexdigest(), name
    assert module.run(verify=True) == report
    read = Path.read_bytes
    monkeypatch.setattr(
        Path, "read_bytes", lambda p: read(p) + (b"\n" if p == Path(series.__file__) else b"")
    )
    with pytest.raises(ValueError, match="复算"):
        module.run(verify=True)
    assert module.main(["--verify"]) == 1
    assert "series.py" in capsys.readouterr().err


@pytest.mark.parametrize("module", [r, additional_replay])
@pytest.mark.parametrize("case", ["duplicate_json_key", "concurrent_change", "invalid_errors"])
def test_reproduction_rejects_inconsistent_inputs_before_writing(
    tmp_path, monkeypatch, module, case
):
    monkeypatch.setattr(module, "ROOT", tmp_path)
    archive = dict(
        version=module.VERSION, datasets={}, errors=dict.fromkeys(module.ADAPTERS, "缺源")
    )
    if module is additional_replay:
        archive.update(design=module._design(), github_attempts=0)
    if case == "invalid_errors":
        archive["errors"] = list(module.ADAPTERS)
    handle = sha256(dumps(archive).encode()).hexdigest()
    path = module._path("archive", handle)
    write_json(path, archive)
    if case == "duplicate_json_key":
        path.write_bytes(b'{"version":"different",' + path.read_bytes()[1:])
    if case == "concurrent_change":
        original = Path.read_bytes
        hits = 0

        def changing(p):
            nonlocal hits
            data = original(p)
            if p == Path(series.__file__):
                hits += 1
                if hits > 1:
                    return data + b"\n"
            return data

        monkeypatch.setattr(Path, "read_bytes", changing)
    with pytest.raises(ValueError) as failure:
        module.run(archive_sha256=handle)
    if case == "concurrent_change":
        assert "series.py" in str(failure.value)
    assert not (tmp_path / "summary.json").exists()
    assert not list(tmp_path.glob("samples-*.jsonl"))


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "wrong_request",
        "bad_hash",
        "stale",
        "future",
        "wrong_doc",
        "wrong_id",
        "wrong_version",
        "wrong_subject",
        "wrong_entity",
        "wrong_rule_source",
        "duplicate_doc",
        "clock",
    ],
)
def test_rehashed_archive_requires_bound_official_receipts(tmp_path, monkeypatch, case):
    f, archive, _, _, _, _ = _event_archive(tmp_path, monkeypatch)
    dataset = archive["datasets"][f.adapter]
    receipt = dataset["receipts"][0]
    raw = dataset["feed"]
    if case == "missing":
        del dataset["receipts"]
    elif case == "duplicate":
        dataset["receipts"].append(receipt)
    elif case == "wrong_request":
        receipt["url"] = "https://pypi.org/pypi/vllm/json"
    elif case == "bad_hash":
        receipt["sha256"] = "invalid"
    elif case == "stale":
        receipt["server_at"] = iso(f.fetched_at - 2 * DAY)
    elif case == "future":
        receipt["fetched_at"] = iso(f.fetched_at + DAY)
    elif case == "wrong_doc":
        raw["evidence"][0]["url"] = "https://pypi.org/pypi/vllm/json"
    elif case == "wrong_id":
        raw["evidence"][0]["id"] = "src_" + "0" * 24
    elif case == "wrong_version":
        raw["evidence"][0]["version"] += 1
    elif case == "wrong_subject":
        raw["entity"]["name"] = "vllm"
    elif case == "wrong_entity":
        raw["entity"]["external_id"] = "vllm"
    elif case == "wrong_rule_source":
        raw["source"] = "https://pypi.org/pypi/vllm/json"
    elif case == "duplicate_doc":
        raw["evidence"] *= 2
    else:
        raw["evidence"][0]["available_at"] = iso(f.fetched_at + DAY)
    handle = r._digest(archive)
    write_json(r._path("archive", handle), archive)
    with pytest.raises(ValueError):
        r.run(archive_sha256=handle)
    assert not (tmp_path / "summary.json").exists()


def test_verify_compares_exact_summary_bytes_and_rejects_ambiguous_modes(tmp_path, monkeypatch):
    _, _, handle, _, _, _ = _event_archive(tmp_path, monkeypatch)
    r.run(archive_sha256=handle)
    with pytest.raises(ValueError):
        r.run(archive_sha256=handle, verify=True)
    path = tmp_path / "summary.json"
    changed = path.read_bytes().replace(b'"production_eligible":false', b'"production_eligible":0')
    path.write_bytes(changed)
    with pytest.raises(ValueError, match="复算"):
        r.run(verify=True)
    assert path.read_bytes() == changed


def test_split_accounts_for_grace_and_keeps_waiting_cycles_out_of_new_events(monkeypatch):
    # The second window ends Dec 31, but the two-day directory grace runs into January.
    monkeypatch.setattr(r, "START", T - 43 * DAY)
    feed = events([T - i * DAY for i in (165, 142, 121, 99, 80, 62, 48)])
    rows = list(r.replay(feed))
    assert [row["stage"] for row in rows[:4]] == ["early", "boundary", "boundary", "holdout"]
    stats = r._analysis(rows, feed, {})
    assert stats["boundary"] == 2 and stats["early"]["scheduled"] == 1
    assert stats["holdout"]["scheduled"] > 0
    assert stats["holdout_new_events"]["scheduled"] == 0
    assert stats["full"]["scheduled"] == len(rows)


def test_late_receipt_does_not_finish_event_grace_past_the_study_end(monkeypatch):
    monkeypatch.setattr(r, "START", T - 14 * DAY)
    monkeypatch.setattr(r, "END", T + 15 * DAY)
    feed = events([T - i * DAY for i in (85, 73, 61, 49, 37, 25, 13, 1)])
    rows = list(r.replay(feed))
    assert len(rows) == 1 and rows[0]["arms"]
    assert rows[0]["resolution"]["status"] == "pending" and not r.summarize(rows)["labels"]


def test_primary_route_and_unexplained_missing_pair_fail_closed(monkeypatch):
    feed = events([T - 61 * DAY, T])
    row = next(r.replay(feed))
    assert not row["arms"] and row["resolution"]["status"] == "verified"
    with pytest.raises(ValueError):
        r.summarize([dict(row, refusal=None)])
    monkeypatch.setattr(series, "specialist", lambda name: series.compute)
    with pytest.raises(DataError):
        next(r.replay(feed))


def test_mixed_series_or_nonpaired_arms_are_not_one_comparison():
    close, touch = list(r.replay(prices()))
    with pytest.raises(ValueError):
        r.summarize([close, touch])
    close["arms"]["other"] = close["arms"]["baseline"]
    with pytest.raises(ValueError):
        r.summarize([close])


def _public_response(request):
    """Short synthetic histories for the production parsers, including both page orders."""
    url = request.url
    dates = [T - i * 10 * DAY for i in range(12, -4, -1)]
    if url.host == "pypi.org":
        releases = {
            f"1.0.{i}": [
                dict(
                    yanked=False,
                    packagetype="sdist",
                    filename=f"{url.path.split('/')[2]}-1.0.{i}.tar.gz",
                    url=f"https://files.pythonhosted.org/packages/{url.path.split('/')[2]}-1.0.{i}.tar.gz",
                    size=100,
                    digests={"sha256": "a" * 64},
                    upload_time_iso_8601=iso(t),
                )
            ]
            for i, t in enumerate(dates)
        }
        return dict(info={"name": url.path.split("/")[2]}, releases=releases)
    if url.host == "data.sec.gov":
        recent = dict(
            form=["8-K"] * len(dates),
            items=["2.02"] * len(dates),
            acceptanceDateTime=[iso(t) for t in dates],
            accessionNumber=[f"0000051143-23-{i:06d}" for i in range(len(dates))],
        )
        return dict(cik=51143, name="IBM", filings={"recent": recent})
    if url.host == "www.federalregister.gov":
        docs = {
            f"{t.year}-{i:05d}": dict(
                document_number=f"{t.year}-{i:05d}",
                type="Rule",
                agencies=[dict(slug="industry-and-security-bureau")],
                publication_date=t.date().isoformat(),
                filed_at=iso(t + timedelta(hours=14)),
            )
            for i, t in enumerate(dates)
        }
        if "public-inspection" in url.path:
            ids = url.path.split("/")[-1].removesuffix(".json").split(",")
            return {"results": [docs[n] for n in ids]}
        return {"results": list(docs.values())}
    if url.host == "api.stlouisfed.org":
        rows = []
        day = date(2021, 9, 1)
        for i in range(29):
            month = (day.replace(day=28) + 4 * DAY).replace(day=1)
            rows.append(
                dict(date=str(day), realtime_start=str(month + 6 * DAY), value=str(4 + i % 6))
            )
            day = month
        return dict(output_type=4, units="lin", observations=rows)
    if url.host == "api.exchange.coinbase.com":
        end = instant(url.params["end"])
        return [
            [int((end - i * DAY).timestamp()), 95, 110, 100, 100 + i % 7, 8] for i in range(1, 296)
        ]
    if url.path.endswith("wngsr.json"):
        return dict(
            current_week="2024-02-09",
            series=[
                dict(
                    series_id="png.nw2_epg0_swo_r48_bcf.w",
                    unitsshort="bcf",
                    data=[["2024-02-09", 2006]],
                    revision_flag=["false"],
                )
            ],
        )
    if url.path.endswith("wngsr.csv"):
        return (
            b"Released: February 15, 2024 at 10:30 a.m. Week Ending February 9, 2024\n"
            b"Next Release: February 22, 2024\nTotal,2006\n"
        )
    assert url.path.endswith(("ngshistory.xls", "revisions.xls"))
    return url.path.encode()


def _gas_book(*, file_contents):
    original = file_contents.endswith(b"revisions.xls")
    table = [[], ["Week ending"] + [None] * 8 + ["Total Lower 48"]] if original else []
    for i in range(262):
        day = date(2024, 2, 9) - (261 - i) * 7 * DAY
        value = 2000 + i % 17 + int(original and i == 261)
        table.append([(day - date(1899, 12, 30)).days, "EIA-912"] + [None] * 7 + [value])
    sheet = SimpleNamespace(nrows=len(table), cell_value=lambda i, j: table[i][j])
    return SimpleNamespace(datemode=0, sheet_by_name=lambda name: sheet)


@pytest.fixture
def panel_archive(tmp_path, monkeypatch):
    now = T + 47 * DAY
    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "START", T - 31 * DAY)
    monkeypatch.setattr(r, "END", T + 46 * DAY)
    monkeypatch.setattr(sources, "Settings", lambda: SimpleNamespace(fred_api_key="fixture-only"))
    monkeypatch.setattr(xlrd, "open_workbook", _gas_book)
    db = r._ledger()
    db.clock = lambda: now
    monkeypatch.setattr(r, "_ledger", lambda: db)

    def serve(self, request):
        data = _public_response(request)
        body = data if isinstance(data, bytes) else dumps(data).encode()
        return httpx.Response(200, content=body, headers={"Date": format_datetime(now)})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    archive = r._collect()
    assert not archive["errors"], archive["errors"]
    assert "fixture-only" not in dumps(archive)
    monkeypatch.setattr(r, "_ledger", lambda: pytest.fail("复算不能访问账本"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *a: pytest.fail("禁止联网"))
    return json.loads(dumps(archive))


def test_all_main_adapters_replay_with_disjoint_inputs_and_independent_scores(panel_archive):
    handle = sha256(dumps(panel_archive).encode()).hexdigest()
    write_json(r._path("archive", handle), panel_archive)
    report = r.run(archive_sha256=handle)
    assert report["status"] == "ok" and len(report["series"]) == 10
    assert report["totals"]["full"]["paired"] == report["paired"]
    assert (
        report["totals"]["full"]["scheduled"]
        == report["samples"]
        == sum(report["resolutions"].values())
    )
    assert report["samples"] == report["boundary"] + sum(
        report["totals"][s]["scheduled"] for s in ("early", "holdout")
    )
    assert report["series"]["supply:gas"]["revision_audit"]["changed_targets"] == 1
    body = r._path("samples", report["samples_sha256"]).read_bytes()
    assert sha256(body).hexdigest() == report["samples_sha256"]
    rows = [json.loads(line) for line in body.splitlines()]
    assert len(rows) == len({row["sample_id"] for row in rows}) == report["samples"]
    for row in rows:
        records = panel_archive["datasets"][row["adapter"]]["feed"]["rows"]
        begin, stop = row["model_history_slice"]
        history = records[begin:stop]
        assert history[-1]["at"] == row["last_input_at"] <= row["cutoff_at"]
        assert sha256(dumps(history).encode()).hexdigest() == row["model_history_sha256"]
        if row["resolution"]["status"] == "verified":
            first, last = row["resolution"]["target_slice"]
            assert stop <= first <= last <= len(records)
    for name, stats in report["series"].items():
        pairs = [
            row
            for row in rows
            if row["series"] == name and row["arms"] and row["resolution"]["status"] == "verified"
        ]
        assert len(pairs) == stats["full"]["paired"] > 0
        # Compare one forecast per series to the estimator call in research.investigate.
        # Emulate the common receipt clock only in this test, never in a replay record.
        sample = pairs[0]
        feed = r._restore_feed(panel_archive["datasets"][sample["adapter"]])
        begin, stop = sample["model_history_slice"]
        cutoff = instant(sample["cutoff_at"])
        view = replace(feed, rows=feed.rows[begin:stop], evidence=[], fetched_at=cutoff)
        features = contracts.features(
            rules.Rule.model_validate(sample["rule"]), view, cutoff=cutoff
        )
        assert sha256(dumps(features).encode()).hexdigest() == sample["features_sha256"]
        n = len(features["history"]) + sum(map(len, features.get("prior_segments", [])))
        live = engines.predict(**features, cutoff_at=cutoff, available_at=[cutoff] * n)
        for arm in ("baseline", "specialist"):
            assert sample["arms"][arm]["parameters"]["availability_sha256"] is None
            assert live[arm]["parameters"]["availability_sha256"]
            for field in ("probability", "method", "version"):
                assert live[arm][field] == sample["arms"][arm][field]
            losses = [
                (row["arms"][arm]["probability"] - row["resolution"]["outcome"]) ** 2
                for row in pairs
            ]
            assert stats["full"][arm]["brier"] == pytest.approx(sum(losses) / len(losses))
    assert r.run(verify=True) == report


def test_independent_projections_reject_changed_catalog_or_page_order(panel_archive):
    datasets = panel_archive["datasets"]
    for name in (r.PRICE, "supply:gas", "supply:bis"):
        dataset = datasets[name]
        assert len(dataset["receipts"]) > 1
        with pytest.raises(DataError):
            r._load_feed(dict(dataset, receipts=dataset["receipts"][::-1]))
    macro = datasets["macro:UNRATE"]
    macro["receipts"][0]["url"] = macro["receipts"][0]["url"].replace("UNRATE", "CPIAUCSL")
    with pytest.raises(DataError):
        r._load_feed(macro)
    bis = datasets["supply:bis"]
    rows = bis["feed"]["rows"]
    rows[-1]["first_public"] = rows[-2]["first_public"]
    raw = dumps(rows).encode()
    doc = bis["feed"]["evidence"][0]
    doc["digest"] = sha256(raw).hexdigest()
    path = object_path(r.ROOT / "scratch", doc["digest"])
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(raw)
    with pytest.raises(DataError, match="预公开"):
        r._load_feed(bis)


def test_network_failure_cannot_be_reported_as_success_or_disclose_details(
    tmp_path, monkeypatch, capsys
):
    class Offline:
        def __init__(self, db):
            self.receipts = []

        def fetch(self, *args, **kwargs):
            raise ConnectionError("synthetic-private-request-details")

    monkeypatch.setattr(r, "ROOT", tmp_path)
    monkeypatch.setattr(r, "_Capture", Offline)
    assert r.main([]) == 2
    report = r.read_summary()
    assert report["paired"] == 0 and report["status"] == "no_sample"
    assert set(report["errors"]) == set(r.ADAPTERS)
    assert "synthetic-private" not in capsys.readouterr().out + dumps(report)
    prior = {"status": "ok", "marker": "上次完整结果"}
    write_json(tmp_path / "summary.json", prior)
    assert r.main([]) == 2
    assert json.loads(capsys.readouterr().out)["previous_preserved"]
    assert r.read_summary() == prior
