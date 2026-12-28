"""Read-only, contemporaneous associations of two already issued specialist histories.

The unit of observation is one completed (start, end] change. Adjacent intervals
share a boundary, never a return. Neither question outcomes nor forecasts are
observations. No lag, significance, effect-size or best-window search is performed.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, localcontext
from urllib.parse import urlsplit

from . import engines, science
from .backup import _commitments
from .calendars import EMPLOYMENT
from .common import dumps, instant, iso, key, sha
from .contracts import features
from .db import InvalidLedger, Ledger, Tx
from .events import Identity, calendar_change
from .evidence import EvidenceStore
from .rules import Rule
from .sources import FRED, SERIES, Feed, _day

# One fixed descriptive floor for both families, including two years of monthly
# changes. This is not a test of significance or a count of independent trials.
_MIN_PAIRS = 24
_PAIRS = (
    ("macro:UNRATE", "macro:PAYEMS"),
    *((f"price:BTC-USD:{s}", f"price:ETH-USD:{s}") for s in (86400, 21600, 3600, 900, 300, 60)),
)
_ADAPTERS = tuple(adapter for pair in _PAIRS for adapter in pair)
_FRESH = timedelta(minutes=20)
_INVALID_INPUT = (
    InvalidLedger,
    OSError,
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    ArithmeticError,
    RecursionError,
)


def _require(ok):
    if not ok:
        raise ValueError("unverifiable paired input")


def _live(t: Tx, stamp: str):
    """Choose once per event and instrument, before examining sample size or r."""
    rows = t.all(
        f"""SELECT q.*, e.domain,e.subject_key,i.namespace,i.external_id,i.name,
                   g.registered_at,g.plan,g.protocol,g.fallback,
                   z.id AS freeze_id,z.research_id,z.frozen_at,r.started_at,r.cutoff,
                   o.method,o.parameters AS official,s.parameters AS specialist,
                   s.method AS engine,s.probability
            FROM questions q JOIN events e ON e.id=q.event_id
            JOIN entities i ON i.id=e.entity_id JOIN registrations g ON g.question_id=q.id
            JOIN freezes z ON z.question_id=q.id JOIN research r ON r.id=z.research_id
            JOIN forecasts o ON o.freeze_id=z.id AND o.arm='official'
            JOIN forecasts s ON s.freeze_id=z.id AND s.arm='specialist'
            WHERE q.adapter IN ({",".join("?" for _ in _ADAPTERS)})
              AND q.cohort IN ('autonomous','benchmark') AND q.deadline>?
              AND i.created_at<=e.created_at AND e.created_at<=q.created_at
              AND q.created_at<=g.registered_at AND g.registered_at<=r.started_at
              AND r.started_at<=r.cutoff AND r.cutoff<=z.frozen_at AND z.frozen_at<=?
              AND r.decision='forecast' AND r.strict_blind=1
              AND o.strict_blind=1 AND s.strict_blind=1
              AND NOT EXISTS (SELECT 1 FROM resolutions x JOIN questions other ON other.id=x.question_id
                              WHERE other.event_id=q.event_id AND other.cohort<>'replay'
                              AND x.verified_at<=? AND (other.id=q.id OR x.status='verified'))
              AND NOT EXISTS (SELECT 1 FROM quotes m
                              WHERE m.freeze_id=z.id AND m.fetched_at<=z.frozen_at)
              AND NOT EXISTS (SELECT 1 FROM readings a JOIN evidence d ON d.id=a.evidence_id
                              WHERE a.research_id=r.id AND (d.isolation<>'structured'
                              OR d.retention<>'facts' OR d.trust NOT IN ('official','primary')
                              OR d.fetched_at>r.cutoff OR d.available_at>r.cutoff
                              OR d.published_at>r.cutoff))
            ORDER BY z.frozen_at DESC,z.id""",
        [*_ADAPTERS, stamp, stamp, stamp],
    )
    latest = {}
    for row in rows:
        latest.setdefault((row["event_id"], row["adapter"]), row)
    return latest.values()


def _contract(t: Tx, row: dict, stamp: str) -> tuple[Rule, int]:
    plan = json.loads(row["plan"])
    cid = plan.pop("cohort_id")
    _require(isinstance(cid, str))
    cohort = t.one("SELECT * FROM cohorts WHERE id=?", [cid])
    _require(
        cohort
        and cohort["cohort"] == row["cohort"]
        and cohort["registered_at"] <= row["registered_at"] < cohort["test_at"]
        and cohort["plan"] == dumps(plan)
        and cohort["plan"] in science._allowed_plans()
        and row["protocol"] == plan["protocol"]
        and row["method"] == plan["policy"]
        and row["fallback"] == plan["fallback"]
        and instant(row["frozen_at"]) - instant(row["cutoff"]) <= _FRESH
        and not t.scalar(
            "SELECT 1 FROM artifacts WHERE id=? AND kind='observed_window' AND created_at<=?",
            [key("observed", row["id"]), stamp],
        )
        and not calendar_change(t, row, stamp)
        and not science._registration_mismatch(t, row)
    )
    rule = Rule.model_validate_json(row["rule_json"])
    params = json.loads(row["params"])
    domain, instrument, *grid = row["adapter"].split(":")
    step = int(grid[0]) if grid else 0
    if step:
        cluster = key("close", instrument, iso(rule.window_end))
        _require(
            (row["namespace"], rule.subject, rule.metric, rule.unit, rule.precision)
            == ("coinbase", instrument, f"{instrument} {step}s", "USD", 2)
            and rule.source == f"https://api.exchange.coinbase.com/products/{instrument}/candles"
            and rule.timezone == "UTC"
            and rule.region == "global"
            and rule.measurement in ("close", "touch")
            and rule.revision_policy == "final"
            and all(
                not d.microsecond and int(d.timestamp()) % step == 0
                for d in (rule.window_start, rule.window_end)
            )
            and (
                rule.measurement != "close"
                or rule.window_end - rule.window_start == timedelta(seconds=step)
            )
            and row["deadline"] == iso(rule.window_end)
        )
    else:
        name, unit, _, precision = SERIES[instrument]
        cluster = key("period", instrument, rule.period)
        _require(
            (row["namespace"], rule.subject, rule.metric, rule.unit, rule.precision)
            == ("fred", name, instrument, unit, precision)
            and rule.source == f"{FRED}?series_id={instrument}&output_type=4"
            and params["calendar"] == EMPLOYMENT
            and rule.timezone == "America/New_York"
            and rule.region == "US"
            and rule.measurement == rule.revision_policy == "first_release"
            and rule.window_start == _day(rule.period)
            and date.fromisoformat(rule.period).day == 1
            and instant(row["deadline"]) < rule.window_end
        )
    _require(
        row["domain"] == domain
        and row["external_id"] == instrument
        and row["name"] == rule.subject
        and rule.event_id == row["subject_key"] == cluster
        and params["instrument"] == row["adapter"]
        and params["parser"] == "facts-v1"
        and (not step or rule.period is None)
        and not params.get("operational_validation")
        and params.get("selection") != "news_screened"
    )
    return rule, step


def _pairs(t: Tx, now: datetime) -> Iterator[tuple[dict, dict]]:
    """Select the coarsest common grid for the same end before opening either body."""
    stamp = iso(now)
    try:
        excluded, blind = science._exclusions(t, now)
    except (InvalidLedger, ValueError, TypeError, LookupError, RecursionError):
        # An untraceable withdrawal may also affect dependent studies.
        return
    groups = {}
    for row in _live(t, stamp):
        if row["freeze_id"] in excluded or row["freeze_id"] in blind:
            continue
        try:
            rule, step = _contract(t, row, stamp)
        except _INVALID_INPUT:
            continue
        group = groups.setdefault((iso(rule.window_end), rule.period or ""), {})
        group[row["adapter"]] = dict(row, rule=rule, step=step)
    for target in sorted(groups):
        group = groups[target]
        for a, b in _PAIRS:
            if a in group and b in group and group[a]["event_id"] != group[b]["event_id"]:
                yield group[a], group[b]
                break


def _series(t: Tx, store: EvidenceStore, row: dict) -> tuple[Feed, dict]:
    """Authenticate one specialist input and derive changes only from its retained rows."""
    _commitments(t, freeze_id=row["freeze_id"])
    rule, step = row["rule"], row["step"]
    (doc,) = t.all(
        """SELECT d.*,a.payload FROM readings a JOIN evidence d ON d.id=a.evidence_id
           WHERE a.research_id=? AND a.consumer='specialist'""",
        [row["research_id"]],
    )
    url = rule.source + (f"?granularity={step}" if step else "")
    meta = json.loads(doc["metadata"])
    attrs = {k: doc[k] for k in ("title", "summary", "url", "source", "published_at")}
    attrs.update(metadata={"parser": "facts-v1"}, cites=[])
    signature = sha(dumps([attrs, doc["digest"], "official", "facts", "structured"]).encode())
    _require(
        doc["trust"] == "official"
        and doc["url"] == url
        and doc["source"] == urlsplit(url).hostname
        and meta["parser"] == "facts-v1"
        and meta["signature"] == signature
        and doc["id"] == key("src", url, doc["version"], signature)
        and (doc["published_at"] or "") <= doc["available_at"] <= doc["fetched_at"] <= row["cutoff"]
    )
    body = store.body(doc)
    rows = json.loads(body)
    _require(isinstance(rows, list) and rows and body == dumps(rows))

    # An unchanged object retains its *first* fetched_at. The specialist commits
    # the receipt actually used, which may predate the final research cutoff.
    params = json.loads(row["specialist"])
    cutoff = instant(params["cutoff_at"])
    _require(instant(row["started_at"]) <= cutoff <= instant(row["cutoff"]))
    checks = t.all(
        """SELECT checked_at,source_date FROM checks WHERE evidence_id=? AND snapshot=?
           AND checked_at>=? AND checked_at<=?""",
        [doc["id"], signature, max(doc["fetched_at"], iso(cutoff - _FRESH)), iso(cutoff)],
    )
    (receipt,) = [
        c
        for c in checks
        if engines._digest([instant(c["checked_at"]).isoformat()] * len(rows))
        == params["availability_sha256"]
    ]
    checked = instant(receipt["checked_at"])
    server = instant(receipt["source_date"]) if receipt["source_date"] else checked
    _require(server <= checked and instant(doc["fetched_at"]) <= checked <= cutoff)
    # Apply the original live adapter's freshness rules at the actual check,
    # not at as_of (which may be much later) or the first archival timestamp.
    if step:
        _require(
            checked - server <= timedelta(seconds=120)
            and server - instant(rows[-1]["at"]) < timedelta(seconds=step + 60)
        )
    else:
        _require(
            doc["published_at"] is None
            and (checked.date() - date.fromisoformat(rows[-1]["vintage"])).days <= 62
        )
    feed = Feed(
        row["adapter"],
        row["domain"],
        Identity(row["namespace"], row["external_id"], row["name"]),
        doc["title"],
        rule.metric,
        rule.unit,
        rule.source,
        rows,
        [doc],
        checked,
        precision=rule.precision,
        granularity=step,
        coverage_start=instant(rows[0]["at"]) - timedelta(seconds=step),
    )
    through = min(server, instant(doc["fetched_at"]))
    return feed, _changes(feed, through, _history(row, feed, params))


def _history(row: dict, feed: Feed, params: dict) -> list[Decimal]:
    """Rebuild the exact specialist projection and both segmented and flat commitments."""
    rule = row["rule"]
    x = features(rule, feed, cutoff=instant(params["cutoff_at"]))
    _require(dumps(x) == feed.evidence[0]["payload"])
    for field in (
        "domain",
        "metric",
        "measurement",
        "operator",
        "precision",
        "threshold",
        "horizon_steps",
    ):
        _require(params[field] == x[field])
    breaks = []
    size = 0
    for segment in x.get("prior_segments", ()):
        size += len(segment)
        breaks.append(size)
    columns = ["value", "high", "low"] if rule.measurement == "touch" else ["value"]
    history = [[engines._number(item[k], k) for item in feed.rows] for k in columns]
    official = json.loads(row["official"])
    _require(
        params["n_obs"] == len(feed.rows)
        and params.get("excluded_gap_indices", []) == breaks
        and params.get("start_offset_steps", 0) == x.get("start_offset_steps", 0)
        and params["history_sha256"] == engines._digest(*history)
        and official["input"] == row["probability"]
        and row["engine"] == f"{official['engine']}@{official['engine_version']}"
    )
    return history[0]


def _changes(feed: Feed, through: datetime, values: list[Decimal]) -> dict:
    """Index changes by both endpoints, including both initial publication dates."""
    rows = feed.rows
    step = feed.granularity
    counts = Counter(p.get("vintage") for p in rows)
    if step:
        _require(feed.evidence[0]["published_at"] == feed.last["at"])
    result = {}
    previous = None
    for point, value in zip(rows, values, strict=True):
        at = instant(point["at"])
        _require(iso(at) == point["at"] and at <= through)
        _require(value == engines.round_to_grid(value, feed.precision))
        if step:
            _require(set(point) == {"at", "value", "open", "low", "high", "volume"})
            low, high, opening, volume = (
                engines._number(point[k], k) for k in ("low", "high", "open", "volume")
            )
            _require(
                not at.microsecond
                and int(at.timestamp()) % step == 0
                and 0 < low <= min(opening, value) <= max(opening, value) <= high
                and volume > 0
            )
            index = int(at.timestamp()) // step
        else:
            _require(set(point) == {"at", "value", "period", "vintage"})
            month, vintage = (
                date.fromisoformat(point["period"]),
                date.fromisoformat(point["vintage"]),
            )
            _require(
                month.day == 1
                and month.isoformat() == point["period"]
                and at == _day(point["period"])
                and vintage.isoformat() == point["vintage"]
                and vintage.replace(day=1) > month
                and _day(point["vintage"], 8, 30) <= through
                and (0 <= value <= 100 if feed.metric == "UNRATE" else value > 0)
            )
            index = month.year * 12 + month.month
        if previous:
            prior, start, base = previous
            _require(index > prior)
            first, last = start.get("vintage"), point.get("vintage")
            if not step:
                _require(first <= last)
            if index == prior + 1 and (step or counts[first] == counts[last] == 1):
                interval = start["at"], point["at"], first, last
                result[interval] = math.log(float(value / base)) if step else float(value - base)
        previous = index, point, value
    return result


def _sample(t: Tx, store: EvidenceStore, left: dict, right: dict) -> dict | None:
    pair = left, right
    first, x = _series(t, store, left)
    second, y = _series(t, store, right)
    intervals = sorted(x.keys() & y.keys())
    n = len(intervals)
    if n < _MIN_PAIRS:
        return None
    a, b = [x[i] for i in intervals], [y[i] for i in intervals]
    if min(a) == max(a) or min(b) == max(b):
        return None
    r = statistics.correlation(a, b)
    if not math.isfinite(r):
        return None
    # Perfectly proportional changes can round one ulp past the mathematical bound.
    r = min(1.0, max(-1.0, r))
    step = left["step"]
    description = (
        f"Coinbase BTC-USD 与 ETH-USD 同步 {step} 秒收盘对数收益"
        if step
        else "UNRATE（百分点）与 PAYEMS（千人）同初版日的连续月度初值变化"
    )
    evidence_ids = [first.ids[0], second.ids[0]]
    return dict(
        upstream=left["event_id"],
        downstream=right["event_id"],
        kind="correlation",
        basis=f"{description}，{n} 对，Pearson r={r:.4f}。仅描述历史同期关联，不推断因果或领先关系。",
        invalidation="任一事件截止、揭晓、暂停或冻结被替代或排除，来源、口径、时钟或配对样本改变时失效。",
        evidence_id=evidence_ids[0],
        evidence_ids=evidence_ids,
        adapters=[p["adapter"] for p in pair],
        question_ids=[p["id"] for p in pair],
        freeze_ids=[p["freeze_id"] for p in pair],
        checked_at=[iso(first.fetched_at), iso(second.fetched_at)],
        cutoffs=[p["cutoff"] for p in pair],
        frozen_at=max(p["frozen_at"] for p in pair),
        starts_at=intervals[0][0],
        ends_at=intervals[-1][1],
        valid_until=min(p["deadline"] for p in pair),
        target_at=iso(left["rule"].window_end),
        n=n,
        r=r,
        method="pearson_log_returns_v1" if step else "pearson_monthly_first_differences_v1",
        intervals_sha256=sha(dumps(intervals).encode()),
    )


def proposals(db: Ledger, *, as_of: datetime | str) -> list[dict]:
    """Return JSON-ready descriptions in one read snapshot at an aware ISO instant.

    IDs, checked_at (actual receipts) and cutoffs (research times) are ordered
    BTC/ETH or UNRATE/PAYEMS. Direction is only a serialization convention.
    Each event/instrument uses its latest strict official freeze. A pair must
    share target_at and, for employment, the reference month. If several grids
    qualify for the same event pair only the coarsest is examined.

    starts_at and ends_at bound historical closes or reference months (UTC).
    intervals_sha256 hashes common.dumps of sorted [start, end, vintage_start,
    vintage_end] tuples, with null vintages for candles. frozen_at is the later
    seal, valid_until the earlier deadline. Re-query for early withdrawals.
    Missing proof, fewer than 24 common changes or zero dispersion omits a pair.
    If the as-of exclusion chain cannot be verified, the whole result is empty.
    No ledger or graph writes are made.
    """
    now = instant(as_of)
    store = EvidenceStore(db)
    result = []
    with db.tx() as t, localcontext(Context(prec=60)):
        for left, right in _pairs(t, now):
            try:
                sample = _sample(t, store, left, right)
            except _INVALID_INPUT:
                # Neither an older study nor another grid can rescue this pair.
                continue
            if sample is not None:
                result.append(sample)
    return result
