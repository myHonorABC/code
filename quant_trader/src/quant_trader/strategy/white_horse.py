"""白马攻防 · 动量增强策略（移植自聚宽版本）。

核心流程（每月首个交易日收盘执行，次日开盘由引擎撮合）：

1. 市场温度：沪深300 近 220 日区间位置 + MA100/MA200，决定持仓数量与动量上限；
2. 基本面筛选：PB、ROA/PB、现金流质量、增长率按温度取不同分位；
3. 动量过滤：25 日加权对数回归，剔除 R² 过低、动量过弱与过热的标的；
4. 等权调仓：卖出不在目标池的持仓（涨停锁仓），买入动量得分靠前的标的。

与聚宽原版的差异（均为修复项）：

- 动量得分参与买入排序，基本面只做筛选；
- ``momentum_cap`` 真正生效（多头 15% / 空头 10.5%）；
- 加权 R² 的权重在分子分母保持一致；
- 现金流质量使用“每股经营现金流 / 每股收益”，而非经营现金流入小计。
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


def weighted_momentum(closes: np.ndarray) -> tuple[float, float, float] | None:
    """对收盘价序列做加权对数线性回归。

    越靠近当前的数据权重越大（1 → 2 线性递增，回归权重为权重平方）。
    返回 ``(年化收益, R², 综合得分)``；数据不足或非法时返回 ``None``。
    """

    values = np.asarray(closes, dtype=float)
    if values.size < 5 or not np.all(np.isfinite(values)) or np.any(values <= 0):
        return None

    y = np.log(values)
    n = y.size
    x = np.arange(n, dtype=float)
    weights = np.linspace(1.0, 2.0, n)
    w = weights**2

    sum_w = w.sum()
    sum_xw = (x * w).sum()
    sum_x2w = (x * x * w).sum()
    det = sum_w * sum_x2w - sum_xw**2
    if abs(det) < 1e-12:
        return None

    sum_yw = (w * y).sum()
    sum_xyw = (w * x * y).sum()
    slope = (sum_w * sum_xyw - sum_xw * sum_yw) / det
    intercept = (sum_x2w * sum_yw - sum_xw * sum_xyw) / det

    y_pred = slope * x + intercept
    y_mean = (w * y).sum() / sum_w
    sse = float((w * (y - y_pred) ** 2).sum())
    sst = float((w * (y - y_mean) ** 2).sum())
    r_sq = 1.0 - sse / sst if sst > 1e-10 else 0.0

    ann_ret = float(np.exp(242.0 * slope) - 1.0)
    return ann_ret, r_sq, ann_ret * r_sq


def _is_excluded_board(code: str) -> bool:
    """剔除科创板（68）与北交所（4/8）标的。"""

    return code.startswith(("68", "8", "4"))


@register_strategy
class WhiteHorseStrategy(Strategy):
    """白马攻防 · 动量增强。"""

    name = "white_horse"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.index_code = bare_code(self.index_symbol)
        self.num_stock_bull = int(p.get("num_stock_bull", 8))
        self.num_stock_bear = int(p.get("num_stock_bear", 4))
        self.pool_depth = int(p.get("pool_depth", 50))
        self.momentum_days = int(p.get("momentum_days", 40))
        self.momentum_cap = float(p.get("momentum_cap", 0.15))
        self.momentum_cap_bear = float(p.get("momentum_cap_bear", 0.105))
        self.min_r_sq = float(p.get("min_r_sq", 0.4))
        self.drop_low = float(p.get("drop_low", 0.30))
        self.drop_high = float(p.get("drop_high", 0.05))
        self.temperature_window = int(p.get("temperature_window", 220))
        self.ma_short = int(p.get("ma_short", 100))
        self.ma_long = int(p.get("ma_long", 200))
        self.cold_threshold = float(p.get("cold_threshold", 0.20))
        self.hot_threshold_bull = float(p.get("hot_threshold_bull", 0.50))
        self.hot_threshold_bear = float(p.get("hot_threshold_bear", 0.90))
        raw = p.get("exclude_board", True)
        self.exclude_board = str(raw).strip().lower() not in (
            "false",
            "0",
            "no",
            "off",
            "",
        )

        self._store = FundamentalStore(
            str(p.get("fundamental_dir", "data_fundamentals_pit")),
            index_code=self.index_code,
        )
        self._last_month: tuple[int, int] | None = None
        self.temperature = "warm"
        self.num_stock = self.num_stock_bull
        # 指数历史缓存：回测初期行情不足 ma_long 时用于补齐温度计算
        self._index_cache: pd.DataFrame | None = None

    # ------------------------------------------------------------------ 生命周期
    def on_init(self) -> None:
        if not self._store.dates:
            logger.warning(
                "未找到指数 %s 的基本面快照，回测将无法选股；"
                "请先运行 scripts/fetch_fundamentals.py",
                self.index_code,
            )

    def required_history_bars(self) -> int:
        """指数温度需要 temperature_window 根日线。"""

        return self.temperature_window + 10

    def on_bar(self, dt, bars: dict[str, Bar]) -> None:
        month_key = (dt.year, dt.month)
        if month_key == self._last_month:
            return
        self._last_month = month_key

        self._update_temperature()
        targets = self._select(dt, bars)
        logger.info(
            "月度调仓 %s | 温度=%s | 持仓目标=%d | 选股池=%d",
            dt.date(),
            self.temperature,
            self.num_stock,
            len(targets),
        )
        self._rebalance(targets, bars)

    # ------------------------------------------------------------------ 市场温度
    def _update_temperature(self) -> None:
        if self.ctx is None:
            return
        hist = self.ctx.history(self.index_symbol, self.temperature_window)
        if len(hist) < self.ma_long:
            hist = self._cached_index_history()
        if len(hist) < self.ma_long:
            logger.warning(
                "指数 %s 历史不足（%d/%d），沿用默认温度参数",
                self.index_symbol,
                len(hist),
                self.ma_long,
            )
            self.temperature = "warm"
            self.num_stock = self.num_stock_bull
            self.momentum_cap = float(self.params.get("momentum_cap", 0.15))
            return

        close = hist["close"].to_numpy(dtype=float)
        window = close[-self.temperature_window :]
        low, high = float(window.min()), float(window.max())
        height = (float(window[-5:].mean()) - low) / (high - low) if high > low else 0.5

        bull = close[-self.ma_short :].mean() > close[-self.ma_long :].mean()
        self.num_stock = self.num_stock_bull if bull else self.num_stock_bear
        self.momentum_cap = self.momentum_cap if bull else self.momentum_cap_bear
        hot_threshold = self.hot_threshold_bull if bull else self.hot_threshold_bear

        if height < self.cold_threshold:
            self.temperature = "cold"
        elif height > hot_threshold:
            self.temperature = "hot"
        else:
            self.temperature = "warm"

    def _cached_index_history(self) -> pd.DataFrame:
        """从本地行情缓存补齐指数历史，避免回测初期温度参数退化。"""

        if self.ctx is None:
            return pd.DataFrame()
        if self._index_cache is None:
            feed = self.ctx.feed
            try:
                self._index_cache = feed.cache.load_cached(
                    self.index_symbol,
                    adjust=feed.adjust,
                    source=feed.source.name,
                )
            except Exception as exc:  # noqa: BLE001 - 缓存缺失时退回默认温度
                logger.warning("读取指数 %s 缓存失败: %s", self.index_symbol, exc)
                self._index_cache = pd.DataFrame()
        frame = self._index_cache
        if frame is None or frame.empty:
            return pd.DataFrame()
        current = self.ctx.current_dt
        if current is not None:
            frame = frame[frame["datetime"] <= current]
        return frame.tail(self.temperature_window)

    # ------------------------------------------------------------------ 选股
    def _select(self, dt, bars: dict[str, Bar]) -> list[str]:
        if self.ctx is None:
            return []
        fund = self._store.latest(dt.date())
        if fund.empty:
            logger.warning("日期 %s 没有可用的基本面快照，本月不调仓", dt.date())
            return []

        candidates = {
            bare_code(sym): sym
            for sym in self.ctx.feed.symbols
            if sym != self.index_symbol
            and (not self.exclude_board or not _is_excluded_board(bare_code(sym)))
        }
        df = fund[fund.index.isin(candidates)].copy()
        df = df[(df["pb_ratio"] > 0) & (df["net_profit"] > 0)]
        df = df.dropna(subset=["pb_ratio", "roa", "inc_return", "profit_yoy", "cash_flow_ratio"])
        if df.empty:
            return []

        # 剔除当日停牌（无 K 线）与涨跌停的标的
        tradable: list[str] = []
        for code in df.index:
            bar = bars.get(candidates.get(code, ""))
            if bar is None or bar.is_limit_up or bar.is_limit_down:
                continue
            tradable.append(code)
        df = df.loc[tradable]
        if df.empty:
            return []

        df["roa_pb_ratio"] = df["roa"] / df["pb_ratio"]
        if self.temperature == "cold":
            pb_q = df["pb_ratio"].quantile(0.30)
            cash_q = df["cash_flow_ratio"].quantile(0.70)
            growth_q = df["profit_yoy"].quantile(0.10)
            picked = df[
                (df["pb_ratio"] < pb_q)
                & (df["cash_flow_ratio"] > cash_q)
                & (df["profit_yoy"] > growth_q)
            ].sort_values("roa_pb_ratio", ascending=False)
        elif self.temperature == "warm":
            pb_q = df["pb_ratio"].quantile(0.40)
            cash_q = df["cash_flow_ratio"].quantile(0.50)
            growth_q = df["profit_yoy"].quantile(0.50)
            picked = df[
                (df["pb_ratio"] < pb_q)
                & (df["cash_flow_ratio"] > cash_q)
                & (df["profit_yoy"] > growth_q)
            ].sort_values("roa_pb_ratio", ascending=False)
        else:  # hot
            pb_q = df["pb_ratio"].quantile(0.60)
            growth_q = df["profit_yoy"].quantile(0.80)
            revenue_q = df["inc_return"].quantile(0.70)
            picked = df[
                (df["pb_ratio"] > pb_q)
                & (df["profit_yoy"] > growth_q)
                & (df["inc_return"] > revenue_q)
            ].sort_values("roa", ascending=False)

        pool = [candidates[code] for code in picked.head(self.pool_depth).index]
        return self._momentum_rank(pool)

    def _momentum_rank(self, pool: list[str]) -> list[str]:
        if self.ctx is None or not pool:
            return []

        rows: list[tuple[str, float, float]] = []
        for symbol in pool:
            hist = self.ctx.history(symbol, self.momentum_days)
            if len(hist) < self.momentum_days:
                continue
            result = weighted_momentum(hist["close"].to_numpy(dtype=float))
            if result is None:
                continue
            ann_ret, r_sq, score = result
            if r_sq < self.min_r_sq or ann_ret > self.momentum_cap:
                continue
            rows.append((symbol, score, ann_ret))

        if not rows:
            return []
        if len(rows) < 5:
            return [item[0] for item in sorted(rows, key=lambda r: r[1], reverse=True)]

        scores = np.array([item[1] for item in rows], dtype=float)
        low = np.quantile(scores, self.drop_low)
        high = np.quantile(scores, 1.0 - self.drop_high)
        kept = [row for row in rows if low <= row[1] <= high]
        return [item[0] for item in sorted(kept, key=lambda r: r[1], reverse=True)]

    # ------------------------------------------------------------------ 调仓
    def _rebalance(self, targets: list[str], bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        targets = [symbol for symbol in targets if symbol in bars]
        target_count = min(self.num_stock, len(targets))
        keep = set(targets[:target_count])

        # 先卖：不在目标池且未涨停的持仓
        held = [
            symbol
            for symbol, pos in self.ctx.account.positions.items()
            if pos.quantity > 0 and symbol != self.index_symbol
        ]
        for symbol in held:
            if symbol in keep:
                continue
            bar = bars.get(symbol)
            if bar is None or bar.is_limit_up:
                continue
            pos = self.ctx.position(symbol)
            if pos.available > 0:
                self.ctx.sell(symbol, pos.available)

        if target_count == 0:
            return

        target_value = self.ctx.total_value / target_count
        for symbol in targets[:target_count]:
            bar = bars[symbol]
            pos = self.ctx.position(symbol)
            diff = target_value - pos.quantity * bar.close
            quantity = int(diff / bar.close / 100) * 100
            if quantity >= 100:
                self.ctx.buy(symbol, quantity)
