"""撮合器测试。"""

from __future__ import annotations

from datetime import datetime

from quant_trader.config import CostConfig
from quant_trader.data.models import Bar, Order, OrderSide, OrderStatus, OrderType
from quant_trader.engine.broker import Broker


def _bar(close: float, limit_up: float | None = None, limit_down: float | None = None) -> Bar:
    return Bar(
        symbol="000001.SZ",
        datetime=datetime(2023, 1, 3),
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1e6,
        limit_up=limit_up,
        limit_down=limit_down,
    )


def test_market_buy_filled_with_slippage() -> None:
    broker = Broker(CostConfig(slippage_bps=10))
    order = Order("1", "000001.SZ", OrderSide.BUY, 100, OrderType.MARKET)
    trade = broker.match(order, _bar(10.0), datetime(2023, 1, 3))
    assert trade is not None
    assert order.status == OrderStatus.FILLED
    # 滑点 10bp -> 10.01
    assert abs(trade.price - 10.01) < 1e-6
    assert trade.commission >= 5.0


def test_sell_has_stamp_tax() -> None:
    broker = Broker(CostConfig(stamp_tax_rate=0.001))
    order = Order("2", "000001.SZ", OrderSide.SELL, 100, OrderType.MARKET)
    trade = broker.match(order, _bar(10.0), datetime(2023, 1, 3))
    assert trade is not None
    assert trade.tax > 0


def test_limit_up_rejects_buy() -> None:
    broker = Broker(CostConfig())
    order = Order("3", "000001.SZ", OrderSide.BUY, 100)
    trade = broker.match(order, _bar(11.0, limit_up=11.0), datetime(2023, 1, 3))
    assert trade is None
    assert order.status == OrderStatus.REJECTED


def test_limit_down_rejects_sell() -> None:
    broker = Broker(CostConfig())
    order = Order("4", "000001.SZ", OrderSide.SELL, 100)
    trade = broker.match(order, _bar(9.0, limit_down=9.0), datetime(2023, 1, 3))
    assert trade is None
    assert order.status == OrderStatus.REJECTED
