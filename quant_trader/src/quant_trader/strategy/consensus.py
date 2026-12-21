"""共识投票策略：把多个相位投票通过的信号放进同一个账户执行。

用于相位平均的「多数投票」收益口径：先跑 N 个相位的回测收集委托，
再按交易日统计支持率（超过半数相位给出同一信号才采纳），最后交给本策略
在一个统一账户里撮合，得到一条真正可执行的净值曲线。
"""

from __future__ import annotations

from datetime import date, datetime

from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy


class ConsensusVoteStrategy(Strategy):
    """按预计算的投票信号下单，自身不产生任何信号。"""

    name = "consensus_vote"

    def __init__(self, signals: dict[date, list[tuple[str, str, int]]]) -> None:
        super().__init__({})
        self.signals = signals

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        for symbol, side, quantity in self.signals.get(dt.date(), []):
            if quantity <= 0 or symbol not in bars:
                continue
            if not self.ctx.is_tradable(symbol):
                continue
            if side == "buy":
                self.ctx.buy(symbol, quantity)
                continue
            position = self.ctx.account.get_position(symbol)
            available = position.available if position is not None else 0
            sell_quantity = min(quantity, available)
            if sell_quantity > 0:
                self.ctx.sell(symbol, sell_quantity)
