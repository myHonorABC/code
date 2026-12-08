"""绩效指标计算。

基于净值曲线与成交记录计算常用指标：
总收益、年化收益、年化波动、夏普、最大回撤、卡玛比率、胜率、换手率等。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

from quant_trader.data.models import OrderSide, Trade

TRADING_DAYS = 252


@dataclass
class PerformanceMetrics:
    """绩效指标集合。"""

    total_return: float = 0.0
    annual_return: float = 0.0
    annual_volatility: float = 0.0
    sharpe: float = 0.0
    max_drawdown: float = 0.0
    calmar: float = 0.0
    win_rate: float = 0.0
    trade_count: int = 0
    turnover: float = 0.0
    final_value: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def _max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    running_max = equity.cummax()
    drawdown = equity / running_max - 1.0
    return float(-drawdown.min())


def _win_rate(trades: list[Trade]) -> tuple[float, int]:
    """按卖出成交配对估算胜率（简化：以卖出笔数计）。"""

    sells = [t for t in trades if t.side == OrderSide.SELL]
    if not sells:
        return 0.0, len(trades)
    # 简化胜率：卖出价高于最近买入均价视为盈利
    buy_prices: dict[str, list[float]] = {}
    wins = 0
    for t in trades:
        if t.side == OrderSide.BUY:
            buy_prices.setdefault(t.symbol, []).append(t.price)
        else:
            prices = buy_prices.get(t.symbol, [])
            if prices:
                avg_buy = sum(prices) / len(prices)
                if t.price > avg_buy:
                    wins += 1
                prices.clear()
    return (wins / len(sells) if sells else 0.0), len(trades)


def compute_metrics(
    equity_curve: pd.Series,
    trades: list[Trade],
    initial_capital: float,
    risk_free_rate: float = 0.0,
) -> PerformanceMetrics:
    """计算绩效指标。

    Args:
        equity_curve: 归一化净值曲线（初始为 1.0）。
        trades: 成交记录。
        initial_capital: 初始资金。
        risk_free_rate: 无风险利率（年化）。
    """

    if equity_curve.empty:
        return PerformanceMetrics()

    total_return = float(equity_curve.iloc[-1] - 1.0)
    n_days = len(equity_curve)
    years = n_days / TRADING_DAYS if n_days > 0 else 1.0
    annual_return = (1 + total_return) ** (1 / years) - 1 if years > 0 else 0.0

    daily_ret = equity_curve.pct_change().dropna()
    annual_vol = float(daily_ret.std() * np.sqrt(TRADING_DAYS)) if not daily_ret.empty else 0.0
    excess = daily_ret.mean() * TRADING_DAYS - risk_free_rate
    sharpe = excess / annual_vol if annual_vol > 0 else 0.0

    mdd = _max_drawdown(equity_curve)
    calmar = annual_return / mdd if mdd > 0 else 0.0

    win_rate, trade_count = _win_rate(trades)
    traded_amount = sum(t.amount for t in trades)
    turnover = traded_amount / initial_capital if initial_capital > 0 else 0.0

    return PerformanceMetrics(
        total_return=total_return,
        annual_return=annual_return,
        annual_volatility=annual_vol,
        sharpe=sharpe,
        max_drawdown=mdd,
        calmar=calmar,
        win_rate=win_rate,
        trade_count=trade_count,
        turnover=turnover,
        final_value=float(equity_curve.iloc[-1] * initial_capital),
    )
