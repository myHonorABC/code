"""策略装饰器：在任意策略之上叠加 ST 过滤。

- 持仓遇 ST：下一个交易日开盘强制清仓（当日收盘提交卖单）；
- 选股遇 ST：把 ST 标的从当日可选池（``ctx.feed.symbols`` 与当日 bars）中剔除，
  策略后续调仓时自然用非 ST 股票补足仓位。
"""

from __future__ import annotations

from datetime import datetime

from quant_trader.data.feed import restrict_bars
from quant_trader.data.models import Bar, Order
from quant_trader.data.st_status import STTimeline
from quant_trader.strategy.base import Strategy


class STFilterStrategy(Strategy):
    """包装内层策略，叠加每日 ST 强平与选股剔除。"""

    def __init__(self, inner: Strategy, timeline: STTimeline) -> None:
        super().__init__(inner.params)
        self.inner = inner
        self.name = inner.name
        self.timeline = timeline
        self.liquidations = 0

    def bind(self, ctx) -> None:  # type: ignore[override]
        super().bind(ctx)
        self.inner.bind(ctx)

    def on_init(self) -> None:
        self.inner.on_init()

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        day = dt.date()
        ctx = self.ctx

        # 1) 持仓 ST 强平（T+1 可卖部分，次日开盘成交）
        for symbol, pos in list(ctx.account.positions.items()):
            if pos.quantity > 0 and pos.available > 0 and self.timeline.is_st(symbol, day):
                ctx.sell(symbol, pos.available)
                self.liquidations += 1

        # 2) 当日选股池剔除 ST
        original_symbols = ctx.feed.symbols
        kept = [s for s in original_symbols if not self.timeline.is_st(s, day)]
        ctx.feed.symbols = kept
        filtered_bars = restrict_bars(bars, kept)
        original_current = ctx.current_bars
        ctx.current_bars = filtered_bars
        try:
            self.inner.on_bar(dt, filtered_bars)
        finally:
            ctx.feed.symbols = original_symbols
            ctx.current_bars = original_current

    def on_order(self, order: Order) -> None:
        self.inner.on_order(order)

    def on_finish(self) -> None:
        self.inner.on_finish()
