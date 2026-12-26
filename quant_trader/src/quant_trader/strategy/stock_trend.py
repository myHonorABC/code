"""个股趋势突破策略：唐奇安通道突破入场 + ATR 移动止损。

- 入场：收盘价突破最近 ``entry_days`` 日最高价（不含当日）；
- 选股：``selection_mode=momentum`` 按突破日动量排序，``equal`` 则等权买入全部突破股；
- 过滤：``extension_atr>0`` 时剔除偏离均线超过该 ATR 倍数的过度延伸股票；
- 出场：收盘价跌破最近 ``exit_days`` 日最低价，或跌破 ATR 移动止损；
- 市场过滤：指数收盘价低于 MA200 时只出不进；
- 等权持有，最多 ``max_positions`` 只，订单次日开盘撮合。
"""

from __future__ import annotations

import logging
from datetime import datetime

import numpy as np

from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy
from quant_trader.strategy.multi_factor import industry_breadth

logger = logging.getLogger(__name__)


def overextended(close: float, ma: float, atr: float, limit: float) -> bool:
    """收盘价偏离均线是否超过 ``limit`` 倍 ATR。"""

    return limit > 0 and atr > 0 and close - ma > limit * atr


@register_strategy
class StockTrendStrategy(Strategy):
    """个股趋势突破。"""

    name = "stock_trend"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.entry_days = int(p.get("entry_days", 20))
        self.exit_days = int(p.get("exit_days", 20))
        self.atr_days = int(p.get("atr_days", 14))
        self.atr_stop = float(p.get("atr_stop", 3.0))
        self.max_positions = int(p.get("max_positions", 10))
        self.weight = float(p.get("weight", 0.9))
        self.ma_days = int(p.get("ma_days", 200))
        self.use_market_filter = str(p.get("use_market_filter", "true")).strip().lower() not in (
            "false",
            "0",
            "no",
        )
        # 选股模式：momentum 按突破动量排序，equal 等权买入全部突破股
        self.selection_mode = str(p.get("selection_mode", "momentum")).strip().lower()
        # 行业宽度择时（默认关闭）：指数在均线之上且足够比例行业处于正动量才开仓
        self.industry_filter = str(p.get("industry_filter", "false")).strip().lower() in (
            "true",
            "1",
            "yes",
        )
        self.industry_days = int(p.get("industry_days", 20))
        self.industry_breadth_min = float(p.get("industry_breadth_min", 0.5))
        self.industry_dir = str(p.get("industry_dir", "data_cache/industry_index"))
        # 过度延伸过滤：偏离均线超过 extension_atr 倍 ATR 的股票不买；0 表示关闭
        self.extension_atr = float(p.get("extension_atr", 0.0))
        self.extension_ma_days = int(p.get("extension_ma_days", 20))
        # 波动率下限：ATR/收盘价低于该值的低波动股，突破多为噪声，不开仓；0 表示关闭
        self.min_atr_pct = max(float(p.get("min_atr_pct", 0.015)), 0.0)
        # 持仓的 ATR 移动止损价
        self._stops: dict[str, float] = {}

    def required_history_bars(self) -> int:
        """突破与 ATR 止损窗口里最长的那个。"""

        return max(self.entry_days, self.exit_days, self.atr_days) + 10

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._update_exits(bars)
        if self.use_market_filter and not self._market_ok():
            return
        self._enter(bars)

    # ------------------------------------------------------------------ 出场
    def _update_exits(self, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        held = {
            symbol
            for symbol, pos in self.ctx.account.positions.items()
            if pos.quantity > 0 and self.ctx.is_tradable(symbol)
        }
        for symbol in list(self._stops):
            if symbol not in held:
                self._stops.pop(symbol, None)

        for symbol in held:
            pos = self.ctx.position(symbol)
            bar = bars.get(symbol)
            if bar is None:
                continue
            hist = self.ctx.history(symbol, max(self.exit_days, self.atr_days) + 2)
            if len(hist) < self.exit_days + 2:
                continue
            close = hist["close"].to_numpy(dtype=float)
            low = hist["low"].to_numpy(dtype=float)
            atr = self._atr(hist)
            previous = self._stops.get(symbol, float("-inf"))
            stop = max(previous, close[-1] - self.atr_stop * atr) if atr > 0 else previous
            self._stops[symbol] = stop
            exit_low = float(low[-self.exit_days - 1 : -1].min())
            if close[-1] >= stop and close[-1] >= exit_low:
                continue
            if pos.available <= 0 or bar.is_limit_down:
                continue
            self.ctx.sell(symbol, pos.available)
            self._stops.pop(symbol, None)
            logger.info("趋势出场 %s %s", symbol, close[-1])

    # ------------------------------------------------------------------ 入场
    def _enter(self, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        held = {
            symbol
            for symbol, pos in self.ctx.account.positions.items()
            if pos.quantity > 0 and self.ctx.is_tradable(symbol)
        }
        slots = self.max_positions - len(held)
        if slots <= 0:
            return

        candidates: list[tuple[str, float]] = []
        for symbol in self.ctx.feed.symbols:
            if not self.ctx.is_tradable(symbol) or symbol in held or symbol not in bars:
                continue
            bar = bars[symbol]
            if bar.is_limit_up:
                continue
            hist = self.ctx.history(symbol, self.entry_days + 2)
            if len(hist) < self.entry_days + 2:
                continue
            close = hist["close"].to_numpy(dtype=float)
            high = hist["high"].to_numpy(dtype=float)
            upper = float(high[-self.entry_days - 1 : -1].max())
            if close[-1] <= upper:
                continue
            if self.min_atr_pct > 0:
                atr = self._atr(hist)
                if atr <= 0 or atr / float(close[-1]) < self.min_atr_pct:
                    continue
            if self.extension_atr > 0:
                ma = float(close[-self.extension_ma_days :].mean())
                atr = self._atr(hist)
                if overextended(float(close[-1]), ma, atr, self.extension_atr):
                    continue
            momentum = float(close[-1] / close[-self.entry_days] - 1.0)
            candidates.append((symbol, momentum))

        if self.selection_mode == "momentum":
            candidates.sort(key=lambda item: item[1], reverse=True)
        else:
            candidates.sort(key=lambda item: item[0])
        target_value = self.ctx.total_value * self.weight / self.max_positions
        for symbol, _ in candidates[:slots]:
            price = bars[symbol].close
            if price <= 0:
                continue
            quantity = int(target_value / price // 100 * 100)
            if quantity >= 100:
                self.ctx.buy(symbol, quantity)

    # ------------------------------------------------------------------ 工具
    def _market_ok(self) -> bool:
        if self.ctx is None:
            return False
        if self.use_market_filter:
            hist = self.ctx.history(self.index_symbol, self.ma_days)
            if len(hist) >= self.ma_days:
                close = hist["close"].to_numpy(dtype=float)
                if not bool(close[-1] > close.mean()):
                    return False
        if not self.industry_filter:
            return True
        # 行业宽度条件：数据缺失时保守不开新仓
        breadth = industry_breadth(self.industry_dir, self.industry_days, self.ctx.current_dt)
        if breadth is None:
            logger.info("行业宽度数据缺失，跳过开仓")
            return False
        return bool(breadth >= self.industry_breadth_min)

    def _atr(self, hist) -> float:
        if len(hist) < 2:
            return 0.0
        high = hist["high"].to_numpy(dtype=float)
        low = hist["low"].to_numpy(dtype=float)
        close = hist["close"].to_numpy(dtype=float)
        previous = close[:-1]
        tr = np.maximum(
            high[1:] - low[1:],
            np.maximum(np.abs(high[1:] - previous), np.abs(low[1:] - previous)),
        )
        if tr.size == 0:
            return 0.0
        count = min(self.atr_days, tr.size)
        return float(tr[-count:].mean())
