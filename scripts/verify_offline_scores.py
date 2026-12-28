"""Independent, read-only checks of archived forecasting reports using only the stdlib."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import zipfile
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from statistics import fmean


def require(ok, name):
    if not ok:
        raise ValueError(f"独立复算不一致，检查 {name}")


def matches(first, second, name):
    if first is None or second is None:
        require(first is second, name)
    else:
        require(
            type(second) in (int, float) and math.isclose(first, second, rel_tol=0, abs_tol=1e-12),
            name,
        )


def _read(path, expected, identity):
    content = path.read_bytes()
    require(hashlib.sha256(content).hexdigest() == expected, "逐题文件摘要")
    rows = [json.loads(line) for line in content.splitlines()]
    require(
        rows and len({r[identity] for r in rows}) == len(rows) and all(r[identity] for r in rows),
        "题目唯一性与非空性",
    )
    return rows


def losses(data):
    brier, logs = [], []
    for p, y in data:
        require(type(p) in (int, float) and 0 <= p <= 1, "概率")
        require(type(y) is int and y in (0, 1), "真值")
        brier.append((p - y) ** 2)
        logs.append(-math.log(max(p if y else 1 - p, 1e-9)))
    if not brier:
        return {"n": 0, "brier": None, "log_loss": None}
    return {"n": len(brier), "brier": fmean(brier), "log_loss": fmean(logs)}


def _verify(data, stored):
    for key, value in losses(data).items():
        matches(value, stored[key], key)


def _cluster(triples):
    groups = defaultdict(list)
    for event, ref, estimate, y in triples:
        groups[event].append((ref - y) ** 2 - (estimate - y) ** 2)
    return len(groups), fmean(fmean(v) for v in groups.values()) if groups else None


def replay(directory):
    report = json.loads((directory / "summary.json").read_bytes())
    digest = report["samples_sha256"]
    require(re.fullmatch("[a-f0-9]{64}", digest), "样本版本")
    rows = _read(directory / f"samples-{digest}.jsonl", digest, "sample_id")
    series = defaultdict(list)
    for row in rows:
        require(row["cohort"] == "replay" and row["production_eligible"] is False, "历史隔离")
        require(row["stage"] in ("boundary", "holdout", "early"), "时间分组")
        series[row["series"]].append(row)
    require(series.keys() == report["series"].keys() and report["can_claim"] is False, "系列")
    totals, checks = defaultdict(lambda: defaultdict(int)), 0
    for name, members in series.items():
        earlier = {r["event_id"] for r in members if r["stage"] != "holdout"}
        holdout = [r for r in members if r["stage"] == "holdout"]
        for period, split in (
            ("full", members),
            ("early", [r for r in members if r["stage"] == "early"]),
            ("holdout", holdout),
            ("holdout_new_events", [r for r in holdout if r["event_id"] not in earlier]),
        ):
            stored = report["series"][name][period]
            known = [r for r in split if r["resolution"]["status"] == "verified"]
            paired = [r for r in known if r["arms"]]
            require(all(bool(r["arms"]) != bool(r["refusal"]) for r in known), "拒答")
            for k, n in (
                ("scheduled", len(split)),
                ("labels", len(known)),
                ("paired", len(paired)),
                ("refused", len(known) - len(paired)),
            ):
                require(stored[k] == n, name + " " + k)
                totals[period][k] += n
            for arm in ("baseline", "specialist"):
                data = [(r["arms"][arm]["probability"], r["resolution"]["outcome"]) for r in paired]
                _verify(data, stored[arm])
                fallback = [(0.5, r["resolution"]["outcome"]) for r in known if not r["arms"]]
                for k, v in losses(data + fallback).items():
                    if k != "n":
                        matches(v, stored[arm]["service_" + k], name + " service " + k)
            count, gain = _cluster(
                (
                    r["event_id"],
                    r["arms"]["baseline"]["probability"],
                    r["arms"]["specialist"]["probability"],
                    r["resolution"]["outcome"],
                )
                for r in paired
            )
            matches(count, stored["events"], name + " events")
            matches(gain, stored["event_gain"], name + " event_gain")
            checks += 1
    require(totals == report["totals"], "全样本及留出分母")
    return dict(totals=totals, series_periods=checks, samples_sha256=digest)


def benchmark(directory):
    report = json.loads((directory / "summary.json").read_bytes())
    run = report["run_id"]
    require(re.fullmatch("[a-f0-9]{24}", run), "外部运行编号")
    rows = _read(directory / "runs" / run / "rows.jsonl", report["rows_sha256"], "uid")
    known = [r for r in rows if r["outcome"] is not None]
    paired = [r for r in known if r["status"] == "paired"]
    counts = dict(
        roster=len(rows),
        eligible=len(known),
        n=len(paired),
        n_events=len({r["event_id"] for r in paired}),
    )
    for k, n in counts.items():
        matches(n, report[k], k)
    require(report["production"] is False and report["can_claim"] is False, "外部回放资格")
    for name, target in report["arms"].items():
        _verify(((r["probabilities"][name], r["outcome"]) for r in paired), target)
    for arm, target in report["answered_and_service"].items():
        samples = [
            (r["probabilities"].get(arm), r["outcome"])
            for r in known
            if arm != "official_naive" or r["target_date"] is not None
            if not arm.startswith("market_") or r["target_date"] is None
        ]
        _verify(((p, y) for p, y in samples if p is not None), target)
        _verify(((0.5 if p is None else p, y) for p, y in samples), target["service"])
    for arm, target in report["comparisons"].items():
        data = [
            (
                r["event_id"],
                r["probabilities"][arm],
                r["probabilities"][report["primary"]],
                r["outcome"],
            )
            for r in paired
            if r["probabilities"].get(arm) is not None
        ]
        matches(len(data), target["n"], arm)
        matches(losses((a, y) for _, a, _, y in data)["brier"], target["reference_brier"], arm)
        matches(losses((b, y) for _, _, b, y in data)["brier"], target["brier"], arm)
        events, gain = _cluster(data)
        matches(events, target["clustered"]["events"], arm + " events")
        matches(gain, target["clustered"]["gain"], arm + " gain")
    return dict(**counts, run_id=run, comparisons=len(report["comparisons"]))


_DELIVERY_ARCHIVE = "cec284030b0a77d6cfb3ae70a620020014b1633870da637560838bcd5be5bffd"
_DELIVERY_MODEL = "df773efefb41fdff0ca4f79fbb8f8ca4ea68ebcee10306c934f3414cc8ca84f9"
_PROJECTS = (
    "celery dagster datasets dspy fastapi gradio jax langchain langgraph litellm llama-index "
    "matplotlib mlflow numpy openai-agents optuna pandas polars prefect pydantic ray ruff "
    "safetensors scipy sentry-sdk streamlit uv wandb"
).split()


def _week_prices(history):
    """Use day membership and exact fractions, independent of timestamp bisection."""
    require(history and max(history) < 0, "周预测使用了截点后的上传记录")

    def active(day):
        return any(d in history for d in range(day - 28, day))

    weeks = range(-21, min(history) + 28, -7)
    recent = [d for d in weeks[:26] if active(d) == active(0)]
    n, m = len(weeks), len(recent)
    if n < 52 or m < 4:
        return None

    def hits(origins):
        return sum(any(d in history for d in range(h + 8, h + 15)) for h in origins)

    y, z = hits(weeks), hits(recent)
    baseline = Fraction(2 * y + 1, 2 * (n + 1))
    candidate = baseline + Fraction(n * z - y * m, (n + 1) * (m + 52))
    return dict(
        baseline=float(baseline),
        candidate=float(candidate),
        parameters=dict(windows=n, matched_windows=m, hits=y, matched_hits=z, active_28d=active(0)),
    )


def _delivery_dates(archive, report):
    with archive.open("rb") as fp:
        digest = hashlib.file_digest(fp, "sha256").hexdigest()
        require(digest == _DELIVERY_ARCHIVE == report["archive_sha256"], "发行目录原件")
        fp.seek(0)
        with zipfile.ZipFile(fp) as bundle:
            docs = {d["id"]: d for d in map(json.loads, bundle.open("tables/evidence.jsonl"))}
            receipts = {
                r["evidence_id"]: r for r in map(json.loads, bundle.open("tables/checks.jsonl"))
            }
            dates = {}
            for project in _PROJECTS:
                ref = report["sources"][project]
                doc = docs[ref["evidence_id"]]
                receipt = receipts[doc["id"]]
                meta = json.loads(doc["metadata"])
                proof = meta["verification"]
                content = doc["digest"]
                data = bundle.read("objects/" + content[:2] + "/" + content[2:])
                require(
                    doc["url"] == f"https://pypi.org/pypi/{project}/json"
                    and proof["project"] == project
                    and doc["source"] == "pypi.org"
                    and doc["version"] == ref["version"]
                    and (doc["trust"], doc["retention"], doc["isolation"])
                    == ("official", "facts", "structured")
                    and receipt["checked_at"] == ref["checked_at"]
                    and receipt["source_date"] == ref["source_date"]
                    and receipt["snapshot"] == meta["signature"]
                    and hashlib.sha256(data).hexdigest() == content == ref["digest"],
                    "目录与回执",
                )
                rows = json.loads(data)
                files = proof["first_files"]
                require(len(files) == len(rows) == ref["releases"], "发行版本数量")
                for row in rows:
                    first = files[row["version"]]
                    require(
                        (first["at"], first["sha256"]) == (row["at"], row["sha256"]), "首次文件"
                    )
                times = [datetime.fromisoformat(row["at"]) for row in rows]
                require(times == sorted(set(times)), "目录顺序或重复时钟")
                dates[project] = times
    return dates


def _verify_delivery_group(rows, group):
    paired = [r for r in rows if r["status"] == "answered"]
    for key, value in dict(
        targets=len(rows),
        covered=len(rows),
        paired=len(paired),
        refused=len(rows) - len(paired),
        uncovered=0,
    ).items():
        require(group[key] == value, "项目周分母 " + key)
    for arm in ("candidate", "baseline"):
        _verify(((r[arm], r["outcome"]) for r in paired), group[arm]["answered"])
        _verify(
            ((r[arm] if r[arm] is not None else 0.5, r["outcome"]) for r in rows),
            group[arm]["service"],
        )
    for key in ("project", "start"):
        n, gain = _cluster((r[key], r["baseline"], r["candidate"], r["outcome"]) for r in paired)
        require(n == group["clusters"][key]["events"], "发行聚类数量")
        matches(gain, group["clusters"][key]["gain"], "发行聚类均值")


def delivery(archive, filename):
    report = json.loads(filename.read_bytes())
    rows = report["samples"]
    raw = json.dumps(
        rows, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()
    require(
        report["replay"] is True
        and report["can_claim"] is False
        and report["official"] is False
        and report["production_eligible"] is False
        and report["model_sha256"] == _DELIVERY_MODEL
        and report["version"] == "delivery-model-v2"
        and len(rows) == 672
        and hashlib.sha256(raw).hexdigest() == report["samples_sha256"]
        and sorted(report["sources"]) == sorted(report["by_project"]) == _PROJECTS,
        "发行再估计身份与隔离",
    )
    dates = _delivery_dates(archive, report)
    start = datetime(2025, 12, 29, tzinfo=UTC)
    require(datetime.fromisoformat(report["logical_start"]) == start, "发行起点")
    groups = defaultdict(list)
    for i, row in enumerate(rows):
        project = _PROJECTS[i % len(_PROJECTS)]
        origin = start + timedelta(days=i // 2)
        require(
            row["project"] == project
            and datetime.fromisoformat(row["logical_origin"]) == origin
            and datetime.fromisoformat(row["start"]) == origin + timedelta(days=8)
            and datetime.fromisoformat(row["end"]) == origin + timedelta(days=15),
            "登记项目和观察周",
        )
        prior = [(at - origin).days for at in dates[project] if at < origin]
        require(row["history_n"] == len(prior), "历史长度")
        estimate = _week_prices(set(prior))
        if estimate is None:
            require(
                row["status"] == "refused" and row["candidate"] is row["baseline"] is None,
                "周预测拒答",
            )
        else:
            require(
                row["status"] == "answered" and all(row[k] == v for k, v in estimate.items()),
                "周预测重估",
            )
        outcome = int(any(8 <= (at - origin).days < 15 for at in dates[project]))
        require(row["outcome"] == outcome, "周预测结果")
        groups[project].append(row)
    _verify_delivery_group(rows, report["summary"])
    for name, members in groups.items():
        _verify_delivery_group(members, report["by_project"][name])
    return dict(
        targets=len(rows),
        paired=report["summary"]["paired"],
        projects=len(groups),
        samples_sha256=report["samples_sha256"],
        official=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--delivery-archive", type=Path)
    parser.add_argument("--delivery-report", type=Path)
    args = parser.parse_args()
    if bool(args.delivery_archive) != bool(args.delivery_report):
        parser.error("发行再估计必须同时指定原始快照和报告")
    root = args.data
    result = {name: replay(root / "nextgen" / name) for name in ("replay", "supplemental-replay")}
    result["forecastbench"] = benchmark(root / "benchmark_v2")
    if args.delivery_archive:
        result["delivery"] = delivery(args.delivery_archive, args.delivery_report)
    print(json.dumps(dict(ok=True, verified=result), ensure_ascii=False))


if __name__ == "__main__":
    main()
