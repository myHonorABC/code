"""pytest 公共夹具。"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# 确保 src 可导入（未安装包时）
SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture(autouse=True)
def _offline_trade_calendar(monkeypatch) -> None:
    """测试环境不联网获取交易日历，未注入 fetcher 时回退工作日判断。"""

    monkeypatch.setattr(
        "quant_trader.data.trade_calendar._fetch_akshare", lambda: None
    )


@pytest.fixture
def sample_bars() -> pd.DataFrame:
    """生成 60 个交易日的示例行情。"""

    rng = np.random.default_rng(0)
    dates = pd.bdate_range("2023-01-01", periods=60)
    close = 10 * np.cumprod(1 + rng.normal(0.001, 0.015, len(dates)))
    return pd.DataFrame(
        {
            "datetime": dates,
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1_000_000.0,
            "amount": close * 1_000_000.0,
        }
    )
