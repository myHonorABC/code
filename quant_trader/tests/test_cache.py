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


class _RangeFakeSource(DataSource):
    """按请求区间返回行情的假数据源，并记录每次请求的区间。"""

    name = "fake"

    def __init__(self, df: pd.DataFrame) -> None:
        self.df = df
        self.calls: list[tuple[date, date]] = []

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        self.calls.append((start, end))
        dates = self.df["datetime"].dt.date
        return self.df[(dates >= start) & (dates <= end)].copy()


def test_update_skips_when_cache_covers(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    source = _RangeFakeSource(sample_bars)
    cache = DataCache(str(tmp_path))
    start, end = date(2023, 1, 2), date(2023, 3, 24)

    first = cache.update(source, "000001.SZ", start, end)
    assert source.calls == [(start, end)]
    assert first["fetched"] == len(sample_bars)
    assert first["total"] == len(sample_bars)

    second = cache.update(source, "000001.SZ", start, end)
    assert len(source.calls) == 1  # 已覆盖，不再回源
    assert second["fetched"] == 0
    assert second["updated"] is False
    assert second["total"] == len(sample_bars)


def test_update_only_fetches_missing_tail(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    source = _RangeFakeSource(sample_bars)
    cache = DataCache(str(tmp_path))
    start = date(2023, 1, 2)

    cache.update(source, "000001.SZ", start, date(2023, 2, 10))
    cached_rows = len(sample_bars[sample_bars["datetime"].dt.date <= date(2023, 2, 10)])
    result = cache.update(source, "000001.SZ", start, date(2023, 3, 24))

    assert len(source.calls) == 2
    assert source.calls[1] == (date(2023, 2, 11), date(2023, 3, 24))
    assert result["fetched"] == len(sample_bars) - cached_rows
    assert result["total"] == len(sample_bars)
    saved = pd.read_parquet(tmp_path / "000001_SZ_qfq_fake.parquet")
    assert len(saved) == len(sample_bars)  # 合并去重，不产生重复


def test_update_only_fetches_missing_head(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    source = _RangeFakeSource(sample_bars)
    cache = DataCache(str(tmp_path))

    cache.update(source, "600000.SH", date(2023, 2, 1), date(2023, 3, 24))
    result = cache.update(source, "600000.SH", date(2023, 1, 2), date(2023, 3, 24))

    assert len(source.calls) == 2
    assert source.calls[1] == (date(2023, 1, 2), date(2023, 1, 31))
    assert result["total"] == len(sample_bars)


def test_cache_read_only_does_not_fetch(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    source = _RangeFakeSource(sample_bars)
    cache = DataCache(str(tmp_path))
    cache.load(source, "000001.SZ", date(2023, 1, 2), date(2023, 2, 10))
    calls = len(source.calls)

    # 请求区间超出缓存时，只读模式返回可用子集，不联网、不落盘
    df = cache.load(
        source, "000001.SZ", date(2022, 1, 1), date(2023, 3, 24), read_only=True
    )
    assert len(source.calls) == calls
    assert not df.empty
    assert df["datetime"].dt.date.max() <= date(2023, 2, 10)


def test_cache_read_only_missing_file(
    tmp_path: Path, sample_bars: pd.DataFrame
) -> None:
    source = _RangeFakeSource(sample_bars)
    cache = DataCache(str(tmp_path))
    df = cache.load(source, "000001.SZ", date(2023, 1, 2), date(2023, 3, 24), read_only=True)
    assert df.empty
    assert not source.calls
