"""数据馈送（DataFeed）。

负责按回测区间加载多标的行情，构建统一的时间轴，并在回测过程中
按时间推进逐根吐出 ``Bar``。引擎通过它获取当前时刻的行情。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Iterator

import pandas as pd

from quant_trader.data.cache import DataCache
from quant_trader.data.models import Bar
from quant_trader.data.sources import DataSource


class DataFeed:
    """多标的行情馈送器。"""

    def __init__(
        self,
        source: DataSource,
        symbols: list[str],
        start: date,
        end: date,
        adjust: str = "qfq",
        cache_dir: str = "data_cache",
        use_cache: bool = True,
    ) -> None:
        self.source = source
        self.symbols = symbols
        self.start = start
        self.end = end
        self.adjust = adjust
        self.cache = DataCache(cache_dir)
        self.use_cache = use_cache
        # symbol -> DataFrame(index=datetime)
        self._data: dict[str, pd.DataFrame] = {}
        self._timeline: list[datetime] = []
        self._load()

    def _load(self) -> None:
        all_times: set[datetime] = set()
        for sym in self.symbols:
            df = self.cache.load(
                self.source, sym, self.start, self.end, self.adjust, self.use_cache
            )
            if df.empty:
                continue
            df = df.set_index("datetime").sort_index()
            self._data[sym] = df
            all_times.update(df.index.to_pydatetime())
        self._timeline = sorted(all_times)

    @property
    def timeline(self) -> list[datetime]:
        return self._timeline

    def get_bar(self, symbol: str, dt: datetime) -> Bar | None:
        """获取某标的某时刻的 K 线。"""

        df = self._data.get(symbol)
        if df is None or dt not in df.index:
            return None
        row = df.loc[dt]
        return Bar(
            symbol=symbol,
            datetime=dt,
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row["volume"]),
            amount=float(row.get("amount", 0.0)),
        )

    def get_history(self, symbol: str, dt: datetime, window: int) -> pd.DataFrame:
        """获取截至 dt（含）的最近 window 根 K 线，供策略计算指标。"""

        df = self._data.get(symbol)
        if df is None:
            return pd.DataFrame()
        sub = df.loc[:dt]
        return sub.tail(window)

    def iter_bars(self) -> Iterator[tuple[datetime, dict[str, Bar]]]:
        """按时间轴逐根迭代，返回 (时间, {symbol: Bar})。"""

        for dt in self._timeline:
            bars: dict[str, Bar] = {}
            for sym in self.symbols:
                bar = self.get_bar(sym, dt)
                if bar is not None:
                    bars[sym] = bar
            if bars:
                yield dt, bars
