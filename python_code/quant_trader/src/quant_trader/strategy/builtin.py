"""内置示例策略。

包含双均线、动量、均值回归三个经典策略，作为框架使用示例与测试基准。
所有策略均基于 ``StrategyContext`` 下单，遵循 T+1 与仓位约束。
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy


def _target_quantity(ctx, symbol: str, price: float, weight: float) -> int:
    """按目标权重计算应持有股数（100 股整数倍）。"""

    target_value = ctx.total_value * weight
    qty = int(target_value / price // 100 * 100) if price > 0 else 0
    return max(qty, 0)


@register_strategy
class DualMAStrategy(Strategy):
    """双均线策略：短均线上穿长均线买入，下穿卖出。"""

    name = "dual_ma"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        self.short = int(self.params.get("short", 5))
        self.long = int(self.params.get("long", 20))
        self.weight = float(self.params.get("weight", 0.9))

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        for symbol, bar in bars.items():
            hist = ctx.history(symbol, self.long + 1)
            if len(hist) < self.long + 1:
                continue
            close = hist["close"]
            short_ma = close.rolling(self.short).mean()
            long_ma = close.rolling(self.long).mean()
            prev_diff = short_ma.iloc[-2] - long_ma.iloc[-2]
            curr_diff = short_ma.iloc[-1] - long_ma.iloc[-1]

            pos = ctx.position(symbol)
            if prev_diff <= 0 < curr_diff:  # 金叉
                target = _target_quantity(ctx, symbol, bar.close, self.weight)
                delta = target - pos.quantity
                if delta >= 100:
                    ctx.buy(symbol, delta)
            elif prev_diff >= 0 > curr_diff:  # 死叉
                if pos.available > 0:
                    ctx.sell(symbol, pos.available)


@register_strategy
class MomentumStrategy(Strategy):
    """动量策略：过去 N 日收益为正则持有，否则清仓。"""

    name = "momentum"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        self.lookback = int(self.params.get("lookback", 20))
        self.weight = float(self.params.get("weight", 0.9))

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        for symbol, bar in bars.items():
            hist = ctx.history(symbol, self.lookback + 1)
            if len(hist) < self.lookback + 1:
                continue
            ret = hist["close"].iloc[-1] / hist["close"].iloc[0] - 1
            pos = ctx.position(symbol)
            if ret > 0:
                target = _target_quantity(ctx, symbol, bar.close, self.weight)
                delta = target - pos.quantity
                if delta >= 100:
                    ctx.buy(symbol, delta)
            else:
                if pos.available > 0:
                    ctx.sell(symbol, pos.available)


@register_strategy
class MeanReversionStrategy(Strategy):
    """均值回归策略：价格低于均线一定比例买入，回归均线卖出。"""

    name = "mean_reversion"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        self.window = int(self.params.get("window", 20))
        self.entry_z = float(self.params.get("entry_z", 1.0))
        self.weight = float(self.params.get("weight", 0.9))

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        for symbol, bar in bars.items():
            hist = ctx.history(symbol, self.window + 1)
            if len(hist) < self.window + 1:
                continue
            close = hist["close"]
            ma = close.rolling(self.window).mean().iloc[-1]
            std = close.rolling(self.window).std().iloc[-1]
            if std <= 0:
                continue
            z = (bar.close - ma) / std
            pos = ctx.position(symbol)
            if z <= -self.entry_z:  # 超跌买入
                target = _target_quantity(ctx, symbol, bar.close, self.weight)
                delta = target - pos.quantity
                if delta >= 100:
                    ctx.buy(symbol, delta)
            elif z >= 0 and pos.available > 0:  # 回归均线卖出
                ctx.sell(symbol, pos.available)
