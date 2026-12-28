"""ForecastBench 历史回放。用 python -m predictor.nextgen.benchmark --help 查看用法。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tarfile
import unicodedata
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from statistics import fmean

import httpx

from predictor.calibration.postprocess import extremize
from predictor.data.benchmarks import (
    MARKETS,
    Target,
    build_roster,
    day,
    resolution_index,
)
from predictor.data.forecastbench_official import (
    OFFICIAL_MODELS,
    PROCESSED_URL,
    VARIANT,
    OfficialCache,
)
from predictor.eval.backtest import arm_scores, official_predictions, paired_scores
from predictor.inference.ensemble import ensemble
from predictor.inference.forecast import ForecastResult
from predictor.nextgen.common import atomic, dumps, sha, utcnow, write_json
from predictor.nextgen.metrics import check_number, score

ROOT = Path("data/benchmark_v2")
DATES = tuple(date(2026, 7, 5) + timedelta(days=14 * i) for i in range(5))
AS_OF = date(2026, 12, 26)
HORIZONS = (7, 30, 90)
LAGS = (112, 140)
PRIMARY = "classic_replay"
ARMS = ("constant_05", "base_rate", *OFFICIAL_MODELS, "median", PRIMARY)
EXTRA = ("official_naive", "market_previous_day", "market_freeze")
LIMITATIONS = [
    "历史回放，仅供外部诊断。没有在当时运行或提交 Foresight，不计入前瞻战绩、训练或晋升。",
    "官方模型为含冻结值的历史零样本预测，可能看到市场。归档没有逐条可核验生成时间，不能证明严格盲测。",
    "classic_replay 仅复用经典集成与外推。输入为三个公开模型，未运行生产检索、研究、专业引擎或校准器。",
    "采用指定 Git 快照的官方二元标签。市场结算仅代表该市场的判定，数据题可能含修订，均非生产独立核验。",
    "只评价已揭晓目标，可能有成熟度偏差。市场对照取截止前一天或题面冻结时的值，均非逐秒同步报价。",
    "事件簇为题面及标的近似，不能消除跨市场或宏观共振。区间和检验仅探索性使用，未作多重比较调整。",
    "按目标等权的原始分数，非官方难度调整榜单。历史模型成本、拒答原因与实际首次可得时刻未知。",
]


def _event(key: Target, item: dict) -> str:
    """仅用发布时题面近似合并同标的多期限、多阈值和重复上架，不宣称实体完全消歧。"""
    text = unicodedata.normalize("NFKC", item["question"]).lower().strip()
    if key.source == "acled":
        match = re.search(r" in (.+?) for the \d+ days", text)
        if match:
            return "acled:" + match[1]
    if key.source == "wikipedia":
        match = re.search(
            r"will (.+?) (?:have an? (?:elo rating|fide ranking)|still hold the world record) ",
            text,
        )
        if match:
            return "wiki:" + match[1]
    if key.source == "fred" and re.fullmatch(r"(?:DGS\w+|T\d+Y\w+)", key.qid):
        return "fred:us_treasury_curve"
    if key.source in MARKETS:
        district = re.search(r"\b([a-z]{2}-\d{2})\b", text)
        if district and "house" in text:
            return "us_house:" + district[1]
        if key.source == "kalshi":
            return "kalshi:" + key.qid.rsplit("-", 1)[0]
        # A stable contract ID is stronger than mutable wording. For threshold families
        # use normalized text as a secondary grouping key in the roster pass.
        if key.source == "polymarket" and key.qid.isdecimal():
            return "polymarket:" + key.qid
        text = re.sub(r"\d+(?:[.,]\d+)*", "#", text)
        return "market:" + sha(" ".join(text.split()).encode())[:24]
    return f"{key.source}:{key.qid}"


def _family(key: Target, item: dict) -> str:
    if key.source in MARKETS and key.source != "kalshi":
        text = unicodedata.normalize("NFKC", item["question"]).lower().strip()
        text = re.sub(r"\d+(?:[.,]\d+)*", "#", text)
        return "market:" + sha(" ".join(text.split()).encode())[:24]
    return _event(key, item)


def _aliases(key: Target, item: dict) -> tuple[str, ...]:
    return tuple(sorted({_event(key, item), _family(key, item), f"id:{key.source}:{key.qid}"}))


def _components(groups) -> dict[str, str]:
    """Join overlapping contract IDs, threshold families and subjects without labels."""
    parent = {}

    def root(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for aliases in groups:
        first, *rest = aliases
        for value in rest:
            a, b = root(first), root(value)
            parent[max(a, b)] = min(a, b)
    return {x: root(x) for x in parent}


def _historical_rates(
    cache: OfficialCache,
    due: date,
    ref: str,
    test_events: set[str],
) -> tuple[dict, dict]:
    """从预测当期能看到的旧快照估算来源×预设期限基准率。排除重叠事件，事件等权。"""
    groups = defaultdict(lambda: defaultdict(list))
    audit = Counter()
    training = []
    aliases = {}
    for lag in LAGS:
        past = due - timedelta(days=lag)
        questions = cache.dataset(past, ref, questions=True)
        roster = build_roster(questions, past, horizons=HORIZONS, audit=audit)
        aliases.update({key: _aliases(key, item) for key, item in roster.items()})
        truths = resolution_index(
            cache.dataset(past, ref), past, as_of=due - timedelta(days=1), audit=audit
        )
        for key, truth in truths.items():
            if key not in roster:
                audit["outside_training_roster"] += 1
                continue
            training.append((key, truth.outcome))
    # Even an as-yet-unresolved past listing can link a renamed contract to the test set.
    components = _components(aliases.values())
    held_out = {components[x] for x in test_events if x in components}
    for key, outcome in training:
        family = components[aliases[key][0]]
        if family in held_out:
            audit["purged_events_rows"] += 1
            continue
        groups[key.source, key.horizon][family].append(outcome)
    rates = {}
    for group, events in groups.items():
        n = len(events)
        rates[group] = (sum(fmean(ys) for ys in events.values()) + 1) / (n + 2), n
    return rates, {
        "prior_dates": [str(due - timedelta(days=lag)) for lag in LAGS],
        "train_through": str(due - timedelta(days=1)),
        "audit": dict(audit),
        "groups": {
            f"{s}/{h or 'market'}": {"p": p, "events": n} for (s, h), (p, n) in rates.items()
        },
    }


def prepare(cache: OfficialCache, due: date) -> tuple[dict, dict]:
    """只负责形成题目清单和统计基线，不接收评分真值、已处理预测包或未来数据。"""
    ref, stamp = cache.revision(due)
    if stamp.date() != due:
        raise ValueError(f"{due} 未找到截止日的公开题集快照")
    audit = Counter()
    roster = build_roster(
        cache.dataset(due, ref, questions=True), due, horizons=HORIZONS, audit=audit
    )
    if not roster:
        raise ValueError(f"{due} 题集没有有效单题")
    aliases = {key: _aliases(key, item) for key, item in roster.items()}
    components = _components(aliases.values())
    rates, training = _historical_rates(cache, due, ref, set(components))
    rows = {}
    for key, item in roster.items():
        p, n = rates.get((key.source, key.horizon), (0.5, 0))
        probs = {"constant_05": 0.5, "base_rate": p}
        if key.source in MARKETS:
            value = item.get("freeze_datetime_value")
            try:
                if isinstance(value, str):
                    value = float(value)
                check_number(value)
                probs["market_freeze"] = value
            except ValueError:
                audit["missing_freeze_value"] += 1
        rows[key] = {
            "uid": key.uid,
            "event_id": components[aliases[key][0]],
            "event_aliases": aliases[key],
            "source": key.source,
            "id": key.qid,
            "forecast_due_date": str(due),
            "freeze_datetime": item["freeze_datetime"],
            "question_sha256": sha(dumps(item).encode()),
            "target_date": str(key.target) if key.target else None,
            "horizon_days": key.horizon,
            "base_rate_events": n,
            "probabilities": probs,
        }
    return rows, {
        "issue_revision": ref,
        "issue_commit_at": stamp.isoformat(),
        "training": training,
        "roster": len(rows),
        "questions_audit": dict(audit),
    }


def match(
    rows: dict[Target, dict],
    due: date,
    as_of: date,
    resolutions: dict,
    forecasts: dict,
) -> dict:
    """先取独立标签，再检查各模型和报价。保留未匹配行以核对分母。"""
    audit = Counter()
    reasons = {}
    all_truths = resolution_index(resolutions, due, as_of=as_of, audit=audit, rejected=reasons)
    truths = {key: truth for key, truth in all_truths.items() if key in rows}
    forecast_audit = {}
    quotes = defaultdict(set)
    for row in rows.values():
        row["excluded"] = {}
        row["probabilities"] = {
            k: p
            for k, p in row["probabilities"].items()
            if k in ("base_rate", "constant_05", "market_freeze")
        }
    for arm in (*OFFICIAL_MODELS, "official_naive"):
        counts = Counter()
        rejected = {}
        predictions, markets = official_predictions(
            forecasts[arm], due, arm, truths, counts, rejected=rejected
        )
        for key, reason in rejected.items():
            rows[key]["excluded"][arm] = reason
        for key, p in predictions.items():
            rows[key]["probabilities"][arm] = p
        for key, p in markets.items():
            quotes[key].add(p)
        forecast_audit[arm] = dict(counts)
    for key, row in rows.items():
        truth = truths.get(key)
        if truth is None:
            row["excluded"]["truth"] = reasons.get(key, "missing_label")
            row.update(outcome=None, resolved_on=None, status="no_verified_label")
            continue
        probs = row["probabilities"]
        if key.source in MARKETS:
            if len(quotes[key]) == 1:
                probs["market_previous_day"] = next(iter(quotes[key]))
            else:
                audit["missing_or_conflicting_market"] += 1
                row["excluded"]["market_previous_day"] = "missing_or_conflicting_market"
        if all(m in probs for m in OFFICIAL_MODELS):
            runs = [ForecastResult(probs[m], "", name) for m, name in OFFICIAL_MODELS.items()]
            probs["median"] = ensemble(runs)
            probs[PRIMARY] = extremize(probs["median"], alpha=0.2)
        row.update(
            outcome=truth.outcome,
            resolved_on=str(truth.resolved_on),
            status="paired" if PRIMARY in probs else "partial",
        )
    return {
        "verified": len(truths),
        "not_verified": len(rows) - len(truths),
        "resolution_audit": dict(audit),
        "forecast_audit": forecast_audit,
    }


def _slice(rows: list[dict]) -> dict:
    valid = [row for row in rows if row["outcome"] is not None]
    paired = [row for row in valid if row["status"] == "paired"]
    return {
        "roster": len(rows),
        "eligible": len(valid),
        "n": len(paired),
        "n_events": len({row["event_id"] for row in paired}),
        "brier": {
            arm: score((row["probabilities"][arm], row["outcome"]) for row in paired)["brier"]
            for arm in ARMS
        },
    }


def summarize(rows: list[dict]) -> dict:
    if len({row["uid"] for row in rows}) != len(rows):
        raise ValueError("评测清单包含重复目标")
    if rows and all(row.get("event_aliases") for row in rows):
        # Also handles callers assembling independent single-round rosters. Keep the
        # full-roster cluster if an omitted bridge contract linked two sampled rows.
        names = [(*row["event_aliases"], row["event_id"]) for row in rows]
        graph = _components(names)
        rows = [dict(row, event_id=graph[row["event_id"]]) for row in rows]
    usable = [row for row in rows if row["outcome"] is not None]
    settlements = {}
    for row in usable:
        if row["source"] in MARKETS:
            market = row["source"], row["id"]
            value = row["resolved_on"], row["outcome"]
            if settlements.setdefault(market, value) != value:
                raise ValueError(f"市场题 {market} 跨期结算日期或真值冲突，须复核")
    paired = [row for row in usable if row["status"] == "paired"]
    subsets = {
        "official_naive": [row for row in usable if row["target_date"] is not None],
        "market_previous_day": [row for row in usable if row["target_date"] is None],
        "market_freeze": [row for row in usable if row["target_date"] is None],
    }
    # arms 一律固定在同一交集。不同适用范围的比较显式返回各自分母。
    arms = {
        arm: score((row["probabilities"][arm], row["outcome"]) for row in paired) for arm in ARMS
    }
    comparisons = {
        arm: paired_scores(paired, PRIMARY, arm) for arm in (*ARMS, *EXTRA) if arm != PRIMARY
    }
    model_comparisons = {
        arm: {
            ref: paired_scores(paired, arm, ref)
            for ref in ("base_rate", "constant_05", "official_naive", "market_previous_day")
        }
        for arm in OFFICIAL_MODELS
    }
    service = {arm: arm_scores(subsets.get(arm, usable), arm) for arm in (*ARMS, *EXTRA)}
    return {
        "status": "ok" if paired else "no_sample",
        "cohort": "replay",
        "benchmark": "ForecastBench",
        "can_claim": False,
        "strict_blind": False,
        "production": False,
        "primary": PRIMARY,
        "roster": len(rows),
        "eligible": len(usable),
        "n": len(paired),
        "n_events": len({row["event_id"] for row in paired}),
        "coverage": len(paired) / len(usable) if usable else None,
        "resolution_rate": len(usable) / len(rows) if rows else None,
        "arms": arms,
        "comparisons": comparisons,
        "answered_and_service": service,
        "official_comparisons": model_comparisons,
        "exclusions": dict(
            Counter(f"{arm}/{reason}" for row in rows for arm, reason in row["excluded"].items())
        ),
        "by_round": {
            due: _slice([row for row in rows if row["forecast_due_date"] == due])
            for due in sorted({row["forecast_due_date"] for row in rows})
        },
        "by_horizon": {
            str(h or "market"): _slice([row for row in rows if row["horizon_days"] == h])
            for h in (*HORIZONS, None)
        },
        "by_source": {
            source: _slice([row for row in rows if row["source"] == source])
            for source in sorted({row["source"] for row in rows})
        },
        "limitations": LIMITATIONS,
        "refusal_rate": None,
        "model_cost_per_question": None,
        "paid_api_calls": 0,
    }


def run_benchmark(
    *,
    root: Path = ROOT,
    dates: tuple[date, ...] = DATES,
    as_of: date = AS_OF,
    sample: int | None = None,
    offline: bool = False,
    refresh: bool = False,
    archive_sha256: str | None = None,
    repair: bool = False,
    transport=None,
) -> dict:
    """生成可核验的完整运行目录。只在整批成功后发布默认报告。"""
    if (
        not dates
        or len(set(dates)) != len(dates)
        or max(dates) >= as_of
        or as_of >= utcnow().date()
    ):
        raise ValueError("期次不得重复，评分日必须晚于所有预测日且已过完整 UTC 日")
    if sample is not None and (type(sample) is not int or sample < 1):
        raise ValueError("样本数必须为正整数")
    dates = tuple(sorted(dates))
    offline = offline or os.environ.get("FORESIGHT_OFFLINE") == "1"
    if (refresh or repair) and (offline or archive_sha256):
        raise ValueError("刷新或修复不能与离线或指定摘要同时使用")
    with httpx.Client(transport=transport, timeout=75, follow_redirects=True) as client:
        cache = OfficialCache(root / "raw", client, offline=offline, repair=repair)
        prepared = {due: prepare(cache, due) for due in dates}
        # Cross-round links are used only for scoring clusters. Never feed a later
        # wording change into an earlier round's baseline or features.
        connected = _components(
            row["event_aliases"] for roster, _ in prepared.values() for row in roster.values()
        )
        for roster, _ in prepared.values():
            for row in roster.values():
                row["event_id"] = connected[row["event_aliases"][0]]
        # 抽样在真值和模型加载之前，包含未决题。取前 N 个哈希序，避免按题源顺序抽样。
        keys = [key for rows, _ in prepared.values() for key in rows]
        keys.sort(key=lambda k: sha(("fb-v2/" + k.uid).encode()))
        selected = set(keys[:sample])
        ref, stamp = cache.revision(as_of)
        forecasts = cache.processed(dates, pin=archive_sha256, refresh=refresh)
        rounds, selected_rows = {}, []
        for due, (roster, info) in prepared.items():
            labels = cache.dataset(due, ref)
            rounds[str(due)] = info | match(roster, due, stamp.date(), labels, forecasts[due])
            selected_rows.extend(row for key, row in roster.items() if key in selected)
    selected_rows.sort(key=lambda row: row["uid"])
    encoded = "".join(dumps(row) + "\n" for row in selected_rows).encode()
    archive = cache.sources[PROCESSED_URL]["sha256"]
    protocol = {
        "version": "forecastbench-v2.1",
        "cluster": "connected components of stable IDs, subjects and normalized threshold families",
        "dates": [str(d) for d in dates],
        "as_of": str(as_of),
        "horizons": list(HORIZONS),
        "sample": sample,
        "sampling": "sha256(fb-v2/uid)",
        "official_models": OFFICIAL_MODELS,
        "variant": VARIANT,
        "aggregation": "classic ensemble + extremize(alpha=0.2), no calibrator",
        "base_rate": "Beta(1,1), by source and scheduled horizon, one vote per event",
        "fallback": 0.5,
        "gain": "reference Brier - arm Brier",
        "archive_sha256": archive,
        "scoring_revision": ref,
        "scoring_commit_at": stamp.isoformat(),
    }
    summary = summarize(selected_rows)
    manifest = {
        "protocol": protocol,
        "rounds": rounds,
        "sources": cache.sources,
        "attribution": "Forecasting Research Institute, ForecastBench, CC BY-SA 4.0",
        "rows_sha256": sha(encoded),
    }
    run_id = sha(dumps([manifest, summary]).encode())[:24]
    folder = root / "runs" / run_id
    summary.update(
        schema_version=2,
        run_id=run_id,
        as_of=str(as_of),
        protocol=protocol,
        rows_sha256=manifest["rows_sha256"],
        manifest=f"runs/{run_id}/manifest.json",
        rows=f"runs/{run_id}/rows.jsonl",
        report=f"runs/{run_id}/summary.json",
    )
    atomic(folder / "rows.jsonl", encoded)
    write_json(folder / "manifest.json", manifest)
    write_json(folder / "summary.json", summary)
    if summary["n"]:
        cache.commit()
    if dates == DATES and as_of == AS_OF and sample is None and summary["n"] > 0:
        write_json(root / "summary.json", summary)
    return summary


def verify_report(root: Path = ROOT, run_id: str | None = None) -> dict:
    """只读校验原始文件、逐题行和报告，重新计算全部评分。完整源数据重建另用 --offline。"""
    if run_id is None:
        current = json.loads((root / "summary.json").read_bytes())
        run_id = current.get("run_id") if isinstance(current, dict) else None
    else:
        current = None
    if not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{24}", run_id):
        raise ValueError("回测运行标识无效")
    folder = root / "runs" / run_id
    summary = json.loads((folder / "summary.json").read_bytes())
    if current is not None and current != summary:
        raise ValueError("默认报告与运行快照不一致")
    manifest = json.loads((folder / "manifest.json").read_bytes())
    encoded = (folder / "rows.jsonl").read_bytes()
    if sha(encoded) != manifest["rows_sha256"] or sha(encoded) != summary["rows_sha256"]:
        raise ValueError("逐题记录摘要不匹配")
    recomputed = summarize([json.loads(line) for line in encoded.splitlines()])
    if (
        sha(dumps([manifest, recomputed]).encode())[:24] != run_id
        or summary["run_id"] != run_id
        or summary["schema_version"] != 2
        or summary["rows"] != f"runs/{run_id}/rows.jsonl"
        or summary["report"] != f"runs/{run_id}/summary.json"
        or summary["manifest"] != f"runs/{run_id}/manifest.json"
        or summary["protocol"] != manifest["protocol"]
        or summary["as_of"] != manifest["protocol"]["as_of"]
        or any(summary[k] != v for k, v in recomputed.items())
    ):
        raise ValueError("评分或清单与运行快照不一致")
    for meta in manifest["sources"].values():
        digest = meta["sha256"]
        if (
            not re.fullmatch("[0-9a-f]{64}", digest)
            or sha((root / "raw" / digest).read_bytes()) != digest
        ):
            raise ValueError("源文件摘要校验失败")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读下载并回放 ForecastBench 公开历史预测")
    parser.add_argument(
        "--round", dest="rounds", action="append", type=day, help="预测日 YYYY-MM-DD，可重复"
    )
    parser.add_argument("--as-of", type=day, default=AS_OF, help=f"真值快照 UTC 日期，默认 {AS_OF}")
    parser.add_argument("--sample", type=int, help="从题面预先抽取的目标总数，含未决，默认全部")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="仅用已校验的本地原件")
    mode.add_argument("--refresh", action="store_true", help="重新下载官方处理后预测包，保留旧版")
    mode.add_argument("--repair", action="store_true", help="只重新获取缺失或损坏的缓存")
    mode.add_argument("--verify", nargs="?", const="current", help="只读核验默认报告或指定运行标识")
    parser.add_argument("--archive-sha256", help="指定已下载的历史预测包摘要")
    parser.add_argument("--db", choices=[":memory:"], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.verify is not None:
            if args.rounds or args.sample is not None or args.archive_sha256 or args.as_of != AS_OF:
                raise ValueError("核验已有快照时不可改动评测参数")
            summary = verify_report(run_id=None if args.verify == "current" else args.verify)
        else:
            summary = run_benchmark(
                dates=tuple(args.rounds or DATES),
                as_of=args.as_of,
                sample=args.sample,
                offline=args.offline,
                refresh=args.refresh,
                archive_sha256=args.archive_sha256,
                repair=args.repair,
            )
    except (
        OSError,
        EOFError,
        tarfile.TarError,
        KeyError,
        TypeError,
        ValueError,
        httpx.HTTPError,
    ) as exc:
        print(dumps({"status": "error", "error": f"回放失败，未发布报告。{exc}"}), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, allow_nan=False, sort_keys=True))
    return 0 if summary["n"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
