"""本地数据缓存。

使用 Parquet 存储行情，按 ``{cache_dir}/{symbol}_{adjust}_{source}.parquet``
组织，读取时按日期区间过滤。缓存覆盖所需区间则直接读取，否则回源并落盘。
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from quant_trader.data.sources import DataSource, get_data_source

logger = logging.getLogger(__name__)

# 缓存首尾日期允许的偏差：容忍周末、节假日导致的端点偏移
_COVERAGE_TOLERANCE_DAYS = 10

# 主数据源失败时按顺序尝试的备用源
_FALLBACK_SOURCES = ("akshare", "xueqiu")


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

        df = self._fetch_with_fallback(source, symbol, start, end, adjust)
        if df.empty:
            return df
        self._merge_save(path, df)
        return df

    def _fetch_with_fallback(
        self, source: DataSource, symbol: str, start: date, end: date, adjust: str
    ) -> pd.DataFrame:
        """拉取行情：主数据源重试一次，仍失败则切换备用源。

        雪球对批量请求较敏感（首页会话偶发 400），东财也会限流；
        两个源互为备份可以显著降低单只标的下载失败率。
        备用源的数据仍以主源文件名落盘，后续回测可直接命中缓存。
        """

        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                return source.get_daily(symbol, start, end, adjust=adjust)
            except Exception as exc:  # noqa: BLE001 - 失败后尝试备用源
                last_exc = exc
                if attempt == 0:
                    time.sleep(1.0)

        for name in _FALLBACK_SOURCES:
            if name == source.name:
                continue
            try:
                frame = get_data_source(name).get_daily(symbol, start, end, adjust=adjust)
            except Exception:  # noqa: BLE001 - 备用源失败时继续尝试下一个
                continue
            if not frame.empty:
                logger.warning(
                    "行情源 %s 获取 %s 失败（%s），已改用 %s", source.name, symbol, last_exc, name
                )
                return frame
        raise last_exc if last_exc else RuntimeError(f"{symbol} 行情获取失败")

    @staticmethod
    def _covers(df: pd.DataFrame, start: date, end: date) -> bool:
        """判断缓存是否连续覆盖 ``[start, end]``（容忍节假日缺口）。

        除了首尾日期，还检查区间内是否存在超过 60 天的空洞，
        避免“只有 2022 和 2026 数据”的缓存被误判为覆盖 2024。
        """

        if df.empty:
            return False
        dates = pd.to_datetime(df["datetime"])
        mask = (dates.dt.date >= start) & (dates.dt.date <= end)
        sub = dates[mask].sort_values().drop_duplicates()
        if sub.empty:
            return False
        tol = timedelta(days=_COVERAGE_TOLERANCE_DAYS)
        first = sub.iloc[0].date()
        last = sub.iloc[-1].date()
        if first > start + tol or last < end - tol:
            return False
        return not (sub.diff().dt.days > 60).any()

    def _merge_save(self, path: Path, df: pd.DataFrame) -> None:
        """与已有缓存合并去重后落盘。"""

        if path.exists():
            old = pd.read_parquet(path)
            old["datetime"] = pd.to_datetime(old["datetime"])
            df = pd.concat([old, df], ignore_index=True)
        df = df.drop_duplicates(subset=["datetime"]).sort_values("datetime")
        df.to_parquet(path, index=False)
