"""实时模拟交易的订单与撮合核心。

与 ``BacktestEngine`` 使用同一套 ``Account`` / ``Broker`` / ``RiskManager``
规则，但由实时运行器按轮询周期驱动。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Callable

from quant_trader.config import BacktestConfig
from quant_trader.data.models import Bar, Order, OrderSide, OrderStatus
from quant_trader.engine.account import Account
from quant_trader.engine.broker import Broker
from quant_trader.risk.manager import RiskManager
from quant_trader.strategy.base import Strategy, StrategyContext, get_strategy


class PaperTradingCore:
    """实时模拟交易的账户、风控与撮合。"""

    def __init__(
        self, config: BacktestConfig, log: Callable[[str], None] | None = None
    ) -> None:
        self.config = config
        self.account = Account(config.initial_capital)
        self.broker = Broker(config.cost)
        self.risk = RiskManager(config.risk)
        self.strategy: Strategy = get_strategy(config.strategy, config.strategy_params)
        # 包装顺序与回测引擎完全一致（由内到外）：Membership，空配置即跳过。
        if config.membership_file:
            from quant_trader.strategy.membership import (
                IndexMembership,
                MembershipFilterStrategy,
            )

            self.strategy = MembershipFilterStrategy(
                self.strategy,
                IndexMembership.from_file(config.membership_file),
                force_sell=config.membership_force_sell,
            )












        self.pending: list[Order] = []
        self.orders: list[Order] = []
        # 信号交易日：与回测「T 日信号、T+1 开盘成交」口径一致，当日下单当日不成交
        self._signal_dates: dict[str, date] = {}
        # 成分时间轴热加载：文件更新（新调样生效）后无需重启会话
        self._membership_path = (
            Path(config.membership_file) if config.membership_file else None
        )
        self._membership_wrapper: Strategy | None = self.strategy if config.membership_file else None
        self._membership_mtime = self._read_mtime(self._membership_path)
        # 延迟买入：等待卖单成交后再提交的买单
        self._deferred_buys: list[Order] = []
        self._deferred_ids: set[str] = set()
        self._ctx: StrategyContext | None = None
        self._log = log

    def _log_msg(self, message: str) -> None:
        if self._log:
            self._log(message)

    @property
    def ctx(self) -> StrategyContext | None:
        return self._ctx

    # ---------- 成分时间轴热加载 ----------
    @staticmethod
    def _read_mtime(path: Path | None) -> float:
        if path is None:
            return 0.0
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def refresh_membership(self) -> dict | None:
        """成分时间轴文件更新后热加载；返回新并集（无变化或读取失败返回 None）。"""

        path = self._membership_path
        if path is None:
            return None
        stamp = self._read_mtime(path)
        if stamp <= 0 or stamp == self._membership_mtime:
            return None
        from quant_trader.strategy.membership import IndexMembership

        try:
            fresh = IndexMembership.from_file(path)
        except (OSError, ValueError):
            return None  # 文件正在写入或损坏，下一轮轮询再试
        self._membership_mtime = stamp
        wrapper = self._membership_wrapper
        if wrapper is not None and hasattr(wrapper, "membership"):
            wrapper.membership = fresh
        return {
            "periods": fresh.periods,
            "latest": fresh.latest,
            "union": fresh.union(),
        }

    def bind(self, feed) -> StrategyContext:
        self._ctx = StrategyContext(feed, self.account, self._submit_order)
        self.strategy.bind(self._ctx)
        self.strategy.on_init()
        return self._ctx

    # ---------- 订单提交 ----------
    def _submit_order(self, order: Order) -> None:
        side_text = "买入" if order.side == OrderSide.BUY else "卖出"
        requested = order.quantity
        # 延迟买入：队列中还有待成交卖单时，先把买单挂起，等卖单成交后再提交
        if (
            order.side == OrderSide.BUY
            and self.config.defer_buy_until_sold
            and order.order_id not in self._deferred_ids
            and any(pending.side == OrderSide.SELL for pending in self.pending)
        ):
            self._deferred_ids.add(order.order_id)
            self._deferred_buys.append(order)
            self._log_msg(
                f"买单延迟：{side_text} {order.symbol} {requested} 股 | 等待卖单成交后提交"
            )
            return
        bar = self._ctx.current_bars.get(order.symbol) if self._ctx else None
        if bar is None:
            order.reason = "无行情"
            self.orders.append(order)
            self._log_msg(
                f"委托失败：{side_text} {order.symbol} {requested} 股 | 当前无行情"
            )
            return

        allowed = self._ctx.allowed_buy_symbols if self._ctx else None
        if order.side == OrderSide.BUY and allowed is not None and order.symbol not in allowed:
            order.reason = "非指数成分，禁止新开仓"
            self.orders.append(order)
            self.strategy.on_order(order)
            self._log_msg(
                f"委托被拒：{side_text} {order.symbol} {requested} 股 | {order.reason}"
            )
            return

        position = self.account.get_position(order.symbol)
        position_value_now = self.account.market_value
        if order.side == OrderSide.BUY and self.config.risk_check_after_sell:
            # 同日「先卖后买」口径：按卖出后仓位校验总仓位上限
            position_value_now -= self._pending_sell_value()
        decision = self.risk.check_order(
            order,
            total_value=self.account.total_value,
            position_value=position.market_value,
            current_price=bar.close,
            total_position_value=position_value_now,
        )
        if not decision.approved:
            order.reason = decision.reason
            self.orders.append(order)
            self.strategy.on_order(order)
            self._log_msg(
                f"委托被拒：{side_text} {order.symbol} {requested} 股 | {decision.reason}"
            )
            return
        if decision.adjusted_quantity is not None:
            order.quantity = decision.adjusted_quantity
            self._log_msg(
                f"风控缩减：{order.symbol} {side_text} {requested} → "
                f"{order.quantity} 股（{decision.reason}）"
            )

        if order.side == OrderSide.SELL:
            order.quantity = min(order.quantity, position.available)
            if order.quantity <= 0:
                order.reason = "无可卖数量(T+1)"
                self.orders.append(order)
                self.strategy.on_order(order)
                self._log_msg(
                    f"委托被拒：{side_text} {order.symbol} {requested} 股 | "
                    f"可卖数量为 {position.available}（T+1）"
                )
                return

        self._mark_signal_date(order)
        self.pending.append(order)
        self.orders.append(order)
        self._log_msg(
            f"委托提交：{side_text} {order.symbol} {order.quantity} 股 | "
            f"参考价 {bar.close:.3f}，等待次一交易日行情撮合"
        )

    def _mark_signal_date(self, order: Order) -> None:
        """记录信号交易日：订单只在更晚的交易日撮合（与回测 T+1 口径一致）。"""

        dt = self._ctx.current_dt if self._ctx else None
        if dt is not None:
            self._signal_dates[order.order_id] = dt.date()

    def _pending_sell_value(self) -> float:
        """队列中待成交卖单的市值，用于按「卖出后仓位」校验买入。"""
        total = 0.0
        bars = self._ctx.current_bars if self._ctx else {}
        for order in self.pending:
            if order.side != OrderSide.SELL:
                continue
            bar = bars.get(order.symbol)
            price = bar.close if bar is not None else 0.0
            if price <= 0:
                price = self.account.get_position(order.symbol).last_price
            total += order.quantity * max(price, 0.0)
        return total

    # ---------- 撮合 ----------
    def match_pending(self, dt: datetime, bars: dict[str, Bar]) -> None:
        pending, self.pending = self.pending, []
        for order in pending:
            bar = bars.get(order.symbol)
            if bar is None:
                self.pending.append(order)
                continue
            # 回测在 T 日收盘后下单、T+1 开盘成交；实时模式同日只挂单不成交
            signal_date = self._signal_dates.get(order.order_id)
            if signal_date is not None and dt.date() <= signal_date:
                self.pending.append(order)
                continue
            side_text = "买入" if order.side == OrderSide.BUY else "卖出"
            if order.side == OrderSide.SELL:
                available = self.account.get_position(order.symbol).available
                order.quantity = min(order.quantity, available)
                if order.quantity <= 0:
                    order.status = OrderStatus.REJECTED
                    order.reason = "可卖数量不足"
                    self._signal_dates.pop(order.order_id, None)
                    self.strategy.on_order(order)
                    self._log_msg(
                        f"成交失败：{side_text} {order.symbol} | 可卖数量不足（T+1）"
                    )
                    continue
            trade = self.broker.match(
                order,
                bar,
                dt,
                cash=self.account.cash,
                execution_price=bar.close,
            )
            if trade is not None:
                self.account.apply_trade(trade)
                self._log_msg(
                    f"成交：{side_text} {trade.symbol} {trade.quantity} 股 "
                    f"@ {trade.price:.3f} | 金额 {trade.amount:,.2f} | "
                    f"费用 {trade.total_cost:,.2f}"
                )
            elif order.status == OrderStatus.PENDING:
                self.pending.append(order)
            elif order.status == OrderStatus.REJECTED:
                self._log_msg(
                    f"成交失败：{side_text} {order.symbol} {order.quantity} 股 | {order.reason}"
                )
            if order.status != OrderStatus.PENDING:
                self._signal_dates.pop(order.order_id, None)
            self.strategy.on_order(order)

        # 卖单已成交，把挂起的买单放回队列，下一轮报价撮合
        if self._deferred_buys:
            deferred, self._deferred_buys = self._deferred_buys, []
            for order in deferred:
                self._submit_order(order)

    # ---------- 止损止盈 ----------
    def _has_pending_sell(self, symbol: str) -> bool:
        """同一持仓是否已有待卖委托，避免重复触发止损/止盈。"""

        return any(
            order.symbol == symbol and order.side == OrderSide.SELL
            for order in self.pending
        )

    def check_stops(self, dt: datetime, bars: dict[str, Bar]) -> None:
        for symbol, position in list(self.account.positions.items()):
            if position.quantity <= 0 or symbol not in bars:
                continue
            reason = self.risk.check_stop(position.pnl_pct)
            if (
                reason
                and position.available > 0
                and not self._has_pending_sell(symbol)
            ):
                order = Order(
                    order_id=f"stop-{symbol}-{dt.timestamp()}",
                    symbol=symbol,
                    side=OrderSide.SELL,
                    quantity=position.available,
                    created_at=dt,
                    retry_until_filled=True,
                )
                order.reason = reason
                self._signal_dates[order.order_id] = dt.date()
                self.pending.append(order)
                self.orders.append(order)
                self._log_msg(
                    f"风控触发：{symbol} {reason} | 浮动盈亏 {position.pnl_pct:.2%} | "
                    f"卖出 {position.available} 股"
                )
