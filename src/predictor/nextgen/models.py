"""Conservative, append-only metering for stateless research and local inference."""

from __future__ import annotations

import html
import json
import re
import time
from datetime import timedelta
from fractions import Fraction
from urllib.parse import unquote, urlsplit

import httpx

from predictor.config import Settings

from . import backup, local
from .common import dumps, instant, iso, key, sha, uid
from .db import Ledger, Tx
from .evidence import clean_url, market_text

# Keep v1 prices pinned when updating the active rate card.
_LEGACY_RATES = {"deepseek-flash": (2, 8), "deepseek-v4-flash": (2, 8), "deepseek-v4-pro": (9, 27)}
_LEGACY_WEB = 5_000
# Peak, uncached CNY per million tokens. An estimate, never a provider invoice.
RATES = _LEGACY_RATES.copy()
_RATE_CARD = "deepseek-cny-peak-2026-12-27"
_CATALOG = {
    "deepseek-flash": "DeepSeek-V4.1-Flash-1214",
    "deepseek-v4-flash": "DeepSeek-V4.1-Flash-1214",
    "deepseek-v4-pro": "DeepSeek-V4-Pro-0813",
}
WEB_CALL = 5_000
SCALE = 1_000_000
_OVERRUN = "模型计费超出保留额度"
_CONFLICT = "对账后收到冲突的计费回执"
_CONFIRM_DELAY = timedelta(hours=1)
_ORIGIN = "https://api.deepseek.com"
_POLICY = "禁止引用市场赔率、媒体概率、未提供的最新事实或预测结果。"
_ERRORS = frozenset(
    {
        "model_error",
        "connect_failed",
        "timeout",
        "transport_error",
        "invalid_json",
        "invalid_answer",
        "market_output",
        "invalid_usage",
        "provider_error",
        "invalid_web",
        "model_mismatch",
        "local_startup",
        "local_low_memory",
        "response_too_large",
        "unauthorized_tools",
    }
)
_QUOTE = re.compile(
    r"""["'](?:yes|no)[_-]?(?:ask|bid|price)(?:[_-]?dollars)?["']\s*:|"""
    r"""["'](?:outcome[_-]?prices|implied[_-]?probability|market[_-]?(?:probability|odds|price)|p_market)["']\s*:|"""
    r"\b(?:yes|no)\s*@\s*[$\d]|market\s+impli(?:es|ed)\b",
    re.I,
)


class BudgetExceeded(RuntimeError):
    pass


class ModelError(RuntimeError):
    def __init__(self, message="模型调用失败", *, code="model_error", retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.expense_id: str | None = None


def _unique(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError("duplicate JSON field")
        obj[name] = value
    return obj


def _object(data: str | bytes) -> dict:
    obj = json.loads(data, object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError("JSON object required")
    dumps(obj).encode()  # Reject non-finite numbers and unpaired surrogates before persistence.
    return obj


def _recovery_blocked(db: Ledger) -> bool:
    # restore publishes this marker before commit and removes it only after recovery.json.
    try:
        (db.home / "objects" / backup._MARKER).lstat()
        return True
    except FileNotFoundError:
        pass
    except OSError:
        return True
    path = db.home / "recovery.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if path.is_symlink() or not path.is_file() or info.st_size > 16_384:
            return True
        return _object(path.read_bytes()).get("paid_calls_blocked") is not False
    except (OSError, ValueError, RecursionError):
        return True


# Immutable requests also hold explicit, operator-only reconciliations. One id per
# expense, never another receipt or a replacement timestamp for an existing charge.
_CHARGES = """
    SELECT e.id,e.model,e.question_id,e.reserved_micro,e.created_at AS started,r.id AS receipt_id,
           r.status,r.cost_micro,r.usage_json,r.created_at AS finished,
           m.model AS actual,a.result AS confirmed,a.fingerprint AS proof,a.received_at AS reconciled
    FROM expenses e LEFT JOIN receipts r ON r.expense_id=e.id
    LEFT JOIN model_calls m ON m.expense_id=e.id
    LEFT JOIN requests a ON a.id='confirm_' || e.id AND a.kind='charge_confirmation'
"""


def _supported_charge(model, actual, cost, usage, *, legacy=False) -> bool:
    rates = _LEGACY_RATES if legacy else RATES
    if model in rates:
        p, c = usage.get("prompt_tokens"), usage.get("completion_tokens")
        i, o = rates[model]
        return (
            actual == model
            and usage.get("reported_model", model) == model
            and usage.get("requested_model", model) == model
            and not usage.get("server_tool_use")
            and _count(p)
            and _count(c)
            and _usage_valid(usage, p, c)
            and cost >= p * i + c * o
        )
    if model not in ("deepseek-search", "deepseek-fetch"):
        return True
    web_rate = _LEGACY_WEB if legacy else WEB_CALL
    # v1 recorded has_content=False for arbitrary objects, including error payloads.
    return (cost == web_rate and usage.get("has_content") is True) or (
        model == "deepseek-search"
        and cost == 0
        and usage.get("has_content") is False
        and actual == model
        and _digest(usage.get("response_sha256"))
    )


def _trust_receipt(row) -> bool:
    """Only v1 receipts need rechecking. v2 validates before its immutable insert."""
    if row["status"] not in ("metered", "invalid"):
        return False
    if row["receipt_id"].startswith("receipt_v2_"):
        return True
    try:
        usage = _object(row["usage_json"])
    except (ValueError, RecursionError):
        return False
    return _supported_charge(row["model"], row["actual"], row["cost_micro"], usage, legacy=True)


def _digest(value) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{64}", value))


def reported_micro(row: dict, conflicts: set[str]) -> int | None:
    """Price a visible expense for reporting. Budget holds stay in _totals."""
    if row["finished"] and (
        row["finished"] < row["started"]
        or type(row["cost_micro"]) is not int
        or row["cost_micro"] < 0
    ):
        return None
    if row["call_at"] and (
        row["call_at"] != row["finished"]
        or row["call_qid"] != row["question_id"]
        or row["call_purpose"] != row["purpose"]
    ):
        return None
    trusted = _trust_receipt(row)
    if row["confirmed"] is None:
        return row["cost_micro"] if trusted else None
    try:
        confirmed = json.loads(row["confirmed"])
    except (ValueError, RecursionError):
        return None
    if (
        type(confirmed) is not int
        or confirmed < 0
        or not _digest(row["proof"])
        or row["confirmed_qid"] != row["question_id"]
        or row["reconciled"] < row["started"]
        or key("conflict", row["id"]) in conflicts
    ):
        return None
    late = (row["finished"] or "") > row["reconciled"]
    if (not row["finished"] or late) and (
        instant(row["reconciled"]) - instant(row["started"]) < _CONFIRM_DELAY
    ):
        return None
    # A confirmation can replace an earlier unknown reservation, including zero.
    # A contradictory later receipt leaves no defensible point estimate.
    if (trusted or late) and row["cost_micro"] != confirmed:
        return None
    return confirmed


def _totals(t: Tx, *cutoffs: str) -> tuple[list[int], dict]:
    # Daily carry covers the maximum worker lifetime plus margin. Monthly
    # authorization retains every unresolved attempt until explicit reconciliation.
    guards = [
        iso(instant(c + "T00:00:00Z") - timedelta(hours=1)) if len(c) == 10 else "" for c in cutoffs
    ]
    # Keep ordinary settled history in the database. Only exceptional rows and
    # legacy receipts need detail-level inspection in Python, even after a restore.
    known = """FROM expenses e JOIN receipts r ON e.id=r.expense_id
               WHERE substr(r.id,1,11)='receipt_v2_' AND r.status IN ('metered','invalid')
               AND NOT EXISTS (SELECT 1 FROM requests a WHERE a.id='confirm_' || e.id
                               AND a.kind='charge_confirmation')"""
    totals = [
        int(
            t.scalar(
                "SELECT COALESCE(SUM(r.cost_micro),0) "
                + known
                + " AND (e.created_at>=? OR r.created_at>=?)",
                [c, c],
            )
        )
        for c in cutoffs
    ]
    pending = uncertain = exposure = 0
    for row in t.execute(
        _CHARGES
        + """
        WHERE r.id IS NULL OR substr(r.id,1,11)<>'receipt_v2_'
           OR r.status NOT IN ('metered','invalid') OR a.id IS NOT NULL"""
    ):
        cost = row["cost_micro"] or 0
        start, end = row["started"], row["finished"] or ""
        resolved = row["confirmed"] is not None
        if resolved:
            confirmed = json.loads(row["confirmed"])
            if not _digest(row["proof"]) or type(confirmed) is not int or confirmed < 0:
                raise BudgetExceeded("人工对账凭据无效")
            # Database transaction order survives a clock tick shared by a
            # confirmation and a conflicting late receipt, or a wall-clock reset.
            late = (
                end > row["reconciled"]
                or _trust_receipt(row)
                or t.scalar(
                    "SELECT 1 FROM alerts WHERE id=? AND title=?",
                    [key("conflict", row["id"]), _CONFLICT],
                )
            )
            cost = max(cost, confirmed) if late else confirmed
        else:
            resolved = _trust_receipt(row)
        if not resolved:
            cost = max(cost, row["reserved_micro"])
            uncertain += 1
            exposure += cost
            pending += not end
        for i, cutoff in enumerate(cutoffs):
            if start >= cutoff or end >= cutoff or (not resolved and max(start, end) >= guards[i]):
                totals[i] += cost
    return totals, dict(pending=pending, uncertain=uncertain, uncertain_micro=exposure)


def committed(t: Tx, since: str) -> int:
    return _totals(t, since)[0][0]


def _overrun(t: Tx, rid: str, qid: str | None, reserved: int, cost: int, now: str) -> None:
    if cost > reserved:
        t.insert(
            "alerts",
            id=key("overrun", rid),
            ignore=True,
            level="critical",
            title=_OVERRUN,
            question_id=qid,
            created_at=now,
            detail=f"{rid} 预留 {reserved} 微元，计费 {cost} 微元，请核对单价和用量",
        )


def confirm_charge(db: Ledger, rid: str, cost: int, *, evidence_sha256: str) -> None:
    """Operator only. The digest identifies the independently verified statement, kept offline."""
    if type(cost) is not int or cost < 0 or not _digest(evidence_sha256):
        raise ValueError("invalid reconciliation")
    with db.tx(write=True) as t:
        row = t.one(_CHARGES + " WHERE e.id=?", [rid])
        if not row or _trust_receipt(row):
            raise ValueError("unresolved expense required")
        if row["confirmed"] is not None:
            if row["confirmed"] != dumps(cost) or row["proof"] != evidence_sha256:
                raise ValueError("conflicting confirmation")
            return
        now = db.now()
        if not row["finished"] and instant(now) - instant(row["started"]) < _CONFIRM_DELAY:
            raise ValueError("reservation may still be in flight")
        _overrun(t, rid, row["question_id"], row["reserved_micro"], cost, now)
        t.insert(
            "requests",
            id="confirm_" + rid,
            kind="charge_confirmation",
            question_id=row["question_id"],
            fingerprint=evidence_sha256,
            received_at=now,
            result=dumps(cost),
        )


def _overruns(t: Tx) -> int:
    return t.scalar("SELECT COUNT(*) FROM alerts WHERE title=?", [_OVERRUN])


def _conflicts(t: Tx) -> int:
    return t.scalar("SELECT COUNT(*) FROM alerts WHERE title=?", [_CONFLICT])


def _last_error(t: Tx) -> tuple[str | None, str | None]:
    row = t.one(
        """
        SELECT * FROM (
            SELECT created_at,usage_json AS detail,status FROM receipts WHERE status<>'metered'
            UNION ALL
            SELECT created_at,response_json AS detail,'invalid' AS status FROM local_calls
            WHERE response_json LIKE ?
        ) AS failures ORDER BY created_at DESC LIMIT 1
        """,
        ['{"error":%'],
    )
    if not row:
        return None, None
    try:
        code = _object(row["detail"]).get("error")
    except (ValueError, RecursionError):
        code = None
    if not isinstance(code, str) or (
        code not in _ERRORS and not re.fullmatch(r"http_[1-5]\d\d", code)
    ):
        code = "unknown" if row["status"] == "unknown" else "invalid"
    return code, row["created_at"]


def budget(db: Ledger) -> dict:
    """Single-snapshot health and cap view. Monetary *_micro fields are integer micro-CNY."""
    with db.tx() as t:
        today = db.now()[:10]
        (spent, month), exposure = _totals(t, today, today[:7])
        overrun = _overruns(t)
        conflicts = _conflicts(t)
        recovery = _recovery_blocked(db)
        error, at = _last_error(t)
        return dict(
            currency="CNY",
            spent=spent / SCALE,
            cap=db.config.daily_cny,
            month_spent=month / SCALE,
            month_cap=db.config.monthly_cny,
            spent_micro=spent,
            month_spent_micro=month,
            **exposure,
            overrun=overrun,
            billing_conflicts=conflicts,
            recovery_blocked=recovery,
            blocked=bool(overrun or conflicts or recovery),
            last_error=error,
            last_error_at=at,
        )


def reserve(
    db: Ledger,
    amount: int,
    purpose: str,
    model: str,
    qid: str | None,
    *,
    priority=False,
    deadline: float | None = None,
) -> str:
    if type(amount) is not int or amount <= 0 or type(priority) is not bool:
        raise ValueError("positive reservation and boolean priority required")
    with db.tx(write=True) as t:
        if _recovery_blocked(db):
            raise BudgetExceeded("账本已恢复或恢复标记异常，对账解锁前暂停付费调用")
        if _overruns(t) or _conflicts(t):
            raise BudgetExceeded("计价异常，已暂停外部调用")
        now = db.now()
        # The calling model cannot consume the follow-up reserve just by
        # claiming priority. Require a prior publication for this exact question.
        if priority and (model in RATES or model in ("deepseek-search", "deepseek-fetch")):
            priority = bool(
                qid
                and purpose not in ("discover", "discovery")
                and t.scalar("SELECT 1 FROM freezes WHERE question_id=? LIMIT 1", [qid])
            )
        fraction = 1 if priority else 1 - Fraction(str(db.config.reserve_fraction))
        totals, _ = _totals(t, now[:10], now[:7])
        for used, cap in zip(totals, (db.config.daily_cny, db.config.monthly_cny), strict=True):
            limit = int(Fraction(str(cap)) * SCALE * fraction)
            if used + amount > limit:
                raise BudgetExceeded("调用将超过限额或占用已登记问题的跟踪预算")
        rid = uid("charge")
        t.insert(
            "expenses",
            id=rid,
            created_at=now,
            purpose=purpose,
            model=model,
            question_id=qid,
            reserved_micro=amount,
        )
        if deadline is not None and time.monotonic() >= deadline:
            # No network I/O can have happened yet. Roll back this unsent attempt.
            raise ModelError("计费预留前操作已超时", code="timeout")
        return rid


def settle(
    db: Ledger,
    rid: str,
    cost: int,
    status: str,
    usage: dict,
    *,
    request=None,
    response=None,
    model=None,
) -> None:
    """Accept identical retries only. A call and its charge are committed together."""
    if (
        type(cost) is not int
        or cost < 0
        or status not in ("metered", "unknown", "invalid")
        or not isinstance(usage, dict)
    ):
        raise ValueError("invalid receipt")
    with db.tx(write=True) as t:
        charge = t.one("SELECT * FROM expenses WHERE id=?", [rid])
        if not charge:
            raise ValueError("unknown reservation")
        actual = (model or charge["model"]) if request is not None else None
        requested = charge["model"]
        upper = 0
        consistent = _supported_charge(requested, actual, cost, usage)
        if requested in RATES:
            sent = request if isinstance(request, dict) else {}
            upper = _usage_risk(usage, requested, actual, sent.get("model"))
            limit = sent.get("max_tokens")
            consistent = (
                consistent
                and sent.get("model") == requested
                and type(limit) is int
                and 1 <= limit <= 4096
                and usage["completion_tokens"] <= limit
                and usage["prompt_tokens"] * RATES[requested][0] + limit * RATES[requested][1]
                <= charge["reserved_micro"]
                and upper <= cost
            )
        if status == "unknown" or not consistent:
            status = "unknown"
            cost = max(cost, charge["reserved_micro"], upper)
        receipt = dict(cost_micro=cost, status=status, usage_json=dumps(usage))
        call = None
        if request is not None:
            call = dict(model=actual, request_json=dumps(request), response_json=dumps(response))
        old = t.one("SELECT cost_micro,status,usage_json FROM receipts WHERE expense_id=?", [rid])
        if old:
            prior = t.one(
                "SELECT model,request_json,response_json FROM model_calls WHERE expense_id=?", [rid]
            )
            if old != receipt or prior != call:
                raise ValueError("conflicting receipt")
            return
        now = db.now()
        confirmed = t.scalar(
            "SELECT result FROM requests WHERE id=? AND kind='charge_confirmation'",
            ["confirm_" + rid],
        )
        if confirmed is not None and confirmed != dumps(cost):
            t.insert(
                "alerts",
                id=key("conflict", rid),
                level="critical",
                title=_CONFLICT,
                question_id=charge["question_id"],
                created_at=now,
                detail=f"{rid} 的迟到回执与已核验账单不一致，暂停付费调用",
            )
        _overrun(t, rid, charge["question_id"], charge["reserved_micro"], cost, now)
        t.insert("receipts", id=key("receipt_v2", rid), expense_id=rid, created_at=now, **receipt)
        if call is not None:
            t.insert(
                "model_calls",
                id=key("call", rid),
                expense_id=rid,
                question_id=charge["question_id"],
                purpose=charge["purpose"],
                created_at=now,
                **call,
            )


def _market(value: str) -> bool:
    # Re-check nested escaping in URLs, JSON strings and HTML snippets.
    for _ in range(3):
        if market_text(value) or _QUOTE.search(value):
            return True
        decoded = html.unescape(unquote(value))
        decoded = decoded.replace("\\\\", "\\")
        decoded = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), decoded)
        decoded = re.sub(r"\\[nrt]", " ", decoded)
        if decoded == value:
            return False
        value = decoded
    return market_text(value) or bool(_QUOTE.search(value))


def _identifier(value) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        return value
    return None


def _identity(result: dict, requested: str) -> dict:
    return dict(
        requested_model=requested,
        reported_model=_identifier(result.get("model")),
        system_fingerprint=_identifier(result.get("system_fingerprint")),
        model_version=_identifier(result.get("model_version")),
        provider_id=_identifier(result.get("id")),
    )


def _count(n) -> bool:
    return type(n) is int and 0 <= n <= 10**12


def _tokens(usage) -> dict:
    """Retain only metering fields, never arbitrary provider diagnostics."""
    if not isinstance(usage, dict):
        return {}
    counts = {
        k: usage[k]
        for k in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "prompt_cache_hit_tokens",
            "prompt_cache_miss_tokens",
        )
        if _count(usage.get(k))
    }
    for group, fields in (
        ("prompt_tokens_details", ("cached_tokens",)),
        ("completion_tokens_details", ("reasoning_tokens", "safety_tokens")),
    ):
        detail = usage.get(group)
        if isinstance(detail, dict):
            counts[group] = {k: detail[k] for k in fields if _count(detail.get(k))}
    return counts


def _usage_valid(usage: dict, prompt: int, completion: int) -> bool:
    if not prompt or not completion or not _count(usage.get("total_tokens")):
        return False
    if usage["total_tokens"] != prompt + completion:
        return False
    for name in ("prompt_tokens_details", "completion_tokens_details"):
        if name in usage and not isinstance(usage[name], dict):
            return False
    cached = usage.get("prompt_tokens_details", {}).get("cached_tokens", 0)
    hit = usage.get("prompt_cache_hit_tokens", cached)
    miss = usage.get("prompt_cache_miss_tokens", prompt - hit if _count(hit) else -1)
    if not all(_count(x) for x in (hit, miss, cached)) or hit + miss != prompt:
        return False
    if "cached_tokens" in usage.get("prompt_tokens_details", {}) and hit != cached:
        return False
    details = usage.get("completion_tokens_details", {})
    parts = [details.get(k, 0) for k in ("reasoning_tokens", "safety_tokens")]
    return all(_count(n) for n in parts) and sum(parts) <= completion


def _usage_risk(usage: dict, *names) -> int:
    """Estimate exposure from contradictory counts without summing overlapping totals."""
    counts = _tokens(usage)
    cached = counts.get("prompt_tokens_details", {}).get("cached_tokens", 0)
    prompt = max(
        counts.get("prompt_tokens", 0),
        max(cached, counts.get("prompt_cache_hit_tokens", 0))
        + counts.get("prompt_cache_miss_tokens", 0),
    )
    completion = max(
        counts.get("completion_tokens", 0),
        sum(counts.get("completion_tokens_details", {}).values()),
    )
    # A larger unallocated total has no reliable split. Price the remainder
    # at the greater rate, exactly once. Valid usage always has zero remainder.
    extra = max(0, counts.get("total_tokens", 0) - prompt - completion)
    models = (*names, usage.get("requested_model"), usage.get("reported_model"))
    return max(
        prompt * i + completion * o + extra * max(i, o)
        for model in models
        if isinstance(model, str) and model in RATES
        for i, o in (RATES[model],)
    )


def _provider_error(result: dict) -> bool:
    choices = result.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if isinstance(choice, dict):
                for part in (choice, choice.get("message")):
                    if isinstance(part, dict) and ("error" in part or part.get("errors")):
                        return True
    return (
        "error" in result
        or bool(result.get("errors"))
        or result.get("success", True) is not True
        or result.get("ok", True) is not True
        or result.get("status", "ok") not in ("ok", "success", 200)
        or result.get("code", 200) not in (200, 0)
    )


def _tools(result: dict) -> bool:
    usage = result.get("usage")
    if isinstance(usage, dict) and usage.get("server_tool_use"):
        return True
    choices = result.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        msg = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(msg, dict) and any(
            msg.get(k) for k in ("server_tool_calls", "tool_calls", "annotations", "function_call")
        ):
            return True
    return False


def _chat_charge(
    result: dict, model: str, amount: int, max_tokens: int, audit: dict
) -> tuple[int, str | None]:
    raw = result.get("usage")
    audit.update(_identity(result, model))
    audit.update(_tokens(raw))
    p, c = audit.get("prompt_tokens", 0), audit.get("completion_tokens", 0)
    i_rate, o_rate = RATES[model]
    cost = _usage_risk(audit, model)
    reported = audit["reported_model"]
    if reported != model:
        return max(amount, cost), "model_mismatch"
    if _provider_error(result):
        return max(amount, cost), "provider_error"
    if _tools(result):
        return max(amount, cost), "unauthorized_tools"
    if (
        not isinstance(raw, dict)
        or not _usage_valid(raw, p, c)
        or c > max_tokens
        or p * i_rate > amount - max_tokens * o_rate
    ):
        return max(amount, cost), "invalid_usage"
    return cost, None


def _answer(result: dict) -> dict:
    try:
        choices = result["choices"]
        if (
            not isinstance(choices, list)
            or len(choices) != 1
            or choices[0]["finish_reason"] != "stop"
        ):
            raise ValueError
        message = choices[0]["message"]
        if (
            message.get("role", "assistant") != "assistant"
            or message.get("refusal")
            or _provider_error(result)
            or _tools(result)
        ):
            raise ValueError
        content = message["content"]
        if not isinstance(content, str):
            raise ValueError
        out = _object(content)
        if not out or "error" in out or out.get("errors"):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ModelError("回答为空、截断、格式错误或含未授权工具", code="invalid_answer") from None
    if _market(dumps(out)):
        raise ModelError("回答含市场线索", code="market_output")
    return out


def _search_item(item) -> bool:
    if (
        not isinstance(item, dict)
        or not isinstance(item.get("title"), str)
        or not item["title"].strip()
        or not isinstance(item.get("url"), str)
        or any(
            not isinstance(item.get(field, ""), str) for field in ("content", "summary", "snippet")
        )
    ):
        return False
    try:
        return _public_host(urlsplit(clean_url(item["url"])).hostname)
    except ValueError:
        return False


def _web_charge(result: dict, purpose: str) -> int:
    if _provider_error(result):
        raise ModelError("检索返回错误对象", code="provider_error")
    if purpose == "search":
        rows = result.get("results")
        if result.get("type") == "text" and isinstance(rows, list):
            if not rows:
                return 0
            if all(_search_item(item) for item in rows):
                return WEB_CALL
    elif (
        isinstance(result.get("title"), str)
        and isinstance(result.get("content"), str)
        and result["content"].strip()
    ):
        return WEB_CALL
    raise ModelError("检索响应无法确认计费", code="invalid_web")


def _wire_error(exc: Exception) -> ModelError:
    if isinstance(exc, ModelError):
        return exc
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return ModelError("模型连接未建立", code="connect_failed", retryable=True)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return ModelError("模型请求超时", code="timeout")
    if isinstance(exc, (ValueError, RecursionError)):
        return ModelError("模型响应不是有效 JSON 对象", code="invalid_json")
    return ModelError("模型请求失败", code="transport_error")


def _request(url: str, payload: dict, headers: dict, transport, timeout: float) -> dict:
    # HTTPX timeouts cover inactivity, not a stream of keep-alive bytes.
    deadline = time.monotonic() + timeout
    with httpx.Client(
        transport=transport, timeout=timeout, trust_env=False, follow_redirects=False
    ) as client:
        with client.stream("POST", url, headers=headers, json=payload) as response:
            if response.status_code != 200:
                status = response.status_code
                raise ModelError(f"模型 HTTP {status}", code=f"http_{status}")
            data = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() >= deadline:
                    raise TimeoutError
                if len(data) + len(chunk) > 4_194_304:
                    raise ModelError("响应超过读取上限", code="response_too_large")
                data.extend(chunk)
    return _object(bytes(data))


def _public_host(host: str) -> bool:
    # A syntactic check only. Do not perform DNS lookups on research-supplied names.
    try:
        name = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False
    labels = name.split(".")
    return (
        len(name) <= 253
        and len(labels) >= 2
        and labels[-1][0:1].isalpha()
        and labels[-1] not in ("localhost", "internal", "local", "lan", "home", "onion")
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
    )


class ResearchClient:
    """A client stays on its selected backend. Only successful calls enter research arms."""

    def __init__(self, db: Ledger, *, settings=None, transport=None):
        self.db = db
        self.transport = transport
        config = db.config
        self.local = local.selected(config)
        if (
            settings is None
            and config.provider == "deepseek"
            and config.model_enabled
            and not config.offline
        ):
            settings = Settings()
        self.settings = settings
        self.model = local.MODEL if self.local else getattr(settings, "deepseek_model", None)
        self.calls: list[dict] = []
        self._denied = None

    @property
    def enabled(self):
        config = self.db.config
        if not config.model_enabled:
            return False
        if self.local:
            return config.provider in ("local", "auto")
        return (
            config.provider == "deepseek"
            and not config.offline
            and isinstance(self.model, str)
            and self.model in RATES
            and getattr(self.settings, "deepseek_base_url", "").rstrip("/")
            in (_ORIGIN, _ORIGIN + "/v1")
            and bool(getattr(self.settings, "deepseek_api_key", None))
        )

    def _post(self, path: str, data: dict, *, timeout: float) -> dict:
        if (
            self.local
            or not self.enabled
            or path not in ("chat/completions", "tools/search", "tools/fetch")
        ):
            raise ModelError("未授权的模型服务端点")
        return _request(
            _ORIGIN + "/v1/" + path,
            data,
            {"Authorization": "Bearer " + self.settings.deepseek_api_key},
            self.transport,
            timeout,
        )

    def _local(self, purpose: str, qid: str | None, payload: dict, schema: dict | None) -> dict:
        config = self.db.config
        payload.pop("thinking", None)
        payload["chat_template_kwargs"] = {"enable_thinking": False}
        if schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "assessment", "strict": True, "schema": schema},
            }
        if len(dumps(payload).encode()) > 64_000:
            raise ModelError("输入超过研究上限")
        start = time.monotonic()
        cid = uid("local")
        audit = dict(sha256=local.MODEL_SHA, requested_model=local.MODEL)
        error = None
        out = None
        try:
            try:
                if self.transport is None:
                    local.ensure(config)
                headers = local.headers(config)
            except local.LowMemory:
                raise ModelError(
                    "系统内存余量不足，暂缓本机推理", code="local_low_memory"
                ) from None
            except Exception:
                raise ModelError("本地模型启动或认证失败", code="local_startup") from None
            result = _request(
                local.ENDPOINT + "/chat/completions",
                payload,
                headers,
                self.transport,
                min(260, config.job_timeout),
            )
            audit.update(_identity(result, local.MODEL))
            audit.update(_tokens(result.get("usage")))
            if audit["reported_model"] != local.MODEL:
                raise ModelError("本地模型标识不匹配", code="model_mismatch")
            out = _answer(result)
        except Exception as exc:
            error = _wire_error(exc)
        elapsed = time.monotonic() - start
        audit["elapsed_ms"] = round(elapsed * 1000)
        with self.db.tx(write=True) as t:
            t.insert(
                "local_calls",
                id=cid,
                question_id=qid,
                purpose=purpose,
                model=local.MODEL,
                request_json=dumps(payload),
                response_json=dumps({"error": error.code} if error else out),
                usage_json=dumps(audit),
                created_at=self.db.now(),
            )
        if error:
            raise error from None
        self.calls.append(
            dict(
                id=cid,
                purpose=purpose,
                model=local.MODEL,
                sha256=local.MODEL_SHA,
                micro=0,
                usage=audit,
                elapsed=elapsed,
            )
        )
        return out

    def _paid(self, purpose, qid, model, path, data, amount, priority) -> dict:
        operation = uid("operation")
        expense_ids = []
        held = 0
        web = path != "chat/completions"
        request = {"sha256": sha(dumps(data).encode())} if web else data
        deadline = time.monotonic() + min(self.db.config.http_timeout, self.db.config.job_timeout)
        for attempt in (1, 2):
            if self._denied:
                raise ModelError("服务商已拒绝请求，停止本次研究的付费调用", code=self._denied)
            if time.monotonic() >= deadline:
                raise ModelError("模型请求超时", code="timeout")
            if not self.enabled or self.local or (web and not self.db.config.search_enabled):
                raise ModelError("外部调用未授权")
            rid = reserve(
                self.db, amount, purpose, model, qid, priority=priority, deadline=deadline
            )
            expense_ids.append(rid)
            start = time.monotonic()
            audit = dict(
                operation_id=operation, attempt=attempt, requested_model=model, rate_card=_RATE_CARD
            )
            if web:
                audit["call_rate_micro"] = WEB_CALL
            else:
                audit.update(
                    catalog_version=_CATALOG[model],
                    input_rate=RATES[model][0],
                    output_rate=RATES[model][1],
                )
            status, cost, out, error = "unknown", amount, None, None
            try:
                if start >= deadline:
                    raise TimeoutError
                result = self._post(path, data, timeout=deadline - start)
                if not isinstance(result, dict):
                    raise ValueError
                if web:
                    cost = _web_charge(result, purpose)
                    status = "invalid"
                    audit.update(
                        has_content=bool(cost), response_sha256=sha(dumps(result).encode())
                    )
                    if _market(dumps(result)):
                        raise ModelError("检索结果含市场线索", code="market_output")
                    out = result
                else:
                    cost, reason = _chat_charge(result, model, amount, data["max_tokens"], audit)
                    if reason:
                        raise ModelError("模型、用量或计费信息不可信", code=reason)
                    status = "invalid"
                    out = _answer(result)
                if time.monotonic() >= deadline:
                    raise TimeoutError
                status = "metered"
            except Exception as exc:
                error = _wire_error(exc)
                error.expense_id = rid
                audit["error"] = error.code
                if error.code in ("http_401", "http_402", "http_403"):
                    self._denied = error.code
            elapsed = time.monotonic() - start
            audit["elapsed_ms"] = round(elapsed * 1000)
            response = (
                {"error": error.code}
                if error
                else ({"sha256": audit["response_sha256"]} if web else out)
            )
            settle(
                self.db,
                rid,
                cost,
                status,
                audit,
                request=request,
                response=response,
                model=audit.get("reported_model") or model,
            )
            if cost > amount:
                raise BudgetExceeded("提供商超出预留计费范围")
            if error:
                # Never replay a possibly delivered POST. Each connect retry needs a new grant.
                if (
                    error.code == "connect_failed"
                    and attempt == 1
                    and time.monotonic() + 0.25 < deadline
                ):
                    held += cost
                    time.sleep(0.25)
                    continue
                raise error from None
            self.calls.append(
                dict(
                    id=rid if web else key("call", rid),
                    purpose=purpose,
                    model=model,
                    expense_id=rid,
                    expense_ids=expense_ids,
                    micro=cost + held,
                    attempt_micro=cost,
                    uncertain_micro=held,
                    elapsed=elapsed,
                    **audit,
                )
            )
            return out

    def ask(
        self,
        purpose: str,
        system: str,
        context: dict,
        *,
        qid=None,
        model=None,
        max_tokens=1300,
        priority=False,
        schema=None,
    ) -> dict:
        chosen = self.model if model is None else model
        if not self.enabled or not isinstance(chosen, str):
            raise ModelError("未配置或未启用该模型")
        if self.local:
            if chosen != local.MODEL:
                raise ModelError("本地模式不允许切换到外部模型")
        elif (
            chosen not in RATES
            or self.db.config.offline
            or chosen not in (self.model, self.db.config.independent_model)
        ):
            raise ModelError("未授权的模型")
        if type(max_tokens) is not int or not 1 <= max_tokens <= 4096:
            raise ValueError("invalid output budget")
        user = dumps(context)
        if (
            _market(system.replace(_POLICY, ""))
            or _market(user)
            or schema is not None
            and _market(dumps(schema))
        ):
            raise ModelError("输入含潜在报价线索，隔离此次研究")
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        payload = {
            "model": chosen,
            "messages": messages,
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        if self.local:
            return self._local(purpose, qid, payload, schema)
        encoded = len(dumps(payload).encode())
        if encoded > 64_000:
            raise ModelError("输入超过研究上限")
        # Bound byte-level input and separately reserve message framing and all output.
        i_rate, o_rate = RATES[chosen]
        amount = (encoded + 1024) * i_rate + max_tokens * o_rate
        return self._paid(purpose, qid, chosen, "chat/completions", payload, amount, priority)

    def web(
        self, *, query: str | None = None, url: str | None = None, qid=None, count=4, priority=False
    ) -> dict:
        if self.local or not self.enabled or not self.db.config.search_enabled:
            raise ModelError("外部检索未启用")
        if (query is None) == (url is None):
            raise ModelError("检索输入不合规")
        if query is not None:
            if (
                not isinstance(query, str)
                or not query.strip()
                or _market(query)
                or type(count) is not int
            ):
                raise ModelError("检索输入不合规")
            purpose = "search"
            args = {
                "query": query.strip()[:180],
                "count": min(8, max(1, count)),
                "need_content": False,
            }
        else:
            try:
                safe = clean_url(url)
                parts = urlsplit(url)
                if (
                    len(safe) > 8192
                    or parts.scheme != "https"
                    or parts.port not in (None, 443)
                    or parts.query
                    or parts.fragment
                    or _market(url)
                    or not _public_host(parts.hostname)
                ):
                    raise ValueError
            except ValueError:
                raise ModelError("只可阅读公开且不含参数的 HTTPS 页面") from None
            purpose, args = "fetch", {"url": safe}
        return self._paid(
            purpose, qid, "deepseek-" + purpose, "tools/" + purpose, args, WEB_CALL, priority
        )
