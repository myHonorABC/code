"""多因子指数增强。

在指数成分股内按月做横截面打分，选出综合得分最高的 ``num_stocks`` 只等权持有：

- 价值：PB 越低越好；
- 质量：ROA、现金流质量越高越好；
- 成长：营收同比、净利润同比越高越好；
- 动量：近 ``momentum_days`` 日收益越高越好；
- 低波：近 ``vol_days`` 日波动越低越好。

各因子先做横截面百分位排名，再按权重加权。仅保留净利润为正、PB 有效的股票；
可选指数均线过滤用于控制系统性风险。信号当日收盘计算，订单次日开盘撮合。
"""

from __future__ import annotations

import logging
from datetime import datetime, datetime as _dt

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


def _parse_dt(ref):
    if isinstance(ref, _dt):
        return ref
    return _dt.combine(ref, _dt.min.time())


@register_strategy
class MultiFactorStrategy(Strategy):
    """多因子指数增强。"""

    name = "multi_factor"

    def __init__(self, params: dict | None = None) -> None:
        super().__init__(params)
        p = self.params
        self.index_symbol = str(p.get("index_symbol", "000300.SH"))
        self.index_code = bare_code(self.index_symbol)
        self.num_stocks = max(int(p.get("num_stocks", 20)), 1)
        self.rebalance_days = max(int(p.get("rebalance_days", 20)), 1)
        self.momentum_days = int(p.get("momentum_days", 60))
        self.momentum_skip = max(int(p.get("momentum_skip", 0)), 0)
        self.vol_days = int(p.get("vol_days", 60))
        self.w_value = float(p.get("w_value", 0.15))
        self.w_quality = float(p.get("w_quality", 0.30))
        self.w_growth = float(p.get("w_growth", 0.15))
        self.w_momentum = float(p.get("w_momentum", 0.35))
        self.w_lowvol = float(p.get("w_lowvol", 0.10))
        self.weight = float(p.get("weight", 0.95))
        self.ma_days = int(p.get("ma_days", 200))
        raw_filter = p.get("use_market_filter", "true")
        self.use_market_filter = str(raw_filter).strip().lower() not in ("false", "0", "no")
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
        """动量 / 波动 / 均线三组窗口里最长的那个。"""

        return max(self.momentum_days, self.vol_days, self.ma_days, self.liquidity_days) + 10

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
        if not self.use_market_filter or self.ctx is None:
            return True
        close = self.ctx.closes(self.index_symbol, self.ma_days + 1)
        if close is None:
            hist = self.ctx.history(self.index_symbol, self.ma_days + 1)
            if len(hist) < self.ma_days:
                return True
            close = hist["close"].to_numpy(dtype=float)
        if close.size < self.ma_days:
            return True
        return bool(close[-1] > close[-self.ma_days :].mean())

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
            momentum, volatility = factors
            rows.append(
                {"code": code, "momentum": momentum, "volatility": volatility}
            )
        if not rows:
            return []

        price = pd.DataFrame(rows).set_index("code")
        scores = self._score(df.loc[price.index], price)
        ordered = [candidates[code] for code in scores.sort_values(ascending=False).index]
        return self._apply_industry_cap(ordered)[: self.num_stocks]

    def _price_factors(self, symbol: str) -> tuple[float, float] | None:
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
        return momentum, volatility

    def _score(self, fund: pd.DataFrame, price: pd.DataFrame) -> pd.Series:
        def pct(series: pd.Series) -> pd.Series:
            return series.rank(pct=True)

        total = (
            self.w_value
            + self.w_quality
            + self.w_growth
            + self.w_momentum
            + self.w_lowvol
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
            rows.append({"code": code, "momentum": momentum, "volatility": volatility})

        if not rows:
            rationale_parts.append("价格因子计算失败")
            return {
                "targets": [], "sell": list(holdings_set), "buy": [],
                "market_ok": True, "rationale": "；".join(rationale_parts), "scores": {},
            }

        price = pd.DataFrame(rows).set_index("code")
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
