"""行业动量轮动（ETF）。

移植自聚宽社区常见的行业轮动思路：

- 每 ``rebalance_days`` 个交易日计算行业 / 主题 ETF 近 ``momentum_days`` 日涨幅；
- 只保留动量为正的品种，按动量从高到低取前 ``top_n`` 只等权持有；
- 沪深300 收盘价低于 MA(``ma_days``) 时清仓，等待趋势恢复；
- 信号按当日收盘计算，订单次日开盘撮合，先卖后买。

标的默认取自配置的 ``universe``（剔除指数），也可通过 ``symbols`` 参数显式指定。
"""

from __future__ import annotations

import logging
from datetime import datetime

from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


def _is_index_symbol(symbol: str) -> bool:
    """判断是否为不可交易的指数代码。"""

    code, _, market = symbol.upper().partition(".")
    if market == "SH" and code.startswith("000"):
        return True
    if market == "SZ" and code.startswith("399"):
        return True
    return False


@register_strategy
class IndustryRotationStrategy(Strategy):
    """行业动量轮动。"""

    name = "industry_rotation"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.momentum_days = int(p.get("momentum_days", 20))
        self.rebalance_days = max(int(p.get("rebalance_days", 20)), 1)
        self.top_n = max(int(p.get("top_n", 3)), 1)
        self.weight = float(p.get("weight", 0.95))
        self.ma_days = int(p.get("ma_days", 200))
        self.min_momentum = float(p.get("min_momentum", 0.0))
        self.use_market_filter = str(p.get("use_market_filter", "true")).strip().lower() not in (
            "false",
            "0",
            "no",
        )
        raw_symbols = p.get("symbols") or []
        if isinstance(raw_symbols, str):
            raw_symbols = [s for s in raw_symbols.replace(";", ",").split(",") if s.strip()]
        self.symbols = [str(s).strip().upper() for s in raw_symbols]
        self._counter = 0

    # ------------------------------------------------------------------ 主循环
    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._counter += 1
        if self._counter < self.rebalance_days:
            return
        self._counter = 0

        universe = self._universe()
        if not universe:
            return

        targets: list[str] = []
        if self._market_ok():
            scores: list[tuple[float, str]] = []
            for symbol in universe:
                if symbol not in bars:
                    continue
                momentum = self._momentum(symbol)
                if momentum is None or momentum <= self.min_momentum:
                    continue
                scores.append((momentum, symbol))
            scores.sort(reverse=True)
            targets = [symbol for _, symbol in scores[: self.top_n]]
            if targets:
                logger.info(
                    "行业轮动 %s | 目标=%s | 动量=%s",
                    dt.date(),
                    targets,
                    [round(m, 4) for m, _ in scores[: self.top_n]],
                )
        self._rebalance(targets, bars)

    def _universe(self) -> list[str]:
        if self.symbols:
            return self.symbols
        if self.ctx is None:
            return []
        return [
            symbol
            for symbol in self.ctx.feed.symbols
            if symbol != self.index_symbol and not _is_index_symbol(symbol)
        ]

    def _momentum(self, symbol: str) -> float | None:
        if self.ctx is None:
            return None
        hist = self.ctx.history(symbol, self.momentum_days + 2)
        if len(hist) < self.momentum_days + 1:
            return None
        close = hist["close"].to_numpy(dtype=float)
        base = close[-1 - self.momentum_days]
        if base <= 0:
            return None
        return float(close[-1] / base - 1.0)

    def _market_ok(self) -> bool:
        if not self.use_market_filter or self.ctx is None:
            return True
        hist = self.ctx.history(self.index_symbol, self.ma_days + 1)
        if len(hist) < self.ma_days:
            return True
        close = hist["close"].to_numpy(dtype=float)
        return bool(close[-1] > close[-self.ma_days :].mean())

    # ------------------------------------------------------------------ 调仓
    def _rebalance(self, targets: list[str], bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        target_set = set(targets)
        held = {
            symbol
            for symbol, pos in self.ctx.account.positions.items()
            if pos.quantity > 0
        }
        for symbol in held - target_set:
            pos = self.ctx.position(symbol)
            bar = bars.get(symbol)
            if pos.available <= 0 or bar is None or bar.is_limit_down:
                continue
            self.ctx.sell(symbol, pos.available)
            logger.info("行业轮动卖出 %s", symbol)

        if not targets:
            return
        per_value = self.ctx.total_value * self.weight / len(targets)
        for symbol in targets:
            bar = bars.get(symbol)
            if bar is None or bar.is_limit_up or bar.close <= 0:
                continue
            pos = self.ctx.position(symbol)
            delta = per_value - pos.market_value
            quantity = int(delta / bar.close // 100 * 100)
            if quantity >= 100:
                self.ctx.buy(symbol, quantity)
                logger.info("行业轮动买入 %s %d", symbol, quantity)
