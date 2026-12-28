"""Continuity of answers, daily reports and scoring views on disposable SQLite ledgers."""

import re
import socket
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import test_associations as series
import test_calendars as calendar_examples
import test_science as rows
import test_science_safety as panels

from predictor.config import Settings
from predictor.nextgen import (
    briefing,
    calendars,
    checkpoints,
    contracts,
    discovery,
    events,
    forecasting,
    interaction,
    operations,
    polls,
    rules,
    science,
    settlement,
    sources,
    views,
)
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore, Source
from predictor.nextgen.presentation import grounded_answer

START = datetime(2026, 10, 1, 12, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
CIK = "0000000001"
MIXED_INTERVALS = (1, 9, 22, 30, 43, 51, 64, 72, 85)


class Local(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path, monkeypatch):
    def external(*args, **kwargs):
        pytest.fail("Unexpected settings lookup or external request")

    monkeypatch.setattr(Settings, "__init__", external)
    monkeypatch.setattr(Config, "__init__", external)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", external)
    monkeypatch.setattr(socket.socket, "connect", external)
    monkeypatch.setattr(socket, "getaddrinfo", external)
    config = Local.model_construct(
        home=tmp_path,
        offline=True,
        provider="none",
        model_enabled=False,
        search_enabled=False,
        daily_cny=0,
        monthly_cny=0,
    )
    ledger = Ledger(config, clock=lambda: rows.at(0))
    assert not ledger.pg and ledger.init()
    yield ledger
    counts = ledger.integrity()
    assert counts["expenses"] == counts["model_calls"] == 0


class Filings(sources.Feeds):
    """Identical SEC directory bytes can be rechecked with or without a source clock."""

    dated = True
    hit = None
    ages = range(1, 92, 10)

    def __init__(self, db):
        super().__init__(db, settings=object())

    def request(self, url, params=None):
        assert url == f"https://data.sec.gov/submissions/CIK{CIK}.json"
        times = [START - age * DAY for age in self.ages]
        if self.hit:
            times.insert(0, self.hit)
        n = len(times)
        recent = dict(
            form=["8-K"] * n,
            items=["2.02"] * n,
            acceptanceDateTime=[iso(t) for t in times],
            accessionNumber=[f"{CIK}-26-{i:06d}" for i in range(n, 0, -1)],
        )
        data = dumps(dict(name="Example", cik=CIK, filings=dict(recent=recent)))
        now = self.db.clock()
        return sources.Response(url, data.encode(), now, now if self.dated else None)


def _enroll(db, cohort="benchmark", *, feeds=None):
    db.clock = lambda: START
    feeds = feeds or Filings(db)
    proposal = contracts.propose(feeds.fetch(f"corporate:{CIK}:2.02"), now=db.clock(), days=10)
    return feeds, proposal.enroll(db, cohort), proposal.rule.window_end


def _answer(db, action, **fields):
    payload = interaction.ask(db, interaction.Request(action=action, **fields))
    text = grounded_answer([action], [{"result": payload}], "")
    return payload, text


def test_same_hour_manual_retry_cannot_republish_a_quarantined_probability(db, monkeypatch):
    _, qid, _ = _enroll(db, "autonomous")
    monkeypatch.setattr(forecasting, "Feeds", Filings)
    issued, original = _answer(db, "research", question_id=qid)
    value = f"{issued['probability']:.2%}"
    assert value in original
    db.clock = lambda: START + 5 * MINUTE
    retry, _ = _answer(db, "research", question_id=qid)
    assert retry["freeze_id"] == issued["freeze_id"]

    operations.quarantine(db, issued["freeze_id"], "申报目录的时间范围待查")
    db.clock = lambda: START + 10 * MINUTE
    current, note = _answer(db, "question", question_id=qid)
    assert not current["latest"] and "隔离" in note and value not in note
    before = db.integrity()
    try:
        reply, text = _answer(db, "research", question_id=qid)
    except ValueError as exc:
        # An explicit refusal to replay the withdrawn answer is also safe.
        reply, text = {}, str(exc)
    assert db.integrity() == before
    assert reply.get("probability") is None and value not in text and "隔离" in text, text


def test_replacement_and_late_refusal_do_not_repair_a_missed_seven_day_pair(db):
    feeds, qid, end = _enroll(db)
    first = forecasting.issue(db, qid, feeds=feeds)
    db.clock = lambda: START + 2 * DAY
    operations.quarantine(db, first["freeze_id"], "需重新核对申报范围")
    db.clock = lambda: START + 4 * DAY
    replacement = forecasting.issue(db, qid, feeds=feeds)
    # Waiting longer than every historical interval exhausts the engine's risk set.
    db.clock = lambda: end - HOUR
    declined = forecasting.issue(db, qid, feeds=feeds)
    assert declined["decision"] == "refuse"
    answer, text = _answer(db, "question", question_id=qid)
    assert answer["latest"]["freeze_id"] == replacement["freeze_id"]
    assert answer["latest"]["previous"] is None
    assert declined["reason"] in text and replacement["issued_at"] in text
    (week,) = checkpoints.report(db, "7d")["rows"]
    (day,) = checkpoints.report(db, "1d")["rows"]
    assert week["freeze_id"] == first["freeze_id"] and not week["baseline_pair"]
    assert day["freeze_id"] == replacement["freeze_id"] and day["baseline_pair"]
    assert not db.integrity()["scores"]

    db.clock = lambda: end + 3 * DAY
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    before = db.integrity()
    weekly, _ = _answer(db, "performance", horizon="7d")
    daily, _ = _answer(db, "performance", horizon="1d")
    assert weekly["n"] == daily["n"] == 1
    assert weekly["disqualified"] == weekly["substituted"] == 1
    assert weekly["answered"] == weekly["refused"] == 0
    assert weekly["brier"] == pytest.approx(weekly["unanswered_fallback"] ** 2)
    assert daily["answered"] == 1
    assert daily["brier"] == pytest.approx(replacement["probability"] ** 2)
    assert db.integrity() == before


def test_digest_uses_recovered_receipt_even_when_original_wait_is_outside_the_day(db):
    feeds, qid, end = _enroll(db)
    db.clock = lambda: end + HOUR
    initial = settlement.settle(db, qid, feeds=feeds)
    db.clock = lambda: end + 26 * HOUR
    feeds.dated = False
    outage = settlement.settle(db, qid, feeds=feeds)
    db.clock = lambda: end + 27 * HOUR
    feeds.dated = True
    recovered = settlement.settle(db, qid, feeds=feeds)
    assert initial == recovered and initial["reason"] != outage["reason"]
    assert recovered["status"] == "pending" and not db.integrity()["scores"]
    answer, _ = _answer(db, "question", question_id=qid)
    assert answer["outcome"]["judged_at"] == db.now()
    assert answer["outcome"]["reason"] == recovered["reason"]
    with db.tx() as t:
        assert polls.recent(t, iso(end), db.now())[qid]["state"] == "waiting"
        lines, _ = briefing.render(t, db.clock())
    section = "\n".join(lines).split("## 揭晓与复核")[1].split("##")[0]
    assert recovered["reason"] in section and outage["reason"] not in section, section


@pytest.mark.parametrize("withdrawn", [False, True], ids=["confirmed", "requires-review"])
def test_early_filing_is_only_a_stop_signal_until_the_complete_directory(db, withdrawn):
    feeds, qid, end = _enroll(db)
    issued = forecasting.issue(db, qid, feeds=feeds)
    feeds.hit = START + 2 * DAY
    db.clock = lambda: START + 2 * DAY + HOUR
    assert forecasting.issue(db, qid, feeds=feeds)["skipped"]
    view, text = _answer(db, "question", question_id=qid)
    assert view["status"] == "pending" and view["outcome"]["outcome"] is None
    assert view["outcome"]["evidence_ids"]
    assert view["latest"]["freeze_id"] == issued["freeze_id"]
    assert "历史" in text and "待核验" in text and not db.integrity()["scores"]
    (row,) = checkpoints.report(db)["rows"]
    assert row["holds"] == ["observed"] and not row["baseline_pair"]
    if withdrawn:
        feeds.hit = None
    db.clock = lambda: end + 3 * DAY
    result = settlement.settle(db, qid, feeds=feeds)
    before = db.integrity()
    final, explanation = _answer(db, "question", question_id=qid)
    overview, headline = _answer(db, "overview")
    weekly, _ = _answer(db, "performance", horizon="7d")
    expected = "review" if withdrawn else "verified"
    assert result["status"] == final["status"] == overview["items"][0]["status"] == expected
    if withdrawn:
        assert final["outcome"]["outcome"] is None and not weekly["n"] and not before["scores"]
        assert "待人工复核" in explanation and "待人工复核" in headline
        assert "已核验为" not in explanation
        assert set(view["outcome"]["evidence_ids"]) <= set(final["outcome"]["evidence_ids"])
    else:
        assert final["outcome"]["outcome"] == 1 and "已核验为是" in explanation
        assert "已核验为是" in headline and before["scores"] > 0
        # The filing was public two days after issue, too early for seven days of lead.
        assert weekly["n"] == weekly["disqualified"] == 1 and not weekly["answered"]
    assert db.integrity() == before


def test_read_clock_between_last_wait_and_verification_cannot_expose_later_result(db):
    feeds, qid, end = _enroll(db)
    forecasting.issue(db, qid, feeds=feeds)
    db.clock = lambda: end + HOUR
    waiting = settlement.settle(db, qid, feeds=feeds)
    assert waiting["status"] == "pending"
    db.clock = lambda: end + 3 * DAY
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    live, _ = _answer(db, "question", question_id=qid)
    assert live["status"] == "verified" and live["outcome"]["outcome"] == 0
    earlier = Ledger(db.config, clock=lambda: end + 2 * HOUR)
    assert science.report(earlier, "benchmark", "7d")["primary"]["service"]["n"] == 0
    assert checkpoints.report(earlier)["windows"][0]["pending"] == 1
    with earlier.tx() as t:
        (summary,) = views.world(t, earlier.now())[0]["questions"]
    detail = views.detail(earlier, qid)
    response, text = _answer(earlier, "question", question_id=qid)
    assert [q["status"] for q in (summary, detail, response)] == ["pending"] * 3, text
    assert summary["outcome"] is detail["outcome"] is response["outcome"]["outcome"] is None
    assert detail["forecasts"][0]["brier"] is None
    assert waiting["reason"] in text and "已核验为否" not in text


def test_later_quarantine_cannot_rewrite_what_the_same_earlier_briefing_reported(db):
    feeds = Filings(db)
    feeds.ages = MIXED_INTERVALS
    _, qid, _ = _enroll(db, feeds=feeds)
    first = forecasting.issue(db, qid, feeds=feeds)
    db.clock = lambda: START + 8 * DAY
    update = forecasting.issue(db, qid, feeds=feeds, reason="临近截止重新估计")
    assert update["probability"] != first["probability"]
    as_of = db.clock() + MINUTE
    db.clock = lambda: as_of
    original, _ = _answer(db, "question", question_id=qid)
    assert original["latest"]["freeze_id"] == update["freeze_id"]
    db.clock = lambda: as_of + HOUR
    operations.quarantine(db, update["freeze_id"], "后续发现申报分类待查")
    current, _ = _answer(db, "question", question_id=qid)
    assert current["study_excluded"] and current["latest"]["freeze_id"] == first["freeze_id"]

    earlier = Ledger(db.config, clock=lambda: as_of)
    with earlier.tx() as t:
        lines, stats = briefing.render(t, as_of)
        (summary,) = views.world(t, earlier.now())[0]["questions"]
    assert stats["changes"] == 1 and not stats["excluded"]
    assert update["freeze_id"] in "\n".join(lines)
    historical, text = _answer(earlier, "question", question_id=qid)
    assert historical["latest"]["freeze_id"] == update["freeze_id"], text
    assert not summary["study_excluded"] and summary["probability"] == update["probability"]
    assert historical["latest"]["previous"] == first["probability"]


def _notice(db, url, content, **metadata):
    return EvidenceStore(db).collect(
        Source(
            url=url,
            title="发布安排",
            summary="本期发布安排有变动",
            source="合成发布机构",
            fetched_at=db.clock(),
            source_date=db.clock(),
            trust="official",
            retention="facts",
            content=dumps(content),
            metadata=metadata,
        ),
        structured=True,
    )["id"]


def test_changed_release_calendar_stops_the_ordinary_open_forecast_in_both_answers(db):
    db.clock = lambda: calendar_examples.NOW
    feed = series._macro(db, "UNRATE")
    proposal = contracts.propose(feed, now=db.clock())
    qid = proposal.enroll(db, "benchmark")
    signed = forecasting.issue(db, qid, feeds=sources.Feeds(db, settings=object()), feed=feed)
    assert signed["decision"] == "forecast"
    q, rule, _ = events.question(db, qid)
    db.clock = lambda: calendar_examples.NOW + HOUR
    entries = {rule.period: iso(rule.window_end - DAY)}
    url = calendars.EMPLOYMENT
    eid = _notice(db, url, entries, parser=calendars._PARSER)
    state = dict(url=url, entries=entries, evidence_id=eid)
    assert calendars._record(db, url, state, db.now())["mismatches"] == 1
    with db.tx() as t:
        assert calendars.lookup(t, rule.metric, rule.period, db.clock())[1] == rule.window_end - DAY
        with pytest.raises(ValueError, match="暂停签发"):
            forecasting._check_open(t, q, db.now())
    (row,) = checkpoints.report(db)["rows"]
    assert row["holds"] == ["calendar"] and not row["baseline_pair"]
    before = db.integrity()
    detail, answer = _answer(db, "question", question_id=qid)
    overview, headline = _answer(db, "overview")
    assert detail["outcome"]["outcome"] is None and overview["count"] == 1
    assert db.integrity() == before
    # The overview preamble always says it prioritizes reviews, even on an empty queue.
    unmarked = [
        text
        for text in (answer, headline.partition("\n")[2])
        if not any(word in text for word in ("复核", "暂停", "停报", "停止出报", "改期"))
    ]
    assert not unmarked, "\n".join(unmarked)


def test_confirmed_cancellation_is_terminal_even_without_a_binary_label(db):
    db.clock = lambda: calendar_examples.NOW
    qid = calendar_examples.enroll(db)
    q, rule, _ = events.question(db, qid)
    db.clock = lambda: rule.window_end + HOUR
    assert checkpoints.report(db)["windows"][0]["pending"] == 1
    eid = _notice(db, rule.source, {"cancelled": rule.period})
    fact = rules.Observation(
        **rule.model_dump(include=rules.Observation.model_fields.keys() - {"version"}),
        kind="cancelled",
        evidence_id=eid,
        published_at=db.clock(),
        available_at=db.clock(),
        retrieved_at=db.clock(),
        version=rule.expected_version,
    )
    verdict = rules.resolve(rule, [fact], now=db.clock())
    assert verdict.status == "void"
    settlement._post(db, q, rule, verdict, [fact], db.clock(), [eid])
    detail, text = _answer(db, "question", question_id=qid)
    assert detail["status"] == "void" and "已作废" in text
    metrics, summary = _answer(db, "performance", horizon="7d")
    assert not metrics["n"] and not db.integrity()["scores"]
    progress = checkpoints.report(db)
    assert progress["windows"][0]["registered"] == 1
    assert not progress["rows"] and not progress["windows"][0]["pending"], summary
    assert "仍有 1 道未决题" not in summary


def test_domain_answer_distinguishes_real_coverage_from_an_identical_fallback_loss(db):
    feeds = Filings(db)
    # Four short and four long intervals give a genuine statistical estimate of one half.
    feeds.ages = MIXED_INTERVALS
    _, qid, end = _enroll(db, feeds=feeds)
    issued = forecasting.issue(db, qid, feeds=feeds)
    assert issued["probability"] == events.PLAN["fallback"]
    db.clock = lambda: end + 3 * DAY
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    original, _ = _answer(db, "performance", horizon="7d")
    _, covered = _answer(db, "performance", horizon="7d", domain="corporate")
    assert original["answered"] == original["n"] == 1 and not original["substituted"]
    db.clock = lambda: end + 4 * DAY
    operations.quarantine(db, issued["freeze_id"], "历史申报样本归属待查")
    current, _ = _answer(db, "performance", horizon="7d")
    _, fallback = _answer(db, "performance", horizon="7d", domain="corporate")
    assert current["n"] == current["substituted"] == 1 and not current["answered"]
    assert current["brier"] == original["brier"] and current["answered_brier"] is None
    assert fallback != covered, fallback
    assert any(word in fallback for word in ("替代", "作答", "覆盖", "隔离")), fallback


def test_empty_original_window_does_not_erase_a_real_independent_comparison(db):
    panels._panel_question(db, "awaiting first release", 20, length=60)
    db.clock = lambda: rows.at(30)
    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    qid, rule = panels._panel_question(db, "extension", 31, extended=True)
    with db.tx(write=True) as t:
        panels._freeze_with_local_receipt(t, qid, rule)
    db.clock = lambda: rows.at(53)
    stats, text = _answer(db, "performance", horizon="7d")
    pair = next(r for r in stats["comparisons"] if r["arm"] == "zero_shot")
    assert stats["n"] == 0 and stats["selection"] == events.PLAN["selection"]
    assert pair["test_kind"] == "independent" and pair["n"] == pair["denominator"] == 1
    assert not pair["can_claim"]
    assert "扩展" in text and "零样本" in text, text
    assert f"{pair['service_brier']:.4f}" in text and f"{pair['brier']:.4f}" in text


def test_market_comparison_discloses_its_own_matching_denominator(db):
    db.clock = lambda: rows.at(30)
    with db.tx(write=True) as t:
        discovery.register_extension(t, db.now())
    # Two eligible UNRATE questions, one matching quote. A third question is out of scope.
    for day, name in enumerate(("paired", "unquoted", "other-series"), start=31):
        metric = "PAYEMS" if name == "other-series" else "UNRATE"
        qid, rule = panels._panel_question(db, name, day, metric=metric)
        with db.tx(write=True) as t:
            rows.freeze(t, qid, day=day + 1)
            if name == "paired":
                panels._panel_quote(t, qid, rule, day + 1)
            panels._panel_settle(t, qid, rule)
    db.clock = lambda: rows.at(60)
    before = db.integrity()
    stats, text = _answer(db, "performance", horizon="7d")
    market = next(r for r in stats["comparisons"] if r["arm"] == "market")
    assert (stats["n"], market["denominator"], market["n"]) == (3, 2, 1)
    assert not market["can_claim_market"] and db.integrity() == before
    market_text = "\n".join(line for line in text.splitlines() if "市场" in line)
    assert f"{market['brier']:.4f}" in market_text
    assert f"{market['service_brier']:.4f}" in market_text
    # A paired count alone cannot distinguish full matching from half coverage.
    assert re.search(r"(?<![\d.])2(?![\d.])|50(?:\.0+)?%", market_text), text
