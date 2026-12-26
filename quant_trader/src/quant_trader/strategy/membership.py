"""指数历史成分（动态标的池）支持。

时间轴文件为 JSON：``{"YYYY-MM-DD": ["300001.SZ", ...], ...}``，
每个日期表示该日**生效后**的成分列表（通常是调样生效日）。
"""

from __future__ import annotations

import bisect
import json
from datetime import date, datetime
from pathlib import Path

from quant_trader.data.feed import restrict_bars
from quant_trader.data.models import Bar, Order
from quant_trader.strategy.base import Strategy


class IndexMembership:
    """按日期查询指数成分。"""

    def __init__(self, raw: dict[str, list[str]]) -> None:
        self._days = sorted(raw)
        self._sets = {day: {s.upper() for s in symbols} for day, symbols in raw.items()}

    @classmethod
    def from_file(cls, path: str | Path) -> "IndexMembership":
        file_path = Path(path)
        if not file_path.exists():
            raise FileNotFoundError(f"成分时间轴文件不存在: {file_path}")
        raw = json.loads(file_path.read_text(encoding="utf-8"))
        if not raw:
            raise ValueError(f"成分时间轴为空: {file_path}")
        return cls(raw)

    def members(self, day: date) -> set[str]:
        pos = bisect.bisect_right(self._days, day.isoformat())
        if pos == 0:
            return set()
        return self._sets[self._days[pos - 1]]

    def union(self) -> list[str]:
        symbols: set[str] = set()
        for item in self._sets.values():
            symbols |= item
        return sorted(symbols)

    @property
    def periods(self) -> int:
        return len(self._days)

    @property
    def latest(self) -> str:
        """最后一个期别的日期（ISO 字符串）。"""

        return self._days[-1] if self._days else ""


class MembershipFilterStrategy(Strategy):
    """叠加指数成分限制：调出的持仓默认不强制卖出，仅禁止再买入。

    ``force_sell=True`` 时调出成分在下一根 K 线直接市价清仓（模拟"调出即卖出"）。
    """

    def __init__(
        self, inner: Strategy, membership: IndexMembership, force_sell: bool = False
    ) -> None:
        super().__init__(inner.params)
        self.inner = inner
        self.name = inner.name
        self.membership = membership
        self.force_sell = force_sell
        # 调出后仍持有的持仓日累计（用于报告展示）
        self.leftover_days = 0

    def bind(self, ctx) -> None:  # type: ignore[override]
        super().bind(ctx)
        self.inner.bind(ctx)

    def required_history_bars(self) -> int:
        return self.inner.required_history_bars()

    def on_init(self) -> None:
        self.inner.on_init()

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        day = dt.date()
        members = self.membership.members(day)
        ctx = self.ctx
        held = {s for s, pos in ctx.account.positions.items() if pos.quantity > 0}
        leftovers = held - members
        self.leftover_days += len(leftovers)
        if self.force_sell and leftovers:
            for symbol in leftovers:
                position = ctx.account.get_position(symbol)
                if position is not None and position.quantity > 0:
                    ctx.sell(symbol, position.quantity)
        # 已调出但仍在持仓的股票保留行情，让策略按自身逻辑卖出
        visible = members | leftovers

        original_symbols = ctx.feed.symbols
        original_current = ctx.current_bars
        original_allowed = ctx.allowed_buy_symbols
        ctx.feed.symbols = [s for s in original_symbols if s in members]
        ctx.current_bars = restrict_bars(bars, visible)
        # 与外层限制取交集，避免覆盖外层的禁止开仓（如市场择时闸门）
        ctx.allowed_buy_symbols = (
            members if original_allowed is None else (members & original_allowed)
        )
        try:
            self.inner.on_bar(dt, ctx.current_bars)
        finally:
            ctx.feed.symbols = original_symbols
            ctx.current_bars = original_current
            ctx.allowed_buy_symbols = original_allowed

    def on_order(self, order: Order) -> None:
        self.inner.on_order(order)

    def on_finish(self) -> None:
        self.inner.on_finish()
