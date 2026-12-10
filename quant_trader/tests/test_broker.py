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


def test_limit_down_opened_can_sell_at_clamped_price() -> None:
    broker = Broker(CostConfig(slippage_bps=50))
    order = Order("5", "000001.SZ", OrderSide.SELL, 100)
    bar = Bar(
        symbol="000001.SZ",
        datetime=datetime(2023, 1, 3),
        open=9.0,
        high=9.5,
        low=9.0,
        close=9.2,
        volume=1e6,
        limit_up=11.0,
        limit_down=9.0,
    )
    trade = broker.match(order, bar, datetime(2023, 1, 3))
    assert trade is not None
    assert order.status == OrderStatus.FILLED
    # 滑点后低于跌停价，成交价应夹紧到跌停价
    assert abs(trade.price - 9.0) < 1e-6


def test_limit_up_opened_can_buy_at_clamped_price() -> None:
    broker = Broker(CostConfig(slippage_bps=50))
    order = Order("6", "000001.SZ", OrderSide.BUY, 100)
    bar = Bar(
        symbol="000001.SZ",
        datetime=datetime(2023, 1, 3),
        open=11.0,
        high=11.0,
        low=10.5,
        close=10.8,
        volume=1e6,
        limit_up=11.0,
        limit_down=9.0,
    )
    trade = broker.match(order, bar, datetime(2023, 1, 3))
    assert trade is not None
    # 滑点后高于涨停价，成交价应夹紧到涨停价
    assert abs(trade.price - 11.0) < 1e-6


def test_market_order_uses_execution_price() -> None:
    broker = Broker(CostConfig(slippage_bps=10))
    order = Order("8", "000001.SZ", OrderSide.SELL, 100)
    bar = Bar(
        symbol="000001.SZ",
        datetime=datetime(2023, 1, 3),
        open=10.0,
        high=11.0,
        low=9.5,
        close=10.5,
        volume=1e6,
    )
    trade = broker.match(
        order, bar, datetime(2023, 1, 3), execution_price=bar.close
    )
    assert trade is not None
    assert abs(trade.price - 10.5 * (1 - 10 / 10_000)) < 1e-6


def test_stop_order_retries_after_sealed_limit_down() -> None:
    broker = Broker(CostConfig())
    order = Order(
        "7",
        "000001.SZ",
        OrderSide.SELL,
        100,
        retry_until_filled=True,
    )
    sealed = Bar(
        symbol="000001.SZ",
        datetime=datetime(2023, 1, 3),
        open=9.0,
        high=9.0,
        low=9.0,
        close=9.0,
        volume=1e6,
        limit_up=11.0,
        limit_down=9.0,
    )
    assert broker.match(order, sealed, datetime(2023, 1, 3)) is None
    assert order.status == OrderStatus.PENDING
    assert order.reason == "跌停无法卖出"

    opened = Bar(
        symbol="000001.SZ",
        datetime=datetime(2023, 1, 4),
        open=9.2,
        high=9.5,
        low=9.0,
        close=9.4,
        volume=1e6,
        limit_up=11.0,
        limit_down=9.0,
    )
    trade = broker.match(order, opened, datetime(2023, 1, 4))
    assert trade is not None
    assert order.status == OrderStatus.FILLED
    assert 9.0 <= trade.price <= 11.0
