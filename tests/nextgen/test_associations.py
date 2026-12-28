"""Offline, synthetic wire data through the real parsers, evidence store and issuer."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import accumulate
from random import Random
from types import SimpleNamespace

import pytest

from predictor.nextgen import associations, contracts, events, forecasting, research
from predictor.nextgen.calendars import EMPLOYMENT
from predictor.nextgen.common import Config, dumps, iso, key, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import Feeds, Response

NOW = datetime(2026, 12, 16, 18, 10, tzinfo=UTC)
DAY = timedelta(days=1)
LAST_CLOSE = datetime(2026, 12, 16, tzinfo=UTC)


class _Offline(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path):
    config = _Offline.model_construct(home=tmp_path, offline=True, provider="none")
    ledger = Ledger(config, clock=lambda: NOW)
    assert not ledger.pg and ledger.init()
    return ledger


class _Local(Feeds):
    def __init__(self, db, data):
        super().__init__(db, settings=SimpleNamespace(fred_api_key=True))
        self.data = data

    def request(self, url, params=None):
        if "granularity" in params:
            url += "?granularity=" + str(params["granularity"])
        return Response(url, dumps(self.data).encode(), self.db.clock(), self.db.clock())


def _price(db, pair, *, step=86400, n=25, gap=None):
    # One cycle of log returns is proportional to (+1,-1,0,0) vs (+1,0,-1,0).
    levels = [100, 110, 100, 100] if pair == "BTC" else [200, 220, 220, 200]
    end = int(db.clock().timestamp()) // step * step
    bars = [
        [end - (n - i) * step, v - 1, v + 1, v, v, 2]
        for i in range(n)
        if i != gap
        for v in [levels[i % 4]]
    ]
    return _Local(db, bars).fetch(f"price:{pair}-USD:{step}")


def _month(i):
    year, month = divmod(2023 * 12 + 10 + i, 12)
    return date(year, month + 1, 1)


def _macro(db, metric, *, n=37, skip=(), shifts=None, linear=False, orthogonal=False, levels=None):
    # Two rising levels, with changes of (0.2, 0) and (0, 20) respectively.
    data = []
    for i in range(37 - n, 37):
        if i in skip:
            continue
        vintage = _month(i + 1) + timedelta(days=3 + (shifts or {}).get(i, 0))
        oscillation = 0 if linear else i % 2
        if orthogonal:
            oscillation = (0, 1, 2, 1)[i % 4]
        rate = f"{(40 + i + oscillation) / 10:.1f}"
        jobs = str(150000 + 10 * (i - oscillation))
        if levels is not None:
            rate = f"{(40 + levels[i]) / 10:.1f}"
            jobs = str(150000 + levels[i])
        data.append(
            dict(
                date=_month(i).isoformat(),
                realtime_start=vintage.isoformat(),
                value=rate if metric == "UNRATE" else jobs,
            )
        )
    body = dict(output_type=4, units="lin", observations=data)
    return _Local(db, body).fetch("macro:" + metric)


def _study(db, feed, *, strict=True, operational=False, **options):
    proposal = contracts.propose(feed, now=db.clock(), **options)
    if operational:
        proposal.params["operational_validation"] = True
    qid = proposal.enroll(db)
    q, rule, _ = events.question(db, qid)
    study = research.Study(q, rule, db.clock(), "合成材料", strict=strict)
    research.investigate(
        db, study, feed, client=SimpleNamespace(enabled=False, calls=[]), feeds=None
    )
    return study


def _freeze(db, study):
    return forecasting.freeze(db, study, study.id)


def _issue(db, feed, **options):
    return _freeze(db, _study(db, feed, **options))


def _query(db, when=NOW):
    return associations.proposals(db, as_of=when)


def test_one_pair_of_frozen_close_returns_even_for_a_touch_contract(db):
    btc = _issue(db, _price(db, "BTC"))
    assert _query(db) == []
    eth = _issue(db, _price(db, "ETH"), measurement="touch")
    before = db.integrity()
    [row] = _query(db)
    assert row["kind"] == "correlation" and row["basis"] and row["invalidation"]
    assert "pearson" in row["method"] and "log" in row["method"]
    assert row["n"] == 24 and row["r"] == pytest.approx(0.5)
    assert row["starts_at"] == iso(LAST_CLOSE - 24 * DAY)
    assert row["ends_at"] == iso(LAST_CLOSE)
    intervals = [
        [iso(LAST_CLOSE - i * DAY), iso(LAST_CLOSE - (i - 1) * DAY), None, None]
        for i in range(24, 0, -1)
    ]
    assert row["intervals_sha256"] == sha(dumps(intervals).encode())
    assert row["valid_until"] == row["target_at"] == iso(LAST_CLOSE + 8 * DAY)
    assert row["adapters"] == ["price:BTC-USD:86400", "price:ETH-USD:86400"]
    assert row["question_ids"] == [btc["question_id"], eth["question_id"]]
    assert row["freeze_ids"] == [btc["freeze_id"], eth["freeze_id"]]
    assert row["evidence_ids"] == btc["evidence_ids"] + eth["evidence_ids"]
    assert row["evidence_id"] == btc["evidence_ids"][0]
    assert [row["upstream"], row["downstream"]] == [
        events.question(db, qid)[0]["event_id"] for qid in row["question_ids"]
    ]
    assert _query(db, iso(NOW)) == [row]
    assert _query(db, "2026-12-16T13:10:00-05:00") == [row]
    with pytest.raises(ValueError):
        _query(db, NOW.replace(tzinfo=None))
    assert db.integrity() == before


def test_aligned_first_print_changes_exclude_both_edges_of_a_bad_vintage_and_a_gap(db):
    _issue(db, _macro(db, "UNRATE", skip={12}))
    _issue(db, _macro(db, "PAYEMS", shifts={24: 1}))
    [row] = _query(db)
    assert row["n"] == 32  # 36 - two touching the gap - two touching the shifted vintage.
    assert row["r"] == pytest.approx(-1)
    assert row["starts_at"] == "2023-11-01T04:00:00.000000Z"
    assert row["ends_at"] == "2026-11-01T04:00:00.000000Z"
    assert row["valid_until"] == "2027-01-08T13:29:00.000000Z"
    assert row["target_at"] == "2027-01-08T13:30:00.000000Z"
    assert "pearson" in row["method"] and "first" in row["method"]


@pytest.mark.parametrize("problem", ["constant_change", "short", "unmatched", "joint"])
def test_insufficient_or_degenerate_months_give_no_record(db, problem):
    joint = {21: 30} if problem == "joint" else None
    _issue(db, _macro(db, "UNRATE", n=25, shifts=joint, linear=problem == "constant_change"))
    # An initial day covering two different reference months is ambiguous.
    shifts = {21: 1} if problem == "unmatched" else joint
    _issue(db, _macro(db, "PAYEMS", n=24 if problem == "short" else 25, shifts=shifts))
    assert _query(db) == []


@pytest.mark.parametrize(
    "other,step,horizon",
    [("ETH", 21600, 32), ("ETH", 86400, 7), ("SOL", 86400, 8)],
)
def test_never_substitute_instrument_grid_or_target_close(db, other, step, horizon):
    db.clock = lambda: LAST_CLOSE
    _issue(db, _price(db, "BTC"))
    _issue(db, _price(db, other, step=step, n=101), steps=horizon)
    assert _query(db) == []


def test_price_history_is_the_same_contiguous_suffix_seen_by_the_engine(db):
    _issue(db, _price(db, "BTC", n=41))
    _issue(db, _price(db, "ETH", n=41, gap=15))
    [row] = _query(db)
    assert (row["n"], row["starts_at"]) == (24, iso(LAST_CLOSE - 24 * DAY))
    assert row["r"] == pytest.approx(0.5)


def _artifact(db, kind, when, **details):
    with db.tx(write=True) as tx:
        tx.insert(
            "artifacts",
            id=key("observed", details["question_id"]) if kind == "observed_window" else kind,
            kind=kind,
            created_at=iso(when),
            detail=dumps(details),
        )


@pytest.mark.parametrize("kind", ["blind_exclusion", "forecast_exclusion", "observed_window"])
def test_point_in_time_freezes_rechecks_and_withdrawals(db, kind):
    _issue(db, _macro(db, "UNRATE"))
    old = _macro(db, "PAYEMS")
    later = NOW + timedelta(hours=1)
    db.clock = lambda: later
    current = _macro(db, "PAYEMS")
    assert old.ids == current.ids  # Exact same object, distinct retrieval receipts.
    result = _issue(db, current)
    withdrawn = later + timedelta(seconds=1)
    _artifact(db, kind, withdrawn, reason="复核", **result)
    assert _query(db, NOW) == []
    [row] = _query(db, later)
    assert row["checked_at"] == [iso(NOW), iso(later)]
    assert row["frozen_at"] == iso(later)
    assert _query(db, withdrawn) == []


def test_unverifiable_eligibility_does_not_authorize_a_pair_or_poison_the_past(db):
    _issue(db, _macro(db, "UNRATE"))
    pay = _issue(db, _macro(db, "PAYEMS"))
    _artifact(db, "blind_exclusion", NOW + DAY, freeze_id=pay["freeze_id"])
    assert len(_query(db)) == 1
    assert _query(db, NOW + DAY) == []


def _resolve(db, q, status):
    with db.tx(write=True) as tx:
        tx.insert(
            "adjudications",
            id="a",
            question_id=q["id"],
            rule_hash=q["rule_hash"],
            status=status,
            reason="测试取消",
            evidence_ids="[]",
            observations="{}",
            created_at=iso(NOW + DAY),
        )
        tx.insert(
            "resolutions",
            id="r",
            question_id=q["id"],
            adjudication_id="a",
            status=status,
            outcome=1 if status == "verified" else None,
            observed_at=iso(NOW),
            verified_at=iso(NOW + DAY),
        )


def test_earliest_deadline_and_an_earlier_resolution_close_the_pair(db):
    _issue(db, _macro(db, "UNRATE"))
    pay = _issue(db, _macro(db, "PAYEMS"))
    q, _, _ = events.question(db, pay["question_id"])
    assert len(_query(db, "2027-01-08T13:28:59Z")) == 1
    assert _query(db, q["deadline"]) == []
    _resolve(db, q, "void")
    assert len(_query(db)) == 1
    assert _query(db, NOW + DAY) == []


@pytest.mark.parametrize(
    "problem",
    [
        "not_blind",
        "operational",
        "refusal",
        "no_specialist_read",
        "unrelated_document",
        "two_specialists",
        "rearranged_segment",
        "wrong_history",
        "wrong_fetch",
        "future_engine",
        "missing_body",
    ],
)
def test_a_seal_alone_does_not_establish_valid_use(db, problem):
    rate = _macro(db, "UNRATE")
    _issue(db, rate)
    jobs = _macro(db, "PAYEMS", skip={12})
    study = _study(db, jobs, strict=problem != "not_blind", operational=problem == "operational")
    read = jobs.ids[0], "specialist"
    params = study.arms["specialist"]["parameters"]
    if problem == "refusal":
        study.decision = "refuse"
    if problem == "no_specialist_read":
        study.readings[jobs.ids[0], "agent"] = study.readings.pop(read)
    if problem == "unrelated_document":
        study.readings[rate.ids[0], "specialist"] = study.readings.pop(read)
        study.readings[jobs.ids[0], "agent"] = research.brief(jobs)
    if problem == "two_specialists":
        study.readings[rate.ids[0], "specialist"] = study.readings[read]
    if problem == "rearranged_segment":
        study.readings[read]["prior_segments"][0].reverse()
    if problem == "wrong_history":
        params["history_sha256"] = "0" * 64
    if problem == "wrong_fetch":
        params["availability_sha256"] = "0" * 64
    if problem == "future_engine":
        params["cutoff_at"] = iso(NOW + DAY)
    _freeze(db, study)
    if problem == "missing_body":
        db.home = db.home / "unavailable-objects"
    assert _query(db) == []


def test_latest_freeze_only_and_dependent_blind_exclusion(db):
    _issue(db, _macro(db, "UNRATE"))
    jobs = _macro(db, "PAYEMS")
    first = _study(db, jobs)
    first.hypotheses.append(dict(title="甲", falsifier="乙", scenario={}))
    root = _freeze(db, first)
    with db.tx() as tx:
        hypothesis = tx.scalar("SELECT id FROM hypotheses WHERE research_id=?", [first.id])
    later = NOW + timedelta(minutes=1)
    db.clock = lambda: later
    update = _study(db, _macro(db, "PAYEMS"))
    update.plan.append(dict(action="memory", independent_hypotheses=[hypothesis]))
    child = _freeze(db, update)
    _artifact(db, "blind_exclusion", later + DAY, freeze_id=root["freeze_id"], reason="复核")
    [before] = _query(db)
    [after] = _query(db, later)
    assert before["freeze_ids"][1] == root["freeze_id"]
    assert after["freeze_ids"][1] == child["freeze_id"]
    assert before["n"] == after["n"] == 36
    assert _query(db, later + DAY) == []


def test_zero_is_a_valid_descriptive_result_and_thresholds_do_not_multiply_it(db):
    _issue(db, _macro(db, "UNRATE"))
    _issue(db, _macro(db, "PAYEMS", orthogonal=True))
    later = NOW + timedelta(minutes=1)
    db.clock = lambda: later
    latest = _issue(db, _macro(db, "PAYEMS", orthogonal=True), threshold=150100)
    [row] = _query(db, later)
    assert row["question_ids"][1] == latest["question_id"]
    assert row["n"] == 36 and row["r"] == pytest.approx(0, abs=1e-14)


def test_same_event_verified_elsewhere_cannot_be_reused_with_a_different_strike(db):
    _issue(db, _macro(db, "UNRATE"))
    jobs = _macro(db, "PAYEMS")
    known = _issue(db, jobs)
    _issue(db, jobs, threshold=150100)
    _resolve(db, events.question(db, known["question_id"])[0], "verified")
    assert len(_query(db)) == 1
    assert _query(db, NOW + DAY) == []


def test_perfect_linear_changes_stay_in_correlation_range(db):
    rng = Random(3)
    levels = list(accumulate((rng.randint(-4, 4) for _ in range(36)), initial=0))
    for metric in ("UNRATE", "PAYEMS"):
        _issue(db, _macro(db, metric, levels=levels))
    [row] = _query(db)
    assert row["r"] == pytest.approx(1)
    assert -1 <= row["r"] <= 1


def test_equal_reference_month_with_different_release_clock_is_not_the_same_report(db):
    _issue(db, _macro(db, "UNRATE"))
    schedule = ("2026-12-01", datetime(2027, 1, 9, 13, 30, tzinfo=UTC), EMPLOYMENT)
    _issue(db, _macro(db, "PAYEMS"), _calendar=schedule)
    assert _query(db) == []


def test_calendar_hold_is_applied_at_its_own_time(db):
    _issue(db, _macro(db, "UNRATE"))
    pay = _issue(db, _macro(db, "PAYEMS"))
    q, _, _ = events.question(db, pay["question_id"])
    with db.tx(write=True) as tx:
        tx.insert(
            "artifacts",
            id=key("hold", q["id"]),
            kind="calendar_hold",
            created_at=iso(NOW + DAY),
            detail=dumps(dict(question_id=q["id"], rule_hash=q["rule_hash"])),
        )
    assert len(_query(db)) == 1
    assert _query(db, NOW + DAY) == []


def test_unrelated_grids_and_reference_months_can_end_at_the_same_instant(db):
    _issue(db, _macro(db, "UNRATE"))
    _issue(db, _macro(db, "PAYEMS"))
    at = datetime(2027, 1, 8, 13, 10, tzinfo=UTC)
    db.clock = lambda: at
    for pair in ("BTC", "ETH"):
        _issue(db, _price(db, pair, step=60, n=81), steps=20)
    rows = _query(db, at)
    assert sorted(row["n"] for row in rows) == [36, 80]
    assert [r["n"] for r in _query(db, at + timedelta(minutes=19))] == [80]


def test_common_end_and_multiple_grids_do_not_multiply_event_pairs(db):
    db.clock = lambda: LAST_CLOSE
    for pair in ("BTC", "ETH"):
        _issue(db, _price(db, pair))
        _issue(db, _price(db, pair, step=21600, n=101), steps=32)
    [row] = _query(db)
    assert row["n"] == 24


def test_a_broken_primary_grid_does_not_trigger_a_search_for_a_replacement(db):
    db.clock = lambda: LAST_CLOSE
    for pair in ("BTC", "ETH"):
        daily = _study(db, _price(db, pair))
        if pair == "ETH":
            daily.arms["specialist"]["parameters"]["history_sha256"] = "0" * 64
        _freeze(db, daily)
        _issue(db, _price(db, pair, step=21600, n=101), steps=32)
    assert _query(db) == []


def test_appended_reading_breaks_its_own_seal_without_hiding_an_unrelated_pair(db):
    _issue(db, _price(db, "BTC"))
    _issue(db, _price(db, "ETH"))
    rate = _issue(db, _macro(db, "UNRATE"))
    pay = _issue(db, _macro(db, "PAYEMS"))
    assert len(_query(db)) == 2
    with db.tx(write=True) as tx:
        research_id = tx.scalar("SELECT research_id FROM freezes WHERE id=?", [pay["freeze_id"]])
        tx.insert(
            "readings",
            id="unsealed",
            research_id=research_id,
            consumer="agent",
            evidence_id=rate["evidence_ids"][0],
            payload="{}",
        )
    [price] = _query(db)
    assert price["n"] == 24 and price["r"] == pytest.approx(0.5)


def test_research_cutoff_is_not_the_engine_clock_or_the_issue_time(db):
    _issue(db, _macro(db, "UNRATE"))
    study = _study(db, _macro(db, "PAYEMS"))
    study.cutoff = NOW + timedelta(minutes=25)
    frozen = study.cutoff + timedelta(seconds=20)
    db.clock = lambda: frozen
    _freeze(db, study)
    assert _query(db, study.cutoff) == []
    [row] = _query(db, frozen)
    assert row["checked_at"] == [iso(NOW), iso(NOW)]
    assert row["cutoffs"] == [iso(NOW), iso(study.cutoff)]
    assert row["frozen_at"] == iso(frozen)


def test_same_day_vintage_before_release_cannot_support_a_change(db):
    db.clock = lambda: datetime(2026, 12, 4, 11, tzinfo=UTC)
    _issue(db, _macro(db, "UNRATE"))
    _issue(db, _macro(db, "PAYEMS"))
    assert _query(db, db.clock()) == []


@pytest.mark.parametrize("issue", ["wrong_host", "stale", "duplicate", "broken_ohlc", "off_grid"])
def test_resealed_but_impossible_exchange_material_is_not_admissible(db, issue):
    _issue(db, _price(db, "BTC", n=29))
    feed = _price(db, "ETH", n=29)
    doc = feed.evidence[0]
    url = doc["url"]
    if issue == "wrong_host":
        url = url.replace("api.exchange.coinbase.com", "example.org")
    if issue == "stale":
        for bar in feed.rows:
            bar["at"] = iso(datetime.fromisoformat(bar["at"]) - DAY)
    if issue == "duplicate":
        feed.rows[2]["at"] = feed.rows[1]["at"]
    if issue == "broken_ohlc":
        feed.rows[2]["high"] = "1"
    if issue == "off_grid":
        feed.rows[2]["at"] = iso(datetime.fromisoformat(feed.rows[2]["at"]) + timedelta(seconds=1))
    retained = _Local(db, []).facts(
        Response(url, b"", NOW, NOW),
        title=doc["title"],
        summary=doc["summary"],
        published_at=datetime.fromisoformat(feed.last["at"]),
        payload=feed.rows,
    )
    _issue(db, replace(feed, evidence=[retained]), until=LAST_CLOSE + 8 * DAY)
    assert _query(db) == []
