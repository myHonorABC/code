"""动量选股 + 通道突破/跌破。

- 观察池：每 ``rebalance_days`` 个交易日按 ``momentum_days`` 日收益排序取前 ``top_n`` 只；
  调出观察池的已持仓不强制卖出（只停止再买入），直到触发跌破离场；
- 买入：收盘价突破前 ``entry_days`` 日最高价（不含当日）→ 次日开盘等权买入；
- 卖出：收盘价跌破前 ``exit_days`` 日最低价（不含当日）→ 次日开盘清仓该只；
- 市场择时：指数收盘价低于 ``ma_days`` 日均线时只出不进；
- 行业宽度择时（默认关闭）：申万一级行业正动量占比低于 ``industry_breadth_min`` 时不开新仓；
- 单只目标权重 ``weight / top_n``，最多 ``max_positions`` 只，订单次日开盘撮合。
"""

from __future__ import annotations

import logging
from datetime import datetime

from quant_trader.data.models import Bar, Order, OrderStatus
from quant_trader.strategy.base import Strategy, register_strategy
from quant_trader.strategy.multi_factor import industry_breadth

logger = logging.getLogger(__name__)


@register_strategy
class MomentumBreakoutStrategy(Strategy):
    """动量观察池 + 唐奇安通道突破/跌破。"""

    name = "momentum_breakout"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.momentum_days = max(int(p.get("momentum_days", 120)), 1)
        self.top_n = max(int(p.get("top_n", 10)), 1)
        self.rebalance_days = max(int(p.get("rebalance_days", 20)), 1)
        self.entry_days = max(int(p.get("entry_days", 40)), 1)
        self.exit_days = max(int(p.get("exit_days", 40)), 1)
        self.max_positions = max(int(p.get("max_positions", 10)), 1)
        self.weight = float(p.get("weight", 0.95))
        self.ma_days = max(int(p.get("ma_days", 200)), 1)
        self.use_market_filter = str(p.get("use_market_filter", "true")).strip().lower() not in (
            "false",
            "0",
            "no",
        )
        # 行业宽度择时（默认关闭）：关闭时不读行业指数目录，也不做宽度判定
        self.industry_filter = str(p.get("industry_filter", "false")).strip().lower() in (
            "true",
            "1",
            "yes",
        )
        self.industry_days = int(p.get("industry_days", 20))
        self.industry_breadth_min = float(p.get("industry_breadth_min", 0.4))
        self.industry_dir = str(p.get("industry_dir", "data_cache/industry_index"))
        # 当前观察池与调仓计数
        self._pool: list[str] = []
        self._counter = 0
        # 已提交但尚未回报终态的标的：同一只不重复下单
        self._pending: set[str] = set()

    def on_init(self) -> None:
        # 同一策略实例可能被多个相位复用，开跑前清空净值与观察池状态
        self.reset_risk_controls()
        self._pool = []
        self._counter = 0
        self._pending.clear()

    def required_history_bars(self) -> int:
        """动量、突破/跌破通道与市场均线里最长的窗口 + 缓冲。"""

        return max(self.momentum_days, self.entry_days, self.exit_days, self.ma_days) + 10

    def on_order(self, order: Order) -> None:
        # 订单进入终态（成交/拒绝/撤销）后解除占位，挂单期间保持占位避免重复下单
        if order.status != OrderStatus.PENDING:
            self._pending.discard(order.symbol)

    # ------------------------------------------------------------------ 主循环
    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._track_equity()
        self._counter += 1
        if self._counter >= self.rebalance_days:
            self._counter = 0
            self._refresh_pool(dt, bars)
        # 卖出优先级最高：先处理跌破离场，再考虑买入
        self._exit_positions(bars)
        if not self._market_ok(dt):
            return
        self._enter(bars)

    # ------------------------------------------------------------------ 选股
    def _refresh_pool(self, dt: datetime, bars: dict[str, Bar]) -> None:
        """按 ``momentum_days`` 日收益排序，重建前 ``top_n`` 只观察池。"""

        if self.ctx is None:
            return
        scored: list[tuple[str, float]] = []
        for symbol in self.ctx.feed.symbols:
            if not self.ctx.is_tradable(symbol) or symbol not in bars:
                continue
            momentum = self._momentum(symbol)
            if momentum is None:
                continue
            scored.append((symbol, momentum))
        scored.sort(key=lambda item: item[1], reverse=True)
        self._pool = [symbol for symbol, _ in scored[: self.top_n]]
        logger.debug(
            "动量突破调仓 %s | 观察池 %d 只 | %s",
            dt.date(),
            len(self._pool),
            [(symbol, round(value, 4)) for symbol, value in scored[: self.top_n]],
        )

    def _momentum(self, symbol: str) -> float | None:
        """``momentum_days`` 日收益；历史不足或基准价无效返回 ``None``。"""

        if self.ctx is None:
            return None
        window = self.momentum_days + 1
        close = self.ctx.closes(symbol, window)
        if close is None:
            hist = self.ctx.history(symbol, window)
            if len(hist) < window:
                return None
            close = hist["close"].to_numpy(dtype=float)
        if close.size < window:
            return None
        base = float(close[-window])
        if base <= 0:
            return None
        return float(close[-1] / base - 1.0)

    # ------------------------------------------------------------------ 出场
    def _exit_positions(self, bars: dict[str, Bar]) -> None:
        """收盘价跌破前 ``exit_days`` 日最低价（不含当日）即清仓该只。"""

        if self.ctx is None:
            return
        for symbol, position in list(self.ctx.account.positions.items()):
            if position.quantity <= 0 or not self.ctx.is_tradable(symbol):
                continue
            if symbol in self._pending:
                continue
            bar = bars.get(symbol)
            if bar is None or bar.is_limit_down or position.available <= 0:
                continue
            hist = self.ctx.history(symbol, self.exit_days + 2)
            if len(hist) < self.exit_days + 2:
                continue
            close = hist["close"].to_numpy(dtype=float)
            low = hist["low"].to_numpy(dtype=float)
            # 前 exit_days 个交易日不含当日：切片右端排除最后一根
            exit_low = float(low[-self.exit_days - 1 : -1].min())
            if close[-1] >= exit_low:
                continue
            self._pending.add(symbol)
            self.ctx.sell(symbol, position.available)
            logger.debug(
                "动量突破卖出 %s | 收盘 %.3f < 前 %d 日最低 %.3f",
                symbol,
                close[-1],
                self.exit_days,
                exit_low,
            )

    # ------------------------------------------------------------------ 入场
    def _enter(self, bars: dict[str, Bar]) -> None:
        """观察池内突破前 ``entry_days`` 日最高价（不含当日）的标的等权买入。"""

        if self.ctx is None or not self._pool:
            return
        held = {
            symbol
            for symbol, position in self.ctx.account.positions.items()
            if position.quantity > 0
        }
        slots = self.max_positions - len(held)
        if slots <= 0:
            return
        target_value = self.ctx.total_value * self._effective_weight() / self.top_n
        bought = 0
        for symbol in self._pool:
            if bought >= slots:
                break
            if symbol in held or symbol in self._pending:
                continue
            if not self.ctx.is_tradable(symbol):
                continue
            bar = bars.get(symbol)
            if bar is None or bar.is_limit_up or bar.close <= 0:
                continue
            hist = self.ctx.history(symbol, self.entry_days + 2)
            if len(hist) < self.entry_days + 2:
                continue
            close = hist["close"].to_numpy(dtype=float)
            high = hist["high"].to_numpy(dtype=float)
            entry_high = float(high[-self.entry_days - 1 : -1].max())
            if close[-1] <= entry_high:
                continue
            quantity = int(target_value / bar.close // 100 * 100)
            if quantity < 100:
                continue
            self._pending.add(symbol)
            self.ctx.buy(symbol, quantity)
            bought += 1
            logger.debug(
                "动量突破买入 %s %d 股 | 收盘 %.3f > 前 %d 日最高 %.3f",
                symbol,
                quantity,
                close[-1],
                self.entry_days,
                entry_high,
            )

    # ------------------------------------------------------------------ 择时
    def _market_ok(self, dt: datetime) -> bool:
        """指数在均线之上且（可选）行业宽度达标才允许开新仓。"""

        if self.ctx is None:
            return False
        if self.use_market_filter:
            hist = self.ctx.history(self.index_symbol, self.ma_days)
            if len(hist) >= self.ma_days:
                close = hist["close"].to_numpy(dtype=float)
                if not bool(close[-1] > close[-self.ma_days :].mean()):
                    logger.debug(
                        "指数 %s 跌破 %d 日均线，本次只出不进", self.index_symbol, self.ma_days
                    )
                    return False
        if not self.industry_filter:
            return True
        # 行业宽度条件：数据缺失时保守不开新仓（宁可不做）
        breadth = industry_breadth(self.industry_dir, self.industry_days, dt)
        if breadth is None:
            logger.debug("行业宽度数据缺失，本次不开新仓")
            return False
        if breadth < self.industry_breadth_min:
            logger.debug(
                "行业宽度 %.2f < 阈值 %.2f，本次不开新仓", breadth, self.industry_breadth_min
            )
            return False
        return True
