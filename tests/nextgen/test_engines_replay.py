"""真实历史快照的接口回归。留出值只喂给揭晓器，时钟是回放用的，不写入任何业务库。"""

from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen.engines import predict
from predictor.nextgen.metrics import score
from predictor.nextgen.rules import Observation, Rule, resolve

# 来源、选择字段与样本范围见 docs/models-v2.md。核验时钟是离线测试的逻辑时钟。
REPLAY = datetime(2026, 12, 27, 6, 50, tzinfo=UTC)


def check_outcome(rule, arms, value, wanted, observed_at=None):
    actual = Observation(
        subject=rule.subject,
        metric=rule.metric,
        unit=rule.unit,
        measurement=rule.measurement,
        source=rule.source,
        window_start=rule.window_start,
        window_end=rule.window_end,
        evidence_id=f"replay-{rule.metric}",
        version=rule.expected_version,
        value=value,
        observed_at=observed_at,
        complete=True,
        published_at=REPLAY,
        available_at=REPLAY,
        retrieved_at=REPLAY,
    )
    assert resolve(rule, [actual], now=REPLAY - timedelta(seconds=1)).status == "pending"
    result = resolve(rule, [actual], now=REPLAY)
    assert result.status == "verified" and result.outcome == wanted
    for part in arms.values():
        p = part["probability"]
        assert 0 < p < 1
        assert score([(p, result.outcome)])["brier"] == pytest.approx((p - wanted) ** 2)


@pytest.mark.parametrize(
    "domain,subject,source,metric,gaps,last,days,observed,wanted",
    [
        # GitHub CLI v2.76.1 至 v2.83.1，下一次发布为 v2.83.2，超过窗口。
        (
            "tech",
            "cli/cli",
            "https://api.github.com/repos/cli/cli/releases",
            "stable_release",
            [614700, 1890104, 2667, 1625750, 1217415, 703540, 1208492, 538196, 1183317, 773732],
            "2025-11-13T17:11:41Z",
            14,
            "2025-12-10T16:56:21Z",
            0,
        ),
        # Apple 8-K Item 2.02，自 2023-02-02 至 2025-07-31，留出 0000320193-25-000077。
        (
            "corporate",
            "Apple",
            "https://data.sec.gov/submissions/CIK0000320193.json",
            "8-K Item 2.02",
            [
                7858810,
                7862378,
                7862411,
                7865998,
                7858804,
                7862392,
                7862399,
                7865998,
                7858798,
                7862404,
            ],
            "2025-07-31T20:30:25Z",
            92,
            "2025-10-30T20:30:35Z",
            1,
        ),
    ],
)
def test_public_release_history_resolves_without_using_next_event(
    domain, subject, source, metric, gaps, last, days, observed, wanted
):
    cutoff = datetime.fromisoformat(last) + timedelta(seconds=1)
    rule = Rule(
        subject=subject,
        source=source,
        metric=metric,
        claim="观察窗口内是否有下一次同类发布",
        operator="occurs",
        measurement="event",
        revision_policy="final",
        unit="次",
        window_start=cutoff,
        window_end=cutoff + timedelta(days=days),
    )
    arms = predict(
        domain,
        rule.metric,
        rule.operator,
        rule.threshold,
        rule.measurement,
        gaps,
        (rule.window_end - cutoff).total_seconds(),
        age_steps=1,
        cutoff_at=cutoff,
    )
    next_event = datetime.fromisoformat(observed)
    occurred = rule.window_start <= next_event < rule.window_end
    check_outcome(rule, arms, occurred, wanted, next_event if occurred else None)


@pytest.mark.parametrize(
    "domain,subject,metric,unit,mode,source,history,threshold,start,end,heldout,hits,wanted",
    [
        # BLS 季调非农净变化初值，2023-09 至 2025-08。留出 2025-09 的 119 千人。
        (
            "macro",
            "US",
            "CES first change",
            "千人",
            "first_release",
            "https://www.bls.gov/web/empsit/cesnaicsrev.htm",
            [
                336,
                150,
                199,
                216,
                353,
                275,
                303,
                175,
                272,
                206,
                114,
                142,
                254,
                12,
                227,
                256,
                143,
                151,
                228,
                177,
                139,
                147,
                73,
                22,
            ],
            150,
            "2025-09-01T00:00:00Z",
            "2025-11-20T13:30:00Z",
            119,
            2,
            0,
        ),
        # EIA 不含战略储备的原油，2025-06-06 至 2025-12-19。留出 12 月 26 日。
        (
            "supply",
            "US",
            "WCESTUS1",
            "千桶",
            "value",
            "https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=WCESTUS1&f=W",
            [
                432415,
                420942,
                415106,
                418951,
                426021,
                422162,
                418993,
                426691,
                423662,
                426698,
                420684,
                418292,
                420707,
                424646,
                415361,
                414754,
                416546,
                420261,
                423785,
                422824,
                415966,
                421168,
                427581,
                424155,
                426929,
                427503,
                425691,
                424417,
                424822,
            ],
            424822,
            "2025-12-26T00:00:00Z",
            "2025-12-27T00:00:00Z",
            422888,
            14,
            0,
        ),
        # Coinbase BTC-USD 2025 年 8 月 UTC 日收盘，留出 9 月 1 日。
        (
            "price",
            "Coinbase",
            "BTC-USD",
            "USD",
            "close",
            "https://api.exchange.coinbase.com/products/BTC-USD/candles",
            [
                113248.73,
                112542.74,
                114215.73,
                115051.85,
                114112.95,
                115028.83,
                117515.49,
                116683.79,
                116492.51,
                119309.37,
                118701.84,
                120113.18,
                123365.63,
                118389.79,
                117436.96,
                117455.68,
                117488.6,
                116286.76,
                112856.19,
                114276,
                112480.3,
                116908.68,
                115383.87,
                113478,
                110127.74,
                111788.01,
                111253.21,
                112574.85,
                108378.32,
                108827.93,
                108247.95,
            ],
            109000,
            "2025-09-01T00:00:00Z",
            "2025-09-02T00:00:00Z",
            "109240.55",
            11,
            1,
        ),
    ],
)
def test_public_series_uses_identical_rule_for_model_and_verifier(
    domain,
    subject,
    metric,
    unit,
    mode,
    source,
    history,
    threshold,
    start,
    end,
    heldout,
    hits,
    wanted,
):
    rule = Rule(
        subject=subject,
        source=source,
        metric=metric,
        claim="下一期是否不低于阈值",
        operator="ge",
        measurement=mode,
        threshold=threshold,
        unit=unit,
        window_start=datetime.fromisoformat(start),
        window_end=datetime.fromisoformat(end),
        revision_policy="first_release" if mode == "first_release" else "final",
        precision=2 if domain == "price" else 0,
    )
    arms = predict(
        domain,
        rule.metric,
        rule.operator,
        rule.threshold,
        rule.measurement,
        history,
        horizon_steps=1,
        precision=rule.precision,
    )
    assert arms["baseline"]["parameters"]["hits"] == hits
    check_outcome(rule, arms, heldout, wanted, rule.window_end if mode == "close" else None)
