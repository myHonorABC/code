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
from datetime import datetime

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

logger = logging.getLogger(__name__)


def _is_index_symbol(symbol: str) -> bool:
    code, _, market = symbol.upper().partition(".")
    if market == "SH" and code.startswith("000"):
        return True
    if market == "SZ" and code.startswith("399"):
        return True
    return False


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
        self.w_value = float(p.get("w_value", 0.25))
        self.w_quality = float(p.get("w_quality", 0.30))
        self.w_growth = float(p.get("w_growth", 0.15))
        self.w_momentum = float(p.get("w_momentum", 0.20))
        self.w_lowvol = float(p.get("w_lowvol", 0.10))
        self.weight = float(p.get("weight", 0.95))
        self.ma_days = int(p.get("ma_days", 200))
        raw_filter = p.get("use_market_filter")
        if raw_filter is None:
            # 缺省即关闭大盘过滤会让策略持续满仓，属于高风险静默失效，必须醒目告警。
            logger.warning(
                "策略参数 use_market_filter 未提供，大盘过滤（%s MA%d）默认关闭，策略将持续满仓；"
                "如需风控请在配置中显式设置 use_market_filter=true",
                self.index_symbol,
                self.ma_days,
            )
            self.use_market_filter = False
        else:
            self.use_market_filter = str(raw_filter).strip().lower() not in ("false", "0", "no")
        self._store = FundamentalStore(
            str(p.get("fundamental_dir", "data_fundamentals_pit")),
            index_code=self.index_code,
        )
        self._counter = 0
        self._warned_mismatch = False

    def on_init(self) -> None:
        if not self._store.dates:
            logger.warning(
                "未找到指数 %s 的基本面快照，策略将无法选股；"
                "请先运行 scripts/fetch_fundamentals.py",
                self.index_code,
            )

    # ------------------------------------------------------------------ 主循环
    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        if self.ctx is None:
            return
        self._counter += 1
        if self._counter < self.rebalance_days:
            return
        self._counter = 0

        targets: list[str] = []
        if self._market_ok():
            targets = self._select(dt, bars)
        logger.info("多因子调仓 %s | 目标 %d 只", dt.date(), len(targets))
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
            if symbol != self.index_symbol and not _is_index_symbol(symbol)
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
            momentum, volatility = factors
            rows.append(
                {"code": code, "momentum": momentum, "volatility": volatility}
            )
        if not rows:
            return []

        price = pd.DataFrame(rows).set_index("code")
        scores = self._score(df.loc[price.index], price)
        picked = scores.sort_values(ascending=False).head(self.num_stocks)
        return [candidates[code] for code in picked.index]

    def _price_factors(self, symbol: str) -> tuple[float, float] | None:
        if self.ctx is None:
            return None
        window = max(self.momentum_days + self.momentum_skip, self.vol_days) + 1
        hist = self.ctx.history(symbol, window)
        if len(hist) < window:
            return None
        close = hist["close"].to_numpy(dtype=float)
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
