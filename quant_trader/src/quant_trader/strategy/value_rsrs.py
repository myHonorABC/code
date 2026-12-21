"""价值选股 + RSRS 择时策略（试点版，移植自聚宽“价值选股与RSRS择时”）。

流程（每个交易日收盘检查，订单次日开盘撮合）：

1. RSRS 择时：指数最近 N 日 ``high ~ low`` 回归斜率 beta 与 R²，
   对最近 M 个 beta 做 z-score，右偏修正为 ``zscore * beta * R²``；
2. 买卖阈值支持两种模式：
   - ``adaptive``（默认）：按该指数自身最近一段信号的分位数动态确定，
     使同一套逻辑可以适配不同指数；
   - ``fixed``：使用固定的 ``buy_threshold`` / ``sell_threshold``；
3. 分数高于买入阈值时，按 PB 升序 + 1/ROE 升序的综合排名选股并等权持有；
4. 分数低于卖出阈值时清仓，中间区间维持现状。

与聚宽原版的差异：

- 原版在开盘时用截至前一交易日的数据计算信号，本版在收盘计算、次日开盘成交；
- 原版从全市场选股，试点版使用回测标的列表（如沪深300成分股）作为股票池；
- 仓位默认 90%，给调仓卖出后的买入留出风控余量。
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, datetime as _dt
from typing import Iterable

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


def rsrs_beta_r2(highs: np.ndarray, lows: np.ndarray) -> tuple[float, float] | None:
    """最小二乘回归 ``high = alpha + beta * low``，返回 ``(beta, R²)``。"""

    x = np.asarray(lows, dtype=float)
    y = np.asarray(highs, dtype=float)
    if x.size < 5 or x.size != y.size:
        return None
    if not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)):
        return None
    x_mean = float(x.mean())
    y_mean = float(y.mean())
    var = float(((x - x_mean) ** 2).sum())
    if var < 1e-12:
        return None
    beta = float(((x - x_mean) * (y - y_mean)).sum() / var)
    alpha = y_mean - beta * x_mean
    sse = float(((y - (alpha + beta * x)) ** 2).sum())
    sst = float(((y - y_mean) ** 2).sum())
    r2 = 1.0 - sse / sst if sst > 1e-12 else 0.0
    return beta, min(1.0, max(0.0, r2))


def adaptive_thresholds(
    history: Iterable[float],
    buy_quantile: float,
    sell_quantile: float,
    min_abs: float,
    max_abs: float,
) -> tuple[float, float]:
    """按历史信号分位数生成买卖阈值，并约束绝对幅度。"""

    values = np.asarray(list(history), dtype=float)
    values = values[np.isfinite(values)]
    if values.size == 0:
        return min_abs, -min_abs
    buy = float(np.quantile(values, buy_quantile))
    sell = float(np.quantile(values, sell_quantile))
    buy = min(max(buy, min_abs), max_abs)
    sell = -min(max(-sell, min_abs), max_abs)
    return buy, sell


@register_strategy
class ValueRsrsStrategy(Strategy):
    """价值选股 + RSRS 择时。"""

    name = "value_rsrs"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.n_days = int(p.get("n_days", 18))
        self.m_days = int(p.get("m_days", 1100))
        self.buy_threshold = float(p.get("buy_threshold", 0.7))
        self.sell_threshold = float(p.get("sell_threshold", -0.7))
        self.threshold_mode = str(p.get("threshold_mode", "adaptive")).strip().lower()
        self.buy_quantile = float(p.get("buy_quantile", 0.75))
        self.sell_quantile = float(p.get("sell_quantile", 0.15))
        self.threshold_window = max(50, int(p.get("threshold_window", 1100)))
        self.min_samples = max(20, int(p.get("min_samples", 250)))
        self.min_abs_threshold = float(p.get("min_abs_threshold", 0.2))
        self.max_abs_threshold = float(p.get("max_abs_threshold", 1.5))
        self.buy_quantile = min(max(self.buy_quantile, 0.5), 0.99)
        self.sell_quantile = min(max(self.sell_quantile, 0.01), self.buy_quantile - 0.01)
        self.stock_num = int(p.get("stock_num", 10))
        # 调仓缓冲带：已持仓且排名落在前 stock_num + hold_buffer 内则继续持有，
        # 避免排名在边界反复进出导致的换手；0 表示关闭（严格按前 stock_num 调仓）
        self.hold_buffer = max(int(p.get("hold_buffer", 3)), 0)
        self.weight = float(p.get("weight", 0.9))
        self.fundamental_dir = str(p.get("fundamental_dir", "data_fundamentals_pit"))
        self._store = FundamentalStore(
            self.fundamental_dir, index_code=bare_code(self.index_symbol)
        )
        self._betas: deque[float] = deque(maxlen=self.m_days)
        self._r2s: deque[float] = deque(maxlen=self.m_days)
        self._signals: deque[float] = deque(maxlen=self.threshold_window)
        self._short_warned = False
        self._last_dt: datetime | None = None

    # ------------------------------------------------------------------ 生命周期
    def on_init(self) -> None:
        if not self._store.dates:
            logger.warning(
                "未找到指数 %s 的基本面快照，策略将无法选股",
                bare_code(self.index_symbol),
            )

    def required_history_bars(self) -> int:
        """RSRS 需要 m_days + n_days 根日线才能形成 Z-Score。"""

        return self.m_days + self.n_days + 20

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        result = self._rsrs_signal(dt)
        if result is None:
            return
        signal, buy, sell = result
        if signal > buy:
            self._rebalance(dt, bars)
        elif signal < sell:
            self._liquidate(bars)

    # ------------------------------------------------------------------ RSRS
    def _rsrs_signal(self, dt: datetime) -> tuple[float, float, float] | None:
        if self.ctx is None:
            return None
        if not self._betas:
            hist = self._index_history(dt)
            if hist is None or len(hist) < self.n_days + 2:
                return None
            self._precompute(hist)
            self._last_dt = dt
        elif self._last_dt != dt:
            hist = self.ctx.history(self.index_symbol, self.n_days)
            if len(hist) >= self.n_days:
                result = rsrs_beta_r2(
                    hist["high"].to_numpy(), hist["low"].to_numpy()
                )
                if result is not None:
                    self._betas.append(result[0])
                    self._r2s.append(result[1])
            self._last_dt = dt

        if not self._betas:
            return None
        section = np.asarray(self._betas, dtype=float)
        sigma = float(section.std())
        zscore = float((section[-1] - section.mean()) / sigma) if sigma > 1e-12 else 0.0
        signal = zscore * self._betas[-1] * self._r2s[-1]
        if self.threshold_mode == "adaptive" and len(self._signals) >= self.min_samples:
            buy, sell = adaptive_thresholds(
                self._signals,
                self.buy_quantile,
                self.sell_quantile,
                self.min_abs_threshold,
                self.max_abs_threshold,
            )
        else:
            buy, sell = self.buy_threshold, self.sell_threshold
        # 阈值只使用历史信号；当天信号在计算完阈值后再入队
        self._signals.append(signal)
        return signal, buy, sell

    def _index_history(self, dt: datetime) -> pd.DataFrame | None:
        """优先读本地缓存（可回看预热区间），失败时退回引擎已加载的行情。"""

        if self.ctx is None:
            return None
        feed = self.ctx.feed
        try:
            raw = feed.cache.load_cached(
                self.index_symbol, feed.adjust, feed.source.name
            )
        except Exception:  # noqa: BLE001 - 缓存不可用时退回回测行情
            raw = pd.DataFrame()
        if not raw.empty:
            raw = raw[pd.to_datetime(raw["datetime"]) <= pd.Timestamp(dt)]
            frame = raw.set_index("datetime").sort_index()
            self._warn_if_short(len(frame))
            return frame
        hist = self.ctx.history(self.index_symbol, self.m_days + self.n_days)
        if hist.empty:
            return None
        self._warn_if_short(len(hist))
        return hist

    def _warn_if_short(self, got: int) -> None:
        """指数历史不足完整窗口时告警一次，避免 Z-Score 静默降级。"""

        need = self.m_days + self.n_days
        if got >= need or self._short_warned:
            return
        self._short_warned = True
        logger.warning(
            "指数 %s 历史仅 %d 根（完整 Z-Score 需要 %d 根），本次按实际长度计算",
            self.index_symbol,
            got,
            need,
        )

    def _precompute(self, hist: pd.DataFrame) -> None:
        highs = hist["high"].astype(float)
        lows = hist["low"].astype(float)
        low_mean = lows.rolling(self.n_days).mean()
        high_mean = highs.rolling(self.n_days).mean()
        cov = (lows * highs).rolling(self.n_days).mean() - low_mean * high_mean
        var = (lows * lows).rolling(self.n_days).mean() - low_mean**2
        beta = cov / var
        std_low = lows.rolling(self.n_days).std(ddof=0)
        std_high = highs.rolling(self.n_days).std(ddof=0)
        r2 = (cov / (std_low * std_high)) ** 2
        frame = pd.DataFrame({"beta": beta, "r2": r2}).dropna().tail(self.m_days)
        self._betas.clear()
        self._r2s.clear()
        self._betas.extend(frame["beta"].tolist())
        self._r2s.extend(frame["r2"].tolist())

        # 预计算历史信号，供自适应阈值在回测首日即可使用（只用当日及以前的数据）
        zscore = (
            beta - beta.rolling(self.m_days).mean()
        ) / beta.rolling(self.m_days).std(ddof=0)
        signal = (zscore * beta * r2).dropna().tail(self.threshold_window)
        self._signals.clear()
        self._signals.extend(signal.tolist())

    # ------------------------------------------------------------------ 选股与调仓
    def _rebalance(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        fund = self._store.latest(dt.date())
        if fund.empty:
            return
        candidates = {
            bare_code(symbol): symbol
            for symbol in self.ctx.feed.symbols
            if self.ctx.is_tradable(symbol)
        }
        df = fund[fund.index.isin(candidates)].copy()
        df = df[(df["pb_ratio"] > 0) & (df["roa"] > 0)]
        df = df.dropna(subset=["pb_ratio", "roa"])
        if df.empty:
            return

        tradable: list[str] = []
        for code in df.index:
            bar = bars.get(candidates.get(code, ""))
            if bar is None or bar.is_limit_up or bar.is_limit_down:
                continue
            tradable.append(code)
        df = df.loc[tradable]
        if df.empty:
            return

        df["point"] = df["pb_ratio"].rank() + (1.0 / df["roa"]).rank()
        ranked = df.sort_values("point")
        picked = ranked.head(self.stock_num)
        targets = [candidates[code] for code in picked.index]
        if not targets:
            return
        keep = set(targets)
        if self.hold_buffer > 0:
            buffer_pool = set(ranked.head(self.stock_num + self.hold_buffer).index)
            for symbol, pos in self.ctx.account.positions.items():
                if pos.quantity > 0 and bare_code(symbol) in buffer_pool:
                    keep.add(symbol)

        # 先卖出不在目标池的持仓
        for symbol, pos in list(self.ctx.account.positions.items()):
            if pos.quantity <= 0 or symbol in keep:
                continue
            bar = bars.get(symbol)
            if bar is None or bar.is_limit_up:
                continue
            if pos.available > 0:
                self.ctx.sell(symbol, pos.available)

        # 再按等权目标买入（保留的缓冲持仓一并计入权重，避免超配）
        target_value = self.ctx.total_value * self.weight / max(1, len(keep))
        for symbol in sorted(keep):
            bar = bars.get(symbol)
            if bar is None or bar.close <= 0:
                continue
            target_qty = int(target_value / bar.close // 100 * 100)
            pos = self.ctx.position(symbol)
            delta = target_qty - pos.quantity
            if delta >= 100:
                self.ctx.buy(symbol, delta)

    def _liquidate(self, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        for symbol, pos in list(self.ctx.account.positions.items()):
            if pos.quantity <= 0 or symbol == self.index_symbol:
                continue
            bar = bars.get(symbol)
            if bar is None or bar.is_limit_down:
                continue
            if pos.available > 0:
                self.ctx.sell(symbol, pos.available)

    # ------------------------------------------------------------------ 独立选股
    def select_targets_via_history(self, feed, end_date, holdings=None):
        dt_ref = _dt.combine(end_date, _dt.min.time()) if isinstance(end_date, _dt) else _dt.combine(end_date, _dt.min.time())
        holdings_set = set(holdings or {})
        rationale_parts = []

        # 1. 算 RSRS 信号
        # 需要 m_days + n_days 根 K 线来生成 m_days 个 beta
        high_window = feed.field_window(self.index_symbol, dt_ref, "high", self.m_days + self.n_days + 1)
        low_window = feed.field_window(self.index_symbol, dt_ref, "low", self.m_days + self.n_days + 1)
        if high_window is None or low_window is None or len(high_window) < self.n_days + 2:
            rationale_parts.append(f"RSRS high/low 数据不足 (需要 {self.m_days + self.n_days + 1} 根)")
            return {
                "targets": list(holdings_set), "sell": [], "buy": [],
                "market_ok": False, "rationale": "；".join(rationale_parts),
                "scores": {}, "mode": "maintain", "rsrs_signal": None,
            }

        betas = []
        r2s = []
        for i in range(len(high_window) - self.n_days):
            result = rsrs_beta_r2(high_window[i:i + self.n_days], low_window[i:i + self.n_days])
            if result is not None:
                betas.append(result[0])
                r2s.append(result[1])
        if len(betas) < self.min_samples:
            rationale_parts.append(f"RSRS beta 样本不足 ({len(betas)}/{self.min_samples})")
            return {
                "targets": list(holdings_set), "sell": [], "buy": [],
                "market_ok": False, "rationale": "；".join(rationale_parts),
                "scores": {}, "mode": "maintain", "rsrs_signal": None,
            }

        betas_arr = np.asarray(betas[-self.m_days:], dtype=float)
        sigma = float(betas_arr.std())
        zscore = float((betas_arr[-1] - betas_arr.mean()) / sigma) if sigma > 1e-12 else 0.0
        signal = zscore * betas_arr[-1] * (r2s[-1] if r2s else 0.5)

        # 2. 算 threshold
        if self.threshold_mode == "adaptive":
            signals_hist = []
            # 用 betas + r2s 算历史 signal 值，和 on_bar 的 _precompute 保持一致：
            # signal = zscore * beta * R²（漏 R² 会让阈值分布偏窄，mode 判断可能错）
            for i in range(len(betas) - self.min_samples + 1):
                b = betas[i:i + self.m_days]
                r = r2s[i:i + self.m_days]
                if len(b) >= self.min_samples:
                    arr = np.asarray(b, dtype=float)
                    r_arr = np.asarray(r, dtype=float)
                    if arr.std() > 1e-12:
                        z = (arr[-1] - arr.mean()) / arr.std()
                        s = float(z * arr[-1] * r_arr[-1])
                    else:
                        s = 0.0
                    signals_hist.append(s)
            buy_thr, sell_thr = adaptive_thresholds(
                signals_hist, self.buy_quantile, self.sell_quantile,
                self.min_abs_threshold, self.max_abs_threshold,
            )
        else:
            buy_thr = self.buy_threshold
            sell_thr = self.sell_threshold

        rationale_parts.append(
            f"RSRS signal={signal:+.3f}, buy_thr={buy_thr:.2f}, sell_thr={sell_thr:.2f}"
        )

        # 3. 判断模式
        if signal > buy_thr:
            mode = "buy"
            rationale_parts.append("RSRS 超买区间 → 选股建仓")
        elif signal < sell_thr:
            mode = "sell"
            rationale_parts.append("RSRS 超卖区间 → 清仓")
        else:
            mode = "maintain"
            rationale_parts.append("RSRS 中性区间 → 维持")

        if mode == "sell":
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": False, "rationale": "；".join(rationale_parts),
                "scores": {}, "mode": "sell", "rsrs_signal": signal,
            }

        if mode == "maintain":
            return {
                "targets": list(holdings_set), "sell": [], "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts),
                "scores": {}, "mode": "maintain", "rsrs_signal": signal,
            }

        # 4. buy 模式：价值选股
        fund = self._store.latest(dt_ref.date())
        if fund.empty:
            rationale_parts.append("无基本面快照，维持现有持仓")
            return {
                "targets": list(holdings_set), "sell": [], "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts),
                "scores": {}, "mode": "maintain", "rsrs_signal": signal,
            }

        candidates = {bare_code(sym): sym for sym in feed.symbols}
        df = fund[fund.index.isin(candidates)].copy()
        df = df[(df["pb_ratio"] > 0) & (df["roa"] > 0)]
        df = df.dropna(subset=["pb_ratio", "roa"])
        if df.empty:
            rationale_parts.append("基本面过滤后为空")
            return {
                "targets": list(holdings_set), "sell": [], "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts),
                "scores": {}, "mode": "maintain", "rsrs_signal": signal,
            }

        df["point"] = df["pb_ratio"].rank() + (1.0 / df["roa"]).rank()
        ranked = df.sort_values("point")
        picked = ranked.head(self.stock_num)
        base_targets = set(candidates[code] for code in picked.index if code in candidates)

        # hold_buffer
        keep = set(base_targets)
        if self.hold_buffer > 0 and holdings_set:
            buffer_pool = set(ranked.head(self.stock_num + self.hold_buffer).index)
            for code in buffer_pool:
                sym = candidates.get(code)
                if sym is not None and sym in holdings_set:
                    keep.add(sym)

        sell = [s for s in holdings_set if s not in keep]
        buy = [s for s in keep if s not in holdings_set]

        rationale_parts.append(
            f"价值选股 top={self.stock_num}, hold_buffer={self.hold_buffer}, "
            f"最终 keep={len(keep)} 只"
        )
        return {
            "targets": list(keep), "sell": sell, "buy": buy,
            "market_ok": True, "rationale": "；".join(rationale_parts),
            "scores": {candidates[code]: float(df.loc[code, "point"]) for code in picked.index if code in candidates},
            "mode": "buy", "rsrs_signal": signal,
        }
