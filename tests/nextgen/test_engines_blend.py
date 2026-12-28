"""独立输入与市场分开，融合只接受冻结后读取的报价。"""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen import engines

T = datetime(2026, 2, 1, tzinfo=UTC)
D = timedelta(days=1)
S = timedelta(seconds=1)


def pool(**kw):
    return engines.blend(
        **{
            "independent": 0.2,
            "market": 0.8,
            "frozen_at": T,
            "market_read_at": T + S,
            **kw,
        }
    )


def test_default_pool_is_symmetric_auditable_and_has_no_training_claim():
    result = pool(market_as_of=T)
    assert result["probability"] == 0.5
    assert result["parameters"]["market_weight"] == 0.5
    assert result["parameters"]["training_events"] == 0
    assert result["parameters"]["market_read_at"] == (T + S).isoformat()
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    assert pool(independent=0, market=0)["probability"] == 0
    assert pool(independent=0.9, market=0.7)["probability"] == pytest.approx(0.8)


@pytest.mark.parametrize(
    "bad",
    [
        {"frozen_at": None},
        {"frozen_at": T.replace(tzinfo=None)},
        {"market_read_at": T - S},
        {"market_read_at": T},
        {"market_read_at": None},
        {"market_as_of": T + 2 * S},
        {"market_as_of": T - D, "max_quote_age": D},
        {"max_quote_age": D},
        {"max_quote_age": -S, "market_as_of": T},
        {"market": -1},
        {"market": 1.1},
        {"market": False},
        {"independent": float("inf")},
        {"market": float("nan")},
        {"independent": None},
        {"independent": True},
    ],
)
def test_pool_is_closed_before_freeze_or_for_ineligible_quotes(bad):
    with pytest.raises(engines.Abstain):
        pool(**bad)


def sample():
    # 概率 0/1 对应的两臂各自总错或总对，四道中市场有三道对。
    return [
        engines.BlendPair(
            event_id=f"history-{n}",
            independent=a,
            market=b,
            outcome=y,
            verified=True,
            blind=True,
            frozen_at=T - 3 * D,
            market_read_at=T - 3 * D + S,
            known_at=T - 2 * D,
            verified_at=T - D,
        )
        for n, (a, b, y) in enumerate([(0, 1, 1), (1, 0, 0), (0, 1, 1), (1, 0, 1)])
    ]


def test_explicit_experimental_fit_minimizes_event_paired_brier_with_convex_weights():
    result = pool(training=sample(), event_id="held-out")
    assert result["parameters"]["market_weight"] == pytest.approx(0.75)
    assert result["probability"] == pytest.approx(0.65)
    assert result["parameters"]["training_events"] == 4
    assert pool(training=sample()[::-1], event_id="held-out") == result
    always_better = [
        replace(p, market=0.6 if p.outcome else 0.4, independent=0.5) for p in sample()
    ]
    assert pool(training=always_better, event_id="held-out")["probability"] == pytest.approx(0.8)
    tied = [replace(p, market=0.5, independent=0.5) for p in sample()]
    with pytest.raises(engines.Abstain):
        pool(training=tied, event_id="held-out")


@pytest.mark.parametrize(
    "bad",
    [
        {"event_id": "held-out"},
        {"event_id": "history-1"},
        {"verified": False},
        {"verified": 1},
        {"blind": False},
        {"known_at": T - 4 * D},
        {"verified_at": T + S},
        {"outcome": 0.5},
        {"verified_at": T - 3 * D},
        {"market_read_at": T - 3 * D},
        {"independent": -0.1},
    ],
)
def test_weight_learning_excludes_duplicates_future_and_unverified_labels(bad):
    rows = sample()
    with pytest.raises(engines.Abstain):
        rows[0] = replace(rows[0], **bad)
        pool(training=rows, event_id="held-out")


def test_fit_cannot_run_without_target_identity_or_training_history():
    with pytest.raises(engines.Abstain):
        pool(training=sample())
    with pytest.raises(engines.Abstain):
        pool(training=[], event_id="held-out")


@pytest.mark.parametrize("bad", [42, object(), "", "  ", "x\n", " x"])
def test_blend_rejects_unserializable_or_ambiguous_target_identifiers(bad):
    with pytest.raises(engines.Abstain):
        pool(event_id=bad)
