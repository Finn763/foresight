"""Research-only public quotes. The sole live entry point requires an existing sealed batch."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Context, Decimal, localcontext
from email.utils import parsedate_to_datetime

import httpx
from httpx import HTTPError

from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .engines import blend
from .events import question, signal
from .evidence import EvidenceStore, Source
from .forecasting import _check_open, record_forecast
from .rules import Rule
from .sources import FRED, NY, DataError, RateLimited, retry_after

KALSHI = "https://external-api.kalshi.com/trade-api/v2/markets/"
MAX_SKEW = timedelta(minutes=5)
MAX_AGE = timedelta(seconds=90)
_CHANGES = {
    "CPI_MOM": ("KXCPI", "CPIAUCSL", "%", 1, "美国季调 CPI-U 环比"),
    "PAYEMS_CHANGE": ("KXPAYROLLS", "PAYEMS", "人", 0, "美国季调非农就业月增减"),
}
_NOTE = "按正常发布的首发口径作条件性比较。缺报时交易所另有处理，不能替代独立核验或年度市场检验。"

# Only these diagnostics may cross the market boundary, including on a retry.
_REASONS = {
    "not_listed": "未挂牌这一参考月、阈值和方向的合约",
    "ticker": "合约编号不匹配",
    "event_ticker": "事件编号不匹配",
    "market_type": "合约不是二元市场",
    "status": "合约不在交易状态",
    "result": "合约已有结果或结果字段无效",
    "strike_type": "合约方向不是严格大于",
    "floor_strike": "合约阈值与登记判据不匹配",
    "cap_strike": "合约另有上界",
    "is_provisional": "合约为暂定状态或标记无效",
    "open_time": "开市时间无效或尚未开市",
    "close_time": "闭市时间无效、已过或不符合登记的发布时间",
    "rules_primary": "主结算条款与登记的指标、月份或判定条件不一致",
    "rules_secondary": "补充结算条款与登记的首发口径或发布安排不一致",
    "price_format": "缺少可核查的双边十进制定点报价",
    "price_range": "双边报价超出有效范围",
    "crossed_book": "双边报价倒挂",
    "spread": "双边价差超过登记上限",
}


class NoComparison(DataError):
    """A missing or inapplicable counterpart cannot be recovered by looking up a later price."""

    code: str | None = None


def _mismatch(code: str) -> NoComparison:
    exc = NoComparison(f"{_REASONS[code]}（{code}）")
    exc.code = code
    return exc


def contract(rule: Rule) -> str | None:
    if rule.metric in _CHANGES:
        series, base, unit, precision, subject = _CHANGES[rule.metric]
        target = date.fromisoformat(rule.period) if rule.period else None
        if (
            rule.measurement != "first_release"
            or rule.revision_policy != "first_release"
            or rule.operator != "gt"
            or rule.region != "US"
            or target is None
            or target.day != 1
            or rule.unit != unit
            or rule.precision != precision
            or rule.subject != subject
            or rule.threshold is None
            or rule.threshold < 0
            or rule.timezone != "America/New_York"
            or rule.source != f"{FRED}?series_id={base}&output_type=2"
            or rule.window_start.astimezone(NY).date() != target
            or rule.window_end.astimezone(NY).strftime("%H%M%S%f") != "083000000000"
        ):
            return None
        month = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[target.month - 1]
        return f"{series}-{target.year % 100:02d}{month}-T{rule.threshold:.{precision}f}"
    if (
        rule.metric == "UNRATE"
        and rule.measurement == "first_release"
        and rule.operator == "gt"
        and rule.region == "US"
        and rule.period
        and rule.unit == "%"
        and rule.precision == 1
        and rule.source
        == "https://api.stlouisfed.org/fred/series/observations?series_id=UNRATE&output_type=4"
    ):
        target = date.fromisoformat(rule.period)
        month = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()[target.month - 1]
        return f"KXU3-{target.year % 100:02d}{month}-T{rule.threshold:.1f}"
    return None


def _change_terms(rule: Rule, primary: str, secondary: str, month: str, close) -> None:
    """Only the named signed monthly change. Reject annual, core, ranges and substitutions."""
    if close != rule.window_end - timedelta(minutes=1):
        raise _mismatch("close_time")
    if rule.metric == "PAYEMS_CHANGE":
        expected = (
            f"if the increase in total non-farm payroll employment is above {rule.threshold:.0f} "
            "as reported by the bureau of labor statistics monthly employment situation report "
            f"for the month of {month}, then the market resolves to yes."
        )
        if primary.replace("nonfarm", "non-farm") != expected:
            raise _mismatch("rules_primary")
        if secondary != "the market closes at 8:29 am et on the expected date of the data release.":
            raise _mismatch("rules_secondary")
        return
    expected = (
        f"if the consumer price index (cpi) increases by more than {rule.threshold:.1f}% "
        f"(single-decimal) in {month}, then the market resolves to yes."
    )
    if primary != expected:
        raise _mismatch("rules_primary")
    at = close.astimezone(NY)
    name = "january february march april may june july august september october november december".split()[
        at.month - 1
    ]
    head = (
        "the market will always close at 8:29 am et on the scheduled day of the data release "
        f"({name} {at.day}, {at.year}). please note: the expiration value is the single-decimal value published at the source agency."
    )
    exception = (
        " in the case of a delay in data caused by a federal government shutdown impacting "
        "the reliability of the source agency, the market’s latest expiration date will be extended to "
        "the sooner of the release of the underlying or six months after the end of the government shutdown."
    )
    if secondary.replace("market's", "market’s") not in (head, head + exception):
        raise _mismatch("rules_secondary")


def _unrate_target(rule: Rule) -> bool:
    """Extra identity checks for an observation, independent of the registered denominator."""
    start = rule.window_start.astimezone(NY)
    return (
        rule.subject in ("美国季调失业率 U-3", "失业率")
        and rule.timezone == "America/New_York"
        and rule.revision_policy == "first_release"
        and start.day == 1
        and start.date().isoformat() == rule.period
        and start.strftime("%H%M%S%f") == "000000000000"
        and rule.window_end.astimezone(NY).strftime("%H%M%S%f") == "083000000000"
        and rule.threshold is not None
        and 0 <= rule.threshold <= 100
    )


def _unrate_terms(rule: Rule, primary: str, secondary: str, month: str, close) -> None:
    if not _unrate_target(rule):
        raise NoComparison("登记的统计窗口或指标身份不符合失业率对照条件")
    threshold = f"{rule.threshold:.1f}%"
    indicator = "seasonally adjusted unemployment rate (u-3)"
    bureau = "bureau of labor statistics"
    expected = (
        f"if the {indicator} reported by the {bureau} in the employment situation report "
        f"is above {threshold} in {month}, then the market resolves to yes."
    )
    terms = (
        'use the "unemployment rate" row in summary table a ("household data, seasonally adjusted") '
        "for the reference month. use the percentage as published to one decimal place "
        "in the first official, non-preliminary release."
    )
    if primary == expected:
        if close != rule.window_end - timedelta(minutes=1):
            raise _mismatch("close_time")
        if secondary.replace("“", '"').replace("”", '"') != terms:
            raise _mismatch("rules_secondary")
        return
    # Short direct statements are accepted only as complete sentences, never as substrings.
    if primary not in {
        f"{indicator} for {month} above {threshold} according to the {bureau}.",
        f"if the {indicator} for {month} is above {threshold} according to the {bureau}.",
    }:
        raise _mismatch("rules_primary")
    if close != rule.window_end:
        raise _mismatch("close_time")
    if secondary != "first official release, rounded to one decimal.":
        raise _mismatch("rules_secondary")


def parse(rule: Rule, m: dict, now):
    try:
        with localcontext(Context(prec=40)):
            return _parse(rule, m, now)
    except (KeyError, AttributeError, TypeError, ValueError, ArithmeticError, OverflowError) as exc:
        if isinstance(exc, DataError):
            raise
        raise DataError("市场合约字段、时间或数值无效") from None


def _market_time(m: dict, field: str):
    try:
        return instant(m.get(field))
    except (ValueError, AttributeError, TypeError, OverflowError):
        pass
    raise _mismatch(field)


def _parse(rule: Rule, m: dict, now):
    ticker = contract(rule)
    if not ticker:
        raise DataError("无匹配的市场合约")
    for field, expected in (
        ("ticker", ticker),
        ("event_ticker", ticker.split("-T")[0]),
        ("market_type", "binary"),
        ("status", "active"),
        ("strike_type", "greater"),
    ):
        if m.get(field) != expected:
            raise _mismatch(field)
    if m.get("result") not in ("", None):
        raise _mismatch("result")
    if m.get("is_provisional") is not None and m["is_provisional"] is not False:
        raise _mismatch("is_provisional")
    if m.get("cap_strike") is not None:
        raise _mismatch("cap_strike")
    try:
        strike = Decimal(str(m.get("floor_strike")))
    except ArithmeticError:
        raise _mismatch("floor_strike") from None
    if not strike.is_finite() or strike != rule.threshold:
        raise _mismatch("floor_strike")
    if not _market_time(m, "open_time") < now:
        raise _mismatch("open_time")
    close = _market_time(m, "close_time")
    if not now < close or abs(close - rule.window_end) > timedelta(minutes=2):
        raise _mismatch("close_time")
    period = date.fromisoformat(rule.period)
    month = "january february march april may june july august september october november december".split()[
        period.month - 1
    ]
    primary, secondary = m.get("rules_primary"), m.get("rules_secondary")
    if not isinstance(primary, str):
        raise _mismatch("rules_primary")
    if not isinstance(secondary, str):
        raise _mismatch("rules_secondary")
    terms = _change_terms if rule.metric in _CHANGES else _unrate_terms
    terms(
        rule,
        " ".join(primary.lower().split()),
        " ".join(secondary.lower().split()),
        f"{month} {period.year}",
        close,
    )
    amounts = [str(m.get(k)) for k in ("yes_bid_dollars", "yes_ask_dollars")]
    if not all(re.fullmatch(r"0\.[0-9]{1,12}", v) for v in amounts):
        raise _mismatch("price_format")
    bid, ask = map(Decimal, amounts)
    if not (bid.is_finite() and ask.is_finite() and 0 < bid < 1 and 0 < ask < 1):
        raise _mismatch("price_range")
    if bid > ask:
        raise _mismatch("crossed_book")
    if ask - bid > Decimal("0.12"):
        raise _mismatch("spread")
    return float(bid), float(ask), float((bid + ask) / 2)


class _QuoteWrite:
    """Let EvidenceStore share the transaction deciding the winner for this freeze."""

    def __init__(self, db: Ledger, t: Tx):
        self.home, self.now, self._tx = db.home, db.now, t

    def tx(self, *, write: bool):
        return nullcontext(self._tx)


def _rejection_code(t: Tx, freeze_id: str) -> str | None:
    """Verify the receipt and return only its allowlisted diagnostic code."""
    row = t.one(
        "SELECT detail,created_at FROM artifacts WHERE id=? AND kind='quote_attempt'",
        [key("quote_attempt", freeze_id)],
    )
    if not row:
        return None
    try:
        data = json.loads(row["detail"])
        eid = data.pop("evidence_id")
        checked = data.pop("check_id")
        if not isinstance(eid, str) or not isinstance(data["fetched_at"], str):
            raise InvalidLedger("无效的市场检查回执")
        receipt = t.one(
            """SELECT e.url,e.version,e.fetched_at,e.metadata,e.title,e.summary,e.source,
                      e.published_at,e.available_at,e.digest,e.retention,c.id AS check_id,c.snapshot,
                      c.source_date,z.question_id,z.frozen_at,q.rule_hash,q.rule_json,q.deadline
               FROM evidence e JOIN checks c ON c.evidence_id=e.id
               JOIN freezes z ON z.id=? JOIN questions q ON q.id=z.question_id
               WHERE e.id=? AND c.checked_at=? AND e.isolation='quote' AND e.trust='market'""",
            [freeze_id, eid, data["fetched_at"]],
        )
        if not receipt:
            raise InvalidLedger("缺少报价尝试对应的隔离证据或检查回执")
        meta = json.loads(receipt["metadata"])
        code = data["reason_code"]
        observed = data["observed_at"]
        attributes = {k: receipt[k] for k in ("title", "summary", "url", "source", "published_at")}
        attributes.update(
            metadata={
                k: v for k, v in meta.items() if k not in ("previous_projection", "signature")
            },
            cites=[],
        )
        signature = sha(
            dumps([attributes, receipt["digest"], "market", "summary", "quote"]).encode()
        )
        if (
            data["freeze_id"] == freeze_id
            and data["status"] == "unmatched"
            and data["monitor"] is False
            and code in _REASONS
            and data["reason"] == str(_mismatch(code))
            and data["http_status"] == (404 if code == "not_listed" else 200)
            and data["rule_hash"] == sha(receipt["rule_json"].encode())
            and data["contract"] == contract(Rule.model_validate_json(receipt["rule_json"]))
            and all(
                data[k] == receipt[k]
                for k in ("question_id", "rule_hash", "frozen_at", "fetched_at")
            )
            and data["frozen_at"] < data["started_at"] <= data["fetched_at"]
            and data["fetched_at"] <= row["created_at"] < receipt["deadline"]
            and instant(row["created_at"]) - instant(data["frozen_at"]) <= MAX_SKEW
            and observed == receipt["source_date"]
            and (
                (observed is None and code == "not_listed")
                or timedelta(0) <= instant(data["fetched_at"]) - instant(observed) <= MAX_AGE
            )
            and receipt["url"] == KALSHI + data["contract"]
            and receipt["title"] == data["contract"]
            and receipt["source"] == "Kalshi"
            and receipt["retention"] == "summary"
            and receipt["available_at"] == receipt["fetched_at"]
            and receipt["published_at"] is None
            and receipt["summary"] == f"{data['contract']} · {data['reason']}"
            and receipt["digest"] == sha(receipt["summary"].encode())
            and meta["attempt"] == data
            and receipt["snapshot"] == meta["signature"] == signature
            and eid == key("src", receipt["url"], receipt["version"], receipt["snapshot"])
            and checked == receipt["check_id"] == key("check", eid, data["fetched_at"])
        ):
            return code
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        pass
    raise InvalidLedger("报价尝试与冻结记录或隔离证据回执不一致")


def verify_attempts(t: Tx) -> int:
    """Bind all post-freeze refusals to their original group during audit or restore."""
    count = 0
    for row in t.stream("SELECT id,detail FROM artifacts WHERE kind='quote_attempt'"):
        try:
            fid = json.loads(row["detail"])["freeze_id"]
            if (
                not isinstance(fid, str)
                or row["id"] != key("quote_attempt", fid)
                or not _rejection_code(t, fid)
                or t.scalar("SELECT 1 FROM quotes WHERE freeze_id=?", [fid])
                or t.scalar(
                    "SELECT 1 FROM forecasts WHERE freeze_id=? AND arm IN ('market','blend')", [fid]
                )
                or not t.scalar(
                    "SELECT 1 FROM forecasts WHERE freeze_id=? AND arm='official' AND strict_blind=1",
                    [fid],
                )
            ):
                raise InvalidLedger("报价拒绝与冻结身份或配对状态冲突")
        except (ValueError, KeyError, TypeError, RecursionError):
            raise InvalidLedger("无效的报价拒绝回执") from None
        count += 1
    return count


def unmatched(t: Tx, freeze_id: str, stamp: str) -> dict | None:
    """Owner-facing diagnostics. Never forward a book, a raw error or prices to research."""
    row = t.one(
        "SELECT detail,created_at FROM artifacts WHERE id=? AND kind='quote_attempt' AND created_at<=?",
        [key("quote_attempt", freeze_id), stamp],
    )
    if row:
        code = _rejection_code(t, freeze_id)
        return dict(
            at=row["created_at"],
            reason_code=code,
            reason=_REASONS[code],
            evidence_id=json.loads(row["detail"])["evidence_id"],
        )
    old = t.one(
        """SELECT updated_at FROM jobs WHERE kind='quote' AND status='skipped'
           AND payload=? AND updated_at<=? ORDER BY updated_at,id LIMIT 1""",
        [dumps({"freeze_id": freeze_id}), stamp],
    )
    if old:
        return dict(
            at=old["updated_at"],
            reason_code="unmatched",
            reason="原报价任务已跳过，缺少可逐项复核的市场回执",
            evidence_id=None,
        )
    return None


def committed_attempt(t: Tx, freeze_id: str) -> dict | None:
    """Recover a rejected pair after a lost acknowledgement, without forwarding stored text."""
    code = _rejection_code(t, freeze_id)
    if not code:
        return None
    return dict(
        skipped=True,
        status="unmatched",
        reason=str(_mismatch(code)),
        freeze_id=freeze_id,
        reused=True,
    )


def _terminal(t: Tx, freeze_id: str) -> dict | None:
    """Read before I/O and again under the ledger's writer lock. Success predates this feature."""
    prior = t.one("SELECT id,contract FROM quotes WHERE freeze_id=?", [freeze_id])
    if prior:
        return dict(**prior, status="matched", reused=True)
    if code := _rejection_code(t, freeze_id):
        raise _mismatch(code)
    # Older jobs have no trustworthy response snapshot. Never invent one or replay their text.
    if t.scalar(
        """SELECT 1 FROM jobs WHERE kind='quote' AND status='skipped'
           AND (id=? OR payload=?) LIMIT 1""",
        [key("job", "quote", freeze_id), dumps({"freeze_id": freeze_id})],
    ):
        raise NoComparison("该冻结的历史报价任务已跳过，不得重采")
    return None


def _response(r, fetched):
    headers = getattr(r, "headers", {})
    until = retry_after(headers, r.status_code, fetched)
    if until is not None:
        raise RateLimited("external-api.kalshi.com", until)
    if r.status_code not in (200, 404):
        raise DataError(f"Kalshi HTTP {r.status_code}")
    # An HTTP Date is a server clock, never a last-tick timestamp. A 404 is final
    # even without a usable Date. In that case attest only the local receipt.
    try:
        server = instant(parsedate_to_datetime(headers["date"]))
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        server = None
    if server is None or not timedelta(0) <= fetched - server <= MAX_AGE:
        if r.status_code == 404:
            return None, None
        raise DataError("missing or stale response time or clock skew")
    if r.status_code == 404:
        return server, None
    try:
        m = r.json()["market"]
    except (KeyError, TypeError, ValueError, RecursionError):
        raise DataError("市场响应缺少有效合约对象") from None
    if not isinstance(m, dict):
        raise DataError("市场响应缺少有效合约对象")
    return server, m


def observe(db: Ledger, freeze_id: str, *, transport=None, monitor=False, lease=None) -> dict:
    from .backup import _commitments

    with db.tx() as t:
        if lease:
            lease(t)
        batch = t.one("SELECT * FROM freezes WHERE id=?", [freeze_id])
        if not batch or sha(batch["manifest"].encode()) != batch["digest"]:
            raise InvalidLedger("报价读取前必须先有独立预测承诺")
        official = t.one(
            f"SELECT * FROM forecasts WHERE freeze_id=? AND arm='official' AND {t.eligible('forecasts.freeze_id', strict=True)}",
            [freeze_id],
        )
        if not official or not official["strict_blind"]:
            return {"status": "ineligible", "reason": "没有合格的独立预测"}
        _commitments(t, freeze_id=freeze_id)
        sealed = json.loads(batch["manifest"])
        if (
            sealed["arms"]["official"]["probability"] != official["probability"]
            or batch["question_id"] != official["question_id"]
        ):
            raise InvalidLedger("独立预测与冻结记录不匹配")
        if not monitor and (prior := _terminal(t, freeze_id)):
            return prior
    qid = batch["question_id"]
    q, rule, _ = question(db, qid)
    ticker = contract(rule)
    if not ticker:
        return {"status": "not_applicable"}
    if rule.metric == "UNRATE" and not _unrate_target(rule):
        raise NoComparison("登记的统计窗口或指标身份不符合失业率对照条件")
    if sealed["rule_hash"] != q["rule_hash"]:
        raise InvalidLedger("contract mismatch")
    start = db.clock()
    frozen = instant(batch["frozen_at"])
    if (
        start <= frozen
        or iso(start) >= q["deadline"]
        or (not monitor and start - frozen > MAX_SKEW)
    ):
        raise NoComparison("没有可用的同期报价窗口，不追补历史")
    if db.config.offline:
        raise ConnectionError("offline mode")
    url = KALSHI + ticker
    try:
        with httpx.Client(
            transport=transport,
            timeout=db.config.http_timeout,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            r = client.get(url, headers={"Cache-Control": "no-cache"})
    except (HTTPError, OSError):
        raise ConnectionError("市场请求失败") from None
    fetched = db.clock()
    if lease:
        with db.tx() as t:
            lease(t)
    if fetched < start or (not monitor and fetched - frozen > MAX_SKEW):
        raise DataError("stale response or clock skew")
    server, m = _response(r, fetched)
    rejection = None
    try:
        if m is None:
            raise _mismatch("not_listed")
        prices = parse(rule, m, fetched)
    except NoComparison as exc:
        if monitor or not exc.code:
            raise
        rejection = _mismatch(exc.code)
        attempt = dict(
            status="unmatched",
            monitor=False,
            freeze_id=freeze_id,
            question_id=qid,
            rule_hash=q["rule_hash"],
            contract=ticker,
            frozen_at=batch["frozen_at"],
            started_at=iso(start),
            fetched_at=iso(fetched),
            observed_at=iso(server) if server else None,
            http_status=r.status_code,
            reason_code=exc.code,
            reason=str(rejection),
        )
        source = Source(
            url=url,
            title=ticker,
            summary=f"{ticker} · {rejection}",
            source="Kalshi",
            fetched_at=fetched,
            source_date=server,
            trust="market",
            retention="summary",
            metadata={
                "attempt": attempt,
                "time_basis": "HTTP Date" if server else "local receipt only",
                "response_sha256": sha(r.content) if hasattr(r, "content") else None,
            },
        )
    else:
        source = _accepted_source(url, ticker, rule, m, prices, fetched, server)

    with db.tx(write=True) as t:
        if lease:
            lease(t)
        if not t.scalar(
            f"SELECT id FROM freezes WHERE id=? AND {t.eligible('freezes.id', strict=True)}",
            [freeze_id],
        ):
            return {"status": "ineligible", "reason": "独立预测已被隔离"}
        if not monitor and (prior := _terminal(t, freeze_id)):
            return prior
        doc = EvidenceStore(_QuoteWrite(db, t)).collect(source, quote=True, lease=lease)
        stamp = db.now()
        _check_open(t, q, stamp)
        if instant(stamp) < fetched:
            raise DataError("stale response or clock skew")
        if not monitor and instant(stamp) - frozen > MAX_SKEW:
            raise NoComparison("quote arrived after matching window")
        if rejection:
            t.insert(
                "artifacts",
                id=key("quote_attempt", freeze_id),
                kind="quote_attempt",
                detail=dumps(
                    {
                        **attempt,
                        "evidence_id": doc["id"],
                        "check_id": key("check", doc["id"], iso(fetched)),
                    }
                ),
                created_at=stamp,
            )
        else:
            result = _publish(t, q, batch, official, source, doc, stamp, prices, monitor)
        if lease:
            lease(t)
    # Raising inside the transaction would roll back the rejection and permit a later sample.
    if rejection:
        raise rejection
    return result


def _accepted_source(url, ticker, rule, m, prices, fetched, server):
    bid, ask, p = prices
    public = {
        k: m.get(k)
        for k in (
            "ticker",
            "event_ticker",
            "floor_strike",
            "cap_strike",
            "strike_type",
            "rules_primary",
            "rules_secondary",
            "status",
            "is_provisional",
            "result",
            "yes_bid_dollars",
            "yes_ask_dollars",
            "open_time",
            "close_time",
            "market_type",
        )
    }
    return Source(
        url=url,
        title=ticker,
        summary=f"公开双边报价 {bid} / {ask}，中点 {p}",
        source="Kalshi",
        fetched_at=fetched,
        source_date=server,
        trust="market",
        retention="facts",
        metadata={
            "time_basis": "HTTP Date",
            "at": iso(server),
            "basis": "normal_release_only" if rule.metric in _CHANGES else "first_release",
        },
        content=dumps(public),
    )


def _publish(t, q, batch, official, source, doc, stamp, prices, monitor):
    freeze_id, qid = batch["id"], q["id"]
    frozen = instant(batch["frozen_at"])
    ticker, server, fetched = source.title, source.source_date, source.fetched_at
    bid, ask, p = prices
    last = t.one(
        "SELECT * FROM market_checks WHERE question_id=? ORDER BY created_at DESC LIMIT 1",
        [qid],
    )
    t.insert(
        "market_checks",
        id=key("mc", qid, doc["id"]),
        ignore=True,
        question_id=qid,
        evidence_id=doc["id"],
        price=p,
        observed_at=iso(server),
        created_at=stamp,
    )
    if monitor:
        reference = t.one(
            f"""SELECT m.* FROM quotes m JOIN freezes z ON m.freeze_id=z.id
                          WHERE z.question_id=? AND {t.eligible("z.id", strict=True)} ORDER BY m.fetched_at DESC LIMIT 1""",
            [qid],
        )
        anchor = (
            (reference["bid"] + reference["ask"]) / 2 if reference else last["price"] if last else p
        )
        moved = abs(p - anchor) >= 0.08
        if moved:
            # No quote value in the research request. Such updates never enter strict trials.
            signal(
                t,
                stamp,
                q["event_id"],
                "外部信号变化",
                doc["id"],
                unique=key("move", qid, freeze_id),
            )
        return {"status": "observed", "triggered": moved}
    mid = key("quote", freeze_id)
    if not t.insert(
        "quotes",
        id=mid,
        ignore=True,
        freeze_id=freeze_id,
        provider="Kalshi",
        contract=ticker,
        bid=bid,
        ask=ask,
        observed_at=iso(server),
        fetched_at=iso(fetched),
        evidence_id=doc["id"],
    ):
        return {"status": "matched", "contract": ticker, "id": mid, "reused": True}
    pooled = blend(
        official["probability"],
        p,
        frozen_at=frozen,
        market_read_at=fetched,
        market_as_of=server,
        max_quote_age=MAX_AGE,
        event_id=q["event_id"],
    )
    quote = dict(
        method="kalshi-mid",
        version="1",
        probability=p,
        parameters={"bid": bid, "ask": ask, "quote": mid, "market_at": iso(server)},
        rationale="与冻结规则匹配的公开双边报价中点，仅作比较。",
    )
    if source.metadata["basis"] == "normal_release_only":
        for data in (quote, pooled):
            data["parameters"]["comparison_basis"] = "normal_release_only"
            data["rationale"] += " " + _NOTE
    for arm, data in (("market", quote), ("blend", pooled)):
        record_forecast(
            t,
            freeze_id=freeze_id,
            qid=qid,
            arm=arm,
            data=data,
            stamp=stamp,
            cutoff=official["cutoff"],
            blind=False,
            cost=official["cost_micro"] if arm == "blend" else 0,
        )
    return dict(
        status="matched",
        contract=ticker,
        market=p,
        blend=pooled["probability"],
        id=mid,
        as_of=iso(server),
        fetched_at=iso(fetched),
    )
