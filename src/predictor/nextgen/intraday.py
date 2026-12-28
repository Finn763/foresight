"""A completed trading hour can veto further daily touch forecasts.

Hourly observations never certify a daily result, move its disclosure clock,
or support a negative label. Only completed Coinbase candles are eligible.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl

from . import polls
from .common import dumps, instant, iso, sha
from .db import InvalidLedger, Ledger, Tx
from .evidence import EvidenceStore
from .rules import Rule, _candle_step
from .sources import DataError, Feeds

HOUR = timedelta(hours=1)
DAY = 24 * HOUR
KIND = "coinbase_closed_hour_v1"


@dataclass(frozen=True)
class Witness:
    doc: dict
    checked_at: str
    bars: list[dict]

    def hit(self, rule: Rule) -> dict | None:
        return next(
            (
                b
                for b in self.bars
                if rule.window_start < instant(b["at"]) <= rule.window_end and rule.touches(b)
            ),
            None,
        )


def applies(rule: Rule, adapter: str) -> bool:
    return (
        rule.measurement == "touch"
        and _candle_step(rule) == DAY
        and rule.revision_policy == "final"
        and adapter == f"price:{rule.subject}:86400"
    )


def _valid(ok) -> None:
    if not ok:
        raise InvalidLedger("小时观测的原始行情、来源或时间回执不匹配")


def _ohlc(bar: dict) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    try:
        _valid(all(isinstance(bar[k], str) for k in ("low", "high", "open", "value", "volume")))
        low, high, opening, close, volume = (
            Decimal(bar[k]) for k in ("low", "high", "open", "value", "volume")
        )
        _valid(
            all(p.is_finite() for p in (low, high, opening, close, volume))
            and 0 < low <= min(opening, close) <= max(opening, close) <= high
            and volume > 0
        )
        return low, high, opening, close
    except (KeyError, InvalidOperation, ValueError, TypeError) as exc:
        raise InvalidLedger("小时观测缺失有效的成交或价格范围") from exc


def _clock(source: str | None, checked: str) -> bool:
    return bool(
        source
        and -timedelta(seconds=2) <= instant(checked) - instant(source) <= timedelta(seconds=120)
    )


def _read(db: Ledger, t: Tx, rule: Rule, eid: str, checked: str) -> Witness:
    doc, check = polls.source_receipt(t, eid, checked)
    source = check["source_date"]
    url, _, query = doc["url"].partition("?")
    params = parse_qsl(query, keep_blank_values=True)
    _valid(
        check["checked_at"] == checked
        and _clock(source, checked)
        and url == rule.source
        and params[:1] == [("granularity", "3600")]
        and doc["source"] == "api.exchange.coinbase.com"
        and doc["title"] == f"Coinbase · {rule.subject} · 3600 秒 K 线"
        and doc["available_at"] == doc["fetched_at"]
        and doc["published_at"] <= min(doc["fetched_at"], source)
    )
    attrs = {k: doc[k] for k in ("source", "url", "title", "summary", "published_at")}
    attrs.update(metadata={"parser": "facts-v1"}, cites=[])
    signature = sha(dumps([attrs, doc["digest"], "official", "facts", "structured"]).encode())
    _valid(signature == check["snapshot"])
    bars = json.loads(EvidenceStore(db).body(doc))
    _valid(isinstance(bars, list) and bars)
    last = instant(doc["published_at"])
    _valid(last.minute == last.second == last.microsecond == 0)
    if len(params) > 1:
        # Feeds.coinbase uses an explicit 295-hour request for an anchored
        # history. This is the same market, even if requested by a different study.
        _valid([k for k, _ in params] == ["granularity", "start", "end"])
        start, end = instant(params[1][1]), instant(params[2][1])
        # Coinbase may prepend older candles to the requested range. Include
        # only trades inside the frozen observation window when evaluating it.
        _valid(end - start == 295 * HOUR and last <= end)
    for i, bar in enumerate(reversed(bars)):
        _valid(bar["at"] == iso(last - i * HOUR))
        _ohlc(bar)
    return Witness(doc, checked, bars)


def _receipts(t: Tx, rule: Rule, stamp: str):
    return t.all(
        """SELECT e.id,c.checked_at,c.source_date FROM evidence e
           JOIN checks c ON c.evidence_id=e.id
           WHERE (e.url=? OR e.url LIKE ?) AND e.title=? AND e.source='api.exchange.coinbase.com'
             AND e.trust='official' AND e.isolation='structured' AND e.retention='facts'
             AND e.published_at>? AND c.checked_at<=? AND c.checked_at<?
           ORDER BY c.checked_at DESC,e.id""",
        [
            rule.source + "?granularity=3600",
            rule.source + "?granularity=3600&start=%&end=%",
            f"Coinbase · {rule.subject} · 3600 秒 K 线",
            iso(rule.window_start),
            stamp,
            iso(rule.window_end),
        ],
    )


def recorded(db: Ledger, t: Tx, rule: Rule, stamp: str):
    """Keep positive history even when a newer suffix no longer contains the hour."""
    seen = set()
    for ref in _receipts(t, rule, stamp):
        if ref["id"] in seen or not _clock(ref["source_date"], ref["checked_at"]):
            continue
        seen.add(ref["id"])
        yield _read(db, t, rule, ref["id"], ref["checked_at"])


def monitor(db: Ledger, q: dict, rule: Rule, feeds: Feeds) -> Witness | None:
    """Inspect retained hours first, then collect once per newly completed hour."""
    now = db.clock()
    if not applies(rule, q["adapter"]) or not rule.window_start + HOUR <= now < rule.window_end:
        return None
    through = iso(now.replace(minute=0, second=0, microsecond=0))
    current = False
    with db.tx() as t:
        for prior in recorded(db, t, rule, iso(now)):
            if prior.hit(rule):
                return prior
            current |= prior.bars[-1]["at"] >= through
    if current:
        return None
    adapter = f"price:{rule.subject}:3600"
    feed = feeds.fetch(adapter)
    if (
        feed.adapter != adapter
        or feed.domain != "price"
        or feed.source != rule.source
        or feed.entity.name != rule.subject
        or feed.entity.namespace != "coinbase"
        or feed.metric != f"{rule.subject} 3600s"
        or feed.unit != rule.unit
        or feed.granularity != 3600
        or len(feed.ids) != 1
        or not now <= feed.fetched_at <= db.clock()
    ):
        raise DataError("辅助行情与目标交易所、标的、周期或获取时钟不一致")
    with db.tx() as t:
        witness = _read(db, t, rule, feed.ids[0], iso(feed.fetched_at))
    _valid(witness.bars == feed.rows and witness.doc == feed.evidence[0])
    return witness if witness.hit(rule) else None


def reopen(db: Ledger, t: Tx, rule: Rule, marker: dict, at: str) -> Witness:
    _valid(
        marker.get("basis") == KIND
        and iso(rule.window_start + HOUR) <= marker["checked_at"] <= at < iso(rule.window_end)
    )
    evidence = _read(db, t, rule, marker["evidence_id"], marker["checked_at"])
    first = evidence.hit(rule)
    _valid(first and first["at"] == marker["hour_end"])
    return evidence


def disagreement(rule: Rule, daily: list[dict], witness: Witness, first_day: datetime) -> bool:
    """Every traded hour constrains the day's range. Only hits constrain its timing."""
    by_end = {row["at"]: row for row in daily}
    for bar in witness.bars:
        end = instant(bar["at"])
        if not rule.window_start < end <= rule.window_end:
            continue
        day = (end - HOUR).replace(hour=0)
        if (first_day > day and rule.touches(bar)) or iso(day + DAY) not in by_end:
            return True
        low, high, opening, close = _ohlc(bar)
        lo, hi, start, finish = _ohlc(by_end[iso(day + DAY)])
        if (
            low < lo
            or high > hi
            or (end == day + HOUR and opening != start)
            or (end == day + DAY and close != finish)
        ):
            return True
    return False


def compare_daily(
    db: Ledger,
    t: Tx,
    rule: Rule,
    stamp: str,
    first_day: datetime,
    ids: list[str],
    witnesses: list[Witness],
) -> dict | None:
    """Reopen a previously marked hour and other retained pre-close trades.

    A crash between writing a receipt and recording the pause cannot make that
    receipt disappear from verification. Keep a reference to the contradiction
    in addition to the complete daily proof.
    """
    from itertools import chain

    daily = None
    seen = set()
    for witness in chain(witnesses, recorded(db, t, rule, stamp)):
        eid = witness.doc["id"]
        if eid in seen:
            continue
        seen.add(eid)
        if daily is None:
            primary, receipt = polls.source_receipt(t, ids[0], stamp)
            _valid(
                primary["url"].partition("?")[0] == rule.source
                and primary["title"] == f"Coinbase · {rule.subject} · 86400 秒 K 线"
                and receipt["checked_at"] >= iso(rule.window_end)
            )
            daily = json.loads(EvidenceStore(db).body(primary))
            if eid not in ids and witness.hit(rule):
                ids.append(eid)
        if disagreement(rule, daily, witness, first_day):
            if eid not in ids:
                ids.append(eid)
            return witness.doc
    return None
