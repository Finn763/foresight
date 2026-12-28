"""历史调试与同题评分。任何回放均不得进入前瞻战绩。"""

import math
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any

from predictor.data.benchmarks import (
    BenchQuestion,
    Target,
    Truth,
    dated_target,
    set_rows,
)
from predictor.data.forecastbench_official import OFFICIAL_MODELS, VARIANT
from predictor.llm.prompts import SUPERFORECASTER_SYSTEM
from predictor.nextgen.metrics import check_number, clustered_test, score

ZERO_SHOT_TEMPLATE = (
    "Predict whether this claim will be true. Output JSON: "
    '{{"probability": 0.0-1.0, "rationale": "..."}}\n'
    "Claim: {title}"
)


def require_outcome(outcome: bool | None) -> bool:
    """outcome 显式降为 bool；None（未揭晓/无地面真值）直接抛错。

    防御 None→False 静默转换：bool(None)=False 会把全部回测题按「未发生」
    计分，回测对比整体失真。调用方必须先显式跳过再计分。
    """
    if outcome is None:
        raise ValueError("outcome 为 None（未揭晓/无地面真值）：禁止按 False 计分，须先显式跳过")
    if type(outcome) not in (bool, int) or outcome not in (0, 1):
        raise ValueError("outcome 必须为已核验的二元结果")
    return bool(outcome)


def json_safe(obj: Any) -> Any:
    """递归把非有限 float（NaN/±Inf）替换为 None（null）。

    json.dumps 默认把 NaN 写成非法 JSON 字面量（json.loads 解析失败）。
    报告序列化前先过此函数，再配合 allow_nan=False：任何残留非有限值
    都会在 dumps 时抛 ValueError，而不是静默产出坏 JSON。
    """
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


@dataclass
class BacktestReport:
    n: int
    brier_mean: float
    brier_sd: float
    ci95_low: float
    ci95_high: float
    baseline_name: str
    skipped_outcome_missing: int = 0


def run_zero_shot_backtest(
    client: Any, questions: list[BenchQuestion], *, sample_size: int = 50
) -> BacktestReport:
    """零样本基线：题目直接给 LLM，无检索。返回 Brier 统计。
    只对已揭晓题（outcome 可判定）计分；未解决题显式跳过并计数（官方提交流程走 Task 22）。"""
    sample = questions[: max(0, sample_size)]
    scores: list[float] = []
    skipped = 0
    for q in sample:
        if q.outcome is None:
            skipped += 1
            continue  # 无答案的题无法计分，跳过
        outcome = require_outcome(q.outcome)  # 防御：禁止 None→False 静默转换
        out = client.chat_json(
            [
                {"role": "system", "content": SUPERFORECASTER_SYSTEM},
                {"role": "user", "content": ZERO_SHOT_TEMPLATE.format(title=q.title)},
            ]
        )
        p = out.get("probability")
        check_number(p)
        scores.append((p - int(outcome)) ** 2)
    if not scores:
        return BacktestReport(
            0,
            float("nan"),
            float("nan"),
            float("nan"),
            float("nan"),
            "zero-shot",
            skipped_outcome_missing=skipped,
        )
    mean = statistics.fmean(scores)
    sd = statistics.stdev(scores) if len(scores) > 1 else 0.0
    se = sd / math.sqrt(len(scores))
    return BacktestReport(
        n=len(scores),
        brier_mean=mean,
        brier_sd=sd,
        ci95_low=mean - 1.96 * se,
        ci95_high=mean + 1.96 * se,
        baseline_name=f"zero-shot {getattr(client, 'model', 'unknown')}",
        skipped_outcome_missing=skipped,
    )


def constant_baseline_brier(pairs: list[tuple[float | None, bool]]) -> dict:
    """常数基线臂：对每对 (base_rate, outcome) 算 Brier。

    base_rate 为 None 时用 0.5 替代（均匀先验）；空列表 brier_mean 为 NaN。
    纯函数，无网络、无 LLM 依赖，供回测对比第三臂使用。"""
    if not pairs:
        return {"n": 0, "brier_mean": float("nan")}
    scores = []
    for base_rate, outcome in pairs:
        p = 0.5 if base_rate is None else base_rate
        check_number(p)
        scores.append((p - int(require_outcome(outcome))) ** 2)
    return {"n": len(pairs), "brier_mean": statistics.fmean(scores)}


def build_compare_report(
    *,
    zero: BacktestReport,
    pipeline_briers: list[float],
    cb: dict,
    pipeline_skipped: int,
    baseline_skipped: int,
    baseline_outcome_skipped: int,
) -> dict:
    """旧版汇总兼容函数，不能将无题号的均值差当作配对证据。

    无样本臂的 brier_mean 为 NaN，序列化时由 json_safe 转 null；对比项在任一侧
    无样本时显式置 None，避免 NaN 差值混入报告。
    """
    mean = statistics.fmean(pipeline_briers) if pipeline_briers else float("nan")
    return {
        "zero_shot": {
            "n": zero.n,
            "skipped_outcome_missing": zero.skipped_outcome_missing,
            "brier_mean": zero.brier_mean,
            "ci95": [zero.ci95_low, zero.ci95_high],
        },
        "pipeline": {
            "n": len(pipeline_briers),
            "skipped_outcome_missing": pipeline_skipped,
            "brier_mean": mean,
        },
        "constant_base_rate": {**cb, "skipped_outcome_missing": baseline_outcome_skipped},
        "constant_base_rate_skipped": baseline_skipped,
        "delta_brier": (zero.brier_mean - mean) if zero.n == len(pipeline_briers) > 0 else None,
        "delta_brier_zero_shot_vs_base_rate": (
            (zero.brier_mean - cb["brier_mean"]) if zero.n == cb["n"] > 0 else None
        ),
        "delta_brier_pipeline_vs_base_rate": (
            (mean - cb["brier_mean"]) if len(pipeline_briers) == cb["n"] > 0 else None
        ),
        "paired": False,
        "note": "旧版分组汇总无题号，均值差仅作诊断，不能认定配对或计入前瞻战绩。",
    }


def official_predictions(
    payload: dict,
    due: date,
    arm: str,
    truths: dict[Target, Truth],
    audit: Counter,
    *,
    rejected: dict | None = None,
) -> tuple[dict[Target, float], dict[Target, float]]:
    """processed 包的答案只可否决不一致的配对，绝不补入真值。市场对照另取前一日。"""
    rows = set_rows(payload, due, "forecasts")
    if (
        payload.get("organization") != "ForecastBench"
        or payload.get("leaderboard_eligible") is not True
    ):
        raise ValueError(f"{due} {arm} 不是合格的官方预测")
    if arm == "official_naive":
        valid = (
            payload.get("model") == "Naive Forecaster"
            and payload.get("model_organization") == "ForecastBench"
        )
    elif arm in OFFICIAL_MODELS:
        slug = OFFICIAL_MODELS[arm]
        valid = payload.get("model_organization") == "OpenAI"
        if due >= date(2026, 7, 5):
            valid &= (
                payload.get("model_run_key") == f"{slug}-run-variant-01"
                and payload.get("model_run_slug") == slug
                and payload.get("forecast_variant_key") == VARIANT
                and payload.get("model") == f"{slug}-{VARIANT}"
            )
        else:
            valid &= str(payload.get("model")).lower() == f"{slug} (zero shot with freeze values)"
    else:
        raise ValueError(f"未知的官方模型 {arm}")
    if not valid:
        raise ValueError(f"{due} {arm} 模型版本或设置不匹配")

    matched = defaultdict(list)
    for row in rows:
        try:
            key, resolved = dated_target(row, due)
            if "forecast_due_date" not in row:
                raise ValueError("预测缺少期次")
        except ValueError:
            audit["invalid_forecast_key"] += 1
            continue
        if key in truths:
            matched[key].append((resolved, row))

    predictions, markets = {}, {}

    def reject(key, reason):
        audit[reason] += 1
        if rejected is not None:
            rejected[key] = reason

    for key, truth in truths.items():
        matches = matched.get(key)
        if not matches:
            reject(key, "missing")
            continue
        if len(matches) != 1:
            reject(key, "duplicate")
            continue
        resolved, row = matches[0]
        y = row.get("resolved_to")
        if (
            row.get("resolved") is not True
            or type(y) not in (int, float)
            or y != truth.outcome
            or resolved != truth.resolved_on
        ):
            reject(key, "truth_conflict")
            continue
        if key.target is None:
            p = row.get("market_value_on_due_date_minus_one")
            try:
                check_number(p)
                markets[key] = p
            except ValueError:
                audit["missing_market"] += 1
        if row.get("imputed") is not False:
            reject(key, "imputed_or_unknown")
            continue
        try:
            check_number(row.get("forecast"))
        except ValueError:
            reject(key, "invalid_probability")
            continue
        predictions[key] = row["forecast"]
    return predictions, markets


def paired_scores(rows: list[dict], arm: str, reference: str) -> dict:
    """只在相同目标行做差。平均分按目标加权，推断先在事件簇内求均值。"""
    seen = set()
    gains, scores, ref_scores = [], [], []
    for row in rows:
        if row["uid"] in seen:
            raise ValueError("同一题、期次与目标日重复计分")
        seen.add(row["uid"])
        p = row["probabilities"].get(arm)
        ref = row["probabilities"].get(reference)
        if p is None or ref is None:
            continue
        check_number(p)
        check_number(ref)
        y = require_outcome(row["outcome"])
        err, ref_err = (p - y) ** 2, (ref - y) ** 2
        scores.append(err)
        ref_scores.append(ref_err)
        gains.append((row["event_id"], ref_err - err))
    mean = statistics.fmean(scores) if scores else None
    baseline = statistics.fmean(ref_scores) if scores else None
    return {
        "arm": arm,
        "reference": reference,
        "n": len(scores),
        "brier": mean,
        "reference_brier": baseline,
        "gain": statistics.fmean(g for _, g in gains) if gains else None,
        "brier_skill": (1 - mean / baseline) if baseline else None,
        "clustered": clustered_test(gains, min_gain=0.0),
    }


def arm_scores(rows: list[dict], arm: str, *, fallback: float = 0.5) -> dict:
    """按可评分清单分别记录真实回答成绩与缺答使用固定替代值后的服务成绩。"""
    check_number(fallback)
    pairs = [(row["probabilities"].get(arm), row["outcome"]) for row in rows]
    actual = score((p, y) for p, y in pairs if p is not None)
    return {
        **actual,
        "eligible": len(rows),
        "missing": len(rows) - actual["n"],
        "coverage": actual["n"] / len(rows) if rows else None,
        "service": score((p if p is not None else fallback, y) for p, y in pairs),
    }
