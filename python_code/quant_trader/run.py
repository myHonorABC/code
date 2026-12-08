"""便捷运行入口（无需安装包）。

用法::

    python run.py backtest -c configs/dual_ma.yaml
    python run.py list-strategies
    python run.py download -c configs/dual_ma.yaml

等价于 ``quant-trader`` 命令，但通过把 ``src`` 加入路径，免去 pip 安装。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 将 src 加入模块搜索路径
SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from quant_trader.cli import app  # noqa: E402

if __name__ == "__main__":
    app()
