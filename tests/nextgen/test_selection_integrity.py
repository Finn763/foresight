"""The clock may be clarified once, but never overrides the agent's choice."""

import json
from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest
import test_radar as radar_cases
from test_science_review import START, Index, _review_ledger

from predictor.nextgen import contracts, discovery, news, radar
from predictor.nextgen.common import dumps, iso
from predictor.nextgen.sources import DataError


@pytest.mark.parametrize(
    "content,review",
    [
        ("并非已经公布，只是影响范围不明确", False),
        ("结果并未确定，证据不足", False),
        ("距离目标日期太远，需求不大", False),
        ("上一次发行已经发生，本次影响范围有限", False),
        ("无法确认是否已经公布", False),
        ("预测窗口已截止，目标已发布", True),
        ("事件已发生", True),
        ("结果已经公布，无法预测", True),
        ("候选的截止日期已过", True),
        ("The deadline has passed", True),
        ("The result has not been published", False),
    ],
)
@pytest.mark.parametrize("elapsed", [0, 65])
def test_reconsider_only_false_time_claims(tmp_path, monkeypatch, content, review, elapsed):
    db = _review_ledger(tmp_path)
    db.config.search_enabled = False
    feed = Index(db).fetch("tech:transformers")
    idea = contracts.live_proposal(db, feed)
    monkeypatch.setattr(discovery, "_candidates", lambda *args: ([idea], []))
    seen = []

    class Skip:
        enabled = True
        calls = []

        def ask(self, purpose, prompt, req, **kw):
            seen.append(json.loads(dumps(req)))
            db.clock = lambda: START + timedelta(seconds=elapsed)
            return dict(choice="skip", value=content, risk="风险较小", research="核对目录")

    result = discovery.discover(db, "tech", client=Skip(), feeds=Index(db))
    assert result["decision"] == "skip" and result["question_id"] is None
    assert len(seen) == 1 + int(review) and not db.integrity()["questions"]
    with db.tx() as t:
        row = json.loads(t.scalar("SELECT candidates FROM discoveries"))
        assert len(row["time_review"]) == int(review)
    if review:
        clock = seen[-1]["clock_audit"]["1"]
        assert clock["deadline"] == iso(idea.deadline)
        assert clock["window_start"] == iso(idea.rule.window_start)
        assert clock["last_seen"] == feed.last["at"]
        assert clock["phase"] == ("open" if elapsed else "upcoming")


def test_publication_must_have_a_correct_weekday_and_precede_the_actual_response(tmp_path):
    db = _review_ledger(tmp_path)
    db.clock = lambda: radar_cases.NOW
    received = db.clock() - timedelta(minutes=2)
    stamps = [
        "Tue, 26 Dec 2026 09:00:00 +0000",
        format_datetime(db.clock()),
        format_datetime(received - timedelta(minutes=1)),
    ]
    xml = (
        "<rss><channel>"
        + "".join(
            f"<item><pubDate>{stamp}</pubDate><title>News {i}</title>"
            f"<link>https://example.org/{i}</link></item>"
            for i, stamp in enumerate(stamps)
        )
        + "</channel></rss>"
    )

    def run(date):
        return news.search(
            db,
            "release",
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text=xml, headers={"Date": date})
            ),
        )

    (article,) = run(format_datetime(received, usegmt=True))
    assert article["title"] == "News 2"
    with db.tx() as t:
        assert t.scalar(
            "SELECT source_date FROM checks WHERE evidence_id=?", [article["id"]]
        ) == iso(received)
    for bad in ("Tue, 26 Dec 2026 09:00:00 GMT", format_datetime(db.clock() + timedelta(hours=1))):
        with pytest.raises(DataError):
            run(bad)
    assert db.integrity()["evidence"] == 1


def test_directory_updates_or_intervening_enrollments_block_the_old_candidate(
    tmp_path, monkeypatch
):
    db = _review_ledger(tmp_path)
    db.clock = lambda: radar_cases.NOW
    db.config.search_enabled = True
    pkg = "glacier"
    name = "tech:" + pkg
    history = radar_cases._history(pkg)
    feeds, _ = radar_cases._feeds(
        db,
        {
            radar_cases.RSS: radar_cases._rss(radar_cases._item(pkg)),
            radar_cases._project(pkg): history,
        },
    )
    (lead,) = radar.suggestions(db, "tech", feeds=feeds)
    monkeypatch.setattr(radar, "suggestions", lambda *a, **k: [lead])
    monkeypatch.setattr(discovery, "search", lambda *a, **k: [])
    monkeypatch.setattr(discovery, "_candidates", lambda *args: ([], []))
    before = feeds.fetch(name)

    class Concurrent:
        enabled = True
        calls = []

        def ask(self, *args, **kwargs):
            assert not self.calls
            self.calls.append(dict(purpose="discover"))
            contracts.live_proposal(db, before).enroll(db, "user")
            return dict(choice="1", value="升级规划", risk="兼容", research="查验源文件")

    agent = Concurrent()
    decision = discovery.discover(db, "tech", client=agent, widen=True, feeds=feeds)
    assert decision["skipped"] and len(agent.calls) == 1
    assert db.integrity()["questions"] == 1 and not db.integrity()["jobs"]
    with db.tx() as t:
        assert t.scalar("SELECT cohort FROM questions") == "user"
    lead["evidence_ids"][-1] = "src_unrelated"
    with pytest.raises(DataError, match="线索|快照|目录|证据"):
        discovery.discover(db, "tech", client=agent, widen=True, feeds=feeds, token="again")
    assert len(agent.calls) == 1
