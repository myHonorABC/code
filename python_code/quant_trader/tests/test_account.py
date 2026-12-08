"""账户与 T+1 结算测试。"""

from __future__ import annotations

from datetime import datetime

from quant_trader.data.models import OrderSide, Trade
from quant_trader.engine.account import Account


def _trade(side: OrderSide, qty: int, price: float) -> Trade:
    return Trade(
        trade_id="t",
        order_id="o",
        symbol="000001.SZ",
        side=side,
        quantity=qty,
        price=price,
        commission=5.0,
        tax=0.0,
        datetime=datetime(2023, 1, 3),
    )


def test_buy_updates_position_and_cash() -> None:
    acc = Account(100_000)
    acc.apply_trade(_trade(OrderSide.BUY, 1000, 10.0))
    pos = acc.get_position("000001.SZ")
    assert pos.quantity == 1000
    assert pos.avg_price == 10.0
    assert acc.cash == 100_000 - 10_000 - 5.0


def test_t_plus_1_available_after_settle() -> None:
    acc = Account(100_000)
    acc.apply_trade(_trade(OrderSide.BUY, 1000, 10.0))
    pos = acc.get_position("000001.SZ")
    # 当日不可卖
    assert pos.available == 0
    acc.settle()
    assert pos.available == 1000


def test_sell_reduces_position() -> None:
    acc = Account(100_000)
    acc.apply_trade(_trade(OrderSide.BUY, 1000, 10.0))
    acc.settle()
    acc.apply_trade(_trade(OrderSide.SELL, 500, 11.0))
    pos = acc.get_position("000001.SZ")
    assert pos.quantity == 500
    assert pos.available == 500
