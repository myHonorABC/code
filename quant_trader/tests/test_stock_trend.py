"""个股趋势突破策略测试。"""

from __future__ import annotations

from quant_trader.strategy import get_strategy
from quant_trader.strategy.stock_trend import overextended


def test_stock_trend_registered() -> None:
    strategy = get_strategy("stock_trend", {})
    assert strategy.name == "stock_trend"


def test_stock_trend_selection_params() -> None:
    strategy = get_strategy(
        "stock_trend",
        {"selection_mode": "equal", "extension_atr": 2.0, "extension_ma_days": 30},
    )
    assert strategy.selection_mode == "equal"
    assert strategy.extension_atr == 2.0
    assert strategy.extension_ma_days == 30


def test_overextended() -> None:
    assert overextended(close=12.0, ma=10.0, atr=1.0, limit=2.0) is False
    assert overextended(close=12.5, ma=10.0, atr=1.0, limit=2.0) is True
    assert overextended(close=12.5, ma=10.0, atr=0.0, limit=2.0) is False
    assert overextended(close=12.5, ma=10.0, atr=1.0, limit=0.0) is False
