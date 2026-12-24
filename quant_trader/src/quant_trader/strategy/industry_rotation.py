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


@register_strategy
class IndustryRotationStrategy(Strategy):
    """行业动量轮动。"""

    name = "industry_rotation"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.momentum_days = int(p.get("momentum_days", 20))
        self.rebalance_days = max(int(p.get("rebalance_days", 40)), 1)
        self.top_n = max(int(p.get("top_n", 6)), 1)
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
    def on_init(self) -> None:
        self.reset_risk_controls()

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._track_equity()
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
                if not self._liquid_enough(symbol):
                    continue
                momentum = self._momentum(symbol)
                if momentum is None or momentum <= self.min_momentum:
                    continue
                scores.append((momentum, symbol))
            scores.sort(reverse=True)
            # 先做行业分散约束再截断：同行业超过上限的标的被跳过，由后续标的补位
            ranked = [symbol for _, symbol in scores]
            targets = self._apply_industry_cap(ranked)[: self.top_n]
            momentum_of = {symbol: m for m, symbol in scores}
            if targets:
                logger.info(
                    "行业轮动 %s | 目标=%s | 动量=%s",
                    dt.date(),
                    targets,
                    [round(momentum_of[symbol], 4) for symbol in targets],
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
            if self.ctx.is_tradable(symbol)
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

    # ------------------------------------------------------------------ 独立选股
    def select_targets_via_history(self, feed, end_date, holdings=None):
        """基于 end_date 当天行情直接选股，不依赖 _counter 状态。"""

        from datetime import datetime as _dt

        # close_window / get_history 需要 datetime，不是 date
        if isinstance(end_date, _dt):
            dt_ref = end_date
        else:
            dt_ref = _dt.combine(end_date, _dt.min.time())

        p = self.params
        index_sym = str(p.get("index_symbol", "000300.SH"))
        momentum_days = int(p.get("momentum_days", 20))
        top_n = max(int(p.get("top_n", 6)), 1)
        ma_days = int(p.get("ma_days", 200))
        min_momentum = float(p.get("min_momentum", 0.0))
        use_filter = str(p.get("use_market_filter", "true")).strip().lower() not in (
            "false", "0", "no",
        )

        # 1. 大盘风控
        market_ok = True
        rationale_parts = []
        if use_filter:
            idx_closes = feed.close_window(index_sym, dt_ref, ma_days + 1)
            if idx_closes is not None and len(idx_closes) >= ma_days:
                ma_val = idx_closes[-ma_days:].mean()
                market_ok = bool(idx_closes[-1] > ma_val)
                deviation = (idx_closes[-1] / ma_val - 1) * 100
                if market_ok:
                    rationale_parts.append(
                        f"沪深300 close={idx_closes[-1]:.0f} > MA{ma_days}={ma_val:.0f} "
                        f"(+{deviation:.1f}%) — 风控通过"
                    )
                else:
                    rationale_parts.append(
                        f"沪深300 close={idx_closes[-1]:.0f} < MA{ma_days}={ma_val:.0f} "
                        f"({deviation:.1f}%) — 风控未通过，建议清仓"
                    )
            else:
                rationale_parts.append(f"沪深300 数据不足 {ma_days} 根，风控默认通过")

        if not market_ok:
            holdings_set = set(holdings or {})
            return {
                "targets": [],
                "sell": list(holdings_set),
                "buy": [],
                "market_ok": False,
                "rationale": "；".join(rationale_parts),
                "scores": {},
            }

        # 2. 动量排名
        # Universe 逻辑与 on_bar 的 _universe() 保持一致：
        # 有显式 self.symbols（ETF 池）优先用它，否则遍历 feed.symbols 排除择时指数
        if self.symbols:
            universe = [s for s in self.symbols if s in feed.symbols]
        else:
            universe = [s for s in feed.symbols if s != index_sym]
        scores = []
        skip_reasons = {"short": 0, "no_data": 0, "non_positive": 0}
        for sym in universe:
            closes = feed.close_window(sym, dt_ref, momentum_days + 2)
            if closes is None:
                skip_reasons["no_data"] += 1
                continue
            if len(closes) < momentum_days + 1:
                skip_reasons["short"] += 1
                continue
            base = closes[-1 - momentum_days]
            if base <= 0:
                skip_reasons["no_data"] += 1
                continue
            m = closes[-1] / base - 1.0
            if m <= min_momentum:
                skip_reasons["non_positive"] += 1
                continue
            scores.append((m, sym))

        scores.sort(reverse=True)
        kept = set(self._apply_industry_cap([s for _, s in scores])[:top_n])
        top = [item for item in scores if item[1] in kept]
        targets = [s for _, s in top]

        # 3. 对比持仓，得到 sell/buy
        holdings_set = set(holdings or {})
        sell = [s for s in holdings_set if s not in targets]
        buy = [s for s in targets if s not in holdings_set]

        rationale_parts.append(
            f"universe={len(universe)}, top_n={top_n}, 有效正动量={len(scores)}, "
            f"跳过: {skip_reasons}"
        )

        return {
            "targets": targets,
            "sell": sell,
            "buy": buy,
            "market_ok": True,
            "rationale": "；".join(rationale_parts),
            "scores": {sym: float(m) for m, sym in top},
        }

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
        per_value = self.ctx.total_value * self._effective_weight() / len(targets)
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
            elif self.vol_target > 0 and delta < 0 and not bar.is_limit_down:
                # 波动率目标降仓：超配不足死区则不动，避免每期削平上涨的持仓
                if -delta < self.trim_tolerance * per_value:
                    continue
                trim = min(int(-delta / bar.close // 100 * 100), pos.available)
                if trim >= 100:
                    self.ctx.sell(symbol, trim)
