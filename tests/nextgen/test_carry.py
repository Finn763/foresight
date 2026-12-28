"""仅使用合成导出、临时 SQLite 和无网络的官方接口替身。"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from predictor.nextgen import carry, legacy
from predictor.nextgen.common import Config, dumps, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore

NOW = datetime(2026, 12, 1, tzinfo=UTC)
CID = "0x" + "1" * 64
QID = "0x" + "2" * 64
TX = "0x" + "3" * 64


@pytest.fixture
def db(tmp_path):
    config = Config.model_construct(home=tmp_path, offline=False, search_enabled=True)
    ledger = Ledger(config, clock=lambda: NOW)
    ledger.init()
    return ledger


def question(i=1, *, market=False, grade="follow_up", days=2, **fields):
    return (
        dict(
            question_id=i,
            grade=grade,
            title="Nvidia 会宣布新一轮合作吗？",
            is_public=False,
            origin="polymarket" if market else "autopick",
            eligible_v2=False,
            market_id=str(9000 + i) if market else None,
            legacy_outcome=None,
            basis="pending",
            created_at=iso(NOW - timedelta(days=8)),
            opens_at=iso(NOW - timedelta(days=7)),
            closes_at=iso(NOW + timedelta(days=days)),
            resolution_class="B",
            flags=["legacy_rule_not_frozen"],
            resolution_spec_sha256="f" * 64,
            pm_comparison="unverified" if market else None,
        )
        | fields
    )


def export(db, questions, *, changes=None, folder=None):
    folder = folder or db.home / "legacy"
    folder.mkdir(exist_ok=True)
    pm = []
    queue = []
    for q in questions:
        change = (changes or {}).get(q["question_id"], {})
        end = None
        if q["origin"] == "polymarket":
            m = dict(
                question_id=q["question_id"],
                market_id=q["market_id"],
                condition_id=CID,
                status="pending",
                comparison=q["pm_comparison"],
                end_at=q["closes_at"],
                legacy_outcome=q["legacy_outcome"],
                eligible_v2=False,
                market_outcome=None,
            )
            m.update(change)
            end = m["end_at"]
            pm.append(m)
        if q["grade"] == "follow_up":
            task = {
                k: q[k]
                for k in (
                    "question_id",
                    "title",
                    "origin",
                    "market_id",
                    "flags",
                    "is_public",
                    "eligible_v2",
                    "closes_at",
                )
            }
            queue.append(
                dict(
                    **task,
                    action="review_and_refreeze",
                    market_end_at=end,
                    review_by=min(q["closes_at"], end or q["closes_at"]),
                )
            )
    report = dict(
        protocol=legacy.PROTOCOL,
        source_sha256="b" * 64,
        eligible_v2=False,
        as_of=iso(NOW - timedelta(hours=1)),
        v2_scored=0,
        v2_training_rows=0,
        counts=dict(questions=len(questions), follow_up=len(queue)),
        polymarket=dict(total=len(pm)),
        pm_snapshot="d" * 64,
    )
    files = {
        k + ".jsonl": b"".join(map(legacy._json, rows))
        for k, rows in {"questions": questions, "pm_comparison": pm, "follow_up": queue}.items()
    }
    legacy._publish(folder, report, files, False)
    return folder


def reviews(db, limit=100):
    with db.tx() as t:
        return {r["question_id"]: r for r in carry.list_reviews(t, limit)}


def isolated(db):
    counts = db.integrity()
    for table in (
        "questions",
        "registrations",
        "events",
        "readings",
        "research",
        "timeline",
        "signals",
        "adjudications",
        "resolutions",
        "scores",
        "forecasts",
        "quotes",
        "market_checks",
        "experiments",
        "lessons",
        "expenses",
        "hypotheses",
        "updates",
    ):
        assert not counts[table], table


def test_import_by_identity_with_sticky_conflict_and_preserved_rules(db):
    rows = [
        question(1),
        question(2, market=True),
        question(3, days=-1, grade="overdue"),
        question(4, grade="quarantine", basis="llm", legacy_outcome=True, flags=["llm_label"]),
        question(
            5,
            market=True,
            grade="conflict",
            basis="llm_fallback",
            legacy_outcome=False,
            flags=["labeled_while_market_pending", "llm_label"],
        ),
        question(
            6, market=True, grade="externally_resolved", pm_comparison="previously_unresolved"
        ),
        question(
            7,
            market=True,
            grade="conflict",
            pm_comparison="mismatch",
            basis="manual_or_other",
            legacy_outcome=True,
            flags=["pm_mismatch"],
        ),
    ]
    folder = export(
        db,
        rows,
        changes={
            2: {"end_at": iso(NOW + timedelta(hours=3))},
            6: {"status": "corroborated", "market_outcome": False},
            7: {"status": "corroborated", "market_outcome": False},
        },
    )
    snapshot = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    counts = carry.import_watchlist(db)
    assert counts["imported"] == 7 and counts["follow_up"] == 2
    assert counts["pm_pending"] == 2 and counts["tracking"] == 4
    assert carry.import_watchlist(db, folder)["imported"] == 0
    assert {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()} == snapshot
    listed = reviews(db)
    assert set(listed) == {f"legacy-{i}" for i in (1, 2, 3, 4, 5, 7)}
    assert set(listed["legacy-1"]) == {
        "question_id",
        "title",
        "created_at",
        "reason",
        "deadline",
        "origin",
        "status",
    }
    assert listed["legacy-2"]["deadline"] == iso(NOW + timedelta(hours=3))
    assert "逾期" in listed["legacy-3"]["reason"]
    assert "模型" in listed["legacy-4"]["reason"]
    assert listed["legacy-5"]["status"] == listed["legacy-7"]["status"] == "conflict"
    assert len(reviews(db, 2)) == 2 and not reviews(db, 0)
    with db.tx() as t:
        meta = json.loads(t.scalar("SELECT metadata FROM watchlist WHERE id='legacy-1'"))
        assert meta["resolution_spec_sha256"] == "f" * 64 and meta["is_public"] is False
        assert meta["eligible_v2"] is False and "legacy_outcome" not in meta
    isolated(db)


def test_lead_persists_in_manual_queue_through_outage_and_quiet_round(db, monkeypatch):
    export(db, [question(days=8)])
    carry.import_watchlist(db)
    mock_http(monkeypatch, lambda req: rss())
    assert carry.follow(db)["leads"] == 1
    db.clock = lambda: NOW + timedelta(hours=25)
    mock_http(monkeypatch, lambda req: httpx.Response(503))
    assert carry.follow(db)["failed"] == 1
    db.clock = lambda: NOW + timedelta(hours=27)
    mock_http(monkeypatch, lambda req: rss("Other news"))
    assert carry.follow(db)["leads"] == 0
    item = reviews(db)["legacy-1"]
    assert item["status"] == "review" and "已有" in item["reason"]
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM watch_checks WHERE evidence_id IS NOT NULL") == 1
    isolated(db)


def test_filtered_subjects_and_cross_language_intent():
    def related(title, headline):
        return carry._related(carry._terms(title), carry._terms(headline))

    assert related("美联储会宣布加息吗", "Federal Reserve issues FOMC statement")
    assert related("特斯拉会完成收购吗", "Tesla closes deal with supplier")
    assert not related("Nvidia 会被罚款吗", "Nvidia launches a new chip partnership")
    assert not related("中国是否调整机器人 Robot 出口管制", "China restricts chip exports")
    assert not related("苹果是否发布新品", "Tesla releases results")


def test_resuming_checks_and_late_arriving_new_evidence(db, monkeypatch):
    export(db, [question(1, days=50), question(2, days=60, title="苹果公司会发布新品吗")])
    carry.import_watchlist(db)
    mock_http(monkeypatch, lambda req: rss("General market news"))
    assert carry.follow(db, 1)["checked"] == 1
    assert carry.import_watchlist(db)["imported"] == 0
    db.clock = lambda: NOW + timedelta(minutes=1)
    mock_http(monkeypatch, lambda req: rss())
    assert carry.follow(db, 1)["leads"] == 1
    assert reviews(db)["legacy-1"]["status"] == "lead"
    assert carry.follow(db, 1)["checked"] == 1
    assert carry.follow(db)["checked"] == 0
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(DISTINCT watch_id) FROM watch_checks") == 2
        assert t.scalar("SELECT COUNT(*) FROM watch_checks") == 3
    isolated(db)


def test_candidate_hints_are_local_and_never_imply_identical_contracts(db):
    cases = [
        ("美联储会宣布加息吗", ["macro:DFEDTARU"]),
        ("美国非农就业初值会下降吗", ["macro:PAYEMS"]),
        ("Tesla 宣布合并协议", ["corporate:0001318605:1.01"]),
        ("比特币会突破 15 万美元吗", ["price:BTC-USD:3600"]),
        ("美国商务部是否发布出口管制规则", ["supply:bis"]),
        ("美国商务部会修订出口额吗", []),
        ("美国 EIA 原油库存下降", []),
        ("中国 CPI 同比上升", []),
        ("Nvidia 提交 10-Q/10-K", ["corporate:0001045810:10-Q", "corporate:0001045810:10-K"]),
    ]
    export(db, [question(i, title=title) for i, (title, _) in enumerate(cases, 1)])
    carry.import_watchlist(db)
    with db.tx() as t:
        for i, (_, adapters) in enumerate(cases, 1):
            row = t.one("SELECT * FROM watchlist WHERE id=?", [f"legacy-{i}"])
            assert json.loads(row["metadata"])["candidate_adapters"] == adapters
            assert row["eligibility"] == "legacy_only"
    assert len(reviews(db)) == len(cases)
    isolated(db)


def test_foreign_watch_and_invalid_time_window_do_not_trigger_requests(db, monkeypatch):
    export(db, [question(1, grade="quarantine", flags=["invalid_window"], days=-10)])
    carry.import_watchlist(db)
    with db.tx(write=True) as t:
        t.insert(
            "watchlist",
            id="other",
            origin="other",
            original_id="1",
            title="外部",
            deadline=db.now(),
            eligibility="legacy_only",
            metadata="{}",
            created_at=db.now(),
        )
    calls = mock_http(monkeypatch, lambda _: pytest.fail("禁止读网"))
    assert carry.follow(db)["skipped"] and not calls
    assert list(reviews(db)) == ["legacy-1"]
    assert reviews(db)["legacy-1"]["status"] == "review"


def test_negative_risk_checks_request_and_conflicting_prices(db, monkeypatch):
    export(db, [question(market=True)])
    carry.import_watchlist(db)
    gamma = market(negRisk=True, negRiskRequestID=TX)
    mock_market(monkeypatch, gamma, [data(question_id=QID)])
    assert not carry.follow(db)["settled"]
    db.clock = lambda: NOW + timedelta(hours=3)
    mock_market(monkeypatch, gamma, [data(question_id=TX)])
    assert carry.follow(db)["settled"] == 1
    isolated(db)


def rss(title="Nvidia launches strategic partnership", when="Mon, 30 Nov 2026 12:00:00 GMT"):
    return httpx.Response(
        200,
        text=f"""<rss><channel><item>
        <title>{title}</title><link>https://example.org/report?utm_source=rss</link>
        <pubDate>{when}</pubDate><description>never retain article bodies</description>
        </item></channel></rss>""",
    )


def test_rss_fixed_channels_local_match_and_priority_no_private_queries(db, monkeypatch):
    export(
        db,
        [
            question(1, days=40, title="Nvidia 会宣布新合作吗 私人内部代号"),
            question(2, days=2, title="Nvidia 会被罚款吗"),
            question(3, days=1, title="苹果会发布新品吗"),
        ],
    )
    carry.import_watchlist(db)
    calls = mock_http(monkeypatch, lambda req: rss())
    run = carry.follow(db, 1)
    assert run["checked"] == 1 and run["leads"] == 1
    assert set(calls) <= set(carry.news.SYNDICATION)
    assert all("?" not in u and "nvidia" not in u.lower() for u in calls)
    assert "私人" not in dumps(run)
    assert reviews(db)["legacy-1"]["status"] == "lead"
    assert carry.follow(db, 2)["leads"] == 0
    assert carry.follow(db)["checked"] == 0
    with db.tx() as t:
        record = t.one("SELECT e.* FROM evidence e JOIN watch_checks w ON w.evidence_id=e.id")
        assert record["retention"] == "metadata" and record["url"] == "https://example.org/report"
        assert t.scalar("SELECT COUNT(*) FROM watch_checks WHERE evidence_id IS NOT NULL") == 1
    store = EvidenceStore(db)
    assert "article" not in store.body(record) and "私人" not in dumps(record)
    with pytest.raises(ValueError, match="citation-only"):
        store.read(record["id"], as_of=db.clock())
    isolated(db)


def test_no_feed_disabled_in_config_or_no_body_fails_safely(db, monkeypatch):
    export(db, [question()])
    carry.import_watchlist(db)
    calls = mock_http(monkeypatch, lambda req: httpx.Response(429, text="secret=do-not-log"))
    db.config.search_enabled = False
    assert carry.follow(db)["checked"] == 0 and not calls
    db.config.search_enabled = True
    result = carry.follow(db)
    assert result["failed"] == 1 and result["feed_errors"] == len(calls) > 0
    assert "do-not-log" not in dumps(reviews(db))
    assert reviews(db)["legacy-1"]["status"] == "retry"
    db.clock = lambda: NOW + timedelta(hours=1)
    mock_http(monkeypatch, lambda req: rss("Nvidia investigates chip shortage"))
    assert carry.follow(db)["failed"] == 0
    assert reviews(db)["legacy-1"]["status"] == "watching"
    isolated(db)


@pytest.mark.parametrize(
    "title,when",
    [
        ("Nvidia partnership confirmed", "Mon, 30 Nov 2027 12:00:00 GMT"),
        ("Nvidia partnership betting odds", "Mon, 30 Nov 2026 12:00:00 GMT"),
        ("Nvidia partnership confirmed", "invalid time"),
    ],
)
def test_rss_never_relies_on_future_market_or_missing_dates(db, monkeypatch, title, when):
    export(db, [question()])
    carry.import_watchlist(db)
    mock_http(monkeypatch, lambda req: rss(title, when))
    result = carry.follow(db)
    assert result["leads"] == 0
    assert db.integrity()["evidence"] == 0
    isolated(db)


def test_rule_change_between_polls_requires_manual_review(db, monkeypatch):
    export(db, [question(market=True)])
    carry.import_watchlist(db)
    mock_market(monkeypatch, market(closed=False, description="rule 1"), [data(status="posed")])
    assert not carry.follow(db)["settled"]
    db.clock = lambda: NOW + timedelta(hours=5)
    mock_market(monkeypatch, market(description="rule 2"), [data()])
    assert carry.follow(db)["settled"] == 1
    assert reviews(db)["legacy-1"]["status"] == "settled_review"
    assert db.integrity()["watch_checks"] == 2
    assert not carry.import_watchlist(db)["imported"]
    assert reviews(db)["legacy-1"]["status"] == "settled_review"
    isolated(db)


def test_concurrent_result_does_not_replace_newer_check(db):
    export(db, [question()])
    carry.import_watchlist(db)
    with db.tx() as t:
        snapshot = carry._watches(t)[0]
    assert carry._record(db, snapshot, ("review", "已复核", None))
    db.clock = lambda: NOW + timedelta(hours=5)
    assert not carry._record(db, snapshot, ("retry", "过时的轮次", None))
    assert db.integrity()["watch_checks"] == 1
    assert reviews(db)["legacy-1"]["reason"] == "已复核"


def market(**change):
    return {
        "id": "9001",
        "closed": True,
        "conditionId": CID,
        "questionID": QID,
        "outcomes": '["No","Yes"]',
        "outcomePrices": '["1","0"]',
        "acceptingOrders": False,
        "closedTime": iso(NOW - timedelta(minutes=30)),
        "endDate": iso(NOW + timedelta(days=2)),
        "umaResolutionStatus": "resolved",
    } | change


def data(**change):
    return {
        "condition_id": CID,
        "question_id": QID,
        "price": "0",
        "status": "resolved",
        "transaction_hash": TX,
        "resolved_at": iso(NOW - timedelta(minutes=10)),
    } | change


def mock_http(monkeypatch, reply):
    calls = []

    def send(client, request, **kwargs):
        calls.append(str(request.url))
        assert request.method == "GET"
        assert not request.headers.get("Authorization")
        response = reply(request)
        response.request = request
        return response

    monkeypatch.setattr(httpx.Client, "send", send)
    return calls


def mock_market(monkeypatch, gamma, records, clob=None):
    def reply(request):
        if str(request.url) == legacy.GAMMA + "/9001":
            return httpx.Response(200, json=gamma)
        if str(request.url).startswith(legacy.RESOLUTIONS + "?"):
            assert request.url.params["condition"] == CID
            return httpx.Response(200, json={"data": records})
        assert str(request.url) == legacy.CLOB + CID and clob
        return httpx.Response(200, json=clob)

    return mock_http(monkeypatch, reply)


def test_final_market_evidence_is_auditable_but_never_readable(db, monkeypatch):
    export(db, [question(market=True)])
    carry.import_watchlist(db)
    calls = mock_market(monkeypatch, market(), [data()])
    run = carry.follow(db)
    assert run["settled"] == run["checked"] == run["pm_checked"] == 1
    assert not reviews(db)
    db.clock = lambda: NOW + timedelta(days=5)
    assert carry.follow(db)["checked"] == 0 and len(calls) == 2
    with db.tx() as t:
        record = t.one("SELECT e.* FROM evidence e JOIN watch_checks w ON w.evidence_id=e.id")
        assert record["isolation"] == "quote" and record["trust"] == "market"
        assert t.scalar("SELECT COUNT(*) FROM citations WHERE relation='cites'") == 1
    store = EvidenceStore(db)
    body = json.loads(store.body(record))
    assert body["gamma"]["outcomes"] == '["No","Yes"]'
    assert body["data"]["transaction_hash"] == TX
    assert body["audit"]["status"] == "corroborated"
    assert body["audit"]["eligible_v2"] is False
    for strict in (False, True):
        with pytest.raises(ValueError, match="isolation"):
            store.read(record["id"], as_of=db.clock(), strict=strict)
    isolated(db)


@pytest.mark.parametrize(
    ("gamma", "records"),
    [
        (market(closed=False), [data()]),
        (market(closed="true"), [data()]),
        (market(acceptingOrders=True), [data()]),
        (market(conditionId=QID), [data()]),
        (market(id="9002"), [data()]),
        (market(outcomePrices="[0.99999999999999999999,0]"), [data()]),
        (market(outcomePrices="[0.5,0.5]"), [data()]),
        (market(disputed=True), [data()]),
        (market(outcomes='["Up","Down"]'), [data()]),
        (market(), [data(extended_review=True)]),
        (market(), [data(resolved_at=iso(NOW + timedelta(days=1)))]),
        (market(), [data(question_id=CID)]),
        (market(), [data(transaction_hash=None)]),
        (market(), [data(price="1000000000000000000")]),
        (market(), [data(condition_id=QID)]),
        (market(), [data(), data()]),
        (market(), []),
    ],
)
def test_never_archive_when_unproven(db, monkeypatch, gamma, records):
    export(db, [question(market=True)])
    carry.import_watchlist(db)
    mock_market(monkeypatch, gamma, records)
    result = carry.follow(db)
    assert result["checked"] == 1 and result["settled"] == 0
    assert reviews(db)["legacy-1"]["status"] in {"changed", "retry"}
    assert carry.follow(db)["checked"] == 0
    isolated(db)


def test_no_question_id_requires_clob_and_does_not_erase_old_conflict(db, monkeypatch):
    export(
        db,
        [
            question(
                market=True,
                grade="conflict",
                basis="llm_fallback",
                legacy_outcome=True,
                flags=["labeled_while_market_pending"],
            )
        ],
    )
    carry.import_watchlist(db)
    clob = {
        "closed": True,
        "condition_id": CID,
        "tokens": [{"outcome": "Yes", "winner": False}, {"outcome": "No", "winner": True}],
    }
    calls = mock_market(
        monkeypatch,
        market(questionID=None),
        [data(price=None, payouts=[1000000, 0], question_id=None)],
        clob,
    )
    assert carry.follow(db)["settled"] == 1 and len(calls) == 3
    assert reviews(db)["legacy-1"]["status"] == "settled_review"
    db.clock = lambda: NOW + timedelta(days=20)
    assert carry.follow(db)["checked"] == 0
    isolated(db)


def test_malformed_market_id_is_never_interpolated(db, monkeypatch):
    export(db, [question(market=True, market_id="123?secret=important")])
    carry.import_watchlist(db)
    calls = mock_http(monkeypatch, lambda _: pytest.fail("不应访问"))
    assert not carry.follow(db)["settled"] and not calls
    assert "important" not in dumps(reviews(db))


def test_retry_isolated_per_market_then_recovers_on_deadline(db, monkeypatch):
    export(db, [question(market=True, days=0.01), question(2, market=True, days=90)])
    carry.import_watchlist(db)

    def timeout(request):
        if request.url.path.endswith("/9001"):
            raise httpx.ConnectTimeout("secret=never-log")
        if request.url.path.endswith("/9002"):
            return httpx.Response(
                200,
                json=market(
                    id="9002",
                    closed=False,
                    outcomePrices="[0.87,0.13]",
                    endDate=iso(NOW + timedelta(days=90)),
                ),
            )
        return httpx.Response(200, json={"data": [data(status="posed")]})

    calls = mock_http(monkeypatch, timeout)
    assert carry.follow(db, 1)["failed"] == 1
    assert len(calls) == 1 and "never-log" not in dumps(reviews(db))
    assert carry.follow(db, 1)["checked"] == 1
    assert carry.follow(db, 1)["checked"] == 0
    with db.tx() as t:
        assert "outcomePrices" not in EvidenceStore(db).body(t.one("SELECT * FROM evidence"))
    db.clock = lambda: NOW + timedelta(minutes=15)
    mock_market(monkeypatch, market(endDate=iso(NOW + timedelta(days=0.01))), [data()])
    assert carry.follow(db, 1)["settled"] == 1
    assert list(reviews(db)) == ["legacy-2"]
    isolated(db)


def test_manifest_corruption_and_ambiguous_rows_abort_atomically(db):
    folder = export(db, [question()])
    path = folder / "questions.jsonl"
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="哈希"):
        carry.import_watchlist(db)
    for q in (question(2, eligible_v2=True), question(1), question(2, closes_at="2027-01-01")):
        export(db, [question(), q])
        with pytest.raises(ValueError):
            carry.import_watchlist(db)
        assert not db.integrity()["watchlist"]


def test_fresh_install_and_offline_are_network_free(db, monkeypatch):
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("离线发出了请求"))
    assert carry.import_watchlist(db)["imported"] == 0
    assert carry.follow(db)["checked"] == 0
    export(db, [question(), question(2, market=True)])
    carry.import_watchlist(db)
    db.config.offline = True
    assert carry.follow(db)["checked"] == 0
    assert len(reviews(db)) == 2
    isolated(db)
