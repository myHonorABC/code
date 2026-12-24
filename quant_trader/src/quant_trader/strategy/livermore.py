"""利弗莫尔（Livermore）趋势突破策略。

核心原则来自《股票大作手回忆录》：

- 顺势而为：只做趋势确认后的强势股，跌破关键低点立刻离场；
- 关键点买入：在突破前期高点时进场，而不是抄底；
- 分批建仓（金字塔）：先建半仓，浮盈达到 ``add_profit_pct`` 后再加满，
  绝不向下摊平亏损；
- 铁律止损：单笔亏损超过 ``stop_loss_pct``（默认 10%）无条件卖出；
- 大势优先：指数跌破 ``ma_days`` 均线时不做多，只允许离场。

与项目内其他策略的差异：没有固定调仓日，突破即买、破位即卖，属于事件驱动型；
加仓状态用 ``_stage`` 记录（1=半仓，2=已加满），卖出后清理。
"""

from __future__ import annotations

import logging
from datetime import datetime

import numpy as np

from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


@register_strategy
class LivermoreStrategy(Strategy):
    """利弗莫尔关键点突破 + 金字塔加仓 + 铁律止损。"""

    name = "livermore"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.entry_days = max(int(p.get("entry_days", 20)), 5)
        self.exit_days = max(int(p.get("exit_days", 20)), 3)
        self.trend_ma = max(int(p.get("trend_ma", 200)), 20)
        self.stop_loss_pct = float(p.get("stop_loss_pct", 0.10))
        self.add_profit_pct = float(p.get("add_profit_pct", 0.05))
        self.initial_weight = min(max(float(p.get("initial_weight", 0.5)), 0.1), 1.0)
        self.max_positions = max(int(p.get("max_positions", 10)), 1)
        self.weight = float(p.get("weight", 0.95))
        self.ma_days = int(p.get("ma_days", 200))
        # 波动率下限：ATR/收盘价低于该值的低波动股，突破多为噪声，不开仓；0 表示关闭
        self.atr_days = max(int(p.get("atr_days", 14)), 2)
        self.min_atr_pct = max(float(p.get("min_atr_pct", 0.015)), 0.0)
        raw_filter = p.get("use_market_filter", "true")
        self.use_market_filter = str(raw_filter).strip().lower() not in (
            "false",
            "0",
            "no",
            "",
        )
        # 每个持仓的建仓阶段：1=半仓，2=已加满
        self._stage: dict[str, int] = {}

    # ------------------------------------------------------------------ 主循环
    def on_init(self) -> None:
        # 同一实例会被多个相位复用：净值缓存、生效仓位与建仓阶段都必须清空，
        # 否则上一相位残留的 _stage 会让新相位误判「已加满」而不再加仓
        self.reset_risk_controls()
        self._stage.clear()

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._track_equity()
        self._exit_positions(bars)
        if self.use_market_filter and not self._market_ok():
            return
        self._add_positions(bars)
        self._enter(bars)

    def _market_ok(self) -> bool:
        if not self.use_market_filter or self.ctx is None:
            return True
        hist = self.ctx.history(self.index_symbol, self.ma_days + 1)
        if len(hist) < self.ma_days:
            return True
        close = hist["close"].to_numpy(dtype=float)
        return bool(close[-1] > close[-self.ma_days :].mean())

    # ------------------------------------------------------------------ 离场
    def _exit_positions(self, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        held = {
            symbol
            for symbol, pos in self.ctx.account.positions.items()
            if pos.quantity > 0 and self.ctx.is_tradable(symbol)
        }
        for symbol in list(self._stage):
            if symbol not in held:
                self._stage.pop(symbol, None)

        for symbol in held:
            pos = self.ctx.position(symbol)
            bar = bars.get(symbol)
            if bar is None or pos.available <= 0 or bar.is_limit_down:
                continue
            reason = ""
            avg = float(pos.avg_price or 0.0)
            if self.stop_loss_pct > 0 and avg > 0 and bar.close <= avg * (1.0 - self.stop_loss_pct):
                reason = f"止损 {bar.close:.2f} ≤ {avg * (1.0 - self.stop_loss_pct):.2f}"
            else:
                hist = self.ctx.history(symbol, self.exit_days + 2)
                if len(hist) >= self.exit_days + 2:
                    low = hist["low"].to_numpy(dtype=float)
                    floor = float(low[-self.exit_days - 1 : -1].min())
                    if bar.close < floor:
                        reason = f"跌破 {self.exit_days} 日低点 {floor:.2f}"
            if not reason:
                continue
            self.ctx.sell(symbol, pos.available)
            self._stage.pop(symbol, None)
            logger.info("利弗莫尔离场 %s %s", symbol, reason)

    # ------------------------------------------------------------------ 加仓
    def _add_positions(self, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        slot_value = self.ctx.total_value * self._effective_weight() / self.max_positions
        for symbol, stage in list(self._stage.items()):
            if stage != 1:
                continue
            pos = self.ctx.position(symbol)
            bar = bars.get(symbol)
            if pos.quantity <= 0 or bar is None or bar.is_limit_up:
                continue
            avg = float(pos.avg_price or 0.0)
            if avg <= 0 or bar.close < avg * (1.0 + self.add_profit_pct):
                continue
            target_qty = int(slot_value / bar.close // 100 * 100)
            delta = target_qty - pos.quantity
            if delta < 100 or self.ctx.cash < delta * bar.close:
                continue
            self.ctx.buy(symbol, delta)
            self._stage[symbol] = 2
            logger.info("利弗莫尔加仓 %s 至 %d 股（浮盈 %.1f%%）", symbol, target_qty, (bar.close / avg - 1) * 100)

    # ------------------------------------------------------------------ 工具
    def _atr(self, hist) -> float:
        """最近 ``atr_days`` 日平均真实波幅（ATR）。"""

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

    # ------------------------------------------------------------------ 入场
    def _enter(self, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        held = {
            symbol
            for symbol, pos in self.ctx.account.positions.items()
            if pos.quantity > 0
        }
        slots = self.max_positions - len(held)
        if slots <= 0:
            return

        window = max(self.entry_days, self.trend_ma) + 2
        candidates: list[tuple[str, float]] = []
        for symbol in self.ctx.feed.symbols:
            if not self.ctx.is_tradable(symbol) or symbol in held or symbol not in bars:
                continue
            bar = bars[symbol]
            if bar.is_limit_up or bar.close <= 0:
                continue
            hist = self.ctx.history(symbol, window)
            if len(hist) < self.trend_ma + 1:
                continue
            close = hist["close"].to_numpy(dtype=float)
            high = hist["high"].to_numpy(dtype=float)
            ma = float(close[-self.trend_ma :].mean())
            if close[-1] <= ma:
                continue
            if self.min_atr_pct > 0:
                atr = self._atr(hist)
                if atr <= 0 or atr / float(close[-1]) < self.min_atr_pct:
                    continue
            if not self._liquid_enough(symbol):
                continue
            prior_high = float(high[-self.entry_days - 1 : -1].max())
            if close[-1] <= prior_high:
                continue
            momentum = float(close[-1] / close[-21] - 1.0) if len(close) > 21 else 0.0
            candidates.append((symbol, momentum))
        if not candidates:
            return

        candidates.sort(key=lambda item: item[1], reverse=True)
        # 先做行业分散约束再截断：同行业超过上限的标的被跳过，由后续标的补位
        ranked = self._apply_industry_cap([symbol for symbol, _ in candidates])[:slots]
        slot_value = self.ctx.total_value * self._effective_weight() / self.max_positions
        for symbol in ranked:
            bar = bars[symbol]
            budget = slot_value * self.initial_weight
            quantity = int(budget / bar.close // 100 * 100)
            if quantity < 100 or self.ctx.cash < quantity * bar.close:
                continue
            self.ctx.buy(symbol, quantity)
            self._stage[symbol] = 1
            logger.info(
                "利弗莫尔建仓 %s %d 股（突破 %d 日高点 %.2f）",
                symbol,
                quantity,
                self.entry_days,
                bar.close,
            )
