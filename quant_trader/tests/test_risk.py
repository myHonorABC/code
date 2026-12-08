"""风控管理器测试。"""

from __future__ import annotations

from quant_trader.config import RiskConfig
from quant_trader.data.models import Order, OrderSide
from quant_trader.risk.manager import RiskManager


def test_position_limit_adjusts_quantity() -> None:
    rm = RiskManager(RiskConfig(max_position_pct=0.1))
    order = Order("1", "000001.SZ", OrderSide.BUY, 10_000)
    decision = rm.check_order(order, total_value=100_000, position_value=0, current_price=10.0)
    assert decision.approved
    # 10% * 100000 / 10 = 1000 股
    assert decision.adjusted_quantity == 1000


def test_drawdown_halt_blocks_buy() -> None:
    rm = RiskManager(RiskConfig(max_drawdown_stop=0.1))
    rm.update_equity(100_000)
    rm.update_equity(85_000)  # 回撤 15%
    assert rm.halted
    order = Order("2", "000001.SZ", OrderSide.BUY, 100)
    decision = rm.check_order(order, total_value=85_000, position_value=0, current_price=10.0)
    assert not decision.approved


def test_sell_always_approved() -> None:
    rm = RiskManager(RiskConfig(max_drawdown_stop=0.1))
    rm.update_equity(100_000)
    rm.update_equity(80_000)
    order = Order("3", "000001.SZ", OrderSide.SELL, 100)
    decision = rm.check_order(order, total_value=80_000, position_value=1000, current_price=10.0)
    assert decision.approved


def test_stop_loss_trigger() -> None:
    rm = RiskManager(RiskConfig(stop_loss_pct=0.05, take_profit_pct=0.2))
    assert rm.check_stop(-0.06) == "止损"
    assert rm.check_stop(0.25) == "止盈"
    assert rm.check_stop(0.0) is None
