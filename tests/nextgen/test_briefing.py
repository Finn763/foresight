from datetime import timedelta

import pytest
from test_science_review import START, Index, _enroll, _review_ledger

from predictor.nextgen import briefing, forecasting, jobs, operations, views
from predictor.nextgen.common import iso


def test_event_summary_separates_unresolved_from_completed_and_shows_small_changes():
    base = dict(
        status="open",
        previous=None,
        probability=0.4,
        event_title="A",
        question_id="q_a",
    )
    rows = [
        base,
        dict(base, status="pending", previous=0.4),
        dict(base, event_title="B 正式发行", question_id="q_b", previous=0.42),
        dict(base, event_title="C 正式发行", question_id="q_c", previous=0.39),
        dict(base, previous=0.40000001),
        dict(base, previous=0.6, probability=None),
        dict(base, status="verified", previous=1.0),
        dict(base, status="review", previous=0.1),
        dict(base, status="void", previous=0.3),
    ]
    original = [item.copy() for item in rows]
    text = briefing.event_summary(rows)
    assert "6 道未决" in text and "已核验 1" in text and "复核 1" in text and "作废 1" in text
    assert "2 道" in text and "42.00% → 40.00%" in text and "39.00% → 40.00%" in text
    assert "q_a" not in text and text.index("q_b") < text.index("q_c")
    assert "B 正式发行" in text and "C 正式发行" in text
    assert rows == original


def test_event_summary_does_not_claim_a_change_without_a_predecessor():
    text = briefing.event_summary([dict(status="open", probability=0.75, previous=None)])
    assert "1 道未决" in text and "没有" in text and "→" not in text


def test_top_items_span_available_domains_and_disclose_selection():
    base = dict(
        status="open",
        deadline=iso(START + timedelta(days=10)),
        previous=None,
        probability=0.5,
        decision="forecast",
    )
    rows = [dict(base, domain="tech", index=n) for n in range(8)]
    for domain in ("corporate", "price", "macro", "supply"):
        rows.append(dict(base, domain=domain))
    rows[-2].update(deadline=iso(START + timedelta(hours=5)))
    rows[-1].update(previous=0.8)
    selected = briefing.shortlist(rows, START)
    assert [item["domain"] for item in selected[:2]] == ["supply", "macro"]
    assert len(selected) == 7 and set(r["domain"] for r in selected[:5]) == set(briefing.DOMAINS)
    assert "两天" in selected[1]["attention"] and "-30.00" in selected[0]["attention"]
    assert all("attention" not in x for x in rows)
    assert selected[2]["index"] == 0


def test_report_shows_valid_updates_and_held_batches_separately(tmp_path):
    db = _review_ledger(tmp_path)
    feeds = Index(db)
    qid, rule = _enroll(db, feeds)
    first = forecasting.issue(db, qid, token="first", feeds=feeds)
    db.clock = lambda: START + timedelta(hours=1)
    feeds.server_at = db.clock()
    second = forecasting.issue(db, qid, token="second", feeds=feeds)
    assert first["freeze_id"] != second["freeze_id"]
    operations.quarantine(db, first["freeze_id"], "测试，发现数据错配")
    original = db.integrity()
    result = operations.digest(db)
    body = (db.home / "daily-brief.md").read_text(encoding="utf-8")
    live, archive = body.split("## 已隔离的历史签发")
    assert first["freeze_id"] not in live and first["freeze_id"] in archive
    assert second["freeze_id"] in live and "上一轮已隔离" in live
    assert result["changes"] == result["updated_questions"] == result["excluded"] == 1
    assert (db.home / "reports" / (db.now()[:10] + ".md")).read_text(encoding="utf-8") == body
    assert views.detail(db, qid)["forecasts"][0]["previous"] is None
    with db.tx() as t:
        assert views.world(t, db.now())[0]["questions"][0]["previous"] is None
    assert original == db.integrity()


def test_report_cannot_publish_after_ownership_changed(tmp_path):
    db = _review_ledger(tmp_path)

    def reject(t):
        raise jobs.LostLease("lease changed")

    with pytest.raises(jobs.LostLease):
        operations.digest(db, lease=reject)
    assert not (db.home / "daily-brief.md").exists() and not (db.home / "reports").exists()


def test_free_text_cannot_insert_section_or_image_in_private_report():
    text = briefing._safe("标题\n## 其他 ![推测](https://example.org) <img>")
    assert "\n" not in text and "![" not in text and "<img>" not in text


def test_digest_separates_latest_judgment_from_prior_wait_and_later_withdrawal(tmp_path):
    from predictor.nextgen import settlement

    db = _review_ledger(tmp_path)
    feeds = Index(db)
    qid, rule = _enroll(db, feeds)
    forecasting.issue(db, qid, feeds=feeds)
    db.clock = lambda: rule.window_end + timedelta(days=3)
    assert settlement.settle(db, qid, feeds=feeds)["status"] == "pending"
    db.clock = lambda: rule.window_end + timedelta(days=3, hours=1)
    feeds.server_at = db.clock()
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    with db.tx() as t:
        lines, stats = briefing.render(t, db.clock())
    news = "\n".join(lines).split("## 揭晓与复核")[1].split("##")[0]
    assert stats["reviews"] == 2 and stats["review_questions"] == 1
    assert news.count("transformers") == 1 and "已核验为否" in news and "此前 1 次" in news
    assert "**待证据**" not in news
    db.clock = lambda: rule.window_end + timedelta(days=5)
    with db.tx(write=True) as t:
        rid = t.scalar("SELECT id FROM resolutions WHERE question_id=?", [qid])
        t.insert(
            "exclusions",
            id="dispute",
            resolution_id=rid,
            created_at=db.now(),
            reason="证据出现新冲突",
        )
        lines, stats = briefing.render(t, db.clock())
    text = "\n".join(lines)
    assert "证据出现新冲突" in text and "已隔离" in text
    assert "已核验为否" not in text and stats["review_questions"] == 1


def test_digest_marks_recovered_research_and_coalesces_repeated_alerts(tmp_path):
    from predictor.nextgen.sources import DataError

    db = _review_ledger(tmp_path)
    feeds = Index(db)
    qid, _ = _enroll(db, feeds)

    def offline(*args, **kwargs):
        raise DataError("临时断网")

    with pytest.MonkeyPatch.context() as m:
        m.setattr(feeds, "request", offline)
        for n in range(2):
            db.clock = lambda n=n: START + timedelta(minutes=n)
            with pytest.raises(DataError):
                forecasting.issue(db, qid, token=f"failed-{n}", feeds=feeds)
            with db.tx(write=True) as t:
                t.insert(
                    "alerts",
                    id=f"notice-{n}",
                    level="important",
                    title="同一来源",
                    detail="未连接",
                    question_id=qid,
                    created_at=db.now(),
                )
    db.clock = lambda: START + timedelta(minutes=2)
    feeds.server_at = db.clock()
    forecasting.issue(db, qid, token="recovered", feeds=feeds)
    with db.tx() as t:
        lines, stats = briefing.render(t, db.clock())
    body = "\n".join(lines)
    assert "失败 2 次" in body and "此后已签发" in body
    assert stats["alerts"] == 2 and body.count("同一来源") == 1
    assert "同类提醒 2 次" in body
