"""绩效指标计算。

基于净值曲线与成交记录计算常用指标：
总收益、年化收益、年化波动、夏普、最大回撤、卡玛比率、胜率、换手率等。
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import datetime

import numpy as np
import pandas as pd

from quant_trader.data.models import OrderSide, Trade

# A股年均交易日约 242 天
TRADING_DAYS = 242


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


def closed_trade_outcomes(trades: list[Trade]) -> list[tuple[datetime, bool]]:
    """按 FIFO 返回每次已平仓批次的（完成时间，是否盈利），供历史胜率序列使用。"""

    lots: dict[str, deque[list[float]]] = defaultdict(deque)  # symbol -> [股数, 每股成本]
    outcomes: list[tuple[datetime, bool]] = []
    for t in trades:
        if t.side == OrderSide.BUY:
            unit_cost = (t.amount + t.total_cost) / t.quantity if t.quantity else t.price
            lots[t.symbol].append([float(t.quantity), unit_cost])
            continue

        remaining = t.quantity
        while remaining > 0 and lots[t.symbol]:
            lot = lots[t.symbol][0]
            qty = min(remaining, lot[0])
            realized = (t.price - lot[1]) * qty - t.total_cost * qty / t.quantity
            lot[0] -= qty
            remaining -= qty
            if lot[0] <= 0:
                lots[t.symbol].popleft()
            outcomes.append((t.datetime, realized > 0))
    return outcomes


def _win_rate(trades: list[Trade]) -> tuple[float, int]:
    """按先进先出（FIFO）配对，逐批次统计已平仓交易的胜率。"""

    outcomes = closed_trade_outcomes(trades)
    closed = len(outcomes)
    wins = sum(is_win for _, is_win in outcomes)
    return (wins / closed if closed else 0.0), len(trades)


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
