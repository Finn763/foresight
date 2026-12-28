"""本机单题旧档核查。只读导入时固定的分级投影，不访问原库、原始响应或当前镜像。"""

import json
import re
import stat
from io import BytesIO
from pathlib import Path

from . import carry, legacy
from .common import iso, sha

_ISOLATION = dict(
    protocol=legacy.PROTOCOL,
    eligibility="legacy_only",
    eligible_v2=False,
    v2_label_eligible=False,
    v2_scored=0,
    v2_training_rows=0,
)
_OTHER_FILES = {"evidence.jsonl", "follow_up.jsonl", "logic.jsonl", "legacy_scores.json"}
_FILES = _OTHER_FILES | {"questions.jsonl", "pm_comparison.jsonl", "predictions.jsonl"}
_BASIS = {"pending", "missing", "llm", "llm_fallback", "legacy_gamma", "quote", "manual_or_other"}
_GRADES = {
    "conflict",
    "quarantine",
    "externally_resolved",
    "overdue",
    "follow_up",
    "corroborated_legacy",
    "unverified_legacy",
}
_FLAGS = (
    set(carry._REASONS)
    | carry._INVALID
    | {
        "legacy_rule_not_frozen",
        "legacy_price_parser_risk",
        "parser_misses_current_settlement",
        "pm_unverified",
        "resolved_before_close",
        "resolved_over_7d_late",
        "missing_resolution_source",
        "no_frozen_resolution_evidence",
        "class_mismatch",
        "no_logged_citations",
        "multiple_resolution_logs",
        "market_cited_for_resolution",
        "unparsed_seed_time",
        "seed_after_creation",
    }
)
_PM_STATUS = {
    "missing_or_duplicate",
    "invalid_condition",
    "missing_or_duplicate_resolution",
    "pending",
    "state_disagreement",
    "incomplete_finality",
    "ambiguous_payout",
    "payout_disagreement",
    "clob_missing",
    "clob_disagreement",
    "corroborated",
}
_SAMPLE_LIMIT = 5


def _require(valid):
    if not valid:
        raise ValueError("invalid legacy projection")


def _stamp(value):
    return iso(value) if value is not None else None


def _unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    _require(len(fields) == len(pairs))
    return fields


def _run(home: Path, meta: dict, imported: str) -> tuple[Path, dict]:
    # 先验证批次名，逐层拒绝链接、Windows 联接和特殊文件。清单不能指定读取路径。
    folder = home.absolute() / "legacy" / "runs" / meta["run_id"]
    _require(not folder.anchor.startswith("\\\\"))
    _require(not {"private", "..", ".env"}.intersection(part.casefold() for part in folder.parts))
    for path in (*reversed(folder.parents), folder):
        _require(not path.is_symlink() and not path.is_junction())
    for name in ("summary.json", *sorted(_FILES)):
        info = (folder / name).lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        _require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    report = carry._summary(folder, imported)
    _require(
        report["run_id"] == meta["run_id"] and report["source_sha256"] == meta["source_sha256"]
    )
    _require(iso(report["as_of"]) == meta["as_of"] and report["files"].keys() == _FILES)
    for value in (
        report["v2_scored"],
        report["v2_training_rows"],
        report["counts"]["questions"],
        report["counts"]["predictions"],
        report["polymarket"]["total"],
    ):
        _require(type(value) is int and value >= 0)
    for name in _OTHER_FILES:
        _require(legacy._sha(folder / name) == report["files"][name])
    return folder, report


def _market(q: dict, pm: dict, meta: dict) -> dict | None:
    if q["origin"] != "polymarket":
        _require(not pm and q["market_id"] is None and q["pm_comparison"] is None)
        return None

    _require(legacy._MARKET.fullmatch(q["market_id"]) and pm["market_id"] == q["market_id"])
    _require(pm["legacy_outcome"] is q["legacy_outcome"])
    _require(pm["comparison"] == q["pm_comparison"] == meta["comparison"])
    _require(pm["status"] in _PM_STATUS and pm["status"] == meta["pm_status"])
    snapshot = meta["pm_snapshot"]
    _require(snapshot is None or legacy._SHA.fullmatch(snapshot))
    _require(snapshot or pm["status"] == "missing_or_duplicate")
    market = {k: pm[k] for k in ("market_id", "status", "comparison", "market_outcome")}
    for field, pattern in (
        ("condition_id", legacy._HEX),
        ("gamma_sha256", legacy._SHA),
        ("data_sha256", legacy._SHA),
        ("clob_sha256", legacy._SHA),
    ):
        value = pm.get(field)
        _require(value is None or pattern.fullmatch(value))
        if field != "clob_sha256":
            _require(meta[field] == value)
        market[field] = value
    for name in ("gamma_received_at", "data_received_at", "clob_received_at"):
        received = _stamp(pm.get(name))
        _require(received is None or received <= meta["as_of"])
        market[name] = received
    market["end_at"] = _stamp(pm.get("end_at"))
    _require(market["end_at"] == meta["market_end_at"])
    if pm["status"] != "corroborated":
        _require(pm["market_outcome"] is None and pm["comparison"] == "unverified")
        return market

    # 仅展示旧审计已双源核实的结算，不从单个报价、旧标签或跟踪队列推断结果。
    winner = pm["market_outcome"]
    _require(type(winner) is bool and pm["gamma_outcome"] is pm["data_outcome"] is winner)
    _require(pm["gamma_closed"] is True and market["condition_id"])
    _require(market["gamma_sha256"] and market["data_sha256"])
    if any(k in pm for k in ("clob_outcome", "clob_sha256", "clob_received_at")):
        _require(
            market["clob_sha256"] and market["clob_received_at"] and pm["clob_outcome"] is winner
        )
    expected = (
        "previously_unresolved"
        if q["legacy_outcome"] is None
        else ("match" if winner is q["legacy_outcome"] else "mismatch")
    )
    _require(pm["comparison"] == expected)
    tx, block = pm.get("transaction_hash"), pm.get("resolved_block")
    _require(tx is None or legacy._HEX.fullmatch(tx))
    _require(block is None or type(block) is int)
    _require(tx or (block or 0) > 0)
    closed, settled = iso(pm["closed_at"]), iso(pm["data_resolved_at"])
    _require(closed <= market["gamma_received_at"] and settled <= market["data_received_at"])
    return market | dict(
        closed_at=closed, data_resolved_at=settled, transaction_hash=tx, resolved_block=block
    )


def _sample(p: dict, outcome: bool | None) -> dict:
    prob, stored, has_score = p["legacy_probability"], p["legacy_brier"], p["has_stored_score"]
    _require(type(has_score) is bool and (has_score or stored is None))
    _require(prob is None or legacy._prob(prob))
    _require(stored is None or legacy._prob(stored))
    _require(p["arm"] in (*legacy._PRODUCTION, "experiment", "unknown"))
    _require(isinstance(p["flags"], list))
    flags = set(p["flags"]) & (legacy._BAD_SCORE | legacy._BAD_TIMING | {"invalid_probability"})
    recomputed = error = None
    if not has_score:
        check = "no_stored_score"
    elif stored is None:
        check = "invalid_score"
    elif prob is None:
        check = "invalid_probability"
    elif outcome is None:
        check = "missing_outcome"
    else:
        recomputed = (prob - int(outcome)) ** 2
        error = abs(stored - recomputed)
        check = "mismatch" if error > 1e-12 else "match"
    return dict(
        prediction_id=p["prediction_id"],
        created_at=iso(p["created_at"]),
        arm=p["arm"],
        legacy_probability=prob,
        has_stored_score=has_score,
        legacy_brier=stored,
        recomputed_brier=recomputed,
        absolute_error=error,
        check=check,
        flags=sorted(flags),
    )


def _scores(folder: Path, report: dict, q: dict) -> dict:
    data = carry._read(folder, "predictions.jsonl", 128 * 1024**2)
    _require(sha(data) == report["files"]["predictions.jsonl"])
    seen, samples = set(), []
    for line in BytesIO(data):
        p = json.loads(line)
        pid = p["prediction_id"]
        _require(type(pid) is int and pid > 0 and pid not in seen)
        _require(type(p["question_id"]) is int and p["eligible_v2"] is False)
        seen.add(pid)
        if p["question_id"] == q["question_id"]:
            samples.append(_sample(p, q["legacy_outcome"]))
    _require(len(seen) == report["counts"]["predictions"])
    stored = sum(s["has_stored_score"] for s in samples)
    _require(type(q["prediction_count"]) is int and type(q["stored_score_count"]) is int)
    _require(len(samples) == q["prediction_count"] and stored == q["stored_score_count"])
    # 统计覆盖整题，展示优先保留异常存量分，再保留其余存量分和最近预测。
    samples.sort(
        key=lambda s: (
            s["has_stored_score"],
            s["check"] != "match",
            bool(legacy._BAD_SCORE.intersection(s["flags"])),
            s["created_at"],
            s["prediction_id"],
        ),
        reverse=True,
    )
    return dict(
        prediction_count=len(samples),
        stored_score_count=stored,
        mismatch_count=sum(s["check"] == "mismatch" for s in samples),
        uncheckable_count=sum(
            s["has_stored_score"] and s["absolute_error"] is None for s in samples
        ),
        truncated=len(samples) > _SAMPLE_LIMIT,
        samples=samples[:_SAMPLE_LIMIT],
    )


def _case(folder: Path, report: dict, meta: dict, qid: int) -> dict:
    questions = carry._index(folder, "questions.jsonl", report, report["counts"]["questions"])
    markets = carry._index(folder, "pm_comparison.jsonl", report, report["polymarket"]["total"])
    _require(markets.keys() == {i for i, row in questions.items() if row["origin"] == "polymarket"})
    q = questions[qid]
    _require(q["origin"] in ("autopick", "other", "polymarket"))
    _require(q["grade"] in _GRADES and q["basis"] in _BASIS)
    _require(q["legacy_outcome"] is None or type(q["legacy_outcome"]) is bool)
    _require((q["legacy_outcome"] is None) == (q["basis"] == "pending"))
    _require(type(q["is_public"]) is bool and q["is_public"] is meta["is_public"])
    _require(isinstance(q["flags"], list) and all(isinstance(f, str) for f in q["flags"]))
    _require(("llm_label" in q["flags"]) == (q["basis"] in ("llm", "llm_fallback")))
    _require(("pm_mismatch" in q["flags"]) == (q["pm_comparison"] == "mismatch"))
    for key in ("origin", "basis", "grade", "market_id", "resolution_spec_sha256", "flags"):
        _require(q[key] == meta[key])
    for key in ("created_at", "opens_at", "closes_at"):
        _require(iso(q[key]) == meta[key])
    if q["origin"] == "polymarket":
        _require(report.get("pm_snapshot") == meta["pm_snapshot"])
    pm = _market(q, markets.get(qid, {}), meta)
    scores = _scores(folder, report, q)
    events = {
        "created": iso(q["created_at"]),
        "opens": iso(q["opens_at"]),
        "closes": iso(q["closes_at"]),
        "legacy_resolved": _stamp(q["resolved_at"]),
        "audit": iso(report["as_of"]),
    }
    if pm:
        events.update(
            pm_end=pm["end_at"],
            pm_closed=pm.get("closed_at"),
            pm_settled=pm.get("data_resolved_at"),
            gamma_received=pm["gamma_received_at"],
            data_received=pm["data_received_at"],
            clob_received=pm["clob_received_at"],
        )
    timeline = [dict(kind=k, at=v) for k, v in events.items() if v]
    timeline.extend(
        dict(kind="prediction", at=s["created_at"], prediction_id=s["prediction_id"])
        for s in scores["samples"]
    )
    timeline.sort(key=lambda event: event["at"])
    return dict(
        available=True,
        run_id=report["run_id"],
        source_sha256=report["source_sha256"],
        question_id=qid,
        origin=q["origin"],
        grade=q["grade"],
        basis=q["basis"],
        legacy_outcome=q["legacy_outcome"],
        flags=sorted(_FLAGS.intersection(q["flags"])),
        polymarket=pm,
        scores=scores,
        timeline=timeline,
    )


def describe(home: Path, watch: dict) -> dict:
    """输入 watchlist 原行。available=False 时没有核查结论，调用方仍可展示原只读详情。"""
    reason = "watch_invalid"
    try:
        _require(watch["origin"] == "legacy" and watch["eligibility"] == "legacy_only")
        original = watch["original_id"]
        _require(re.fullmatch("[1-9][0-9]{0,18}", original) and watch["id"] == f"legacy-{original}")
        _require(isinstance(watch["metadata"], str))
        meta = json.loads(watch["metadata"], object_pairs_hook=_unique_fields)
        _require(meta["eligible_v2"] is False)
        _require(
            legacy._SHA.fullmatch(meta["run_id"]) and legacy._SHA.fullmatch(meta["source_sha256"])
        )
        imported = iso(watch["created_at"])
        reason = "archive_invalid"
        folder, report = _run(home, meta, imported)
        return _ISOLATION | _case(folder, report, meta, int(original))
    except FileNotFoundError:
        reason = "archive_missing"
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        RecursionError,
    ):
        pass
    return _ISOLATION | dict(available=False, reason=reason, timeline=[])
