"""多因子指数增强。

在指数成分股内按月做横截面打分，选出综合得分最高的 ``num_stocks`` 只等权持有：

- 价值：PB 越低越好；
- 质量：ROA、现金流质量越高越好；
- 成长：营收同比、净利润同比越高越好；
- 动量：近 ``momentum_days`` 日收益越高越好；
- 低波：近 ``vol_days`` 日波动越低越好；
- 盈利加速度（可选）：本期 ``profit_yoy`` 减上一期 ``profit_yoy``，越高越好；
- 振幅（可选）：近 ``AMPLITUDE_DAYS`` 日 ``(high-low)/close`` 均值，越低越好。

各因子先做横截面百分位排名，再按权重加权。仅保留净利润为正、PB 有效的股票；
可选指数均线过滤用于控制系统性风险。信号当日收盘计算，订单次日开盘撮合。
可选行业宽度择时（``industry_filter``）默认关闭：开启后还要求申万一级行业指数中
「过去 ``industry_days`` 日收益 > 0」的行业占比不低于 ``industry_breadth_min``。
可选的盈利加速度 / 振幅权重默认 0.0（关闭），关闭时打分与引入前者完全一致。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, datetime as _dt
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)

#: 振幅因子回看窗口（交易日）
AMPLITUDE_DAYS = 20

#: 行业宽度指标要求的最少有效行业数，不足时视为无数据（不参与择时判定）
MIN_INDUSTRY_COUNT = 10


def _parse_dt(ref):
    if isinstance(ref, _dt):
        return ref
    return _dt.combine(ref, _dt.min.time())


def _mean_amplitude(feed, symbol: str, dt, days: int = AMPLITUDE_DAYS) -> float | None:
    """最近 ``days`` 个交易日的平均振幅 ``(high-low)/close``；数据不足返回 ``None``。"""

    if feed is None or dt is None or days <= 0:
        return None
    hist = feed.get_history(symbol, dt, days)
    if hist is None or len(hist) < days:
        return None
    if not {"high", "low", "close"}.issubset(hist.columns):
        return None
    high = hist["high"].to_numpy(dtype=float)
    low = hist["low"].to_numpy(dtype=float)
    close = hist["close"].to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratios = np.where(close > 0, (high - low) / close, np.nan)
    valid = np.isfinite(ratios)
    if not valid.any():
        return None
    return float(ratios[valid].mean())


@lru_cache(maxsize=16)
def industry_breadth_series(directory: str, days: int) -> pd.Series:
    """申万一级行业指数「过去 ``days`` 日收益 > 0」的行业占比，按日期索引。

    读入 ``directory`` 下全部行业指数 parquet 的 ``datetime`` / ``close``，拼成
    收盘价宽表（行=日期升序去重，列=行业代码）后按 ``days`` 日动量统计正收益
    行业占比。有效行业数不足 ``MIN_INDUSTRY_COUNT`` 的日期直接剔除，样本过少时
    返回空 ``Series``。

    Note:
        结果按「目录 + 天数」缓存在进程内，行业数据文件新增/更新后需调用
        ``industry_breadth_series.cache_clear()`` 才能重新读盘。
    """

    empty = pd.Series(dtype="float64")
    if days <= 0:
        return empty
    closes: dict[str, pd.Series] = {}
    for path in sorted(Path(directory).glob("*.parquet")):
        try:
            frame = pd.read_parquet(path, columns=["datetime", "close"])
        except (OSError, ValueError, KeyError):
            continue
        if frame.empty:
            continue
        series = pd.Series(
            frame["close"].to_numpy(dtype=float), index=pd.to_datetime(frame["datetime"])
        )
        # 同一日期重复行保留最后一条，再按日期升序排列
        closes[path.stem] = series[~series.index.duplicated(keep="last")].sort_index()
    if len(closes) < MIN_INDUSTRY_COUNT:
        return empty
    wide = pd.DataFrame(closes).sort_index()
    mom = wide / wide.shift(days) - 1.0
    valid = mom.notna().sum(axis=1)
    # 全行业都还没有 ``days`` 日历史时 valid 为 0，用 where 避免除零得到 inf
    breadth = (mom > 0).sum(axis=1) / valid.where(valid > 0)
    return breadth[valid >= MIN_INDUSTRY_COUNT].astype(float)


def industry_breadth(directory: str, days: int, dt) -> float | None:
    """信号日 ``dt`` 的行业动量宽度（PIT）：取不晚于该日的最后一个交易日。

    Args:
        directory: 行业指数 parquet 目录。
        days: 动量回看天数。
        dt: 信号日（``datetime.date`` 或 ``datetime``）。

    Returns:
        正收益行业占比；``dt`` 之前无数据、有效行业不足 ``MIN_INDUSTRY_COUNT``
        或宽度尚未成形时返回 ``None``。只使用 ``dt`` 当日及之前的数据，不用未来数据。
    """

    if dt is None:
        return None
    series = industry_breadth_series(str(directory), int(days))
    if series.empty:
        return None
    # 严格右界：取「不晚于 dt」的最后一个交易日，避免用到 dt 之后的数据
    position = int(series.index.searchsorted(pd.Timestamp(dt), side="right")) - 1
    if position < 0:
        return None
    value = series.iloc[position]
    return None if pd.isna(value) else float(value)


@register_strategy
class MultiFactorStrategy(Strategy):
    """多因子指数增强。"""

    name = "multi_factor"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.index_code = bare_code(self.index_symbol)
        self.num_stocks = max(int(p.get("num_stocks", 10)), 1)
        self.rebalance_days = max(int(p.get("rebalance_days", 20)), 1)
        self.momentum_days = int(p.get("momentum_days", 60))
        self.momentum_skip = max(int(p.get("momentum_skip", 0)), 0)
        self.vol_days = int(p.get("vol_days", 60))
        self.w_value = float(p.get("w_value", 0.15))
        self.w_quality = float(p.get("w_quality", 0.30))
        self.w_growth = float(p.get("w_growth", 0.15))
        self.w_momentum = float(p.get("w_momentum", 0.35))
        self.w_lowvol = float(p.get("w_lowvol", 0.10))
        # 新增因子默认权重 0.0（关闭）：不改配置时与引入前的结果逐位一致
        self.w_earnings_accel = float(p.get("w_earnings_accel", 0.0))
        self.w_amplitude = float(p.get("w_amplitude", 0.0))
        self.weight = float(p.get("weight", 0.95))
        self.ma_days = int(p.get("ma_days", 200))
        raw_filter = p.get("use_market_filter", "true")
        self.use_market_filter = str(raw_filter).strip().lower() not in ("false", "0", "no")
        # 行业宽度择时：默认关闭；关闭时不读行业指数目录，择时结果与引入前逐位一致
        self.industry_filter = str(p.get("industry_filter", "false")).strip().lower() in (
            "true",
            "1",
            "yes",
        )
        self.industry_days = int(p.get("industry_days", 20))
        self.industry_breadth_min = float(p.get("industry_breadth_min", 0.5))
        self.industry_dir = str(p.get("industry_dir", "data_cache/industry_index"))
        # 多因子按基本面打分选股，行业分散可明显降低集中度风险，本策略缺省开启 cap2
        self.max_per_industry = max(int(p.get("max_per_industry", 2)), 0)
        self._store = FundamentalStore(
            str(p.get("fundamental_dir", "data_fundamentals_pit")),
            index_code=self.index_code,
        )
        self._counter = 0
        self._warned_mismatch = False
        # 符号 → 6 位代码的惰性缓存（标的池会随成分调整变化，不能缓存整个池子）
        self._codes: dict[str, str] = {}

    def on_init(self) -> None:
        # 同一策略实例可能被多个相位复用，开跑前清空净值与仓位状态
        self.reset_risk_controls()
        if not self._store.dates:
            logger.warning(
                "未找到指数 %s 的基本面快照，策略将无法选股；"
                "请先运行 scripts/fetch_fundamentals.py",
                self.index_code,
            )

    # ------------------------------------------------------------------ 主循环
    def required_history_bars(self) -> int:
        """动量 / 波动 / 振幅 / 均线 / 流动性几组窗口里最长的那个。"""

        amplitude = AMPLITUDE_DAYS if self.w_amplitude > 0 else 0
        return max(
            self.momentum_days, self.vol_days, self.ma_days, self.liquidity_days, amplitude
        ) + 10

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._track_equity()
        self._counter += 1
        if self._counter < self.rebalance_days:
            return
        self._counter = 0

        targets: list[str] = []
        if self._market_ok():
            targets = self._select(dt, bars)
        logger.info(
            "多因子调仓 %s | 目标 %d 只 | 目标仓位 %.2f",
            dt.date(),
            len(targets),
            self._effective_weight(),
        )
        self._rebalance(targets, bars)

    def _market_ok(self) -> bool:
        if self.ctx is None:
            return True
        if self.use_market_filter:
            close = self.ctx.closes(self.index_symbol, self.ma_days + 1)
            if close is None:
                hist = self.ctx.history(self.index_symbol, self.ma_days + 1)
                close = None if hist.empty else hist["close"].to_numpy(dtype=float)
            if not self._index_trend_ok(close):
                return False
        # 行业宽度条件默认关闭：关闭时不做任何额外取数，行为与引入前一致
        return self._breadth_ok(self.ctx.current_dt)

    def _index_trend_ok(self, closes) -> bool:
        """指数收盘价在 ``ma_days`` 日均线之上；历史不足时按放行处理（沿用原口径）。"""

        if closes is None:
            return True
        values = np.asarray(closes, dtype=float)
        if values.size < self.ma_days:
            return True
        return bool(values[-1] > values[-self.ma_days :].mean())

    def _breadth(self, dt) -> float | None:
        """信号日的行业动量宽度（PIT）；未开启宽度条件或数据不足返回 ``None``。"""

        if not self.industry_filter:
            return None
        day = dt.date() if isinstance(dt, datetime) else dt
        return industry_breadth(self.industry_dir, self.industry_days, day)

    def _breadth_ok(self, dt) -> bool:
        """行业宽度达标才允许开新仓：宽度数据缺失时保守不放行（宁可不做）。"""

        if not self.industry_filter:
            return True
        breadth = self._breadth(dt)
        if breadth is None:
            logger.info(
                "多因子宽度条件 %s | 行业宽度数据缺失（有效行业不足 %d），按不通过处理",
                dt,
                MIN_INDUSTRY_COUNT,
            )
            return False
        logger.debug(
            "多因子宽度条件 %s | breadth=%.2f threshold=%.2f",
            dt,
            breadth,
            self.industry_breadth_min,
        )
        return breadth >= self.industry_breadth_min

    # ------------------------------------------------------------------ 选股
    def _select(self, dt: datetime, bars: dict[str, Bar]) -> list[str]:
        if self.ctx is None:
            return []
        fund = self._store.latest(dt.date())
        if fund.empty:
            logger.warning("日期 %s 没有可用的基本面快照，本月不调仓", dt.date())
            return []

        candidates: dict[str, str] = {}
        for symbol in self.ctx.feed.symbols:
            if not self.ctx.is_tradable(symbol):
                continue
            code = self._codes.get(symbol)
            if code is None:
                code = bare_code(symbol)
                self._codes[symbol] = code
            candidates[code] = symbol
        df = fund[fund.index.isin(candidates)].copy()
        if df.empty:
            if not self._warned_mismatch:
                logger.warning(
                    "标的池与指数 %s 的基本面快照无交集（标的 %d 个），"
                    "请检查 index_symbol 与标的池是否匹配",
                    self.index_code,
                    len(candidates),
                )
                self._warned_mismatch = True
            return []
        df = df[(df["pb_ratio"] > 0) & (df["net_profit"] > 0)]
        df = df.dropna(subset=["pb_ratio", "roa", "profit_yoy", "inc_return", "cash_flow_ratio"])
        if df.empty:
            return []

        rows: list[dict] = []
        for code in df.index:
            symbol = candidates.get(code)
            if symbol is None or symbol not in bars:
                continue
            factors = self._price_factors(symbol)
            if factors is None:
                continue
            if not self._liquid_enough(symbol):
                continue
            momentum, volatility, amplitude = factors
            row = {"code": code, "momentum": momentum, "volatility": volatility}
            if amplitude is not None:
                row["amplitude"] = amplitude
            rows.append(row)
        if not rows:
            return []

        price = pd.DataFrame(rows).set_index("code")
        if self.w_earnings_accel > 0:
            # 放在价格因子之后算，避免为已被跳过的股票白做一次基本面差分
            df = self._with_earnings_accel(df, dt.date())
        scores = self._score(df.loc[price.index], price)
        ordered = scores.sort_values(ascending=False)
        if self.industry_penalty > 0:
            # 软惩罚模式：不截断候选，只把挤在同一行业的标的往后排
            scored = [(candidates[code], float(value)) for code, value in ordered.items()]
            return self._rank_with_industry_penalty(scored, self.num_stocks)
        ranked = [candidates[code] for code in ordered.index]
        return self._apply_industry_cap(ranked)[: self.num_stocks]

    def _price_factors(self, symbol: str) -> tuple[float, float, float | None] | None:
        """动量 / 波动 / 振幅；任一必备窗口不足返回 ``None``（该股票本期跳过）。

        振幅权重为 0 时不取振幅（第三个元素为 ``None``），既省一次历史切片，
        也保证关闭状态下与引入该因子之前的行为完全一致。
        """

        ctx = self.ctx
        if ctx is None:
            return None
        window = max(self.momentum_days + self.momentum_skip, self.vol_days) + 1
        close = ctx.closes(symbol, window)
        if close is None:
            hist = ctx.history(symbol, window)
            if len(hist) < window:
                return None
            close = hist["close"].to_numpy(dtype=float)
        if close.size < window:
            return None
        end = close[-1 - self.momentum_skip]
        base = close[-1 - self.momentum_skip - self.momentum_days]
        if base <= 0:
            return None
        momentum = float(end / base - 1.0)
        recent = close[-self.vol_days - 1 :]
        returns = np.diff(recent) / recent[:-1]
        volatility = float(np.std(returns)) if returns.size else 0.0
        amplitude: float | None = None
        if self.w_amplitude > 0:
            amplitude = _mean_amplitude(ctx.feed, symbol, ctx.current_dt, AMPLITUDE_DAYS)
            if amplitude is None:
                # 振幅窗口不足：与其它窗口不足一致，本期跳过该股票
                return None
        return momentum, volatility, amplitude

    def _with_earnings_accel(self, fund: pd.DataFrame, day: date) -> pd.DataFrame:
        """补一列 ``earnings_accel``：本期 ``profit_yoy`` 减上一期 ``profit_yoy``（PIT）。

        上一期取同一股票在 ``day`` 时点已公告的上一个报告期；缺上一期或取值非数值时
        该列记为 NaN。``_score`` 把它按中性百分位处理，不会因为缺这一项就丢掉整只股票。
        """

        previous = self._store.previous(day)
        if previous.empty or "profit_yoy" not in previous.columns:
            fund["earnings_accel"] = np.nan
            return fund
        fund["earnings_accel"] = fund["profit_yoy"] - previous["profit_yoy"].reindex(
            fund.index
        )
        return fund

    def _score(self, fund: pd.DataFrame, price: pd.DataFrame) -> pd.Series:
        def pct(series: pd.Series) -> pd.Series:
            return series.rank(pct=True)

        # 新因子权重为 0（或列缺失）时不参与打分也不计入权重和，关闭状态下与历史一致
        w_accel = self.w_earnings_accel if "earnings_accel" in fund.columns else 0.0
        w_amp = self.w_amplitude if "amplitude" in price.columns else 0.0

        total = (
            self.w_value
            + self.w_quality
            + self.w_growth
            + self.w_momentum
            + self.w_lowvol
            + w_accel
            + w_amp
        )
        if total <= 0:
            total = 1.0
        score = (
            self.w_value * (1.0 - pct(fund["pb_ratio"]))
            + self.w_quality
            * 0.5
            * (pct(fund["roa"]) + pct(fund["cash_flow_ratio"]))
            + self.w_growth
            * 0.5
            * (pct(fund["profit_yoy"]) + pct(fund["inc_return"]))
            + self.w_momentum * pct(price["momentum"])
            + self.w_lowvol * (1.0 - pct(price["volatility"]))
        )
        if w_accel:
            # 缺上一期时为 NaN：rank 自然忽略它，这里补中性 0.5 让该股仍可排序
            score = score + w_accel * pct(fund["earnings_accel"]).fillna(0.5)
        if w_amp:
            score = score + w_amp * (1.0 - pct(price["amplitude"]))
        return score / total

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
            elif self.vol_target > 0 and delta < 0 and not bar.is_limit_down:
                # 波动率目标降仓时按目标市值卖出超配部分；单只偏离不足死区则不动，
                # 否则每期都把上涨的股票 trim 回去，换手翻倍且系统性削弱动量
                if -delta < self.trim_tolerance * per_value:
                    continue
                trim = min(int(-delta / bar.close // 100 * 100), pos.available)
                if trim >= 100:
                    self.ctx.sell(symbol, trim)

    # ------------------------------------------------------------------ 独立选股
    def select_targets_via_history(self, feed, end_date, holdings=None):
        dt_ref = _parse_dt(end_date)
        # 大盘风控
        market_ok = True
        rationale_parts = []
        if self.use_market_filter:
            idx_closes = feed.close_window(self.index_symbol, dt_ref, self.ma_days + 1)
            if idx_closes is not None and len(idx_closes) >= self.ma_days:
                ma_val = idx_closes[-self.ma_days :].mean()
                # 均线判定与回测内共用 _index_trend_ok，避免两条路径口径漂移
                market_ok = self._index_trend_ok(idx_closes)
                deviation = (idx_closes[-1] / ma_val - 1) * 100
                status = "通过" if market_ok else "清仓"
                rationale_parts.append(
                    f"沪深300 close={idx_closes[-1]:.0f} > MA{self.ma_days}={ma_val:.0f} "
                    f"({deviation:+.1f}%) — 风控{status}"
                )

        # 行业宽度择时（默认关闭）：判定复用 _breadth_ok，保证与回测内一致
        if market_ok and self.industry_filter:
            breadth = self._breadth(dt_ref)
            market_ok = self._breadth_ok(dt_ref)
            if breadth is None:
                rationale_parts.append("行业宽度数据缺失（有效行业不足）— 宽度风控清仓")
            else:
                status = "通过" if market_ok else "清仓"
                rationale_parts.append(
                    f"行业宽度 breadth={breadth:.2f} vs 阈值{self.industry_breadth_min:.2f} "
                    f"（{self.industry_days} 日动量）— 宽度风控{status}"
                )

        holdings_set = set(holdings or {})

        if not market_ok:
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": False, "rationale": "；".join(rationale_parts), "scores": {},
            }

        # 拿基本面快照
        fund = self._store.latest(dt_ref.date())
        if fund.empty:
            rationale_parts.append("无可用基本面快照")
            return {
                "targets": [], "sell": [], "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        # 候选集（指数成分）
        code_map = {bare_code(sym): sym for sym in feed.symbols}
        candidates = {code_map.get(c, sym): c for c, sym in code_map.items()}
        df = fund[fund.index.isin(candidates)].copy()
        if df.empty:
            rationale_parts.append("标的池与基本面无交集")
            return {
                "targets": [], "sell": [], "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        df = df[(df["pb_ratio"] > 0) & (df["net_profit"] > 0)]
        df = df.dropna(subset=["pb_ratio", "roa", "profit_yoy", "inc_return", "cash_flow_ratio"])
        if df.empty:
            rationale_parts.append("过滤后无可选标的")
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        # 价格因子
        rows = []
        for code in df.index:
            symbol = candidates.get(code)
            if symbol is None:
                continue
            if self.min_avg_amount > 0:
                amounts = feed.field_window(symbol, dt_ref, "amount", self.liquidity_days)
                if amounts is None or len(amounts) < self.liquidity_days:
                    continue
                if float(sum(amounts) / len(amounts)) < self.min_avg_amount:
                    continue
            window = max(self.momentum_days + self.momentum_skip, self.vol_days) + 1
            closes = feed.close_window(symbol, dt_ref, window)
            if closes is None or len(closes) < window:
                continue
            end = closes[-1 - self.momentum_skip]
            base = closes[-1 - self.momentum_skip - self.momentum_days]
            if base <= 0:
                continue
            momentum = float(end / base - 1.0)
            recent = closes[-self.vol_days - 1 :]
            returns = np.diff(recent) / recent[:-1]
            volatility = float(np.std(returns)) if returns.size else 0.0
            row = {"code": code, "momentum": momentum, "volatility": volatility}
            if self.w_amplitude > 0:
                amplitude = _mean_amplitude(feed, symbol, dt_ref, AMPLITUDE_DAYS)
                if amplitude is None:
                    continue
                row["amplitude"] = amplitude
            rows.append(row)

        if not rows:
            rationale_parts.append("价格因子计算失败")
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        price = pd.DataFrame(rows).set_index("code")
        if self.w_earnings_accel > 0:
            df = self._with_earnings_accel(df, dt_ref.date())
        scores = self._score(df.loc[price.index], price)
        ordered = [candidates[code] for code in scores.sort_values(ascending=False).index]
        targets = self._apply_industry_cap(ordered)[: self.num_stocks]
        picked_codes = [bare_code(symbol) for symbol in targets]

        sell = [s for s in holdings_set if s not in targets]
        buy = [s for s in targets if s not in holdings_set]

        rationale_parts.append(
            f"universe={len(feed.symbols)}, 过滤后={len(df)}, 打分后={len(ordered)}, "
            f"top_n={self.num_stocks}"
        )
        return {
            "targets": targets, "sell": sell, "buy": buy,
            "market_ok": True, "rationale": "；".join(rationale_parts),
            "scores": {candidates[code]: float(scores[code]) for code in picked_codes},
        }
