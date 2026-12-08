"""生成示例行情数据（随机游走），用于离线快速体验与测试。

用法::

    python scripts/gen_sample_data.py

会在 ``data_cache/`` 下生成 ``000001_SZ.csv`` 与 ``600000_SH.csv``。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

SYMBOLS = {
    "000001.SZ": 12.0,
    "600000.SH": 8.0,
}
START = "2023-01-01"
END = "2023-12-31"
SEED = 42


def generate(symbol: str, start_price: float, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(START, END)
    n = len(dates)
    # 几何随机游走 + 轻微趋势
    returns = rng.normal(0.0005, 0.02, n)
    close = start_price * np.cumprod(1 + returns)
    open_ = close * (1 + rng.normal(0, 0.005, n))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.008, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.008, n)))
    volume = rng.integers(1_000_000, 10_000_000, n).astype(float)
    amount = volume * close
    return pd.DataFrame(
        {
            "datetime": dates,
            "open": open_.round(2),
            "high": high.round(2),
            "low": low.round(2),
            "close": close.round(2),
            "volume": volume,
            "amount": amount.round(2),
        }
    )


def main() -> None:
    out_dir = Path("data_cache")
    out_dir.mkdir(parents=True, exist_ok=True)
    for i, (symbol, price) in enumerate(SYMBOLS.items()):
        df = generate(symbol, price, SEED + i)
        # CSV 数据源按 {symbol}.csv 命名（保留点号）
        path = out_dir / f"{symbol}.csv"
        df.to_csv(path, index=False)
        print(f"生成 {path} ({len(df)} 行)")


if __name__ == "__main__":
    main()
