"""格雷厄姆成长股公式策略。

本杰明·格雷厄姆在《聪明的投资者》中给出的成长股估值公式::

    V = EPS × (8.5 + 2g)

其中 ``g`` 为预期年化增长率（百分数），8.5 是无增长公司的合理市盈率。

本项目的基本面快照不含股本，拿不到每股收益 EPS，但可以等价变形：由
``P = PB × BPS`` 与 ``ROE = EPS / BPS`` 可得

    V / P = ROE × (8.5 + 2g) / PB

即用「净资产收益率 + 净利润同比增速 + 市净率」就能算出内在价值相对价格的
倍数，不需要额外的每股收益数据。ROE 取东财业绩报表的「净资产收益率」
（列名 ``roa``，命名历史原因沿用），增长率取净利润同比 ``profit_yoy``，
并按 ``growth_floor`` / ``growth_cap`` 截断，避免单季异常增速把估值放大。

选股规则：

- 只保留净利润为正、PB 有效、ROE 不低于 ``min_roe`` 的股票；
- 按 V/P 从高到低排序（越便宜越靠前），``min_ratio`` 为最低安全边际，
  ``max_pe`` 可额外限制买入市盈率上限（0 表示不限制）；
- 取前 ``num_stocks`` 只等权持有，每 ``rebalance_days`` 个交易日调仓；
- 可选指数均线过滤（``use_market_filter``），默认开启。

信号当日收盘计算，订单次日开盘撮合。
"""

from __future__ import annotations

import logging
from datetime import datetime, datetime as _dt

import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


def graham_ratio(roe: float, growth: float, pb: float) -> float | None:
    """返回格雷厄姆成长股公式的内在价值/价格倍数。

    等价于 ``V = EPS × (8.5 + 2g)`` 除以价格 ``P = PB × BPS``。
    ``roe`` / ``growth`` 以百分数传入（如 12.5 表示 12.5%）。数据无效时返回 None。
    """

    values = (roe, growth, pb)
    if any(value is None for value in values):
        return None
    if not all(isinstance(value, (int, float)) for value in values):
        return None
    if any(value != value for value in values):  # NaN
        return None
    if pb <= 0 or roe <= 0:
        return None
    multiple = 8.5 + 2.0 * float(growth)
    if multiple <= 0:
        return None
    return (float(roe) / 100.0) * multiple / float(pb)


@register_strategy
class GrahamGrowthStrategy(Strategy):
    """格雷厄姆成长股公式选股。"""

    name = "graham_growth"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.index_code = bare_code(self.index_symbol)
        self.num_stocks = max(int(p.get("num_stocks", 10)), 1)
        self.rebalance_days = max(int(p.get("rebalance_days", 20)), 1)
        self.growth_floor = float(p.get("growth_floor", 0.0))
        self.growth_cap = float(p.get("growth_cap", 30.0))
        self.min_roe = float(p.get("min_roe", 8.0))
        self.min_ratio = float(p.get("min_ratio", 1.0))
        self.max_pe = float(p.get("max_pe", 0.0))
        self.weight = float(p.get("weight", 0.95))
        self.ma_days = int(p.get("ma_days", 200))
        raw_filter = p.get("use_market_filter", "true")
        self.use_market_filter = str(raw_filter).strip().lower() not in (
            "false",
            "0",
            "no",
        )
        self._store = FundamentalStore(
            str(p.get("fundamental_dir", "data_fundamentals_pit")),
            index_code=self.index_code,
        )
        self._counter = 0
        self._warned_mismatch = False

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
        return max(self.ma_days, self.liquidity_days) + 10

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
            "格雷厄姆成长股调仓 %s | 目标 %d 只 | 目标仓位 %.2f",
            dt.date(),
            len(targets),
            self._effective_weight(),
        )
        self._rebalance(targets, bars)

    def _market_ok(self) -> bool:
        if not self.use_market_filter or self.ctx is None:
            return True
        hist = self.ctx.history(self.index_symbol, self.ma_days + 1)
        if len(hist) < self.ma_days:
            return True
        close = hist["close"].to_numpy(dtype=float)
        return bool(close[-1] > close[-self.ma_days :].mean())

    # ------------------------------------------------------------------ 选股
    def _select(self, dt: datetime, bars: dict[str, Bar]) -> list[str]:
        if self.ctx is None:
            return []
        fund = self._store.latest(dt.date())
        if fund.empty:
            logger.warning("日期 %s 没有可用的基本面快照，本月不调仓", dt.date())
            return []

        candidates = {
            bare_code(symbol): symbol
            for symbol in self.ctx.feed.symbols
            if self.ctx.is_tradable(symbol)
        }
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

        df = df[(df["net_profit"] > 0) & (df["pb_ratio"] > 0)]
        df = df.dropna(subset=["pb_ratio", "roa", "profit_yoy"])
        df = df[df["roa"] >= self.min_roe]
        if df.empty:
            return []

        roe = df["roa"].astype(float)
        growth = df["profit_yoy"].astype(float).clip(self.growth_floor, self.growth_cap)
        pb = df["pb_ratio"].astype(float)
        # V / P = ROE × (8.5 + 2g) / PB，等价于 Graham 成长股公式
        df["ratio"] = (roe / 100.0) * (8.5 + 2.0 * growth) / pb
        df["pe"] = pb / (roe / 100.0)
        df = df[df["ratio"] >= self.min_ratio]
        if self.max_pe > 0:
            df = df[df["pe"] <= self.max_pe]
        if df.empty:
            return []

        ordered_codes = list(df.sort_values("ratio", ascending=False).index)
        symbols = [candidates[code] for code in ordered_codes if code in candidates]
        symbols = [symbol for symbol in symbols if self._liquid_enough(symbol)]
        # 行业分散约束在多因子上的验证结论同样适用于基本面选股，缺省值由策略层给定
        symbols = self._apply_industry_cap(symbols)[: self.num_stocks]
        targets: list[str] = []
        for symbol in symbols:
            bar = bars.get(symbol)
            if bar is None or bar.is_limit_up or bar.is_limit_down:
                continue
            targets.append(symbol)
        return targets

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
                # 波动率目标降仓：超配不足死区则不动，避免每期削平上涨的持仓
                if -delta < self.trim_tolerance * per_value:
                    continue
                trim = min(int(-delta / bar.close // 100 * 100), pos.available)
                if trim >= 100:
                    self.ctx.sell(symbol, trim)

    # ------------------------------------------------------------------ 独立选股
    def select_targets_via_history(self, feed, end_date, holdings=None):
        dt_ref = _dt.combine(end_date, _dt.min.time()) if isinstance(end_date, _dt) else _dt.combine(end_date, _dt.min.time())
        # 大盘风控
        market_ok = True
        rationale_parts = []
        if self.use_market_filter:
            idx_closes = feed.close_window(self.index_symbol, dt_ref, self.ma_days + 1)
            if idx_closes is not None and len(idx_closes) >= self.ma_days:
                ma_val = idx_closes[-self.ma_days :].mean()
                market_ok = bool(idx_closes[-1] > ma_val)
                deviation = (idx_closes[-1] / ma_val - 1) * 100
                status = "通过" if market_ok else "清仓"
                rationale_parts.append(
                    f"沪深300 close={idx_closes[-1]:.0f} > MA{self.ma_days}={ma_val:.0f} "
                    f"({deviation:+.1f}%) — 风控{status}"
                )

        holdings_set = set(holdings or {})
        if not market_ok:
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": False, "rationale": "；".join(rationale_parts), "scores": {},
            }

        fund = self._store.latest(dt_ref.date())
        if fund.empty:
            rationale_parts.append("无可用基本面快照")
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        candidates = {bare_code(sym): sym for sym in feed.symbols}
        df = fund[fund.index.isin(candidates)].copy()
        if df.empty:
            rationale_parts.append("标的池与基本面无交集")
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        df = df[(df["net_profit"] > 0) & (df["pb_ratio"] > 0)]
        df = df.dropna(subset=["pb_ratio", "roa", "profit_yoy"])
        df = df[df["roa"] >= self.min_roe]
        if df.empty:
            rationale_parts.append(f"ROE>={self.min_roe} 过滤后为空")
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        roe = df["roa"].astype(float)
        growth = df["profit_yoy"].astype(float).clip(self.growth_floor, self.growth_cap)
        pb = df["pb_ratio"].astype(float)
        df["ratio"] = (roe / 100.0) * (8.5 + 2.0 * growth) / pb
        df["pe"] = pb / (roe / 100.0)
        df = df[df["ratio"] >= self.min_ratio]
        if self.max_pe > 0:
            df = df[df["pe"] <= self.max_pe]
        if df.empty:
            rationale_parts.append(f"ratio>={self.min_ratio} 过滤后为空")
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        ordered = [
            candidates[code]
            for code in df.sort_values("ratio", ascending=False).index
            if code in candidates
        ]
        targets = [
            t for t in self._apply_industry_cap(ordered)[: self.num_stocks] if t in feed.symbols
        ]
        picked = df.loc[[code for code in df.sort_values("ratio", ascending=False).index if candidates.get(code) in targets]]

        sell = [s for s in holdings_set if s not in targets]
        buy = [s for s in targets if s not in holdings_set]

        rationale_parts.append(
            f"universe={len(feed.symbols)}, 过滤后={len(df)}, top_n={self.num_stocks}"
        )
        return {
            "targets": targets, "sell": sell, "buy": buy,
            "market_ok": True, "rationale": "；".join(rationale_parts),
            "scores": {candidates[code]: float(df.loc[code, "ratio"]) for code in picked.index if code in candidates},
        }
