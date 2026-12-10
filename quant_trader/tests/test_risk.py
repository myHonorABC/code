"""风控管理器测试。"""

from __future__ import annotations

from datetime import date, timedelta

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


def test_drawdown_cooldown_resumes() -> None:
    rm = RiskManager(RiskConfig(max_drawdown_stop=0.1, drawdown_cooldown_days=2))
    day = date(2026, 1, 5)
    rm.update_equity(100_000, day)
    rm.update_equity(85_000, day + timedelta(days=1))  # 回撤 15%，熔断
    assert rm.halted
    # 同日多次调用不重复计数
    rm.update_equity(85_000, day + timedelta(days=1))
    assert rm.halted
    rm.update_equity(85_000, day + timedelta(days=2))  # 第 1 个冷却交易日
    assert rm.halted
    rm.update_equity(85_000, day + timedelta(days=3))  # 第 2 个冷却交易日，恢复
    assert not rm.halted
    order = Order("4", "000001.SZ", OrderSide.BUY, 100)
    decision = rm.check_order(order, total_value=85_000, position_value=0, current_price=10.0)
    assert decision.approved


def test_drawdown_halt_without_day_stays_halted() -> None:
    rm = RiskManager(RiskConfig(max_drawdown_stop=0.1, drawdown_cooldown_days=2))
    day = date(2026, 1, 5)
    rm.update_equity(100_000, day)
    rm.update_equity(85_000, day + timedelta(days=1))
    assert rm.halted
    # 不传日期（非交易时段）不推进冷却
    for _ in range(5):
        rm.update_equity(85_000)
    assert rm.halted


def test_drawdown_zero_cooldown_stays_halted() -> None:
    rm = RiskManager(RiskConfig(max_drawdown_stop=0.1, drawdown_cooldown_days=0))
    day = date(2026, 1, 5)
    rm.update_equity(100_000, day)
    rm.update_equity(85_000, day + timedelta(days=1))
    assert rm.halted
    for offset in range(2, 60):
        rm.update_equity(85_000, day + timedelta(days=offset))
    assert rm.halted


def test_drawdown_resume_resets_peak() -> None:
    rm = RiskManager(RiskConfig(max_drawdown_stop=0.1, drawdown_cooldown_days=1))
    day = date(2026, 1, 5)
    rm.update_equity(100_000, day)
    rm.update_equity(85_000, day + timedelta(days=1))
    assert rm.halted
    rm.update_equity(85_000, day + timedelta(days=2))
    assert not rm.halted
    # 峰值已重置为恢复时的净值，同一净值不会因旧峰值再次熔断
    rm.update_equity(85_000, day + timedelta(days=3))
    assert not rm.halted
