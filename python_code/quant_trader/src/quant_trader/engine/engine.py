"""回测引擎主循环。

事件驱动流程（每根 K 线）：
1. 更新账户持仓最新价
2. 风控止损止盈检查（生成平仓单）
3. 撮合待处理订单
4. 调用策略 ``on_bar``（策略可下单，订单进入下一根 K 线撮合）
5. 日终结算（T+1）与净值快照
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import pandas as pd

from quant_trader.config import BacktestConfig
from quant_trader.data.feed import DataFeed
from quant_trader.data.models import AccountSnapshot, Bar, Order, OrderSide, Trade
from quant_trader.data.sources import get_data_source
from quant_trader.engine.account import Account
from quant_trader.engine.broker import Broker
from quant_trader.risk.manager import RiskManager
from quant_trader.strategy.base import Strategy, StrategyContext, get_strategy


@dataclass
class BacktestResult:
    """回测结果。"""

    config: BacktestConfig
    snapshots: list[AccountSnapshot]
    trades: list[Trade]
    orders: list[Order] = field(default_factory=list)

    @property
    def equity_curve(self) -> pd.Series:
        """净值曲线（以初始资金归一化）。"""

        if not self.snapshots:
            return pd.Series(dtype=float)
        idx = [s.datetime for s in self.snapshots]
        values = [s.total_value for s in self.snapshots]
        series = pd.Series(values, index=pd.DatetimeIndex(idx), name="equity")
        return series / self.config.initial_capital


class BacktestEngine:
    """回测引擎。"""

    def __init__(self, config: BacktestConfig, strategy: Strategy | None = None) -> None:
        self.config = config
        self.strategy = strategy or get_strategy(config.strategy, config.strategy_params)
        self.account = Account(config.initial_capital)
        self.broker = Broker(config.cost)
        self.risk = RiskManager(config.risk)
        self.orders: list[Order] = []
        self._pending: list[Order] = []
        self._feed: DataFeed | None = None
        self._ctx: StrategyContext | None = None

    # ---------- 订单提交 ----------
    def _submit_order(self, order: Order) -> None:
        """策略下单入口：先风控，再进入待撮合队列。"""

        bar = self._ctx.current_bars.get(order.symbol) if self._ctx else None
        if bar is None:
            order.reason = "无行情"
            self.orders.append(order)
            return

        pos = self.account.get_position(order.symbol)
        decision = self.risk.check_order(
            order,
            total_value=self.account.total_value,
            position_value=pos.market_value,
            current_price=bar.close,
        )
        if not decision.approved:
            order.reason = decision.reason
            self.orders.append(order)
            self.strategy.on_order(order)
            return
        if decision.adjusted_quantity is not None:
            order.quantity = decision.adjusted_quantity

        # 卖出数量不能超过可卖数量（T+1）
        if order.side == OrderSide.SELL:
            order.quantity = min(order.quantity, pos.available)
            if order.quantity <= 0:
                order.reason = "无可卖数量(T+1)"
                self.orders.append(order)
                self.strategy.on_order(order)
                return

        # 买入资金校验
        if order.side == OrderSide.BUY:
            est_cost = bar.close * order.quantity * 1.001
            if est_cost > self.account.cash:
                max_qty = int(self.account.cash / (bar.close * 1.001) // 100 * 100)
                order.quantity = max_qty
                if order.quantity <= 0:
                    order.reason = "资金不足"
                    self.orders.append(order)
                    self.strategy.on_order(order)
                    return

        self._pending.append(order)
        self.orders.append(order)

    # ---------- 撮合 ----------
    def _match_pending(self, dt: datetime, bars: dict[str, Bar]) -> None:
        still_pending: list[Order] = []
        for order in self._pending:
            bar = bars.get(order.symbol)
            if bar is None:
                still_pending.append(order)
                continue
            trade = self.broker.match(order, bar, dt)
            if trade is not None:
                self.account.apply_trade(trade)
            self.strategy.on_order(order)
        self._pending = still_pending

    # ---------- 风控止损止盈 ----------
    def _check_stops(self, dt: datetime, bars: dict[str, Bar]) -> None:
        for symbol, pos in list(self.account.positions.items()):
            if pos.quantity <= 0 or symbol not in bars:
                continue
            reason = self.risk.check_stop(pos.pnl_pct)
            if reason and pos.available > 0:
                order = Order(
                    order_id=f"stop-{symbol}-{dt.timestamp()}",
                    symbol=symbol,
                    side=OrderSide.SELL,
                    quantity=pos.available,
                    created_at=dt,
                )
                order.reason = reason
                self._pending.append(order)
                self.orders.append(order)

    # ---------- 主循环 ----------
    def run(self) -> BacktestResult:
        source = get_data_source(
            self.config.data.source,
            token=self.config.data.token,
            cache_dir=self.config.data.cache_dir,
        )
        self._feed = DataFeed(
            source=source,
            symbols=self.config.universe,
            start=self.config.start_date,
            end=self.config.end_date,
            adjust=self.config.data.adjust,
            cache_dir=self.config.data.cache_dir,
        )
        self._ctx = StrategyContext(self._feed, self.account, self._submit_order)
        self.strategy.bind(self._ctx)
        self.strategy.on_init()

        for dt, bars in self._feed.iter_bars():
            self._ctx.current_dt = dt
            self._ctx.current_bars = bars

            # 1. 更新持仓最新价
            for symbol, bar in bars.items():
                self.account.update_price(symbol, bar.close)

            # 2. 风控止损止盈
            self._check_stops(dt, bars)

            # 3. 撮合上一根 K 线产生的订单
            self._match_pending(dt, bars)

            # 4. 策略逻辑
            self.strategy.on_bar(dt, bars)

            # 5. 日终结算与快照
            self.account.settle()
            snap = self.account.snapshot(dt)
            self.risk.update_equity(snap.total_value)

        self.strategy.on_finish()
        return BacktestResult(
            config=self.config,
            snapshots=self.account.snapshots,
            trades=self.account.trades,
            orders=self.orders,
        )
