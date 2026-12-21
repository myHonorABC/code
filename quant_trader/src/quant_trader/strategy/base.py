"""策略基类与上下文。

策略通过钩子函数接入回测引擎：
- ``on_init``：初始化，可预计算指标
- ``on_bar``：每根 K 线触发，策略在此下单
- ``on_order``：订单状态变化回调
- ``on_finish``：回测结束回调

策略通过 ``StrategyContext`` 访问行情、账户与下单接口，不直接依赖引擎实现。
"""

from __future__ import annotations

import logging
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from typing import TYPE_CHECKING, Callable

import pandas as pd

from quant_trader.data.models import Bar, Order, OrderSide, OrderType

if TYPE_CHECKING:
    import numpy as np

    from quant_trader.engine.account import Account
    from quant_trader.data.feed import DataFeed


logger = logging.getLogger(__name__)


def is_index_symbol(symbol: str) -> bool:
    """按代码规则判断是否为不可直接交易的指数。

    覆盖沪市 000 段（如上证50 000016、科创50 000688）、
    深市 399 段（如创业板指 399006）与北交所 899 段（北证50 899050）。
    """

    code, _, market = symbol.upper().partition(".")
    if market == "SH" and code.startswith("000"):
        return True
    if market == "SZ" and code.startswith("399"):
        return True
    if market == "BJ" and code.startswith("899"):
        return True
    return False


class StrategyContext:
    """策略运行上下文，封装对行情、账户与下单的访问。"""

    def __init__(
        self,
        feed: "DataFeed",
        account: "Account",
        submit_order: Callable[[Order], None],
    ) -> None:
        self.feed = feed
        self.account = account
        self._submit_order = submit_order
        self.current_dt: datetime | None = None
        self.current_bars: dict[str, Bar] = {}
        # 当日允许新开仓的标的集合（None 表示不限制），用于指数成分动态过滤
        self.allowed_buy_symbols: set[str] | None = None
        #: 不可交易的指数集合（引擎注入：基准、择时指数等，含代码规则识别的指数）
        self.non_tradable_symbols: set[str] = set()
        #: 是否支持 O(1) 指标取值（回测的 DataFeed 支持；模拟交易的实时视图
        #: 需要把当日报价拼进窗口，走 history 兜底路径以保证口径一致）
        self._fast_indicators = hasattr(feed, "value_at") and hasattr(feed, "stamp_back")
        # 指数历史不足的告警去重：(symbol, window)
        self._short_history_warned: set[tuple[str, int]] = set()

    def _warn_short_history(self, symbol: str, window: int, got: int) -> None:
        """指数历史不足时告警一次：否则大盘过滤会静默放行。"""

        if symbol not in self.non_tradable_symbols:
            return
        key = (symbol, window)
        if key in self._short_history_warned:
            return
        self._short_history_warned.add(key)
        logger.warning(
            "指数 %s 历史仅 %d 根（需要 %d 根），相关择时/过滤条件将按放行处理",
            symbol,
            got,
            window,
        )

    def is_tradable(self, symbol: str) -> bool:
        """是否可交易：排除引擎注入的指数集合与代码规则判定的指数。"""

        return symbol not in self.non_tradable_symbols and not is_index_symbol(symbol)

    # ---------- 行情 ----------
    def history(self, symbol: str, window: int) -> pd.DataFrame:
        if self.current_dt is None:
            return pd.DataFrame()
        frame = self.feed.get_history(symbol, self.current_dt, window)
        if len(frame) < window:
            self._warn_short_history(symbol, window, len(frame))
        return frame

    def closes(self, symbol: str, window: int) -> "np.ndarray | None":
        """最近 ``window`` 根收盘价数组；无快路径或数据不足时返回 ``None``。"""

        if self.current_dt is None or not self._fast_indicators:
            return None
        values = self.feed.close_window(symbol, self.current_dt, window)
        if values is None:
            self._warn_short_history(symbol, window, 0)
        return values

    def bars(self, symbol: str) -> int:
        """截至当日累计的 K 线数量（用于"数据是否足够"的判断）。"""

        if self.current_dt is None:
            return 0
        if self._fast_indicators:
            return self.feed.bars_before(symbol, self.current_dt)
        return len(self.history(symbol, 20000))

    def ma(self, symbol: str, window: int, offset: int = 0) -> float | None:
        """均线值：截至当日（或向前 ``offset`` 日）的 ``window`` 日均价。

        等价于 ``close.rolling(window).mean().iloc[-1 - offset]``，但结果按标的
        预计算缓存，逐日取数只需一次数组访问。
        """

        if self.current_dt is None or offset < 0 or window <= 0:
            return None
        if self._fast_indicators:
            dt = self._shifted(symbol, offset)
            if dt is None:
                return None
            return self.feed.value_at(symbol, dt, "mean", window)
        hist = self.history(symbol, window + offset)
        if len(hist) < window + offset:
            return None
        value = hist["close"].rolling(window).mean().iloc[-1 - offset]
        return None if pd.isna(value) else float(value)

    def std(self, symbol: str, window: int, offset: int = 0) -> float | None:
        """标准差：等价于 ``close.rolling(window).std().iloc[-1 - offset]``。"""

        if self.current_dt is None or offset < 0 or window <= 0:
            return None
        if self._fast_indicators:
            dt = self._shifted(symbol, offset)
            if dt is None:
                return None
            return self.feed.value_at(symbol, dt, "std", window)
        hist = self.history(symbol, window + offset)
        if len(hist) < window + offset:
            return None
        value = hist["close"].rolling(window).std().iloc[-1 - offset]
        return None if pd.isna(value) else float(value)

    def change(self, symbol: str, window: int) -> float | None:
        """近 ``window`` 日涨幅，等价于 ``close.iloc[-1] / close.iloc[-(window+1)] - 1``。"""

        if self.current_dt is None or window <= 0:
            return None
        if self._fast_indicators:
            return self.feed.change(symbol, self.current_dt, window)
        hist = self.history(symbol, window + 1)
        if len(hist) < window + 1:
            return None
        close = hist["close"]
        base = float(close.iloc[0])
        if base <= 0:
            return None
        return float(close.iloc[-1] / base - 1.0)

    def _shifted(self, symbol: str, offset: int) -> datetime | None:
        """当前时间向前推进 ``offset`` 个交易日（仅用于指标取值）。"""

        if offset == 0 or self.current_dt is None:
            return self.current_dt
        return self.feed.stamp_back(symbol, self.current_dt, offset)

    def bar(self, symbol: str) -> Bar | None:
        return self.current_bars.get(symbol)

    # ---------- 账户 ----------
    @property
    def cash(self) -> float:
        return self.account.cash

    @property
    def total_value(self) -> float:
        return self.account.total_value

    def position(self, symbol: str):
        return self.account.get_position(symbol)

    # ---------- 下单 ----------
    def order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        order_type: OrderType = OrderType.MARKET,
        price: float | None = None,
    ) -> Order:
        order = Order(
            order_id=str(uuid.uuid4()),
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            price=price,
            created_at=self.current_dt,
        )
        self._submit_order(order)
        return order

    def buy(self, symbol: str, quantity: int, price: float | None = None) -> Order:
        return self.order(symbol, OrderSide.BUY, quantity, price=price)

    def sell(self, symbol: str, quantity: int, price: float | None = None) -> Order:
        return self.order(symbol, OrderSide.SELL, quantity, price=price)


class Strategy(ABC):
    """策略抽象基类。"""

    #: 策略名称，用于注册与配置引用
    name: str = "base"

    def __init__(self, params: dict | None = None) -> None:
        self.params = params or {}
        self.ctx: StrategyContext | None = None

    def bind(self, ctx: StrategyContext) -> None:
        self.ctx = ctx

    def required_history_bars(self) -> int:
        """策略指标所需的最少历史日线根数；用于自动延长预热。"""

        return 0

    # ---------- 生命周期钩子 ----------
    def on_init(self) -> None:
        """初始化钩子，默认空实现。"""

    @abstractmethod
    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        """每根 K 线触发，子类必须实现。"""
        raise NotImplementedError

    def on_order(self, order: Order) -> None:
        """订单状态变化回调，默认空实现。"""

    def on_finish(self) -> None:
        """回测结束回调，默认空实现。"""

    # ---------- 独立选股（方案 5：不依赖回测状态） ----------
    def select_targets_via_history(
        self,
        feed: Any,
        end_date: datetime,
        holdings: dict[str, float] | None = None,
    ) -> dict[str, Any] | None:
        """基于历史行情直接选股，不依赖回测状态（_counter/_bars 等）。

        用于：相位平均模式下的 next_trade（end_date 当天选股），
        以及模拟盘 / 实盘的每日选股建议。

        Args:
            feed: DataFeed 实例（需已加载包含 end_date 在内的完整行情）
            end_date: 选股基准日期（通常是回测 end_date 或今天）
            holdings: 当前持仓 {symbol: quantity}，用于判断卖/留（有 buffer 的策略需要）

        Returns:
            dict 或 None（该策略不支持独立选股，fallback 到回测 pending_orders）:
              {
                  "targets": list[str],               # 目标持仓（end_date 应持有）
                  "sell": list[str],                   # 应卖出的（不在 targets 里但在 holdings 里）
                  "buy": list[str],                    # 应买入的（在 targets 里但不在 holdings 里）
                  "market_ok": bool,                   # 大盘风控是否通过
                  "rationale": str,                    # 选股说明
                  "scores": dict[str, float | dict],   # 各标的分数/指标（用于调试）
              }
        """
        # 默认返回 None：子类覆写来支持独立选股
        return None


# ---------- 策略注册表 ----------
_REGISTRY: dict[str, type[Strategy]] = {}


def register_strategy(cls: type[Strategy]) -> type[Strategy]:
    """策略注册装饰器。"""

    _REGISTRY[cls.name] = cls
    return cls


def get_strategy(name: str, params: dict | None = None) -> Strategy:
    """按名称实例化策略。"""

    if name not in _REGISTRY:
        raise KeyError(f"未注册的策略: {name}，可用: {list(_REGISTRY)}")
    return _REGISTRY[name](params)
