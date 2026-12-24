"""内置示例策略。

包含双均线、动量、均值回归三个经典策略，作为框架使用示例与测试基准。
所有策略均基于 ``StrategyContext`` 下单，遵循 T+1 与仓位约束。
"""

from __future__ import annotations

from datetime import datetime as _dt

import pandas as pd

from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, is_index_symbol, register_strategy


def _parse_dt(ref):
    """把 date 或 datetime 转成 datetime。"""
    if isinstance(ref, _dt):
        return ref
    return _dt.combine(ref, _dt.min.time())


def _target_quantity(ctx, symbol: str, price: float, weight: float) -> int:
    """按目标权重计算应持有股数（100 股整数倍）。"""

    target_value = ctx.total_value * weight
    qty = int(target_value / price // 100 * 100) if price > 0 else 0
    return max(qty, 0)


#: 均线相关比较的容差：滚动均值对全体序列与对局部窗口的求和顺序不同，
#: 结果存在 1e-16 量级差异；不设容差时"恰好相等"的交易日会随机判定，
#: 使回测结果不可复现。价格量级下 1e-9 远小于最小变动单位。
_MA_EPS = 1e-9


def _snap(value: float) -> float:
    """把均线差中的浮点噪声归零，使"恰好相等"的判断稳定可复现。"""

    return 0.0 if -_MA_EPS < value < _MA_EPS else value


def _tradable_bars(ctx, bars: dict[str, Bar]) -> dict[str, Bar]:
    """剔除指数等不可交易标的（未绑定上下文时退回代码规则）。"""

    if ctx is None:
        return {s: b for s, b in bars.items() if not is_index_symbol(s)}
    return {s: b for s, b in bars.items() if ctx.is_tradable(s)}


#: 双均线差值小于该阈值时回退逐窗口精确计算：浮点求和顺序可能改变"是否穿越"
#: 的判定，回退后与旧实现的成交序列逐笔一致。
_MA_DIFF_EPS = 1e-6


@register_strategy
class DualMAStrategy(Strategy):
    """双均线策略：短均线上穿长均线买入，下穿卖出。

    单标的时按 ``weight`` 作为该标的的目标仓位；多标的时自动切换为
    组合模式：金叉买入、死叉卖出，最多持有 ``max_positions`` 只并等权分配。
    默认叠加指数趋势过滤（指数收盘价在 200 日均线之上才允许开仓）。
    """

    name = "dual_ma"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        self.short = int(self.params.get("short", 10))
        self.long = int(self.params.get("long", 20))
        self.weight = float(self.params.get("weight", 0.9))
        self.max_positions = int(self.params.get("max_positions", 10))
        self.index_symbol = str(self.params.get("index_symbol", "000300.SH"))
        self.index_ma = int(self.params.get("index_ma", 200))
        # Web 表单传入的是字符串，需按文本解析，否则 "false" 会被 bool() 判为真
        raw_index_filter = self.params.get("use_index_filter", True)
        self.use_index_filter = str(raw_index_filter).strip().lower() not in (
            "false",
            "0",
            "no",
        )

    def _regime_ok(self) -> bool:
        """指数位于长期均线上方时才允许开新仓；数据不足时不干预。"""

        if not self.use_index_filter:
            return True
        hist = self.ctx.history(self.index_symbol, self.index_ma + 1)
        if len(hist) < self.index_ma:
            return True
        close = hist["close"]
        return float(close.iloc[-1]) > float(close.iloc[-self.index_ma :].mean())

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        tradable = _tradable_bars(ctx, bars)
        if len(tradable) <= 1:
            self._on_bar_single(tradable)
            return
        self._on_bar_portfolio(tradable)

    def _diff_pair(self, symbol: str) -> tuple[float, float] | None:
        """快慢均线差值（前一日、当日）；数据不足时返回 ``None``。

        与 ``close.rolling(...).mean()`` 的 ``iloc[-2] / iloc[-1]`` 语义一致，但走
        预计算的滚动均值快路径，逐日取数只做一次数组访问。差值贴近 0 时回退
        逐窗口精确计算：浮点求和顺序不同可能翻转"是否穿越"的判定。
        """

        ctx = self.ctx
        if ctx.bars(symbol) < self.long + 1:
            return None
        short_now = ctx.ma(symbol, self.short)
        short_prev = ctx.ma(symbol, self.short, 1)
        long_now = ctx.ma(symbol, self.long)
        long_prev = ctx.ma(symbol, self.long, 1)
        if None in (short_now, short_prev, long_now, long_prev):
            return None
        prev_diff = short_prev - long_prev
        curr_diff = short_now - long_now
        if abs(prev_diff) >= _MA_DIFF_EPS and abs(curr_diff) >= _MA_DIFF_EPS:
            return prev_diff, curr_diff
        close = ctx.history(symbol, self.long + 1)["close"]
        short_ma = close.rolling(self.short).mean()
        long_ma = close.rolling(self.long).mean()
        return (
            float(short_ma.iloc[-2] - long_ma.iloc[-2]),
            float(short_ma.iloc[-1] - long_ma.iloc[-1]),
        )

    def _on_bar_single(self, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        for symbol, bar in bars.items():
            pair = self._diff_pair(symbol)
            if pair is None:
                continue
            prev_diff, curr_diff = pair

            pos = ctx.position(symbol)
            if prev_diff <= 0 < curr_diff:  # 金叉
                target = _target_quantity(ctx, symbol, bar.close, self.weight)
                delta = target - pos.quantity
                if delta >= 100:
                    ctx.buy(symbol, delta)
            elif prev_diff >= 0 > curr_diff:  # 死叉
                if pos.available > 0:
                    ctx.sell(symbol, pos.available)

    def _on_bar_portfolio(self, bars: dict[str, Bar]) -> None:
        """多标的：金叉买入、死叉卖出，最多持有 ``max_positions`` 只，等权分配。"""

        ctx = self.ctx
        allow_entry = self._regime_ok()
        slot_value = ctx.total_value * self.weight / max(1, self.max_positions)
        entries: list[tuple[float, str, float]] = []
        for symbol, bar in bars.items():
            pair = self._diff_pair(symbol)
            if pair is None:
                continue
            prev_diff, curr_diff = pair

            pos = ctx.position(symbol)
            if prev_diff >= 0 > curr_diff:  # 死叉离场
                if pos.available > 0:
                    ctx.sell(symbol, pos.available)
            elif allow_entry and prev_diff <= 0 < curr_diff:  # 金叉入场
                entries.append((curr_diff, symbol, bar.close))

        if not entries:
            return
        held = sum(1 for p in ctx.account.positions.values() if p.quantity > 0)
        free_slots = max(0, self.max_positions - held)
        if free_slots <= 0:
            return
        entries.sort(reverse=True)
        for _, symbol, price in entries[:free_slots]:
            target_qty = int(slot_value / price // 100 * 100) if price > 0 else 0
            pos = ctx.position(symbol)
            delta = target_qty - pos.quantity
            if delta >= 100:
                ctx.buy(symbol, delta)

    # ------------------------------------------------------------------ 独立选股
    def select_targets_via_history(self, feed, end_date, holdings=None):
        dt_ref = _parse_dt(end_date)
        p = self.params
        index_sym = str(p.get("index_symbol", "000300.SH"))
        short = int(p.get("short", 10))
        long_ma = int(p.get("long", 20))
        max_positions = max(int(p.get("max_positions", 10)), 1)
        index_ma = int(p.get("index_ma", 200))
        use_filter = str(p.get("use_index_filter", "true")).strip().lower() not in (
            "false", "0", "no",
        )

        market_ok = True
        rationale_parts = []
        if use_filter:
            idx_closes = feed.close_window(index_sym, dt_ref, index_ma + 1)
            if idx_closes is not None and len(idx_closes) >= index_ma:
                ma_val = idx_closes[-index_ma:].mean()
                market_ok = bool(idx_closes[-1] > ma_val)
                deviation = (idx_closes[-1] / ma_val - 1) * 100
                status = "通过" if market_ok else "清仓"
                rationale_parts.append(
                    f"沪深300 close={idx_closes[-1]:.0f} > MA{index_ma}={ma_val:.0f} "
                    f"({deviation:+.1f}%) — 风控{status}"
                )

        universe = [s for s in feed.symbols if s != index_sym]
        scores = []
        for sym in universe:
            closes = feed.close_window(sym, dt_ref, max(long_ma + 2, short + 2))
            if closes is None or len(closes) < long_ma + 1:
                continue
            ma_short = closes[-short:].mean()
            ma_long = closes[-long_ma:].mean()
            diff = ma_short - ma_long
            if diff > 0:
                scores.append((diff, sym))

        scores.sort(reverse=True)
        entries = scores[:max_positions]
        buy_syms = [s for _, s in entries]

        holdings_set = set(holdings or {})
        sell_syms = []
        for sym in holdings_set:
            if sym in buy_syms:
                continue
            closes = feed.close_window(sym, dt_ref, max(long_ma + 2, short + 2))
            if closes is not None and len(closes) >= long_ma + 1:
                ma_short = closes[-short:].mean()
                ma_long = closes[-long_ma:].mean()
                if ma_short <= ma_long:
                    sell_syms.append(sym)
            else:
                sell_syms.append(sym)

        if not market_ok:
            sell_syms = list(holdings_set)
            buy_syms = []
            entries = []

        rationale_parts.append(
            f"universe={len(universe)}, 金叉={len(scores)}, "
            f"short={short}/long={long_ma}, max_pos={max_positions}"
        )
        return {
            "targets": buy_syms, "sell": sell_syms, "buy": buy_syms,
            "market_ok": market_ok, "rationale": "；".join(rationale_parts),
            "scores": {sym: float(diff) for diff, sym in entries},
        }


def _regime_ok(ctx, symbol: str, ma: int, enabled: bool) -> bool:
    """指数趋势过滤：收盘价在 ``ma`` 日均线上方时允许开仓。"""

    if not enabled:
        return True
    if ctx.bars(symbol) < ma:
        return True
    line = ctx.ma(symbol, ma)
    # 不能用 ctx.bar：动态成分池每日会把 current_bars 收窄成当日成分，
    # 指数不在其中，取到 None 会让过滤静默失效（永远放行）。
    last = ctx.ma(symbol, 1)
    if line is None or last is None:
        return True
    return _snap(last - line) > 0


@register_strategy
class MomentumStrategy(Strategy):
    """动量策略：按过去 N 日收益排序，做多最强的若干只，定期再平衡。"""

    name = "momentum"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        self.lookback = int(self.params.get("lookback", 20))
        # 跳过最近 N 个交易日再算动量（经典 12-1 动量口径），用于规避短期反转；
        # 0 表示直接从最新收盘价算起，与历史结果一致
        self.momentum_skip = max(int(self.params.get("momentum_skip", 0)), 0)
        self.weight = float(self.params.get("weight", 0.9))
        self.max_positions = int(self.params.get("max_positions", 10))
        self.rebalance_days = int(self.params.get("rebalance_days", 20))
        self.index_symbol = str(self.params.get("index_symbol", "000300.SH"))
        self.index_ma = int(self.params.get("index_ma", 200))
        # Web 表单传入的是字符串，需按文本解析，否则 "false" 会被 bool() 判为真
        raw_index_filter = self.params.get("use_index_filter", True)
        self.use_index_filter = str(raw_index_filter).strip().lower() not in (
            "false",
            "0",
            "no",
        )
        self._bars = 0

    def on_init(self) -> None:
        self.reset_risk_controls()

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        self._track_equity()
        tradable = _tradable_bars(self.ctx, bars)
        if len(tradable) <= 1:
            self._on_bar_single(tradable)
            return
        self._bars += 1
        if self._bars % max(1, self.rebalance_days) != 0:
            return
        self._on_bar_portfolio(tradable)

    def _momentum(self, symbol: str) -> float | None:
        """近 ``lookback`` 日收益；``momentum_skip`` > 0 时跳过最近若干交易日。"""

        ctx = self.ctx
        if ctx is None:
            return None
        if self.momentum_skip <= 0:
            return ctx.change(symbol, self.lookback)
        need = self.lookback + self.momentum_skip + 1
        hist = ctx.history(symbol, need)
        if len(hist) < need:
            return None
        close = hist["close"].to_numpy(dtype=float)
        base = close[-1 - self.momentum_skip - self.lookback]
        if base <= 0:
            return None
        return float(close[-1 - self.momentum_skip] / base - 1.0)

    def _on_bar_single(self, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        for symbol, bar in bars.items():
            ret = self._momentum(symbol)
            if ret is None:
                continue
            pos = ctx.position(symbol)
            if ret > 0:
                target = _target_quantity(ctx, symbol, bar.close, self.weight)
                delta = target - pos.quantity
                if delta >= 100:
                    ctx.buy(symbol, delta)
            else:
                if pos.available > 0:
                    ctx.sell(symbol, pos.available)

    def _on_bar_portfolio(self, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        allow_entry = _regime_ok(ctx, self.index_symbol, self.index_ma, self.use_index_filter)
        scores: list[tuple[float, str, float]] = []
        if allow_entry:
            for symbol, bar in bars.items():
                ret = self._momentum(symbol)
                if ret is None:
                    continue
                if not self._liquid_enough(symbol):
                    continue
                if ret > 0:
                    scores.append((ret, symbol, bar.close))
        scores.sort(reverse=True)
        # 先做行业分散约束再截断：同行业超过上限的标的被跳过，由后续标的补位
        ranked = [symbol for _, symbol, _ in scores]
        kept = set(self._apply_industry_cap(ranked)[: max(1, self.max_positions)])
        selected = [item for item in scores if item[1] in kept]
        targets = {symbol for _, symbol, _ in selected}

        for symbol, pos in list(ctx.account.positions.items()):
            if pos.quantity > 0 and symbol not in targets and pos.available > 0:
                ctx.sell(symbol, pos.available)
        if not selected:
            return
        per_value = ctx.total_value * self._effective_weight() / len(selected)
        for _, symbol, price in selected:
            target_qty = int(per_value / price // 100 * 100) if price > 0 else 0
            pos = ctx.position(symbol)
            delta = target_qty - pos.quantity
            if delta >= 100:
                ctx.buy(symbol, delta)
            elif self.vol_target > 0 and delta < 0 and pos.available > 0:
                # 波动率目标降仓：超配不足死区则不动，避免每期削平上涨的持仓
                bar = bars.get(symbol)
                if bar is None or bar.is_limit_down:
                    continue
                if -delta * price < self.trim_tolerance * per_value:
                    continue
                trim = min(int(-delta // 100 * 100), pos.available)
                if trim >= 100:
                    ctx.sell(symbol, trim)

    # ------------------------------------------------------------------ 独立选股
    def select_targets_via_history(self, feed, end_date, holdings=None):
        dt_ref = _parse_dt(end_date)
        p = self.params
        index_sym = str(p.get("index_symbol", "000300.SH"))
        lookback = int(p.get("lookback", 20))
        max_positions = max(int(p.get("max_positions", 10)), 1)
        index_ma = int(p.get("index_ma", 200))
        use_filter = str(p.get("use_index_filter", "true")).strip().lower() not in (
            "false", "0", "no",
        )

        # 大盘风控
        market_ok = True
        rationale_parts = []
        if use_filter:
            idx_closes = feed.close_window(index_sym, dt_ref, index_ma + 1)
            if idx_closes is not None and len(idx_closes) >= index_ma:
                ma_val = idx_closes[-index_ma:].mean()
                market_ok = bool(idx_closes[-1] > ma_val)
                deviation = (idx_closes[-1] / ma_val - 1) * 100
                status = "通过" if market_ok else "清仓"
                rationale_parts.append(
                    f"沪深300 close={idx_closes[-1]:.0f} > MA{index_ma}={ma_val:.0f} "
                    f"({deviation:+.1f}%) — 风控{status}"
                )

        if not market_ok:
            holdings_set = set(holdings or {})
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": False, "rationale": "；".join(rationale_parts), "scores": {},
            }

        # 动量排名（momentum_skip > 0 时跳过最近若干交易日，与 on_bar 口径一致）
        momentum_skip = max(int(p.get("momentum_skip", 0)), 0)
        need = lookback + momentum_skip + 1
        universe = [s for s in feed.symbols if s != index_sym]
        scores = []
        skip = {"short": 0, "no_data": 0, "non_positive": 0}
        for sym in universe:
            closes = feed.close_window(sym, dt_ref, need + 1)
            if closes is None:
                skip["no_data"] += 1; continue
            if len(closes) < need:
                skip["short"] += 1; continue
            base = closes[-1 - momentum_skip - lookback]
            if base <= 0:
                skip["no_data"] += 1; continue
            m = closes[-1 - momentum_skip] / base - 1.0
            if m <= 0:
                skip["non_positive"] += 1; continue
            scores.append((m, sym))
        scores.sort(reverse=True)
        kept = set(self._apply_industry_cap([s for _, s in scores])[:max_positions])
        top = [item for item in scores if item[1] in kept]
        targets = [s for _, s in top]

        holdings_set = set(holdings or {})
        sell = [s for s in holdings_set if s not in targets]
        buy = [s for s in targets if s not in holdings_set]

        rationale_parts.append(
            f"universe={len(universe)}, top_n={max_positions}, 正动量={len(scores)}, 跳过={skip}"
        )
        return {
            "targets": targets, "sell": sell, "buy": buy, "market_ok": True,
            "rationale": "；".join(rationale_parts),
            "scores": {sym: float(m) for m, sym in top},
        }


@register_strategy
class MeanReversionStrategy(Strategy):
    """均值回归策略：价格低于均线一定比例买入，回归均线卖出。"""

    name = "mean_reversion"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        self.window = int(self.params.get("window", 10))
        self.entry_z = float(self.params.get("entry_z", 2.0))
        self.exit_z = float(self.params.get("exit_z", -0.5))
        self.trend_ma = int(self.params.get("trend_ma", 60))
        self.weight = float(self.params.get("weight", 0.9))
        self.max_positions = int(self.params.get("max_positions", 10))
        self.index_symbol = str(self.params.get("index_symbol", "000300.SH"))
        self.index_ma = int(self.params.get("index_ma", 200))
        # Web 表单传入的是字符串，需按文本解析，否则 "false" 会被 bool() 判为真
        raw_index_filter = self.params.get("use_index_filter", True)
        self.use_index_filter = str(raw_index_filter).strip().lower() not in (
            "false",
            "0",
            "no",
        )
        # 个股止损：跌破成本价该比例即离场，避免超跌后继续下行；0 表示关闭
        self.stop_loss_pct = max(float(self.params.get("stop_loss_pct", 0.08)), 0.0)

    def _stopped_out(self, ctx, symbol: str, price: float) -> bool:
        """持仓是否触及个股止损线。"""

        if self.stop_loss_pct <= 0:
            return False
        pos = ctx.position(symbol)
        avg = float(pos.avg_price or 0.0)
        return pos.quantity > 0 and avg > 0 and price <= avg * (1.0 - self.stop_loss_pct)

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        tradable = _tradable_bars(self.ctx, bars)
        if len(tradable) <= 1:
            self._on_bar_single(tradable)
            return
        self._on_bar_portfolio(tradable)

    def _on_bar_single(self, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        for symbol, bar in bars.items():
            if ctx.bars(symbol) < self.window + 1:
                continue
            z, _ = self._zscore(symbol, bar.close)
            if z is None:
                continue
            pos = ctx.position(symbol)
            if self._stopped_out(ctx, symbol, bar.close):
                if pos.available > 0:
                    ctx.sell(symbol, pos.available)
                continue
            if z <= -self.entry_z:  # 超跌买入
                target = _target_quantity(ctx, symbol, bar.close, self.weight)
                delta = target - pos.quantity
                if delta >= 100:
                    ctx.buy(symbol, delta)
            elif z >= self.exit_z and pos.available > 0:  # 回归到阈值上方卖出
                ctx.sell(symbol, pos.available)

    def _zscore(self, symbol: str, price: float):
        ctx = self.ctx
        ma = ctx.ma(symbol, self.window)
        std = ctx.std(symbol, self.window)
        if ma is None or std is None or std <= 0:
            return None, None
        return (price - ma) / std, ma

    def _on_bar_portfolio(self, bars: dict[str, Bar]) -> None:
        ctx = self.ctx
        allow_entry = _regime_ok(ctx, self.index_symbol, self.index_ma, self.use_index_filter)
        slot_value = ctx.total_value * self.weight / max(1, self.max_positions)
        entries: list[tuple[float, str, float]] = []
        for symbol, bar in bars.items():
            if ctx.bars(symbol) < self.window + 1:
                continue
            z, _ = self._zscore(symbol, bar.close)
            if z is None:
                continue
            uptrend = True
            if self.trend_ma > 0:
                if ctx.bars(symbol) < self.trend_ma:
                    uptrend = False
                else:
                    trend_line = ctx.ma(symbol, self.trend_ma)
                    uptrend = trend_line is not None and _snap(bar.close - trend_line) >= 0
            pos = ctx.position(symbol)
            if self._stopped_out(ctx, symbol, bar.close):
                if pos.available > 0:
                    ctx.sell(symbol, pos.available)
                continue
            if (z >= self.exit_z or not allow_entry or not uptrend) and pos.available > 0:
                ctx.sell(symbol, pos.available)
            elif allow_entry and uptrend and z <= -self.entry_z:
                entries.append((z, symbol, bar.close))

        if not entries:
            return
        held = sum(1 for p in ctx.account.positions.values() if p.quantity > 0)
        free_slots = max(0, self.max_positions - held)
        if free_slots <= 0:
            return
        entries.sort()
        for _, symbol, price in entries[:free_slots]:
            target_qty = int(slot_value / price // 100 * 100) if price > 0 else 0
            pos = ctx.position(symbol)
            delta = target_qty - pos.quantity
            if delta >= 100:
                ctx.buy(symbol, delta)

    # ------------------------------------------------------------------ 独立选股
    def select_targets_via_history(self, feed, end_date, holdings=None):
        dt_ref = _parse_dt(end_date)
        p = self.params
        index_sym = str(p.get("index_symbol", "000300.SH"))
        window = int(p.get("window", 10))
        entry_z = float(p.get("entry_z", 2.0))
        exit_z = float(p.get("exit_z", -0.5))
        trend_ma = int(p.get("trend_ma", 60))
        max_positions = max(int(p.get("max_positions", 10)), 1)
        index_ma = int(p.get("index_ma", 200))
        use_filter = str(p.get("use_index_filter", "true")).strip().lower() not in (
            "false", "0", "no",
        )

        market_ok = True
        rationale_parts = []
        if use_filter:
            idx_closes = feed.close_window(index_sym, dt_ref, index_ma + 1)
            if idx_closes is not None and len(idx_closes) >= index_ma:
                ma_val = idx_closes[-index_ma:].mean()
                market_ok = bool(idx_closes[-1] > ma_val)
                deviation = (idx_closes[-1] / ma_val - 1) * 100
                status = "通过" if market_ok else "清仓"
                rationale_parts.append(
                    f"沪深300 close={idx_closes[-1]:.0f} > MA{index_ma}={ma_val:.0f} "
                    f"({deviation:+.1f}%) — 风控{status}"
                )

        universe = [s for s in feed.symbols if s != index_sym]
        entries = []
        sell_syms = []
        holdings_set = set(holdings or {})

        for sym in universe:
            closes = feed.close_window(sym, dt_ref, max(window + 3, trend_ma + 2))
            if closes is None or len(closes) < window + 1:
                continue
            price = closes[-1]
            ma = closes[-window:].mean()
            std = closes[-window:].std()
            if std <= 0 or ma <= 0:
                continue
            z = (price - ma) / std
            # trend_ma=0 时关闭趋势过滤，与 on_bar 保持一致
            if trend_ma > 0 and len(closes) >= trend_ma:
                trend_ok = closes[-1] > closes[-trend_ma:].mean()
            else:
                trend_ok = True
            if market_ok and trend_ok and z <= -entry_z:
                entries.append((z, sym))
            # 持仓卖出条件（与 on_bar _on_bar_portfolio 保持一致）：
            # z 回归 exit_z 以上 OR 大盘破位（market_ok=False 时整体清仓）
            # OR 个股 trend_ma 破位（单独处理）
            if sym in holdings_set and (z >= exit_z or not trend_ok):
                sell_syms.append(sym)

        entries.sort()
        buy_syms = [s for _, s in entries[:max_positions]]

        if not market_ok:
            sell_syms = list(holdings_set)
            buy_syms = []

        rationale_parts.append(
            f"universe={len(universe)}, 超跌={len(entries)}, "
            f"window={window}, entry_z={entry_z}, max_pos={max_positions}"
        )
        return {
            "targets": buy_syms, "sell": sell_syms, "buy": buy_syms,
            "market_ok": market_ok, "rationale": "；".join(rationale_parts),
            "scores": {sym: float(z) for z, sym in entries[:max_positions]},
        }
