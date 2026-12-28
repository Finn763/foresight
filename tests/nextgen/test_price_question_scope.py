"""Answer a lookup only when the instrument, measurement and explicit bar agree."""

import pytest
import test_question_scope as lookups

from predictor.nextgen import interaction


@pytest.fixture
def db(monkeypatch):
    value = lookups.db.__wrapped__(monkeypatch)
    questions = [
        ("ETH-USD:3600", "close", "1581.2"),
        ("ETH-USD:21600", "close", "1577.69"),
        ("ETH-USD:86400", "touch", "1600"),
        ("BTC-USD:86400", "close", "49000"),
        ("BTC-USD:3600", "close", "49292.13"),
        ("shfe:ag2706:settlement", "settlement", "10162"),
    ]
    events = []
    for name, measurement, strike in questions:
        label = name.split(":")[0]
        unit = "元/千克" if name.startswith("shfe") else "USD"
        row = lookups._row(name, name, label, strike, unit)
        row["adapter"] = "price:" + name
        row["target"]["measurement"] = measurement
        events.append(dict(domain="price", title=label, entity=label, topics=[], questions=[row]))
    monkeypatch.setattr(interaction, "world", lambda t, now: events)
    return value


@pytest.mark.parametrize(
    "query,match",
    [
        ("ETH 触及 1600 美元的判断有变化吗？", "ETH-USD:86400"),
        ("ETH-USD 日 K", "ETH-USD:86400"),
        ("以太坊六小时收盘是否高于1577.69美元？", "ETH-USD:21600"),
        ("以太币1小时收盘", "ETH-USD:3600"),
        ("ETH 3600 秒 K 线", "ETH-USD:3600"),
        ("比特币日线收盘", "BTC-USD:86400"),
        ("BTC 收盘价高于49,000美元", "BTC-USD:86400"),
        ("BTC 1h close", "BTC-USD:3600"),
        ("What is the Bitcoin daily close forecast?", "BTC-USD:86400"),
        ("白银 ag2706 结算价高于 10,162 元/千克？", "shfe:ag2706:settlement"),
    ],
)
def test_frozen_market_measurement_lookup(db, query, match):
    assert lookups._ask(db, query)["id"] == match


@pytest.mark.parametrize(
    "query",
    [
        "白银收盘价",
        "银价 ag2706 盘中触及",
        "上期所 ag2707 结算价",
        "白银现货价格",
        "白银结算高于 10160",
        "ETH 每日收盘价",
        "BTC 日线触及",
        "ETH 触及 1550 美元",
        "BTC 四小时收盘",
        "ETH 触及题高于 1600 元",
        "ETH 结算价",
        "BTC 日线不低于49000美元",
    ],
)
def test_explicit_wrong_metric_instrument_or_price_never_substitutes(db, query):
    assert lookups._ask(db, query)["count"] == 0


def test_partial_series_is_ambiguous_and_scenario_edits_are_not_lookup_filters(db):
    assert lookups._ask(db, "ETH")["count"] == 3
    assert lookups._ask(db, "ETH 收盘")["count"] == 2
    with pytest.raises(ValueError, match="统计口径"):
        lookups._ask(db, "ETH", measurement="touch")
    with pytest.raises(ValueError, match="唯一"):
        interaction.ask(db, interaction.Request(action="scenario", q="ETH", threshold=1600))
