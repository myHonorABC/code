"""临时探针：实测「缓存是否会导致重复下载」（验证后删除）。"""

from __future__ import annotations

import sys
from datetime import date

sys.path.insert(0, "src")

from quant_trader.data.cache import DataCache
from quant_trader.data.sources import XueQiuSource


class CountingSource(XueQiuSource):
    """统计 get_daily 调用次数的雪球数据源。"""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, date, date]] = []

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq"):
        self.calls.append((symbol, start, end))
        return super().get_daily(symbol, start, end, adjust)


cache = DataCache("data_cache")
print("已有缓存文件:", sorted(p.name for p in cache.cache_dir.glob("*.parquet")))

src = CountingSource()

df = cache.load(src, "600000.SH", date(2023, 1, 1), date(2023, 12, 31))
print(f"[1] 请求区间=缓存区间(2023)   -> 行数={len(df)} 联网次数={len(src.calls)}")

df = cache.load(src, "600000.SH", date(2020, 1, 1), date(2023, 12, 31))
print(
    f"[2] 请求区间>缓存(2020-2023)  -> 行数={len(df)} "
    f"{df['datetime'].min().date()}~{df['datetime'].max().date()} 联网次数={len(src.calls)}"
)

df = cache.load(src, "600000.SH", date(2019, 1, 1), date(2019, 12, 31))
print(
    f"[3] 请求区间与缓存无交集(2019) -> 行数={len(df)} 联网次数={len(src.calls)} "
    f"调用参数={src.calls[-1] if src.calls else None}"
)
