"""Offline regression checks for market screening and SEC period identity."""

from datetime import UTC, datetime
from email.utils import format_datetime
from itertools import permutations
from types import SimpleNamespace

import httpx
import pytest

from predictor.nextgen import grounding, models, reading
from predictor.nextgen.common import Config, dumps
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore, Source, market_text
from predictor.nextgen.sources import DataError, Feeds, Response

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
ENGLISH = "YES contracts changing hands at 73 cents"
CHINESE = "该事件的肯定合约每份成交七十三美分，到期兑现一美元"
QUARTER = {
    "start": "2026-07-01",
    "end": "2026-09-30",
    "filed": "2026-11-03",
    "form": "10-Q",
    "accn": "0000000999-26-000081",
    "val": 910,
}


class TemporaryConfig(Config):
    def dsn(self):
        return None


@pytest.fixture
def db(tmp_path):
    config = TemporaryConfig.model_construct(
        home=tmp_path, offline=True, provider="none", daily_cny=0, monthly_cny=0
    )
    ledger = Ledger(config, clock=lambda: NOW)
    assert not ledger.pg and ledger.home == tmp_path and ledger.init()
    return ledger


@pytest.mark.parametrize(
    "text",
    [
        ENGLISH,
        CHINESE,
        "No shares traded at 27¢",
        "NO @ 27¢",
        "YES: $0.73",
        "27¢ for NO",
        "YES contracts trade at 73 U.S. cents",
        "YES contracts now quoted at 0.73",
        "A YES contract costs eight cents",
        "The YES side now costs $0.73 per share",
        "NO is trading for 27c",
        "YES contracts quoted at seventy-three cents",
        "A 73-cent YES contract",
        "27 cents for a ‘no’ share",
        "The event contract fetched 73 US cents",
        "Contracts change hands for 73¢ and pay out $1 if the bill passes",
        "A contract that pays one dollar if approved is trading at $0.73",
        "The contract settles at $1 if approved and now costs 73¢",
        "The 73-cent contract has a $1 payout if approved",
        "A contract paying $1.00 if approved is worth 73 cents",
        "A 73¢ contract pays a dollar if the bill passes",
        "Y<b>ES</b> shares traded at 73 cents",
        "是&lt;em&gt;方&lt;/em&gt;报七十三美分",
        "yes%20contracts%20at%2073%26cent%3B",
        "ＹＥ\u200bＳ contracts\nchanging hands at ７３￠",
        "YES contracts" + " " * 130 + "quoted at 73      cents",
        "https://example.org/yes-contracts-at-73-cents",
        "否定合约报二十七美分",
        "否合约现价27美分",
        "买是合约每份成交七十三美分",
        "“是”报七十三美分，“否”报二十七美分",
        "该事件的肯定合约每份成交柒拾叁美分，到期兑现壹美元",
        "该事件的 YES 价格为 73 美分",
        "该事件的肯定合约每份成交 七 十 三 美 分",
        "事件合约成交零点七三美元",
        "「是」合約現報 ７３ 美分",
        "押注该事件的“否”份额成交价为 0.27 美元",
        "每份事件合约的买价为七十三美分",
        "合约每份成交七十三美分，到期兑付一美元",
        "面值1美元的合约目前报73美分",
        "合约每份成交七十三美分，到期可获得一美元",
        "若事件发生则每份支付 1 美元，目前合约报 73 美分",
        "合约报价七十三美分，命中可获一美元",
        "事件发生可获 1 美元，合约现报 73 美分",
        "YES contracts changing hands at 73 cents per share",
        "YES contracts quoted at 73 cents. Wheat is $1 per bushel.",
        "棉花期货每磅73美分。该事件的肯定合约成交七十美分。",
        "历史样本中有73%的概率按期发布。Kalshi YES 78 cents.",
        "Traders price cotton at 73 cents per pound. NO shares now trade at 27¢",
    ],
)
def test_indirect_binary_prices_are_screened(text):
    assert market_text(text)


@pytest.mark.parametrize(
    "text",
    [
        "Corn futures contracts changed hands at 73 cents per bushel.",
        "Shares of the chipmaker are trading at $0.73 after the earnings call",
        "Traders price cotton at 73 cents per pound",
        "Traders price crude oil at $73 per barrel",
        "Traders price corn at 73 cents/bushel",
        "Traders priced corn at 73 cents a bushel",
        "No contracts were traded at 73 cents a bushel",
        "No contracts traded at $0.73 per pound",
        "The new carrier contract pays $1 per mile and 73 cents per package",
        "Oil contracts gained 27¢. Natural gas fell $0.73 per MMBtu.",
        "No contracts were signed. Cotton traded at 73 cents per pound.",
        "No change in the 73-cent unit cost of the chip.",
        "US CPI rose 0.3%. In 73% of earlier months it rose less.",
        "The historical probability of 73% was based on 100 trials.",
        "Historical probability of a recession was 73%",
        "YES was the answer in 73% of historical cases",
        "Technology preview 0.73.1 is now available for testing",
        "The CPU runs at 73C and the battery costs $0.73",
        "小麦期货合约每蒲式耳成交七十三美分，玉米合约每磅报价 27 美分。",
        "芯片现货价每颗0.73美元，每股收益为七十三美分。",
        "电力合同每千瓦时结算价为 73 美分，运费每件 1 美元。",
        "棉花合约每磅报价七十三美分，另支付1美元运费",
        "交易员将棉花期货定价为每磅73美分",
        "科技企业的云服务市场份额升至73%",
        "历史样本中有73%的概率按期发布",
        "过去 100 次有 73% 的概率按期发布",
        "去年CPI同比上升0.73%，市场预期为0.7%",
        "过去 100 次事件中 73 次为肯定结果，历史命中率 73%。",
        '{"yes_if_h":0.73,"yes_other":0.27,"reason":"历史基准率为73%"}',
    ],
)
def test_observed_prices_and_historical_rates_are_not_predictions(text):
    assert not market_text(text)


@pytest.mark.parametrize("text", [ENGLISH, CHINESE])
def test_model_rejects_indirect_output_and_evidence_stays_blocked(db, text):
    response = {"message": {"content": dumps({"support": text})}, "finish_reason": "stop"}
    with pytest.raises(models.ModelError) as failure:
        models._answer({"choices": [response]})
    assert failure.value.code == "market_output"
    store = EvidenceStore(db)
    record = store.collect(
        Source(
            "https://example.org/news", "Release", "Details", "test", NOW, metadata={"note": text}
        )
    )
    assert record["isolation"] == "blocked"
    with pytest.raises(ValueError, match="isolation"):
        store.read(record["id"], as_of=NOW)


def test_rss_filters_hidden_quotes_before_title_deduplication(db):
    clean = "Cotton traded at 73 cents per pound"
    items = "".join(
        f"<item><title>{title}</title><link>https://example.org/item/{i}</link>"
        f"<description>{description}</description><pubDate>{format_datetime(NOW)}</pubDate></item>"
        for i, (title, description) in enumerate(
            [
                (clean, CHINESE),
                ("News", "YES <b>contracts</b> now at 73 cents"),
                ("News 2", "YES &lt;b&gt;contracts&lt;/b&gt; now at 73 cents"),
                ("News 3", '<a href="https://kalshi.com/">announcement</a>'),
                (clean, "Cotton"),
            ]
        )
    )
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=f"<rss>{items}</rss>"))
    db.config.offline = False
    feeds = Feeds(db, transport=transport, settings=object())
    feed = SimpleNamespace(domain="supply", entity=SimpleNamespace(namespace="test"))
    leads = reading.leads(feeds, feed, "news:recent")
    assert [item["title"] for item in leads] == [clean]
    with db.tx() as tx:
        assert tx.all("SELECT url FROM evidence") == [{"url": "https://example.org/item/4"}]


def test_long_near_misses_do_not_hide_a_quote_or_turn_into_a_price():
    prefix = "No" + " " * 6_000 + "update. " + "9" * 20_000 + " cents. "
    assert not market_text(prefix)
    assert market_text(prefix + ENGLISH)
    assert not market_text("肯定合约" * 5_000)
    assert market_text("No contract " * 5_000 + ". " + CHINESE)


def test_unreadable_numeric_entity_is_rejected_without_aborting_a_feed():
    assert market_text("&#" + "9" * 5_000 + ";")


def financial(db, facts, concept="revenue"):
    company = SimpleNamespace(entity=SimpleNamespace(namespace="sec-cik", external_id="0000000999"))
    feeds = Feeds(db, settings=object())

    def statement(url):
        tag = url.rsplit("/", 1)[-1].removesuffix(".json")
        data = {"cik": 999, "tag": tag, "taxonomy": "us-gaap", "units": {"USD": facts}}
        return Response(url, dumps(data).encode(), NOW, NOW)

    feeds.request = statement
    return reading.document(feeds, company, "document:" + concept)


def test_overlapping_periods_keep_separate_revisions_without_a_spurious_comparison(db):
    shorter = dict(QUARTER, start="2026-07-15", val=770)
    revised = dict(QUARTER, filed="2026-11-10", accn="0000000999-26-000082", val=920)
    versions = [financial(db, rows) for rows in permutations([QUARTER, shorter, revised])]
    eid, doc = versions[0]
    assert all(version == (eid, doc) for version in versions)
    (row,) = doc["rows"]
    assert row["end"] == "2026-09-30" and "value" not in row
    assert [(r["start"], r["value"], r["accession"]) for r in row["period_conflict"]] == [
        ("2026-07-01", "920", revised["accn"]),
        ("2026-07-15", "770", QUARTER["accn"]),
    ]
    assert "起始日" in doc["summary"] and "美元" not in doc["summary"]
    notes = [{"evidence_id": eid, "stance": "support", "statement": "收入上升"}]
    claims = grounding.project(notes, {eid: doc})["claims"]
    assert not any("920" in c["statement"] or "770" in c["statement"] for c in claims)


def test_prior_ambiguity_is_not_used_as_the_previous_quarter(db):
    older = dict(QUARTER, start="2026-04-01", end="2026-06-30", val=610)
    ytd = dict(QUARTER, start="2026-01-01", val=2000)
    _, doc = financial(db, [older, dict(older, start="2026-04-10", val=600), ytd, QUARTER])
    previous, current = doc["rows"]
    assert "value" not in previous and len(previous["period_conflict"]) == 2
    assert current["start"] == "2026-07-01" and current["value"] == "910"
    assert "2026-07-01" in doc["summary"] and "2026-09-30" in doc["summary"]


def test_same_period_conflict_still_fails_and_cash_is_an_instant(db):
    with pytest.raises(DataError, match="冲突"):
        financial(db, [QUARTER, dict(QUARTER, val=770)])
    cash = {key: value for key, value in QUARTER.items() if key != "start"}
    _, doc = financial(db, [cash, cash], "cash")
    (row,) = doc["rows"]
    assert row["start"] is None and row["value"] == "910"
    assert "截至 2026-09-30" in doc["summary"]
