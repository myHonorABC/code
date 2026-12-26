"""回测引擎主循环。

事件驱动流程（每根 K 线）：
1. 更新账户持仓最新价
2. 撮合上一根 K 线产生的订单（市价单按本根开盘价成交）
3. 调用策略 ``on_bar``（策略可下单，订单进入下一根 K 线撮合）
4. 风控止损止盈检查（基于本根收盘，生成平仓单，次日开盘撮合）
5. 波动率目标仓位调整（可选：实际仓位明显高于目标暴露时按比例降仓）
6. 现金计息（可选：闲置资金按年化收益率逐日累积，默认关闭）
7. 日终结算（T+1）与净值快照，并更新下一日的暴露系数
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import pandas as pd

from quant_trader.config import BacktestConfig
from quant_trader.data.cache import DataCache
from quant_trader.data.feed import DataFeed
from quant_trader.data.models import AccountSnapshot, Bar, Order, OrderSide, OrderStatus, Trade
from quant_trader.data.sources import get_data_source
from quant_trader.data.trade_calendar import TradeCalendar
from quant_trader.engine.account import Account
from quant_trader.engine.broker import LOT_SIZE, Broker
from quant_trader.risk.manager import RiskManager
from quant_trader.strategy.base import Strategy, StrategyContext, get_strategy, is_index_symbol

logger = logging.getLogger(__name__)


class BacktestCancelled(RuntimeError):
    """回测被用户主动取消（任务层面中断，不产出部分结果）。"""


#: 依赖基本面快照的策略：财报数据覆盖不到的区间会全程空仓，因此需要校验起始日期
FUNDAMENTAL_STRATEGIES = {"multi_factor", "graham_growth", "white_horse"}

#: 波动率目标：暴露系数的日滑均线长度，避免单日波动跳变带来频繁调仓
VOL_SMOOTH_DAYS = 5
#: 波动率目标：实际仓位高于目标暴露多少以上才触发降仓（死区，避免频繁微调）
VOL_TRIM_BUFFER = 0.10
#: 年化波动率换算所用的交易日数（与绩效指标口径保持一致）
TRADING_DAYS = 242
#: 池自然波动自动定标：沿用跨池验证的折扣、最少观测数与目标边界
POOL_VOL_DISCOUNT = 0.8
POOL_VOL_MIN_OBSERVATIONS = 60
POOL_VOL_MIN_TARGET = 0.10
POOL_VOL_MAX_TARGET = 0.25
#: 绩效动态目标：固定候选网格、历史评估窗口和 EMA 平滑天数
DYNAMIC_VOL_LEVELS = (0.10, 0.125, 0.15, 0.175, 0.20, 0.225, 0.25)
DYNAMIC_VOL_LOOKBACK = 252
DYNAMIC_VOL_SMOOTH_DAYS = 60


def earliest_fundamental_date(directory: str | Path) -> date | None:
    """返回基本面快照的最早可用日（最早报告期文件里的最小公告日）。"""

    base = Path(directory)
    files = sorted(base.glob("fundamentals_*.csv"))
    if not files:
        return None
    try:
        frame = pd.read_csv(files[0], usecols=["announce_date"])
    except (OSError, ValueError):
        return None
    stamps = pd.to_datetime(frame["announce_date"], errors="coerce").dropna()
    if stamps.empty:
        return None
    return stamps.min().date()


def validate_backtest_window(config: BacktestConfig) -> None:
    """校验回测起始日期是否落在数据可用区间内，避免前段静默空仓。

    - 动态成分：起始日期不能早于成分时间轴的首个期别；
    - 基本面策略：起始日期不能早于基本面快照的最早可用日。
    """

    if config.membership_file:
        path = Path(config.membership_file)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if raw:
            first_period = date.fromisoformat(min(raw))
            if config.start_date < first_period:
                raise ValueError(
                    f"起始日期 {config.start_date} 早于成分时间轴首个期别 {first_period}"
                    f"（{path.name}），该日期之前没有任何可交易成分。"
                    f"请把起始日期改到 {first_period} 之后。"
                )

    if config.strategy in FUNDAMENTAL_STRATEGIES:
        params = config.strategy_params or {}
        directory = str(params.get("fundamental_dir") or "data_fundamentals_pit")
        earliest = earliest_fundamental_date(directory)
        if earliest is not None and config.start_date < earliest:
            raise ValueError(
                f"{config.strategy} 依赖基本面数据，最早可用日为 {earliest}"
                f"（目录 {directory}）；起始日期 {config.start_date} 早于此日期时"
                f"策略将全程空仓。请把起始日期改到 {earliest} 之后。"
            )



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
    # 绩效动态目标的逐日领先目标、EMA实际目标与历史资格；固定目标时为 None
    vol_target_schedule: pd.DataFrame | None = None
    # 最后一日收盘后仍未撮合的委托，即下一交易日待执行交易
    pending_orders: list[Order] = field(default_factory=list)
    # 最后一日各标的行情，供次日交易计划展示参考价
    last_bars: dict[str, Bar] = field(default_factory=dict)

    @property
    def equity_curve(self) -> pd.Series:
        """净值曲线（以初始资金归一化）。"""

        if not self.snapshots:
            return pd.Series(dtype=float)
        idx = [s.datetime for s in self.snapshots]
        values = [s.total_value for s in self.snapshots]
        series = pd.Series(values, index=pd.DatetimeIndex(idx), name="equity")
        return series / self.config.initial_capital


def build_dynamic_vol_schedule(
    candidate_results: dict[float, BacktestResult], base_target: float
) -> pd.DataFrame:
    """根据候选账户历史净值生成动态目标，T 日只使用截至 T-1 的数据。

    所有候选均有 252 日收益之前保持 ``base_target``；此后夏普与卡玛排名各占
    50% 选出领先目标，实际目标以 60 日 EMA 向其靠拢。修改未来净值不会改变
    此前的输出，该性质由专项测试保证。
    """

    days = pd.DatetimeIndex(
        sorted(
            {
                pd.Timestamp(stamp).normalize()
                for result in candidate_results.values()
                for stamp in result.equity_curve.index
            }
        )
    )
    sharpe_rows: list[pd.Series] = []
    calmar_rows: list[pd.Series] = []
    ready_rows: list[pd.Series] = []
    for level in sorted(candidate_results):
        equity = candidate_results[level].equity_curve.copy()
        equity.index = pd.to_datetime(equity.index).normalize()
        equity = equity / equity.iloc[0]
        history = pd.Series(range(len(equity)), index=equity.index, dtype="float64")
        returns = equity.pct_change()
        rolling = returns.rolling(DYNAMIC_VOL_LOOKBACK)
        volatility = rolling.std(ddof=1)
        sharpe = (
            rolling.mean() / volatility * TRADING_DAYS**0.5
        ).where(volatility > 0, 0.0)
        annual_return = equity / equity.shift(DYNAMIC_VOL_LOOKBACK) - 1.0
        rolling_peak = equity.rolling(DYNAMIC_VOL_LOOKBACK + 1).max()
        drawdown = equity / rolling_peak - 1.0
        max_drawdown = -drawdown.rolling(DYNAMIC_VOL_LOOKBACK + 1).min()
        calmar = (annual_return / max_drawdown).where(max_drawdown > 1e-12, 0.0)
        sharpe_rows.append(sharpe.shift(1).reindex(days).ffill().rename(level))
        calmar_rows.append(calmar.shift(1).reindex(days).ffill().rename(level))
        # 排名资格由真实历史长度决定，不能用 where 填充的 0 判断。
        ready_rows.append(
            (history > DYNAMIC_VOL_LOOKBACK).reindex(days).ffill().fillna(False)
        )

    sharpes = pd.concat(sharpe_rows, axis=1)
    calmars = pd.concat(calmar_rows, axis=1)
    ready = pd.concat(ready_rows, axis=1).all(axis=1)
    eligible = ready & sharpes.notna().all(axis=1) & calmars.notna().all(axis=1)
    score = (sharpes.rank(axis=1, pct=True) + calmars.rank(axis=1, pct=True)) / 2.0
    leaders = pd.Series(base_target, index=days, dtype="float64")
    leaders.loc[eligible] = score.loc[eligible].idxmax(axis=1).astype(float)

    current = float(base_target)
    dynamic: list[float] = []
    for day in days:
        if eligible.loc[day]:
            current += (leaders.loc[day] - current) / DYNAMIC_VOL_SMOOTH_DAYS
        dynamic.append(current)
    return pd.DataFrame(
        {"leader_target": leaders, "dynamic_target": dynamic, "eligible": eligible},
        index=days,
    )


#: 市场择时默认基准：所有策略、所有标的池统一用沪深300，避免换池后择时口径漂移。
DEFAULT_TIMING_INDEX = "000300.SH"


def resolve_timing_index(config: BacktestConfig) -> None:
    """把策略参数里的 ``index_symbol: auto`` 解析为默认择时指数（沪深300）。"""

    params = config.strategy_params or {}
    if str(params.get("index_symbol", "")).strip().lower() != "auto":
        return
    if config.strategy_params is None:
        config.strategy_params = params
    params["index_symbol"] = DEFAULT_TIMING_INDEX


class BacktestEngine:
    """回测引擎。"""

    def __init__(
        self,
        config: BacktestConfig,
        strategy: Strategy | None = None,
        progress: Callable[[float, str], None] | None = None,
        log: Callable[[str], None] | None = None,
        warm_start: date | None = None,
        log_label: str = "回测",
        calendar: TradeCalendar | None = None,
        cache_read_only: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        shared_feed: DataFeed | None = None,
    ) -> None:
        self.config = config
        resolve_timing_index(config)
        self.strategy = strategy or get_strategy(config.strategy, config.strategy_params)
        # 动态目标需要复用原始策略/共识信号，不能拿到成分池包装后的策略再次包装。
        self._source_strategy = self.strategy
        self._membership = None
        if config.membership_file:
            # 指数历史成分：调出即清仓，且只对当日成分股开放选股
            from quant_trader.strategy.membership import (
                IndexMembership,
                MembershipFilterStrategy,
            )

            self._membership = IndexMembership.from_file(config.membership_file)
            self.strategy = MembershipFilterStrategy(
                self.strategy,
                self._membership,
                force_sell=config.membership_force_sell,
            )
        # 行业择时、风格择时、市场择时闸门已删除，市场过滤回到各策略内置参数
        self.account = Account(config.initial_capital)















        self.broker = Broker(config.cost)
        self.risk = RiskManager(config.risk)
        self.calendar = calendar
        # 只读缓存：不回源、不落盘，供参数优化等并行场景使用
        self.cache_read_only = cache_read_only
        # 取消检查：返回 True 时中断回测并抛 BacktestCancelled（Web 任务取消用）
        self._cancel_check = cancel_check
        self.orders: list[Order] = []
        self._pending: list[Order] = []
        self._feed: DataFeed | None = None
        # 多相位回测共享的行情：由首个相位加载一次，后续相位复用并只调整可见起点
        self._shared_feed = shared_feed
        self._ctx: StrategyContext | None = None
        # 数据加载阶段的进度与日志回调（Web 任务使用，CLI 为 None）
        self._progress = progress
        self._log = log
        # 预热起点：只加载行情、不交易，用于模拟交易时让策略指标有足够历史
        self.warm_start = warm_start
        self._log_label = log_label
        # 快速重建（模拟交易恢复）期间静默，避免重复输出历史订单与进度
        self._quiet = False
        # 波动率目标：下一日买入下单使用的暴露系数与平滑历史
        self._vol_scaler = 1.0
        self._vol_history: deque[float] = deque(maxlen=VOL_SMOOTH_DAYS)
        # 绩效动态目标：由候选账户预评估后注入逐日目标；固定目标时为 None
        self._vol_target_schedule: pd.Series | None = None
        # 池自然波动：预热与回测共用同一逐日历史，只用当日及此前可见行情
        self._pool_universe = set(config.universe)
        self._pool_prev_close: dict[str, float] = {}
        self._pool_seed_attempted: set[str] = set()
        self._pool_cache = DataCache(config.data.cache_dir) if config.pool_vol_auto else None
        self._pool_return_history: deque[float] = deque(maxlen=int(config.pool_vol_window))
        # 现金计息：把年化收益率折成逐日复利利率（0 表示不计息）
        rate = max(float(getattr(config, "cash_annual_rate", 0.0) or 0.0), 0.0)
        self._cash_daily_rate = (1.0 + rate) ** (1.0 / TRADING_DAYS) - 1.0 if rate > 0 else 0.0
        # 延迟买入：等待卖单成交后再提交的买单
        self._deferred_buys: list[Order] = []
        self._deferred_ids: set[str] = set()

    def _log_msg(self, message: str) -> None:
        """输出运行日志（CLI/测试未注入日志回调或快速重建时忽略）。"""

        if self._quiet:
            return
        if self._log:
            self._log(message)

    # ---------- 订单提交 ----------
    def _submit_order(self, order: Order) -> None:
        """策略下单入口：先风控，再进入待撮合队列。"""

        side_text = "买入" if order.side == OrderSide.BUY else "卖出"
        requested = order.quantity
        # 延迟买入：队列中还有待成交卖单时，先把买单挂起，
        # 等卖单撮合、资金到账后再提交（成交推迟一根 K 线）
        if (
            order.side == OrderSide.BUY
            and self.config.defer_buy_until_sold
            and order.order_id not in self._deferred_ids
            and any(pending.side == OrderSide.SELL for pending in self._pending)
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
            self._log_msg(f"委托失败：{side_text} {order.symbol} {requested} 股 | 当前无行情")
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

        pos = self.account.get_position(order.symbol)
        # 波动率目标：暴露系数小于 1 时按比例缩减买入数量（卖出不受影响）
        if order.side == OrderSide.BUY and self._vol_scaler < 1.0:
            scaled = int(order.quantity * self._vol_scaler // LOT_SIZE) * LOT_SIZE
            if scaled <= 0:
                order.reason = "波动率目标降仓"
                order.status = OrderStatus.REJECTED
                self.orders.append(order)
                self.strategy.on_order(order)
                self._log_msg(
                    f"委托被拒：{side_text} {order.symbol} {requested} 股 | "
                    f"目标暴露 {self._vol_scaler:.0%}，折算不足 {LOT_SIZE} 股"
                )
                return
            if scaled < order.quantity:
                self._log_msg(
                    f"波动率目标缩减：{order.symbol} {side_text} {order.quantity} → "
                    f"{scaled} 股（目标暴露 {self._vol_scaler:.0%}）"
                )
                order.quantity = scaled
        position_value_now = self.account.market_value
        if order.side == OrderSide.BUY and self.config.risk_check_after_sell:
            # 同日「先卖后买」口径：按卖出后仓位校验总仓位上限
            position_value_now -= self._pending_sell_value()
        decision = self.risk.check_order(
            order,
            total_value=self.account.total_value,
            position_value=pos.market_value,
            current_price=bar.close,
            total_position_value=position_value_now,
        )
        if not decision.approved:
            order.reason = decision.reason
            order.status = OrderStatus.REJECTED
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

        # 卖出数量不能超过可卖数量（T+1）
        if order.side == OrderSide.SELL:
            order.quantity = min(order.quantity, pos.available)
            if order.quantity <= 0:
                order.reason = "无可卖数量(T+1)"
                order.status = OrderStatus.REJECTED
                self.orders.append(order)
                self.strategy.on_order(order)
                self._log_msg(
                    f"委托被拒：{side_text} {order.symbol} {requested} 股 | "
                    f"可卖数量为 {pos.available}（T+1）"
                )
                return

        self._pending.append(order)
        self.orders.append(order)
        self._log_msg(
            f"委托提交：{side_text} {order.symbol} {order.quantity} 股 | "
            f"参考价 {bar.close:.3f}，等待下一根 K 线撮合"
        )

    # ---------- 撮合 ----------
    def _pending_sell_value(self) -> float:
        """队列中待成交卖单的市值，用于按「卖出后仓位」校验买入。"""
        total = 0.0
        bars = self._ctx.current_bars if self._ctx else {}
        for order in self._pending:
            if order.side != OrderSide.SELL:
                continue
            bar = bars.get(order.symbol)
            price = bar.close if bar is not None else 0.0
            if price <= 0:
                price = self.account.get_position(order.symbol).last_price
            total += order.quantity * max(price, 0.0)
        return total

    def _match_pending(self, dt: datetime, bars: dict[str, Bar]) -> None:
        # 先交换队列，让 on_order 回调中新下的单进入新队列而不被覆盖
        pending, self._pending = self._pending, []
        for order in pending:
            bar = bars.get(order.symbol)
            if bar is None:
                self._pending.append(order)
                continue
            side_text = "买入" if order.side == OrderSide.BUY else "卖出"
            if order.side == OrderSide.SELL:
                # 成交前复核可卖数量，避免多张卖单叠加导致超卖
                available = self.account.get_position(order.symbol).available
                order.quantity = min(order.quantity, available)
                if order.quantity <= 0:
                    order.status = OrderStatus.REJECTED
                    order.reason = "可卖数量不足"
                    self.strategy.on_order(order)
                    self._log_msg(
                        f"成交失败：{side_text} {order.symbol} | 可卖数量不足（T+1）"
                    )
                    continue
            trade = self.broker.match(order, bar, dt, cash=self.account.cash)
            if trade is not None:
                self.account.apply_trade(trade)
                self._log_msg(
                    f"成交：{side_text} {trade.symbol} {trade.quantity} 股 "
                    f"@ {trade.price:.3f} | 金额 {trade.amount:,.2f} | "
                    f"费用 {trade.total_cost:,.2f}"
                )
            elif order.status == OrderStatus.PENDING:
                # 限价单未触及，继续挂单
                self._pending.append(order)
            elif order.status == OrderStatus.REJECTED:
                self._log_msg(
                    f"成交失败：{side_text} {order.symbol} {order.quantity} 股 | {order.reason}"
                )
            self.strategy.on_order(order)

        # 卖单已在本次撮合中成交，把挂起的买单放回队列，下一根 K 线开盘成交
        if self._deferred_buys:
            deferred, self._deferred_buys = self._deferred_buys, []
            for order in deferred:
                self._submit_order(order)

    # ---------- 风控止损止盈 ----------
    def _has_pending_sell(self, symbol: str) -> bool:
        """同一持仓是否已有待卖委托，避免重复触发止损/止盈。"""

        return any(
            order.symbol == symbol and order.side == OrderSide.SELL
            for order in self._pending
        )

    def _check_stops(self, dt: datetime, bars: dict[str, Bar]) -> None:
        for symbol, pos in list(self.account.positions.items()):
            if pos.quantity <= 0 or symbol not in bars:
                continue
            reason = self.risk.check_stop(pos.pnl_pct)
            if reason and pos.available > 0 and not self._has_pending_sell(symbol):
                order = Order(
                    order_id=f"stop-{symbol}-{dt.timestamp()}",
                    symbol=symbol,
                    side=OrderSide.SELL,
                    quantity=pos.available,
                    created_at=dt,
                    retry_until_filled=True,
                )
                order.reason = reason
                self._pending.append(order)
                self.orders.append(order)
                self._log_msg(
                    f"风控触发：{symbol} {reason} | 浮动盈亏 {pos.pnl_pct:.2%} | "
                    f"卖出 {pos.available} 股"
                )

    # ---------- 波动率目标仓位 ----------
    def _cached_previous_close(self, symbol: str, dt: datetime) -> float | None:
        """读取首个在线样本之前的最近收盘价，覆盖长期停牌后复牌的情形。"""

        if self._pool_cache is None:
            return None
        path = self._pool_cache._path(
            symbol, self.config.data.adjust, self.config.data.source
        )
        if not path.exists():
            return None
        try:
            frame = pd.read_parquet(path, columns=["datetime", "close"])
            stamps = pd.to_datetime(frame["datetime"])
            earlier = frame.loc[stamps < pd.Timestamp(dt)].assign(
                datetime=stamps[stamps < pd.Timestamp(dt)]
            )
            if earlier.empty:
                return None
            close = float(earlier.sort_values("datetime").iloc[-1]["close"])
        except (OSError, ValueError):
            return None
        return close if pd.notna(close) and close > 0 else None

    def _update_pool_return_history(self, day: date, bars: dict[str, Bar]) -> None:
        """累计当期成分等权日收益；预热期也调用，但不产生任何交易。"""

        members = (
            self._membership.members(day)
            if self._membership is not None
            else self._pool_universe
        )
        returns: list[float] = []
        for symbol, bar in bars.items():
            if symbol not in self._pool_universe:
                continue
            previous = self._pool_prev_close.get(symbol)
            if (
                symbol in members
                and previous is None
                and symbol not in self._pool_seed_attempted
            ):
                self._pool_seed_attempted.add(symbol)
                previous = self._cached_previous_close(symbol, bar.datetime)
                if previous is not None:
                    self._pool_prev_close[symbol] = previous
            if symbol in members and previous is not None and previous > 0 and bar.close > 0:
                returns.append(bar.close / previous - 1.0)
            if bar.close > 0:
                # 即使当日调出成分也保留最后价格，重新调入时仍可计算跨期收益。
                self._pool_prev_close[symbol] = bar.close
        if len(returns) >= 3:
            self._pool_return_history.append(sum(returns) / len(returns))

    def _current_vol_target(self) -> float | None:
        """返回当日收盘后用于下一交易日的目标波动率。"""

        if self._vol_target_schedule is not None and self._ctx is not None:
            scheduled = self._vol_target_schedule.get(
                pd.Timestamp(self._ctx.current_dt).normalize()
            )
            if scheduled is not None and pd.notna(scheduled):
                return float(scheduled)
        target = self.config.portfolio_vol_target
        if not target or target <= 0:
            return target
        if (
            not self.config.pool_vol_auto
            or len(self._pool_return_history) < POOL_VOL_MIN_OBSERVATIONS
        ):
            return target
        natural_vol = float(
            pd.Series(self._pool_return_history).std(ddof=1) * TRADING_DAYS**0.5
        )
        if not pd.notna(natural_vol):
            return target
        calibrated = natural_vol * POOL_VOL_DISCOUNT
        return min(POOL_VOL_MAX_TARGET, max(POOL_VOL_MIN_TARGET, calibrated))

    def _update_vol_scaler(self) -> None:
        """按组合已实现波动更新下一交易日的暴露系数。

        已实现波动取最近 ``vol_window`` 个交易日组合净值的收益率标准差年化，
        暴露系数 = 目标波动 / 已实现波动（截断到 [0, 1]），再做 5 日均滑。
        数据不足一个窗口时保持 1.0（满仓）。

        ``vol_scaler_tolerance`` > 0 时启用死区：新系数相对当前值的变化不足该比例
        就不更新，避免系数在阈值附近来回跳动导致每天小额调仓（换手翻数倍）。
        """

        target = self._current_vol_target()
        if not target or target <= 0:
            return
        window = max(2, int(self.config.vol_window))
        values = [snap.total_value for snap in self.account.snapshots[-(window + 1):]]
        if len(values) < window + 1:
            return
        returns = pd.Series(values).pct_change().dropna()
        realized = float(returns.std(ddof=1) * TRADING_DAYS**0.5)
        if not pd.notna(realized) or realized <= 1e-8:
            return
        self._vol_history.append(min(1.0, target / realized))
        candidate = sum(self._vol_history) / len(self._vol_history)
        tolerance = max(0.0, float(self.config.vol_scaler_tolerance))
        if tolerance > 0 and self._vol_scaler > 0:
            if abs(candidate - self._vol_scaler) <= tolerance * self._vol_scaler:
                return
        self._vol_scaler = candidate

    def _apply_vol_target(self, dt: datetime, bars: dict[str, Bar]) -> None:
        """波动率目标降仓：实际仓位明显高于目标暴露时按比例卖出。

        仅当实际仓位比例超过 ``暴露系数 + 10%`` 死区时才调仓，卖出数量受
        T+1 可卖数量限制，并与止损单去重，避免同一持仓重复挂卖单。
        """

        target = self.config.portfolio_vol_target
        if not target or target <= 0:
            return
        total = self.account.total_value
        if total <= 0:
            return
        exposure = self.account.market_value / total
        if exposure <= self._vol_scaler + VOL_TRIM_BUFFER:
            return
        trim_ratio = min(1.0, max(0.0, 1.0 - self._vol_scaler / exposure))
        if trim_ratio <= 0:
            return
        trimmed = False
        for symbol, pos in list(self.account.positions.items()):
            if pos.quantity <= 0 or pos.available <= 0 or symbol not in bars:
                continue
            if self._has_pending_sell(symbol):
                continue
            quantity = int(pos.available * trim_ratio // LOT_SIZE) * LOT_SIZE
            if quantity <= 0:
                continue
            order = Order(
                order_id=f"voltrim-{symbol}-{dt.timestamp()}",
                symbol=symbol,
                side=OrderSide.SELL,
                quantity=quantity,
                created_at=dt,
            )
            order.reason = "波动率目标降仓"
            self._pending.append(order)
            self.orders.append(order)
            trimmed = True
        if trimmed:
            self._log_msg(
                f"波动率目标降仓：实际仓位 {exposure:.0%} 高于目标暴露 "
                f"{self._vol_scaler:.0%}，按 {trim_ratio:.0%} 比例减仓"
            )

    def _run_dynamic_vol_target(
        self,
        *,
        on_step: Callable[[datetime, Account, int, int], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        pace: Callable[[], None] | None = None,
        fast_forward_until: date | None = None,
    ) -> BacktestResult:
        """先评估固定候选账户，再用同一组信号运行 EMA 动态目标账户。"""

        from quant_trader.strategy.consensus import ConsensusVoteStrategy

        base_target = float(self.config.portfolio_vol_target or 0.0)
        base_cfg = self.config.model_copy(update={"dynamic_vol_target": False})
        self._log_msg(
            f"绩效动态目标：先运行固定 {base_target:.1%} 基础账户，再评估历史候选表现"
        )
        base_engine = BacktestEngine(
            base_cfg,
            strategy=deepcopy(self._source_strategy),
            calendar=self.calendar,
            cache_read_only=self.cache_read_only,
            cancel_check=self._cancel_check,
            warm_start=self.warm_start,
            shared_feed=self._shared_feed,
        )
        base_result = base_engine.run()
        # 基础账户与各候选账户的区间、预热完全相同，共用同一份已加载行情
        shared_feed = getattr(base_engine, "_feed", None)

        if isinstance(self._source_strategy, ConsensusVoteStrategy):
            # 相位共识已经拥有原始静态信号，避免把基础账户的风控委托重复回放。
            signals = self._source_strategy.signals
        else:
            signals: dict[date, list[tuple[str, str, int]]] = {}
            for order in base_result.orders:
                if order.status in {OrderStatus.REJECTED, OrderStatus.CANCELLED}:
                    continue
                signals.setdefault(order.created_at.date(), []).append(
                    (order.symbol, order.side.value, order.quantity)
                )
        if not signals:
            self._log_msg("绩效动态目标：基础账户没有可回放信号，保持固定目标结果")
            base_result.config = self.config
            return base_result

        # 每一档候选都要跑一次完整回测，档位数量直接决定耗时；
        # 默认 7 档（与历史实验口径一致），可在配置里用 dynamic_vol_levels 覆盖。
        configured = tuple(self.config.dynamic_vol_levels or DYNAMIC_VOL_LEVELS)
        levels = sorted({float(level) for level in configured if level > 0} | {base_target})
        candidates: dict[float, BacktestResult] = {base_target: base_result}
        for level in levels:
            if level == base_target:
                continue
            worker_cfg = base_cfg.model_copy(update={"portfolio_vol_target": level})
            candidates[level] = BacktestEngine(
                worker_cfg,
                strategy=ConsensusVoteStrategy(signals),
                calendar=self.calendar,
                cache_read_only=self.cache_read_only,
                cancel_check=self._cancel_check,
                warm_start=self.warm_start,
                shared_feed=shared_feed,
            ).run()
            self._log_msg(f"绩效动态目标：候选 {level:.1%} 评估完成")

        schedule = build_dynamic_vol_schedule(candidates, base_target)
        worker = BacktestEngine(
            base_cfg,
            strategy=ConsensusVoteStrategy(signals),
            progress=self._progress,
            log=self._log,
            calendar=self.calendar,
            cache_read_only=self.cache_read_only,
            cancel_check=self._cancel_check,
            warm_start=self.warm_start,
            log_label=self._log_label,
            shared_feed=shared_feed,
        )
        worker._vol_target_schedule = schedule["dynamic_target"]
        result = worker.run(
            on_step=on_step,
            should_stop=should_stop,
            pace=pace,
            fast_forward_until=fast_forward_until,
        )
        # 报告保留用户实际选择的动态模式，而不是内部工作账户的固定目标副本。
        result.config = self.config
        result.vol_target_schedule = schedule
        changed = (schedule["dynamic_target"] - base_target).abs() > 1e-12
        first = schedule.index[changed][0].date().isoformat() if changed.any() else "无"
        self._log_msg(
            "绩效动态目标："
            f"首次偏离 {first} | 目标范围 {schedule['dynamic_target'].min():.2%}"
            f" ~ {schedule['dynamic_target'].max():.2%}"
        )
        return result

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

        if self.config.dynamic_vol_target:
            return self._run_dynamic_vol_target(
                on_step=on_step,
                should_stop=should_stop,
                pace=pace,
                fast_forward_until=fast_forward_until,
            )
        validate_backtest_window(self.config)

        source = get_data_source(
            self.config.data.source,
            token=self.config.data.token,
            cache_dir=self.config.data.cache_dir,
        )
        st_periods: dict[str, list[tuple[date, date]]] = {}
        for period in self.config.data.st_periods:
            st_periods.setdefault(period.symbol, []).append((period.start, period.end))

        # 显式预热起点优先于配置，保留模拟回放的独立预热设置。
        warm_start = self.warm_start
        required_bars = 0
        index_prefetch_start: date | None = None
        if warm_start is None:
            warm_start = self.config.start_date - timedelta(days=self.config.warmup_days)
            # 策略指标窗口较大时只给指数/基准补更早历史，成分股仍按配置预热，
            # 避免为了一个指数窗口把整个股票池多下载数年
            required_bars = int(self.strategy.required_history_bars())
            if required_bars > 0:
                needed = self.config.start_date - timedelta(
                    days=int(required_bars * 1.6) + 10
                )
                if needed < warm_start:
                    index_prefetch_start = needed
        data_start = min(self.config.start_date, warm_start)
        self._quiet = fast_forward_until is not None
        if not self._quiet:
            self._log_msg(
                f"{self._log_label}区间：{self.config.start_date} ~ {self.config.end_date} | "
                f"初始资金 {self.config.initial_capital:,.0f} | "
                f"标的 {len(self.config.universe)} 个 | 策略 {self.config.strategy}"
            )
            if data_start < self.config.start_date:
                self._log_msg(
                    f"预热区间：{data_start} ~ {self.config.start_date}（仅加载行情，不交易）"
                )
            if index_prefetch_start is not None:
                self._log_msg(
                    f"指数将额外预热至 {index_prefetch_start}：约需 {required_bars} 根日线"
                )
            if self.calendar is not None:
                self.calendar.is_trading_day(self.config.start_date)
                self._log_msg(f"交易日历：{self.calendar.status_text()}")
        if (
            self._shared_feed is not None
            and self._shared_feed.start <= data_start
            and self._shared_feed.end >= self.config.end_date
        ):
            # 复用首个相位已加载的行情：跳过重复预取与整池重建，
            # 仅把可见起点收到本相位的预热起点，保证历史窗口与单独加载一致。
            self._feed = self._shared_feed
        else:
            if index_prefetch_start is not None:
                self._prefetch_index_history(source, index_prefetch_start)
            self._feed = DataFeed(
                source=source,
                symbols=self._feed_symbols(),
                start=data_start,
                end=self.config.end_date,
                adjust=self.config.data.adjust,
                cache_dir=self.config.data.cache_dir,
                st_periods=st_periods,
                progress=self._progress,
                # 快速重建时不重复输出历史行情加载明细
                log=None if fast_forward_until is not None else self._log,
                read_only_cache=self.cache_read_only,
            )
        self._feed.set_visible_from(data_start)
        self._ctx = StrategyContext(self._feed, self.account, self._submit_order)
        # 指数（基准、择时指数等）不可直接交易，统一注入给策略
        self._ctx.non_tradable_symbols = self._non_tradable_symbols()
        self.strategy.bind(self._ctx)
        self.strategy.on_init()

        if not self._feed.timeline:
            raise ValueError(
                f"未获取到任何行情数据：{self.config.universe} "
                f"{self.config.start_date} ~ {self.config.end_date}"
            )

        non_tradable = self._ctx.non_tradable_symbols

        def _has_tradable_bars(bars: dict[str, Bar]) -> bool:
            # 指数行情可能覆盖比个股更长的区间，只有指数有行情的日期不构成交易日
            return any(s not in non_tradable for s in bars)

        total_days = self._feed.count_tradable_days(
            [s for s in self._feed.symbols if s not in non_tradable],
            self.config.start_date,
        )
        if not self._quiet:
            self._log_msg(
                f"行情就绪：{total_days} 个交易日（"
                f"{self.config.start_date} ~ {self.config.end_date}）"
            )
        done_days = 0
        stopped = False
        # 记录每个标的最后一个有行情的日期：最后一日停牌/退市的标的也要有参考价。
        # 只记日期不建 Bar，收尾时再按需物化，避免每天把整池 K 线都实例化一遍。
        last_seen: dict[str, datetime] = {}
        progress_step = max(1, total_days // 20)
        for dt, bars in self._feed.iter_bars():
            if self.config.pool_vol_auto and self.config.portfolio_vol_target:
                self._update_pool_return_history(dt.date(), bars)
            # 预热区间只提供历史数据，不交易
            if dt.date() < self.config.start_date:
                continue
            # 非交易日不交易（防御数据源混入异常日期）
            if self.calendar is not None and not self.calendar.is_trading_day(dt.date()):
                continue
            # 指数行情可能覆盖比个股更长的区间，只有指数有行情的日期不构成交易日
            if not _has_tradable_bars(bars):
                continue
            # 恢复回放时，越过保存日期后才重新输出日志
            self._quiet = (
                fast_forward_until is not None and dt.date() <= fast_forward_until
            )
            if should_stop is not None and should_stop():
                stopped = True
                break
            # 取消检查按 20 个交易日一次，避免逐日调用开销
            if (
                self._cancel_check is not None
                and done_days % 20 == 0
                and self._cancel_check()
            ):
                raise BacktestCancelled(
                    f"回测已取消（已完成 {done_days}/{total_days} 个交易日）"
                )

            self._ctx.current_dt = dt
            self._ctx.current_bars = bars
            last_seen.update(dict.fromkeys(bars, dt))

            # 1. 更新持仓最新价（空仓标的的价格没有使用者，不必逐日刷新）
            for symbol, position in self.account.positions.items():
                if position.quantity <= 0:
                    continue
                bar = bars.get(symbol)
                if bar is not None:
                    position.last_price = bar.close

            # 2. 撮合上一根 K 线产生的订单（市价单按本根开盘价成交）
            self._match_pending(dt, bars)

            # 3. 策略逻辑（基于本根收盘数据下单，次日开盘撮合）
            self.strategy.on_bar(dt, bars)

            # 4. 风控止损止盈（本根收盘触发，次日开盘撮合）
            self._check_stops(dt, bars)

            # 5. 波动率目标降仓（实际仓位明显高于目标暴露时，次日开盘撮合）
            self._apply_vol_target(dt, bars)

            # 6. 现金计息：闲置资金按日累积货币收益（cash_annual_rate=0 时跳过）
            if self._cash_daily_rate > 0:
                self.account.cash *= 1.0 + self._cash_daily_rate

            # 7. 日终结算与快照，并更新下一日的暴露系数
            self.account.settle()
            snap = self.account.snapshot(dt)
            self.risk.update_equity(snap.total_value, dt.date())
            self._update_vol_scaler()
            done_days += 1

            fast_forwarding = (
                fast_forward_until is not None and dt.date() <= fast_forward_until
            )
            if fast_forwarding:
                continue
            if done_days == 1 or done_days % progress_step == 0 or done_days == total_days:
                positions = sum(
                    1 for item in self.account.positions.values() if item.quantity > 0
                )
                self._log_msg(
                    f"进度 {done_days}/{total_days} | {dt:%Y-%m-%d} | "
                    f"总资产 {snap.total_value:,.2f} | "
                    f"收益率 {snap.total_value / self.config.initial_capital - 1:.2%} | "
                    f"持仓 {positions} 只 | 成交 {len(self.account.trades)} 笔"
                )
            if on_step is not None:
                on_step(dt, self.account, done_days, total_days)
            if pace is not None:
                pace()

        if stopped:
            self._log_msg(
                f"{self._log_label}中止：已处理 {done_days} 个交易日 | "
                f"成交 {len(self.account.trades)} 笔"
            )
        else:
            final_value = self.account.total_value
            self._log_msg(
                f"{self._log_label}结束：{done_days} 个交易日 | "
                f"成交 {len(self.account.trades)} 笔 | 期末资产 {final_value:,.2f} | "
                f"收益率 {final_value / self.config.initial_capital - 1:.2%}"
            )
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
        # 收尾时按记录的最后日期物化 K 线（每个标的只建一根）
        last_bars = {
            symbol: bar
            for symbol, day in last_seen.items()
            if (bar := self._feed.get_bar(symbol, day)) is not None
        }
        return BacktestResult(
            config=self.config,
            snapshots=self.account.snapshots,
            trades=self.account.trades,
            orders=self.orders,
            benchmark=self._load_benchmark(source),
            benchmarks=benchmarks,
            pending_orders=list(self._pending),
            last_bars=last_bars,
        )

    def _feed_symbols(self) -> list[str]:
        """标的池之外的指数行情也要加载，供策略的大盘过滤使用。"""

        params = self.config.strategy_params or {}
        extra = [
            str(params.get("index_symbol") or ""),
            self.config.benchmark,
            *(self.config.benchmarks or []),
        ]
        symbols = list(self.config.universe)
        for symbol in extra:
            if symbol and symbol not in symbols:
                symbols.append(symbol)
        return symbols

    def _prefetch_index_history(self, source, start: date) -> None:
        """把指数/基准行情补到更早区间；成分股不额外下载。"""

        extras = [s for s in self._feed_symbols() if s not in self.config.universe]
        if not extras:
            return
        cache = DataCache(cache_dir=self.config.data.cache_dir)
        for symbol in extras:
            try:
                cache.load(
                    source,
                    symbol,
                    start,
                    self.config.end_date,
                    self.config.data.adjust,
                    read_only=self.cache_read_only,
                )
            except Exception as exc:  # noqa: BLE001 - 指数预热失败不应中断回测
                logger.warning("指数 %s 预热补数失败: %s", symbol, exc)

    def _non_tradable_symbols(self) -> set[str]:
        """不可交易的指数集合：显式基准/择时指数 + 代码规则识别的指数。"""

        params = self.config.strategy_params or {}
        declared = {
            self.config.benchmark,
            *(self.config.benchmarks or []),
            str(params.get("index_symbol") or ""),
        }
        return {s for s in declared if s} | {
            s for s in self._feed_symbols() if is_index_symbol(s)
        }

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
                    read_only=self.cache_read_only,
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
