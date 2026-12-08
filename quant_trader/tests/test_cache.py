"""本地缓存测试。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd

from quant_trader.data.cache import DataCache
from quant_trader.data.sources import STANDARD_COLUMNS, DataSource


class _FakeSource(DataSource):
    """返回固定行情的假数据源，并统计调用次数。"""

    name = "fake"

    def __init__(self, df: pd.DataFrame) -> None:
        self.df = df
        self.calls = 0

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        self.calls += 1
        return self.df.copy()


def test_cache_saves_and_reuses(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    source = _FakeSource(sample_bars)
    cache = DataCache(str(tmp_path))
    # 样本数据止于 2023-03-24，end 取相近日期以命中覆盖判定（容忍 10 天）
    start, end = date(2023, 1, 1), date(2023, 3, 31)

    first = cache.load(source, "000001.SZ", start, end)
    assert source.calls == 1
    assert list(first.columns) == STANDARD_COLUMNS
    assert (tmp_path / "000001_SZ_qfq_fake.parquet").exists()

    second = cache.load(source, "000001.SZ", start, end)
    assert source.calls == 1  # 命中缓存，不再回源
    assert len(second) == len(first)


def test_cache_use_cache_false_still_saves(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    source = _FakeSource(sample_bars)
    cache = DataCache(str(tmp_path))
    start, end = date(2023, 1, 1), date(2023, 12, 31)

    cache.load(source, "000001.SZ", start, end)
    df = cache.load(source, "000001.SZ", start, end, use_cache=False)
    assert source.calls == 2
    assert len(df) == len(sample_bars)
    # 合并落盘且去重，行数不会翻倍
    saved = pd.read_parquet(tmp_path / "000001_SZ_qfq_fake.parquet")
    assert len(saved) == len(sample_bars)


def test_cache_clear(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    cache = DataCache(str(tmp_path))
    cache.load(_FakeSource(sample_bars), "600000.SH", date(2023, 1, 1), date(2023, 12, 31))
    path = tmp_path / "600000_SH_qfq_fake.parquet"
    assert path.exists()

    cache.clear("600000.SH", adjust="qfq", source="fake")
    assert not path.exists()
