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
import math
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from typing import TYPE_CHECKING, Callable

import numpy as np
import pandas as pd

from quant_trader.analysis.metrics import TRADING_DAYS
from quant_trader.data.models import Bar, Order, OrderSide, OrderType

if TYPE_CHECKING:
    from quant_trader.engine.account import Account
    from quant_trader.data.feed import DataFeed


logger = logging.getLogger(__name__)

#: 行业映射缓存：文件路径 → {6 位代码: 行业名}，多个策略实例共用，避免重复读盘
_INDUSTRY_CACHE: dict[str, dict[str, str]] = {}


def _load_industry_map(file: str) -> dict[str, str]:
    """读取申万行业成分 CSV（``code, name, industry_code, industry_name``）。"""

    cached = _INDUSTRY_CACHE.get(file)
    if cached is not None:
        return cached
    mapping: dict[str, str] = {}
    try:
        frame = pd.read_csv(file, dtype={"code": str})
        for code, name in zip(
            frame["code"].astype(str).str.zfill(6), frame["industry_name"].astype(str)
        ):
            mapping[code] = name.strip()
    except (OSError, ValueError, KeyError):
        mapping = {}
    _INDUSTRY_CACHE[file] = mapping
    return mapping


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

    def avg_amount(self, symbol: str, window: int) -> float | None:
        """近 ``window`` 日平均成交额（元）；数据不足返回 ``None``。

        流动性过滤用：成交额过低的标的一是冲击成本高，二是容易被少数资金
        拉抬，回测里看起来能成交、实盘却买不进也卖不出。
        """

        if self.current_dt is None or window <= 0:
            return None
        if self._fast_indicators:
            values = self.feed.field_window(symbol, self.current_dt, "amount", window)
            if values is None or len(values) < window:
                return None
            return float(sum(values) / len(values))
        hist = self.history(symbol, window)
        if len(hist) < window or "amount" not in hist.columns:
            return None
        return float(hist["amount"].mean())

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
        self._init_risk_controls()

    # ------------------------------------------------------ 通用风控（所有策略共用）
    def _init_risk_controls(self) -> None:
        """解析三个策略共用的风控参数，默认全部关闭，不影响历史结果。"""

        p = self.params
        # 流动性过滤：日均成交额低于阈值（元）的标的不入池
        self.min_avg_amount = float(p.get("min_avg_amount", 0.0))
        self.liquidity_days = max(int(p.get("liquidity_days", 20)), 1)
        # 波动率目标：按组合已实现波动缩放总仓位
        self.vol_target = float(p.get("vol_target", 0.0))
        self.vol_lookback = max(int(p.get("vol_lookback", 20)), 2)
        self.vol_tolerance = max(float(p.get("vol_tolerance", 0.10)), 0.0)
        self.trim_tolerance = max(float(p.get("trim_tolerance", 0.25)), 0.0)
        # 行业分散约束：同一行业最多入选只数，0 表示不约束（各策略自行决定缺省值）
        self.max_per_industry = max(int(p.get("max_per_industry", 0)), 0)
        # 行业分散的软惩罚强度：>0 时改用「同行业已选 k 只则分数除以 1+λk」替代硬性上限
        self.industry_penalty = max(float(p.get("industry_penalty", 0.0)), 0.0)
        self.industry_file = str(p.get("industry_file", "data_industry/sw_members.csv"))
        self._industry_map: dict[str, str] | None = None
        self._equity: list[float] = []
        self._applied_weight: float | None = None

    def reset_risk_controls(self) -> None:
        """同一策略实例被多个相位复用时，开跑前清空风控状态。"""

        self._equity.clear()
        self._applied_weight = None

    def _industry_of(self, symbol: str) -> str | None:
        """标的所属申万一级行业；无映射返回 ``None``。"""

        if self._industry_map is None:
            self._industry_map = _load_industry_map(self.industry_file)
        return self._industry_map.get(symbol.split(".")[0].zfill(6))

    def _apply_industry_cap(self, ranked: list[str], cap: int | None = None) -> list[str]:
        """按给定顺序保留标的，同一行业不超过 ``cap`` 只。

        Args:
            ranked: 已按分数从高到低排好的标的列表。
            cap: 单行业上限，缺省取 ``max_per_industry``；``<=0`` 时原样返回。

        Returns:
            过滤后的列表。无行业映射的标的归入「未分类」并同样受限，
            避免未收录的股票绕过分散约束。
        """

        limit = self.max_per_industry if cap is None else cap
        if limit <= 0:
            return ranked
        industries = [self._industry_of(symbol) for symbol in ranked]
        # 整池都查不到行业（如行业/主题 ETF 这类非股票池）时不施加约束，
        # 否则所有标的会被归成同一个「未分类」行业而误杀
        if not any(industries):
            return ranked
        counts: dict[str, int] = {}
        kept: list[str] = []
        for symbol, industry in zip(ranked, industries):
            key = industry or "未分类"
            if counts.get(key, 0) >= limit:
                continue
            counts[key] = counts.get(key, 0) + 1
            kept.append(symbol)
        return kept

    def _rank_with_industry_penalty(
        self, scored: list[tuple[str, float]], limit: int
    ) -> list[str]:
        """软性行业分散：贪心挑选，同行业每多选一只按分数跨度扣减 ``λ``。

        分数先线性归一到 [0, 1]，再对同行业第 k 只扣 ``λ·(k-1)``。用「占分数跨度的比例」
        而非乘法折扣，是因为百分位打分的极差只有零点几，乘法（如除以 2）会把任何重复项
        直接压到全部候选之下，等价于硬性上限，失去软约束的意义。

        与硬性上限的区别：硬上限会直接丢掉同行业第 3 只及之后的标的（哪怕它分数最高），
        软惩罚只是把它排到后面，异行业标的选完后仍有入选机会，因此对收益的损伤更小。

        Args:
            scored: ``(symbol, score)`` 列表，分数需为正（负分标的应在调用前过滤）。
            limit: 目标持仓数。

        Returns:
            按调整后优先级挑选的标的列表，长度不超过 ``limit``。
        """

        lam = self.industry_penalty
        ranked = [symbol for symbol, _ in scored]
        if lam <= 0 or limit <= 0:
            return ranked[:limit]
        industries = [self._industry_of(symbol) for symbol in ranked]
        # 整池都没有行业映射（ETF / 非股票池）时不施加约束
        if not any(industries):
            return ranked[:limit]
        keys = {symbol: (industry or "未分类") for symbol, industry in zip(ranked, industries)}
        values = [float(score) for _, score in scored]
        low, high = min(values), max(values)
        span = high - low
        if span <= 1e-12:
            return ranked[:limit]
        counts: dict[str, int] = {}
        # 硬上限仍作为天花板生效：λ 决定「第 k 只多难被选中」，上限决定「最多几只」，
        # 两者组合可以在 cap2 与「完全不限」之间取到中间态
        ceiling = self.max_per_industry
        pending = list(scored)
        picked: list[str] = []
        while pending and len(picked) < limit:
            best_index = -1
            best_value = float("-inf")
            for index, (symbol, score) in enumerate(pending):
                key = keys[symbol]
                if ceiling > 0 and counts.get(key, 0) >= ceiling:
                    continue
                normalized = (float(score) - low) / span
                adjusted = normalized - lam * counts.get(key, 0)
                if adjusted > best_value:
                    best_value = adjusted
                    best_index = index
            if best_index < 0:  # 剩余候选都被行业上限挡住
                break
            symbol, _ = pending.pop(best_index)
            key = keys[symbol]
            counts[key] = counts.get(key, 0) + 1
            picked.append(symbol)
        return picked

    def _liquid_enough(self, symbol: str) -> bool:
        """流动性过滤：日均成交额达不到阈值（或数据不足）的标的不入池。"""

        if self.min_avg_amount <= 0:
            return True
        if self.ctx is None:
            return True
        avg = self.ctx.avg_amount(symbol, self.liquidity_days)
        return avg is not None and avg >= self.min_avg_amount

    def _track_equity(self) -> None:
        """逐日记录账户总值，供波动率目标估算组合已实现波动。"""

        if self.vol_target <= 0 or self.ctx is None:
            return
        self._equity.append(float(self.ctx.total_value))

    def _realized_vol(self) -> float | None:
        """组合近 ``vol_lookback`` 日的年化已实现波动（指数加权）；样本不足返回 ``None``。"""

        need = self.vol_lookback + 1
        if len(self._equity) < need:
            return None
        recent = np.asarray(self._equity[-need:], dtype=float)
        if np.any(recent <= 0):
            return None
        returns = np.diff(recent) / recent[:-1]
        if returns.size == 0:
            return None
        alpha = 2.0 / (self.vol_lookback + 1.0)
        weights = (1.0 - alpha) ** np.arange(returns.size - 1, -1, -1)
        total = float(weights.sum())
        mean = float((weights * returns).sum() / total)
        var = float((weights * (returns - mean) ** 2).sum() / total)
        return float(math.sqrt(max(var, 0.0)) * math.sqrt(TRADING_DAYS))

    def _effective_weight(self, base: float | None = None) -> float:
        """按波动率目标缩放后的总仓位。

        Args:
            base: 策略自身的总仓位上限，缺省取 ``self.weight``。

        Returns:
            缩放后的仓位；未启用、样本不足或仍在死区内时返回 ``base`` 或上次生效值。
        """

        cap = float(base if base is not None else getattr(self, "weight", 1.0))
        if self.vol_target <= 0:
            return cap
        realized = self._realized_vol()
        if realized is None or realized <= 1e-9:
            return cap
        raw = cap * min(1.0, self.vol_target / realized)
        applied = self._applied_weight
        if applied is None:
            self._applied_weight = raw
            return raw
        if abs(raw - applied) <= self.vol_tolerance * applied:
            return applied
        self._applied_weight = raw
        return raw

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
