"""实时模拟交易的订单与撮合核心。

与 ``BacktestEngine`` 使用同一套 ``Account`` / ``Broker`` / ``RiskManager``
规则，但由实时运行器按轮询周期驱动。
"""

from __future__ import annotations

from datetime import datetime

from quant_trader.config import BacktestConfig
from quant_trader.data.models import Bar, Order, OrderSide, OrderStatus
from quant_trader.engine.account import Account
from quant_trader.engine.broker import Broker
from quant_trader.risk.manager import RiskManager
from quant_trader.strategy.base import Strategy, StrategyContext, get_strategy


class PaperTradingCore:
    """实时模拟交易的账户、风控与撮合。"""

    def __init__(self, config: BacktestConfig) -> None:
        self.config = config
        self.account = Account(config.initial_capital)
        self.broker = Broker(config.cost)
        self.risk = RiskManager(config.risk)
        self.strategy: Strategy = get_strategy(config.strategy, config.strategy_params)
        self.pending: list[Order] = []
        self.orders: list[Order] = []
        self._ctx: StrategyContext | None = None

    @property
    def ctx(self) -> StrategyContext | None:
        return self._ctx

    def bind(self, feed) -> StrategyContext:
        self._ctx = StrategyContext(feed, self.account, self._submit_order)
        self.strategy.bind(self._ctx)
        self.strategy.on_init()
        return self._ctx

    # ---------- 订单提交 ----------
    def _submit_order(self, order: Order) -> None:
        bar = self._ctx.current_bars.get(order.symbol) if self._ctx else None
        if bar is None:
            order.reason = "无行情"
            self.orders.append(order)
            return

        position = self.account.get_position(order.symbol)
        decision = self.risk.check_order(
            order,
            total_value=self.account.total_value,
            position_value=position.market_value,
            current_price=bar.close,
            total_position_value=self.account.market_value,
        )
        if not decision.approved:
            order.reason = decision.reason
            self.orders.append(order)
            self.strategy.on_order(order)
            return
        if decision.adjusted_quantity is not None:
            order.quantity = decision.adjusted_quantity

        if order.side == OrderSide.SELL:
            order.quantity = min(order.quantity, position.available)
            if order.quantity <= 0:
                order.reason = "无可卖数量(T+1)"
                self.orders.append(order)
                self.strategy.on_order(order)
                return

        self.pending.append(order)
        self.orders.append(order)

    # ---------- 撮合 ----------
    def match_pending(self, dt: datetime, bars: dict[str, Bar]) -> None:
        pending, self.pending = self.pending, []
        for order in pending:
            bar = bars.get(order.symbol)
            if bar is None:
                self.pending.append(order)
                continue
            if order.side == OrderSide.SELL:
                available = self.account.get_position(order.symbol).available
                order.quantity = min(order.quantity, available)
                if order.quantity <= 0:
                    order.status = OrderStatus.REJECTED
                    order.reason = "可卖数量不足"
                    self.strategy.on_order(order)
                    continue
            trade = self.broker.match(order, bar, dt, cash=self.account.cash)
            if trade is not None:
                self.account.apply_trade(trade)
            elif order.status == OrderStatus.PENDING:
                self.pending.append(order)
            self.strategy.on_order(order)

    # ---------- 止损止盈 ----------
    def check_stops(self, dt: datetime, bars: dict[str, Bar]) -> None:
        for symbol, position in list(self.account.positions.items()):
            if position.quantity <= 0 or symbol not in bars:
                continue
            reason = self.risk.check_stop(position.pnl_pct)
            if reason and position.available > 0:
                order = Order(
                    order_id=f"stop-{symbol}-{dt.timestamp()}",
                    symbol=symbol,
                    side=OrderSide.SELL,
                    quantity=position.available,
                    created_at=dt,
                )
                order.reason = reason
                self.pending.append(order)
                self.orders.append(order)
