"""策略层：策略基类、注册机制与内置示例策略。"""

from quant_trader.strategy.base import Strategy, StrategyContext, register_strategy, get_strategy
from quant_trader.strategy import (  # noqa: F401  触发内置策略注册
    builtin,
    graham_growth,
    industry_rotation,
    livermore,
    momentum_breakout,
    multi_factor,
    stock_trend,
    value_rsrs,
    white_horse,
)

__all__ = ["Strategy", "StrategyContext", "register_strategy", "get_strategy"]
