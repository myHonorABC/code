"""本地数据缓存。

使用 Parquet 存储行情，按 ``{cache_dir}/{symbol}_{adjust}_{source}.parquet``
组织，读取时按日期区间过滤。缓存覆盖所需区间则直接读取，否则回源并落盘。
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from quant_trader.data.sources import DataSource

# 缓存首尾日期允许的偏差：容忍周末、节假日导致的端点偏移
_COVERAGE_TOLERANCE_DAYS = 10


class DataCache:
    """行情缓存管理器。"""

    def __init__(self, cache_dir: str = "data_cache") -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, symbol: str, adjust: str, source: str) -> Path:
        safe = symbol.replace(".", "_").replace("/", "_")
        return self.cache_dir / f"{safe}_{adjust}_{source}.parquet"

    def clear(self, symbol: str, adjust: str = "qfq", source: str = "xueqiu") -> None:
        """删除某标的的本地缓存文件（用于强制重新下载）。"""

        self._path(symbol, adjust, source).unlink(missing_ok=True)

    def load(
        self,
        source: DataSource,
        symbol: str,
        start: date,
        end: date,
        adjust: str = "qfq",
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """加载行情，优先读缓存。

        ``use_cache=True`` 且缓存覆盖所需区间时直接返回缓存；否则回源下载，
        下载结果总会与已有缓存合并后落盘（``use_cache=False`` 即强制回源）。
        """

        path = self._path(symbol, adjust, source.name)
        if use_cache and path.exists():
            df = pd.read_parquet(path)
            df["datetime"] = pd.to_datetime(df["datetime"])
            if self._covers(df, start, end):
                mask = (df["datetime"].dt.date >= start) & (df["datetime"].dt.date <= end)
                sub = df.loc[mask]
                if not sub.empty:
                    return sub.reset_index(drop=True)

        df = source.get_daily(symbol, start, end, adjust=adjust)
        if df.empty:
            return df
        self._merge_save(path, df)
        return df

    @staticmethod
    def _covers(df: pd.DataFrame, start: date, end: date) -> bool:
        """判断缓存首尾日期是否覆盖 ``[start, end]``（容忍节假日缺口）。"""

        if df.empty:
            return False
        first = df["datetime"].min().date()
        last = df["datetime"].max().date()
        tol = timedelta(days=_COVERAGE_TOLERANCE_DAYS)
        return first <= start + tol and last >= end - tol

    def _merge_save(self, path: Path, df: pd.DataFrame) -> None:
        """与已有缓存合并去重后落盘。"""

        if path.exists():
            old = pd.read_parquet(path)
            old["datetime"] = pd.to_datetime(old["datetime"])
            df = pd.concat([old, df], ignore_index=True)
        df = df.drop_duplicates(subset=["datetime"]).sort_values("datetime")
        df.to_parquet(path, index=False)
