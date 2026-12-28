"""官方格式的离线回放、快照选择、故障与幂等性。测试数据不写正式回放目录。"""

import io
import json
import tarfile
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from predictor.data.benchmarks import BENCH_RAW_URL, latest_set
from predictor.data.forecastbench_official import (
    OFFICIAL_MODELS,
    PROCESSED_URL,
    VARIANT,
    OfficialCache,
    model_file,
)
from predictor.llm.client import LLMError
from predictor.nextgen import benchmark as b
from predictor.nextgen.common import sha

DUE = date(2026, 7, 5)
END = date(2026, 12, 26)
ISSUE_SHA = "a" * 40
SCORE_SHA = "b" * 40


def envelope(due, **kw):
    return {"forecast_due_date": str(due), "question_set": f"{due}-llm.json", **kw}


def question(due, qid="x", source="fred"):
    return dict(
        id=qid,
        source=source,
        question=f"Will {qid} exceed 1?",
        resolution_dates=[str(due + timedelta(days=7))] if source == "fred" else "N/A",
        freeze_datetime=f"{due - timedelta(days=10)}T00:00:00Z",
        freeze_datetime_value="0.3",
    )


def resolution(due, qid="x", source="fred", **kwargs):
    return (
        dict(
            id=qid,
            source=source,
            resolution_date=str(due + timedelta(days=7)),
            resolved=True,
            resolved_to=1.0,
            direction=None,
        )
        | kwargs
    )


def archive(*, missing=False, duplicate=False, nonfile=False, conflict=False):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tf:
        for arm in (*OFFICIAL_MODELS, "official_naive"):
            if missing and arm == "gpt_5_4":
                continue
            header = envelope(DUE, organization="ForecastBench", leaderboard_eligible=True)
            if arm in OFFICIAL_MODELS:
                model = OFFICIAL_MODELS[arm]
                header.update(
                    model_organization="OpenAI",
                    model_run_slug=model,
                    model=f"{model}-{VARIANT}",
                    model_run_key=f"{model}-run-variant-01",
                    forecast_variant_key=VARIANT,
                )
            else:
                header.update(model_organization="ForecastBench", model="Naive Forecaster")
            p = {"gpt_5_mini": 0.7, "gpt_5_4": 0.8, "gpt_5_nano": 0.6, "official_naive": 0.5}[arm]
            rows = [
                resolution(DUE, forecast=p, imputed=False),
                resolution(DUE, "y", forecast=p, imputed=arm == "gpt_5_nano"),
                resolution(DUE, "z", forecast=p, imputed=False),
                resolution(
                    DUE,
                    "m",
                    "polymarket",
                    forecast=p,
                    imputed=arm == "official_naive",
                    market_value_on_due_date_minus_one=0.1
                    if conflict and arm == "gpt_5_4"
                    else 0.75,
                ),
            ]
            for row in rows:
                row["forecast_due_date"] = f"{DUE}T00:00:00.000"
            data = json.dumps(header | {"forecasts": rows}).encode()
            name = f"forecastbench-processed-forecast-sets/{DUE}/{model_file(DUE, arm)}"
            member = tarfile.TarInfo(name)
            if nonfile:
                member.type = tarfile.SYMTYPE
                member.linkname = "../../outside"
            else:
                member.size = len(data)
            tf.addfile(member, io.BytesIO(data))
            if duplicate:
                tf.addfile(member, io.BytesIO(data))
    return out.getvalue()


def server(calls, *, no_truth=False, **opts):
    """检测历史版本与评分版本是否被混用，不接受任何非 GET 请求。"""

    def respond(request):
        u = request.url
        assert request.method == "GET"
        assert u.host in ("api.github.com", "raw.githubusercontent.com", "www.forecastbench.org")
        calls.append(str(u))
        if str(u) == PROCESSED_URL:
            return httpx.Response(200, content=archive(**opts))
        if u.path.endswith("/commits"):
            when = u.params["until"][:10]
            assert when in (str(DUE), str(END))
            return httpx.Response(
                200,
                json=[
                    dict(
                        sha=ISSUE_SHA if when == str(DUE) else SCORE_SHA,
                        commit={"committer": {"date": f"{when}T00:00:00Z"}},
                    )
                ],
            )
        if "/question_sets/" in u.path:
            due = date.fromisoformat(u.path.split("/")[-1][:10])
            assert u.params["ref"] == ISSUE_SHA
            questions = [question(due)]
            if due == DUE:
                questions.extend(
                    [question(due, "y"), question(due, "z"), question(due, "m", "polymarket")]
                )
            else:
                questions.extend([question(due, "train"), question(due, "late", "polymarket")])
            return httpx.Response(200, json=envelope(due, questions=questions))
        assert "/resolution_sets/" in u.path
        due = date.fromisoformat(u.path.split("/")[-1][:10])
        if due == DUE:
            assert SCORE_SHA in u.path
            resolutions = (
                []
                if no_truth
                else [
                    resolution(due),
                    resolution(due, "y"),
                    resolution(due, "m", "polymarket"),
                    resolution(due, "z", resolved=False, resolved_to=0),
                ]
            )
        else:
            assert ISSUE_SHA in u.path and (DUE - due).days in (112, 140)
            resolutions = [
                resolution(due, "train"),
                resolution(due, "x", resolved_to=0.0),
                resolution(due, "late", "polymarket", resolution_date=str(DUE)),
            ]
        return httpx.Response(200, json=envelope(due, resolutions=resolutions))

    return httpx.MockTransport(respond)


def replay(root, **kwargs):
    return b.run_benchmark(root=root, dates=(DUE,), as_of=END, **kwargs)


def test_realistic_replay_is_pinned_paired_reproducible_and_read_only(tmp_path, monkeypatch):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    calls = []
    result = replay(tmp_path, transport=server(calls))
    assert result["status"] == "ok" and not result["can_claim"]
    assert (result["roster"], result["eligible"], result["n"], result["n_events"]) == (4, 3, 2, 2)
    assert result["coverage"] == pytest.approx(2 / 3)
    assert result["arms"]["classic_replay"]["brier"] == pytest.approx((1 - 0.74) ** 2)
    assert result["arms"]["median"]["brier"] == pytest.approx(0.09)
    assert result["comparisons"]["market_previous_day"]["n"] == 1
    assert result["comparisons"]["market_previous_day"]["reference_brier"] == 0.0625
    assert result["comparisons"]["official_naive"]["n"] == 1
    assert result["answered_and_service"]["classic_replay"]["service"]["n"] == 3
    assert result["answered_and_service"]["gpt_5_4"]["n"] == 3
    assert result["protocol"]["scoring_revision"] == SCORE_SHA
    assert result["paid_api_calls"] == 0
    assert not (tmp_path / "summary.json").exists()
    manifest = json.loads((tmp_path / result["manifest"]).read_bytes())
    assert len(manifest["sources"]) == len(calls)
    assert len(manifest["sources"][PROCESSED_URL]["members"]) == 4
    training = manifest["rounds"][str(DUE)]["training"]
    assert training["audit"]["purged_events_rows"] == 2
    assert training["audit"]["out_of_time"] == 2
    assert training["groups"] == {"fred/7": {"events": 1, "p": 2 / 3}}
    data = (tmp_path / result["rows"]).read_bytes()
    assert result["rows_sha256"] == sha(data)
    rows = {row["id"]: row for row in map(json.loads, data.splitlines())}
    assert rows["z"]["outcome"] is None and rows["z"]["status"] == "no_verified_label"
    assert "gpt_5_nano" not in rows["y"]["probabilities"]
    assert rows["m"]["probabilities"]["market_freeze"] == 0.3
    assert rows["m"]["probabilities"]["base_rate"] == 0.5
    assert rows["m"]["base_rate_events"] == 0 and rows["m"]["horizon_days"] is None

    def fail_network(request):
        pytest.fail(f"离线重放发出网络请求 {request}")

    monkeypatch.setenv("FORESIGHT_OFFLINE", "1")
    replayed = replay(tmp_path, transport=httpx.MockTransport(fail_network))
    assert replayed == result
    assert (
        replay(tmp_path, offline=True, archive_sha256=result["protocol"]["archive_sha256"])
        == result
    )
    assert replay(tmp_path, sample=2, offline=True)["roster"] == 2
    assert data == (tmp_path / result["rows"]).read_bytes()


def test_conflicting_market_history_is_not_used(tmp_path, monkeypatch):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    report = replay(tmp_path, transport=server([], conflict=True))
    assert report["n"] == 2
    assert report["comparisons"]["market_previous_day"]["n"] == 0
    assert report["comparisons"]["market_freeze"]["n"] == 1


def test_missing_truth_is_not_recovered_from_processed_answers(tmp_path, monkeypatch):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    result = replay(tmp_path, transport=server([], no_truth=True))
    assert result["status"] == "no_sample" and result["coverage"] is None
    assert result["eligible"] == result["n"] == 0
    assert not (tmp_path / "summary.json").exists()
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("failure", ["missing", "duplicate", "nonfile"])
def test_archive_failure_never_overwrites_last_good_report(tmp_path, monkeypatch, failure):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    saved = tmp_path / "summary.json"
    saved.write_bytes(b"preserved")
    with pytest.raises(ValueError, match="模型"):
        replay(tmp_path, transport=server([], **{failure: True}))
    assert saved.read_bytes() == b"preserved" and not (tmp_path / "outside").exists()


def test_cache_honors_hash_and_rejects_postdated_commit(tmp_path):
    with httpx.Client(transport=server([])) as client:
        c = OfficialCache(tmp_path, client)
        assert c.revision(DUE)[0] == ISSUE_SHA
        meta = next(iter(c.sources.values()))
        raw = tmp_path / meta["sha256"]
        raw.write_bytes(b"X" * len(raw.read_bytes()))
        with pytest.raises(ValueError, match="损坏"):
            c.revision(DUE)
    response = [{"sha": SCORE_SHA, "commit": {"committer": {"date": f"{END}T12:00:00Z"}}}]
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json=response))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(ValueError, match="历史版本"):
            OfficialCache(tmp_path / "future", client).revision(DUE)


def test_timeout_then_same_version_github_api_fallback(tmp_path):
    def handler(request):
        if request.url.host == "raw.githubusercontent.com":
            raise httpx.ReadTimeout("timeout", request=request)
        assert request.url.params["ref"] == SCORE_SHA
        assert request.headers["Accept"] == "application/vnd.github.raw+json"
        return httpx.Response(200, json=envelope(DUE, resolutions=[]))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        c = OfficialCache(tmp_path, client)
        assert c.dataset(DUE, SCORE_SHA) == envelope(DUE, resolutions=[])
        with pytest.raises(ValueError, match="完整提交号"):
            c.dataset(DUE, "main")


def test_retry_public_get_and_no_undeclared_network(tmp_path, monkeypatch):
    monkeypatch.setattr("predictor.data.forecastbench_official.time.sleep", lambda _: None)
    calls = Counter()

    def handler(request):
        calls[str(request.url)] += 1
        if calls[str(request.url)] == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=envelope(DUE, resolutions=[]))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        c = OfficialCache(tmp_path, client)
        assert c.dataset(DUE, SCORE_SHA) == envelope(DUE, resolutions=[])
        assert sorted(calls.values()) == [1, 2]
        with pytest.raises(ValueError, match="本地缺少"):
            OfficialCache(tmp_path, client, offline=True).revision(END)
        with pytest.raises(ValueError, match="摘要"):
            c.processed((DUE,), pin="../../x")


@pytest.mark.parametrize("scenario", ["pointer", "truncated", "malicious"])
def test_latest_pointer_is_strictly_limited_to_dated_same_repository_files(scenario):
    def handler(request):
        url = str(request.url)
        assert request.url.host in ("raw.githubusercontent.com", "api.github.com")
        if scenario == "malicious":
            return httpx.Response(200, content=b"../../private.json")
        if url == BENCH_RAW_URL:
            if scenario == "pointer":
                return httpx.Response(200, content=b"2026-07-05-llm.json")
            return httpx.Response(503)
        if "latest-llm.json" in url:
            partial = json.dumps(envelope(DUE))[:-1].encode().ljust(2**20, b" ")
            return httpx.Response(200, content=partial)
        assert "2026-07-05-llm.json" in url
        return httpx.Response(200, json=envelope(DUE, questions=[question(DUE)]))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        if scenario == "malicious":
            with pytest.raises(LLMError):
                latest_set(client)
        else:
            assert latest_set(client)["question_set"] == "2026-07-05-llm.json"


def test_cli_offline_error_status_and_no_sample_status(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert b.main(["--offline"]) == 1
    assert json.loads(capsys.readouterr().err)["status"] == "error"
    monkeypatch.setattr(b, "run_benchmark", lambda **kw: {"status": "no_sample", "n": 0})
    assert b.main(["--offline", "--sample", "1"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "no_sample"


@pytest.mark.parametrize("kw", [{"sample": 0}, {"sample": -1}, {"refresh": True, "offline": True}])
def test_invalid_options_fail_before_requests(tmp_path, kw):
    with pytest.raises(ValueError):
        replay(tmp_path, **kw)
    assert not list(Path(tmp_path).iterdir())


def test_repair_refetches_only_corrupt_data_and_keeps_immutable_scores(tmp_path, monkeypatch):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    initial = replay(tmp_path, transport=server([]))
    assert b.verify_report(tmp_path, initial["run_id"]) == initial
    raw = tmp_path / "raw"
    manifest = json.loads((tmp_path / initial["manifest"]).read_bytes())
    item = next(v for k, v in manifest["sources"].items() if "resolution_sets" in k)
    (raw / item["sha256"]).write_bytes(b"interrupted")
    with pytest.raises(ValueError, match="摘要"):
        b.verify_report(tmp_path, initial["run_id"])
    with pytest.raises(ValueError, match="损坏"):
        replay(tmp_path, offline=True)
    calls = []
    repaired = replay(tmp_path, transport=server(calls), repair=True)
    assert calls == [item["url"]]
    assert repaired["rows_sha256"] == initial["rows_sha256"]
    assert b.verify_report(tmp_path, initial["run_id"]) == initial
    (tmp_path / initial["rows"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="逐题"):
        b.verify_report(tmp_path, initial["run_id"])


def test_refresh_invalid_archive_does_not_replace_valid_reference(tmp_path, monkeypatch):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    initial = replay(tmp_path, transport=server([]))
    with pytest.raises(ValueError, match="模型"):
        replay(tmp_path, refresh=True, transport=server([], missing=True))
    assert replay(tmp_path, offline=True) == initial
    with pytest.raises(ValueError, match="标识"):
        b.verify_report(tmp_path, "../outside")


def test_summary_distinguishes_actual_models_service_and_missing_labels(tmp_path, monkeypatch):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    report = replay(tmp_path, transport=server([]))
    assert report["official_comparisons"]["gpt_5_mini"]["base_rate"]["n"] == 2
    assert report["official_comparisons"]["gpt_5_mini"]["market_previous_day"]["n"] == 1
    assert report["exclusions"] == {
        "truth/unresolved": 1,
        "gpt_5_nano/imputed_or_unknown": 1,
        "official_naive/imputed_or_unknown": 1,
    }
    assert report["answered_and_service"]["gpt_5_4"]["n"] == 3
    assert report["answered_and_service"]["gpt_5_nano"]["n"] == 2
    assert report["answered_and_service"]["gpt_5_nano"]["service"]["n"] == 3
    assert report["refusal_rate"] is None and report["model_cost_per_question"] is None


@pytest.mark.parametrize("conflict", [{"resolved_on": "2026-08-28"}, {"outcome": 0}])
def test_market_settlement_is_unique_across_rounds(conflict):
    row = {
        "uid": "a",
        "source": "manifold",
        "id": "market",
        "outcome": 1,
        "resolved_on": "2026-08-27",
    }
    with pytest.raises(ValueError, match="跨期"):
        b.summarize([row, row | {"uid": "b"} | conflict])


def test_report_rejects_untrusted_paths_even_if_scores_are_intact(tmp_path, monkeypatch):
    monkeypatch.delenv("FORESIGHT_OFFLINE", raising=False)
    result = replay(tmp_path, transport=server([]))
    p = tmp_path / result["report"]
    p.write_text(json.dumps(result | {"rows": "../not-an-artifact"}), encoding="utf-8")
    with pytest.raises(ValueError, match="快照"):
        b.verify_report(tmp_path, result["run_id"])
