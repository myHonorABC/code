"""二八轮动策略测试。"""

from __future__ import annotations

from quant_trader.strategy import get_strategy


def test_erba_rotation_registered() -> None:
    strategy = get_strategy("erba_rotation", {})
    assert strategy.name == "erba_rotation"


def test_erba_rotation_params() -> None:
    strategy = get_strategy(
        "erba_rotation",
        {"momentum_days": 25, "rebalance_days": 10, "weight": 0.9},
    )
    assert strategy.momentum_days == 25
    assert strategy.rebalance_days == 10
    assert strategy.weight == 0.9
