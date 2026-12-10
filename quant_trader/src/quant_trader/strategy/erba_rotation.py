"""二八轮动：沪深300 与中证500 的周度动量轮动。

规则（聚宽社区经典版本）：

- 每 ``rebalance_days`` 个交易日检查一次；
- 比较沪深300 与中证500 近 ``momentum_days`` 日涨幅；
- 持有涨幅更高且为正的一方对应 ETF；
- 两者均为负时空仓（持有现金）。

信号按当日收盘计算，订单次日开盘撮合。
"""

from __future__ import annotations

import logging
from datetime import datetime

from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


@register_strategy
class ErbaRotationStrategy(Strategy):
    """二八轮动。"""

    name = "erba_rotation"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_a = str(p.get("index_a", "000300.SH"))
        self.index_b = str(p.get("index_b", "000905.SH"))
        self.etf_a = str(p.get("etf_a", "510300.SH"))
        self.etf_b = str(p.get("etf_b", "510500.SH"))
        self.momentum_days = int(p.get("momentum_days", 20))
        self.rebalance_days = max(int(p.get("rebalance_days", 5)), 1)
        self.weight = float(p.get("weight", 0.95))
        self._counter = 0

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._counter += 1
        if self._counter < self.rebalance_days:
            return
        self._counter = 0

        momentum_a = self._momentum(self.index_a)
        momentum_b = self._momentum(self.index_b)
        if momentum_a is None or momentum_b is None:
            return

        target: str | None = None
        if momentum_a >= momentum_b and momentum_a > 0:
            target = self.etf_a
        elif momentum_b > momentum_a and momentum_b > 0:
            target = self.etf_b
        self._rebalance(target, bars)

    def _momentum(self, symbol: str) -> float | None:
        if self.ctx is None:
            return None
        hist = self.ctx.history(symbol, self.momentum_days + 2)
        if len(hist) < self.momentum_days + 1:
            return None
        close = hist["close"].to_numpy(dtype=float)
        if close[-1 - self.momentum_days] <= 0:
            return None
        return float(close[-1] / close[-1 - self.momentum_days] - 1.0)

    def _rebalance(self, target: str | None, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        held = {
            symbol
            for symbol, pos in self.ctx.account.positions.items()
            if pos.quantity > 0
        }
        for symbol in held:
            if symbol == target:
                continue
            pos = self.ctx.position(symbol)
            bar = bars.get(symbol)
            if pos.available <= 0 or bar is None or bar.is_limit_down:
                continue
            self.ctx.sell(symbol, pos.available)
            logger.info("二八轮动卖出 %s", symbol)

        if target is None:
            return
        bar = bars.get(target)
        if bar is None or bar.is_limit_up or bar.close <= 0:
            return
        pos = self.ctx.position(target)
        target_value = self.ctx.total_value * self.weight
        delta = target_value - pos.market_value
        if delta <= 0:
            return
        quantity = int(delta / bar.close // 100 * 100)
        if quantity >= 100:
            self.ctx.buy(target, quantity)
            logger.info("二八轮动买入 %s %d", target, quantity)
