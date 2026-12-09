"""回测引擎主循环。

事件驱动流程（每根 K 线）：
1. 更新账户持仓最新价
2. 撮合上一根 K 线产生的订单（市价单按本根开盘价成交）
3. 调用策略 ``on_bar``（策略可下单，订单进入下一根 K 线撮合）
4. 风控止损止盈检查（基于本根收盘，生成平仓单，次日开盘撮合）
5. 日终结算（T+1）与净值快照
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable

import pandas as pd

from quant_trader.config import BacktestConfig
from quant_trader.data.feed import DataFeed
from quant_trader.data.models import AccountSnapshot, Bar, Order, OrderSide, OrderStatus, Trade
from quant_trader.data.sources import get_data_source
from quant_trader.engine.account import Account
from quant_trader.engine.broker import Broker
from quant_trader.risk.manager import RiskManager
from quant_trader.strategy.base import Strategy, StrategyContext, get_strategy

logger = logging.getLogger(__name__)


@dataclass
class BacktestResult:
    """回测结果。"""

    config: BacktestConfig
    snapshots: list[AccountSnapshot]
    trades: list[Trade]
    orders: list[Order] = field(default_factory=list)
    # 基准净值曲线（归一化，初始为 1.0），未配置或取数失败时为 None
    benchmark: pd.Series | None = None
    # 图表对比基准：symbol -> 归一化净值曲线
    benchmarks: dict[str, pd.Series] = field(default_factory=dict)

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

    def __init__(
        self,
        config: BacktestConfig,
        strategy: Strategy | None = None,
        progress: Callable[[float, str], None] | None = None,
        log: Callable[[str], None] | None = None,
        warm_start: date | None = None,
    ) -> None:
        self.config = config
        self.strategy = strategy or get_strategy(config.strategy, config.strategy_params)
        self.account = Account(config.initial_capital)
        self.broker = Broker(config.cost)
        self.risk = RiskManager(config.risk)
        self.orders: list[Order] = []
        self._pending: list[Order] = []
        self._feed: DataFeed | None = None
        self._ctx: StrategyContext | None = None
        # 数据加载阶段的进度与日志回调（Web 任务使用，CLI 为 None）
        self._progress = progress
        self._log = log
        # 预热起点：只加载行情、不交易，用于模拟交易时让策略指标有足够历史
        self.warm_start = warm_start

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
            total_position_value=self.account.market_value,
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

        self._pending.append(order)
        self.orders.append(order)

    # ---------- 撮合 ----------
    def _match_pending(self, dt: datetime, bars: dict[str, Bar]) -> None:
        # 先交换队列，让 on_order 回调中新下的单进入新队列而不被覆盖
        pending, self._pending = self._pending, []
        for order in pending:
            bar = bars.get(order.symbol)
            if bar is None:
                self._pending.append(order)
                continue
            if order.side == OrderSide.SELL:
                # 成交前复核可卖数量，避免多张卖单叠加导致超卖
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
                # 限价单未触及，继续挂单
                self._pending.append(order)
            self.strategy.on_order(order)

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
    def run(
        self,
        *,
        on_step: Callable[[datetime, Account, int, int], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        pace: Callable[[], None] | None = None,
        fast_forward_until: date | None = None,
    ) -> BacktestResult:
        """执行回测或模拟交易回放。

        - ``on_step``：每个交易日处理完成后回调 ``(dt, account, done, total)``，
          ``done/total`` 只统计回测区间内的交易日，供 Web 实时监控使用。
        - ``should_stop``：返回 True 时立即中断（不再调用 ``on_finish``）。
        - ``pace``：每根 K 线处理后的等待/暂停回调，由模拟交易运行器控制速度。
        - ``fast_forward_until``：该日期及之前只静默重建账户状态，不回调、
          不等待，用于服务重启后恢复回放会话。
        """

        source = get_data_source(
            self.config.data.source,
            token=self.config.data.token,
            cache_dir=self.config.data.cache_dir,
        )
        st_periods: dict[str, list[tuple[date, date]]] = {}
        for period in self.config.data.st_periods:
            st_periods.setdefault(period.symbol, []).append((period.start, period.end))

        data_start = self.config.start_date
        if self.warm_start is not None and self.warm_start < data_start:
            data_start = self.warm_start
        self._feed = DataFeed(
            source=source,
            symbols=self.config.universe,
            start=data_start,
            end=self.config.end_date,
            adjust=self.config.data.adjust,
            cache_dir=self.config.data.cache_dir,
            st_periods=st_periods,
            progress=self._progress,
            log=self._log,
        )
        self._ctx = StrategyContext(self._feed, self.account, self._submit_order)
        self.strategy.bind(self._ctx)
        self.strategy.on_init()

        if not self._feed.timeline:
            raise ValueError(
                f"未获取到任何行情数据：{self.config.universe} "
                f"{self.config.start_date} ~ {self.config.end_date}"
            )

        total_days = sum(
            1 for dt in self._feed.timeline if dt.date() >= self.config.start_date
        )
        done_days = 0
        stopped = False
        for dt, bars in self._feed.iter_bars():
            # 预热区间只提供历史数据，不交易
            if dt.date() < self.config.start_date:
                continue
            if should_stop is not None and should_stop():
                stopped = True
                break

            self._ctx.current_dt = dt
            self._ctx.current_bars = bars

            # 1. 更新持仓最新价
            for symbol, bar in bars.items():
                self.account.update_price(symbol, bar.close)

            # 2. 撮合上一根 K 线产生的订单（市价单按本根开盘价成交）
            self._match_pending(dt, bars)

            # 3. 策略逻辑（基于本根收盘数据下单，次日开盘撮合）
            self.strategy.on_bar(dt, bars)

            # 4. 风控止损止盈（本根收盘触发，次日开盘撮合）
            self._check_stops(dt, bars)

            # 5. 日终结算与快照
            self.account.settle()
            snap = self.account.snapshot(dt)
            self.risk.update_equity(snap.total_value)
            done_days += 1

            fast_forwarding = (
                fast_forward_until is not None and dt.date() <= fast_forward_until
            )
            if fast_forwarding:
                continue
            if on_step is not None:
                on_step(dt, self.account, done_days, total_days)
            if pace is not None:
                pace()

        if not stopped:
            self.strategy.on_finish()
        # 未显式配置对比基准时，默认画出主基准与上证50，保证报告始终有参照线
        compare_symbols = list(dict.fromkeys(self.config.benchmarks))
        if not compare_symbols:
            compare_symbols = [s for s in (self.config.benchmark, "000016.SH") if s]
            if not compare_symbols:
                compare_symbols = ["000300.SH", "000016.SH"]
        benchmarks: dict[str, pd.Series] = {}
        for symbol in compare_symbols:
            series = self._load_benchmark_series(source, symbol)
            if series is not None:
                benchmarks[symbol] = series
        return BacktestResult(
            config=self.config,
            snapshots=self.account.snapshots,
            trades=self.account.trades,
            orders=self.orders,
            benchmark=self._load_benchmark(source),
            benchmarks=benchmarks,
        )

    def _load_benchmark(self, source) -> pd.Series | None:
        """加载主基准收盘价并归一化；失败时不影响主回测。"""

        return self._load_benchmark_series(source, self.config.benchmark)

    def _load_benchmark_series(self, source, symbol: str) -> pd.Series | None:
        """加载指定基准（指数）收盘价并归一化。"""

        if not symbol:
            return None
        df = None
        for attempt in range(2):
            try:
                df = self._feed.cache.load(
                    source,
                    symbol,
                    self.config.start_date,
                    self.config.end_date,
                    self.config.data.adjust,
                )
                break
            except Exception as exc:  # 基准属可选数据，取数失败只告警
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                logger.warning("基准 %s 加载失败: %s", symbol, exc)
                return None
        if df.empty:
            logger.warning("基准 %s 无行情数据", symbol)
            return None
        close = df.set_index("datetime")["close"].sort_index()
        return close / close.iloc[0]
