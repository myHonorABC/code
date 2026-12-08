"""本地数据缓存。

使用 Parquet 存储行情，按 ``{cache_dir}/{symbol}.parquet`` 组织，
读取时按日期区间过滤。缓存命中则直接读取，未命中则回源并落盘。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd

from quant_trader.data.sources import DataSource


class DataCache:
    """行情缓存管理器。"""

    def __init__(self, cache_dir: str = "data_cache") -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, symbol: str) -> Path:
        safe = symbol.replace(".", "_").replace("/", "_")
        return self.cache_dir / f"{safe}.parquet"

    def load(
        self,
        source: DataSource,
        symbol: str,
        start: date,
        end: date,
        adjust: str = "qfq",
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """加载行情，优先读缓存。"""

        path = self._path(symbol)
        if use_cache and path.exists():
            df = pd.read_parquet(path)
            df["datetime"] = pd.to_datetime(df["datetime"])
            mask = (df["datetime"].dt.date >= start) & (df["datetime"].dt.date <= end)
            sub = df.loc[mask]
            if not sub.empty:
                return sub.reset_index(drop=True)

        df = source.get_daily(symbol, start, end, adjust=adjust)
        if df.empty:
            return df
        if use_cache:
            self._merge_save(path, df)
        return df

    def _merge_save(self, path: Path, df: pd.DataFrame) -> None:
        """与已有缓存合并去重后落盘。"""

        if path.exists():
            old = pd.read_parquet(path)
            old["datetime"] = pd.to_datetime(old["datetime"])
            df = pd.concat([old, df], ignore_index=True)
        df = df.drop_duplicates(subset=["datetime"]).sort_values("datetime")
        df.to_parquet(path, index=False)
