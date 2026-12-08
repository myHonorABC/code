"""quant-trader: A股/期货量化回测框架。

顶层包，暴露常用入口，便于 ``from quant_trader import BacktestEngine`` 使用。
"""

from quant_trader.config import BacktestConfig, load_config
from quant_trader.engine import BacktestEngine

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "BacktestConfig",
    "load_config",
    "BacktestEngine",
]
