"""多因子风控开关测试：流动性过滤与波动率目标仓位缩放。"""

from __future__ import annotations

import math
from types import SimpleNamespace

import numpy as np
import pytest

from quant_trader.analysis.metrics import TRADING_DAYS
from quant_trader.strategy.multi_factor import MultiFactorStrategy


def _strategy(**params) -> MultiFactorStrategy:
    base = {
        "min_avg_amount": 0.0,
        "liquidity_days": 20,
        "vol_target": 0.0,
        "vol_lookback": 20,
    }
    base.update(params)
    return MultiFactorStrategy(base)


def _ctx_with_avg_amount(value: float | None):
    return SimpleNamespace(avg_amount=lambda symbol, window: value)


# --------------------------------------------------------------- 流动性过滤
def test_liquidity_filter_disabled_by_default() -> None:
    """阈值为 0 时不过滤，即使成交额数据缺失也放行。"""

    strategy = _strategy()
    strategy.bind(_ctx_with_avg_amount(None))
    assert strategy._liquid_enough("600000.SH") is True


def test_liquidity_filter_rejects_thin_symbol() -> None:
    """日均成交额低于阈值时剔除。"""

    strategy = _strategy(min_avg_amount=5e7)
    strategy.bind(_ctx_with_avg_amount(2e7))
    assert strategy._liquid_enough("600000.SH") is False


def test_liquidity_filter_keeps_symbol_above_threshold() -> None:
    """日均成交额达标时保留。"""

    strategy = _strategy(min_avg_amount=5e7)
    strategy.bind(_ctx_with_avg_amount(1.2e8))
    assert strategy._liquid_enough("600000.SH") is True


def test_liquidity_filter_rejects_missing_data() -> None:
    """成交额数据不足（新股、长期停牌）判为不达标，避免证据不足时承担流动性风险。"""

    strategy = _strategy(min_avg_amount=5e7)
    strategy.bind(_ctx_with_avg_amount(None))
    assert strategy._liquid_enough("600000.SH") is False


# --------------------------------------------------------------- 波动率目标
def test_vol_target_disabled_keeps_configured_weight() -> None:
    """未启用波动率目标时，总仓位等于配置值。"""

    strategy = _strategy(weight=0.95)
    strategy._equity = [100.0, 130.0, 90.0, 140.0]
    assert strategy._effective_weight() == pytest.approx(0.95)


def test_vol_target_scales_down_when_realized_exceeds_target() -> None:
    """实测波动高于目标时按 `目标/实测` 等比降仓。"""

    strategy = _strategy(weight=0.95, vol_target=0.15, vol_lookback=20)
    # 构造日波动约 2% 的净值序列，年化波动约 31%，明显高于 15% 目标
    returns = [0.02 if i % 2 == 0 else -0.02 for i in range(20)]
    equity = [1.0]
    for ret in returns:
        equity.append(equity[-1] * (1 + ret))
    strategy._equity = equity
    realized = strategy._realized_vol()
    assert realized is not None

    expected = 0.95 * min(1.0, 0.15 / realized)
    assert strategy._effective_weight() == pytest.approx(expected)
    assert strategy._effective_weight() < 0.95


def test_vol_target_never_levers_up() -> None:
    """实测波动低于目标时不放大仓位，仍以配置仓位为上限。"""

    strategy = _strategy(weight=0.95, vol_target=0.30, vol_lookback=20)
    equity = [1.0 + 0.0005 * i for i in range(21)]
    strategy._equity = equity
    realized = strategy._realized_vol()
    assert realized is not None and realized < 0.30
    assert strategy._effective_weight() == pytest.approx(0.95)


def test_vol_target_waits_for_enough_samples() -> None:
    """净值样本不足时不动仓位，避免开仓初期被噪声放大或缩小。"""

    strategy = _strategy(weight=0.95, vol_target=0.10, vol_lookback=20)
    strategy._equity = [1.0, 1.05, 1.02]
    assert strategy._realized_vol() is None
    assert strategy._effective_weight() == pytest.approx(0.95)


def test_track_equity_only_when_enabled() -> None:
    """关闭波动率目标时不记录净值，避免无谓的内存占用。"""

    disabled = _strategy()
    disabled.bind(SimpleNamespace(total_value=1_000_000.0))
    disabled._track_equity()
    assert disabled._equity == []

    enabled = _strategy(vol_target=0.15)
    enabled.bind(SimpleNamespace(total_value=1_000_000.0))
    enabled._track_equity()
    assert enabled._equity == [1_000_000.0]


def test_realized_vol_matches_ewma_computation() -> None:
    """已实现波动 = 指数加权日收益标准差 × sqrt(242)。"""

    strategy = _strategy(vol_target=0.15, vol_lookback=10)
    equity = [1.0, 1.02, 0.99, 1.05, 1.01, 1.08, 1.03, 1.11, 1.06, 1.15, 1.09]
    strategy._equity = equity
    recent = np.asarray(equity[-11:], dtype=float)
    returns = np.diff(recent) / recent[:-1]
    alpha = 2.0 / (10 + 1.0)
    weights = (1.0 - alpha) ** np.arange(returns.size - 1, -1, -1)
    total = float(weights.sum())
    mean = float((weights * returns).sum() / total)
    var = float((weights * (returns - mean) ** 2).sum() / total)
    assert strategy._realized_vol() == pytest.approx(float(np.sqrt(var) * math.sqrt(TRADING_DAYS)))


# --------------------------------------------------------------- 仓位死区
def _volatile_equity() -> list[float]:
    """日波动约 2% 的净值序列，年化波动约 31%。"""

    equity = [1.0]
    for i in range(20):
        equity.append(equity[-1] * (1 + (0.02 if i % 2 == 0 else -0.02)))
    return equity


def test_deadband_holds_previous_weight_on_small_change() -> None:
    """波动只小幅变化时沿用上次生效仓位，不再触发重新买卖。"""

    strategy = _strategy(weight=0.95, vol_target=0.15, vol_lookback=20, vol_tolerance=0.30)
    strategy._equity = _volatile_equity()
    first = strategy._effective_weight()
    # 在净值上叠加千分之一量级的扰动，原始目标变化远小于 30% 死区
    strategy._equity = [v * (1 + 0.0005 * (i % 2)) for i, v in enumerate(_volatile_equity())]
    assert strategy._effective_weight() == pytest.approx(first)


def test_deadband_updates_when_volatility_collapses() -> None:
    """波动显著下降导致目标仓位大幅上调时，突破死区应当更新。"""

    strategy = _strategy(weight=0.95, vol_target=0.15, vol_lookback=20, vol_tolerance=0.05)
    strategy._equity = _volatile_equity()
    first = strategy._effective_weight()
    assert first < 0.95
    strategy._equity = [1.0 + 0.0001 * i for i in range(21)]
    assert strategy._effective_weight() == pytest.approx(0.95)
