"""本地数据缓存。

使用 Parquet 存储行情，按 ``{cache_dir}/{symbol}_{adjust}_{source}.parquet``
组织，读取时按日期区间过滤。缓存覆盖所需区间则直接读取，否则回源并落盘。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quant_trader.data.sources import STANDARD_COLUMNS, DataSource, get_data_source

logger = logging.getLogger(__name__)

# 缓存首尾日期允许的偏差：容忍周末、节假日导致的端点偏移
_COVERAGE_TOLERANCE_DAYS = 10

# 主数据源失败时按顺序尝试的备用源
_FALLBACK_SOURCES = ("akshare", "xueqiu")

#: 数据源已确认过的区间记录文件名（隐藏文件，与行情缓存同目录）
_COVERAGE_FILE = ".coverage.json"
#: 每个缓存文件最多保留的已确认区间数，超出时丢弃最窄的
_COVERAGE_MAX_RANGES = 6
#: 进程内共享的区间记录：{缓存目录绝对路径: {文件名: [[start, end], ...]}}
_COVERAGE_STATE: dict[str, dict[str, dict[str, Any]]] = {}
_COVERAGE_LAST_FLUSH: dict[str, float] = {}
_COVERAGE_LOCK = threading.RLock()

#: 进程级 Parquet 原始帧缓存。
#:
#: 相位回测与绩效动态候选账户会在同一进程内反复读取同一批行情文件，
#: ``pd.read_parquet`` 的解析开销远高于按日期切片。这里按
#: (路径, mtime, 大小) 缓存已解析、已按时间排序的原始帧，命中时只做切片，
#: 从而把「N 个相位 + 候选账户」的重复解析压缩为每文件一次。
#: 文件被更新（mtime/大小变化）或超出容量时自动失效。
_RAW_FRAME_CACHE: "OrderedDict[tuple[str, int, int], pd.DataFrame]" = OrderedDict()
_RAW_FRAME_LOCK = threading.Lock()
_RAW_FRAME_MAX = 3000


def _read_parquet_cached(path: Path) -> pd.DataFrame:
    """读取 Parquet 原始帧，进程内按 (路径, mtime, 大小) 复用。

    返回的 DataFrame 是**只读共享对象**：调用方只能切片或读取，不能原地修改，
    否则会污染同一进程内其他回测。需要改动时请先 ``.copy()``。
    """

    try:
        stat = path.stat()
    except OSError:
        return pd.DataFrame()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _RAW_FRAME_LOCK:
        cached = _RAW_FRAME_CACHE.get(key)
        if cached is not None:
            _RAW_FRAME_CACHE.move_to_end(key)
            return cached
    try:
        df = pd.read_parquet(path)
    except (OSError, ValueError):
        return pd.DataFrame()
    df["datetime"] = pd.to_datetime(df["datetime"])
    df = df.sort_values("datetime").reset_index(drop=True)
    with _RAW_FRAME_LOCK:
        _RAW_FRAME_CACHE[key] = df
        while len(_RAW_FRAME_CACHE) > _RAW_FRAME_MAX:
            _RAW_FRAME_CACHE.popitem(last=False)
    return df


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

    def load_cached(
        self, symbol: str, adjust: str = "qfq", source: str = "xueqiu"
    ) -> pd.DataFrame:
        """只读取本地缓存，不联网；文件不存在时返回空表。"""

        path = self._path(symbol, adjust, source)
        if not path.exists():
            return pd.DataFrame()
        df = _read_parquet_cached(path)
        # 调用方可能修改返回值，这里给出副本，避免污染进程级共享帧
        return df.copy() if not df.empty else pd.DataFrame()

    def load(
        self,
        source: DataSource,
        symbol: str,
        start: date,
        end: date,
        adjust: str = "qfq",
        use_cache: bool = True,
        read_only: bool = False,
    ) -> pd.DataFrame:
        """加载行情，优先读缓存。

        ``use_cache=True`` 且缓存覆盖所需区间时直接返回缓存；否则回源下载，
        下载结果总会与已有缓存合并后落盘（``use_cache=False`` 即强制回源）。

        是否"覆盖"除了看首尾日期与中间空洞，还要看数据源是否已经确认过该区间：
        缓存文件会被记录已确认区间（``.coverage.json``），命中记录时不再联网。
        这样同一段区间只会回源一次——否则"上市较晚""长期停牌""已退市"的标的
        每次回测都会白白重下，单个回测白跑数十秒。

        ``read_only=True`` 时只读本地缓存，不联网也不落盘；缓存不足时返回
        可用区间（可能为空），供参数优化等并行只读场景使用。
        """

        path = self._path(symbol, adjust, source.name)
        if path.exists():
            # 复用进程级原始帧：相位回测与候选账户只做切片，不再重复解析 Parquet
            df = _read_parquet_cached(path)
            if not df.empty:
                mask = (df["datetime"].dt.date >= start) & (df["datetime"].dt.date <= end)
                sub = df.loc[mask]
                if use_cache:
                    if self._coverage_confirmed(path, start, end):
                        # 数据源已确认过该区间：即便返回空表也不再回源
                        return sub.reset_index(drop=True)
                    if self._covers(df, start, end) and not sub.empty:
                        self.mark_coverage(path, start, end)
                        return sub.reset_index(drop=True)
                if read_only:
                    return sub.reset_index(drop=True) if not sub.empty else pd.DataFrame()
        elif read_only:
            return pd.DataFrame()

        df = self._fetch_with_fallback(source, symbol, start, end, adjust)
        if df.empty:
            # 数据源在该区间确实没有数据：记录后避免反复回源
            if not read_only:
                self.mark_coverage(path, start, end)
            return df
        self._merge_save(path, df)
        if not read_only:
            self.mark_coverage(path, start, end)
        return df

    def update(
        self,
        source: DataSource,
        symbol: str,
        start: date,
        end: date,
        adjust: str = "qfq",
    ) -> dict[str, Any]:
        """增量更新行情缓存，只回源下载本地缺失的首尾区间。

        已有数据不会重复请求；缓存文件不存在或损坏时退化为整段下载。
        返回 ``{"df", "fetched", "total", "updated", "start", "end"}``。
        """

        path = self._path(symbol, adjust, source.name)
        existing: pd.DataFrame | None = None
        if path.exists():
            try:
                existing = pd.read_parquet(path)
                existing["datetime"] = pd.to_datetime(existing["datetime"])
            except Exception as exc:  # noqa: BLE001 - 缓存损坏时整段重下
                logger.warning("缓存文件 %s 读取失败，将重新下载: %s", path, exc)
                existing = None

        if existing is None or existing.empty:
            fetched = self._fetch_with_fallback(source, symbol, start, end, adjust)
            new_rows = len(fetched)
            if not fetched.empty:
                self._merge_save(path, fetched)
            # 整段区间都问过数据源了，记录后回测不必再次回源
            self.mark_coverage(path, start, end)
        else:
            dates = existing["datetime"]
            cached_start = dates.min().date()
            cached_end = dates.max().date()
            ranges: list[tuple[date, date]] = []
            if start < cached_start:
                ranges.append((start, min(end, cached_start - timedelta(days=1))))
            if end > cached_end:
                ranges.append((max(start, cached_end + timedelta(days=1)), end))

            frames: list[pd.DataFrame] = []
            consulted: list[tuple[date, date]] = []
            for part_start, part_end in ranges:
                if part_start > part_end:
                    continue
                frame = self._fetch_with_fallback(source, symbol, part_start, part_end, adjust)
                consulted.append((part_start, part_end))
                if not frame.empty:
                    frames.append(frame)
            new_rows = sum(len(frame) for frame in frames)
            if frames:
                self._merge_save(path, pd.concat(frames, ignore_index=True))
            # 已有区间 + 本次补拉的首尾区间若能拼成连续覆盖，记录整段已确认
            if consulted:
                spans = [(cached_start, cached_end), *consulted]
                if _hull_covers(spans, start, end):
                    self.mark_coverage(path, start, end)
            else:
                # 本地已覆盖请求区间、本次没有回源：仍按文件实际区间补记一次，
                # 否则覆盖率统计会把「文件早就完整」的标的当成无缓存记录
                self.mark_coverage(path, cached_start, cached_end)

        merged = pd.DataFrame()
        if path.exists():
            merged = pd.read_parquet(path)
            merged["datetime"] = pd.to_datetime(merged["datetime"])
        if merged.empty:
            sub = merged
        else:
            mask = (merged["datetime"].dt.date >= start) & (merged["datetime"].dt.date <= end)
            sub = merged.loc[mask].sort_values("datetime").reset_index(drop=True)
        return {
            "df": sub,
            "fetched": int(new_rows),
            "total": int(len(sub)),
            "updated": bool(new_rows),
            "start": sub["datetime"].min().date() if not sub.empty else None,
            "end": sub["datetime"].max().date() if not sub.empty else None,
        }

    def _fetch_with_fallback(
        self, source: DataSource, symbol: str, start: date, end: date, adjust: str
    ) -> pd.DataFrame:
        """拉取行情：主数据源失败后立即切换备用源。

        主源本身已内置重试（雪球会重建会话），这里不再叠加二次尝试，
        避免单个失败标的耗时过长（批量回测时会被放大数百倍）。
        备用源的数据仍以主源文件名落盘，后续回测可直接命中缓存。
        """

        last_exc: Exception | None = None
        try:
            return source.get_daily(symbol, start, end, adjust=adjust)
        except Exception as exc:  # noqa: BLE001 - 失败后尝试备用源
            last_exc = exc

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

    # ------------------------------------------------------------ 已确认区间
    def mark_coverage(self, path: Path, start: date, end: date) -> None:
        """记录"数据源已确认过 [start, end]"：区间内没有的数据就是真没有。

        记录写在与行情缓存同目录的 ``.coverage.json``，进程内共享一份，
        避免每次回测都为"上市较晚/停牌/退市"的标的重复联网。
        记录同时保存文件修改时间，缓存文件被外部改动后记录自动失效。
        """

        store = _coverage_store(self.cache_dir)
        key = path.name
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = time.time()
        with _COVERAGE_LOCK:
            entry = store.get(key) or {"ranges": [], "mtime": mtime}
            merged = _merge_ranges(
                [*entry.get("ranges", []), [start.isoformat(), end.isoformat()]]
            )
            if merged == entry.get("ranges") and entry.get("mtime") == mtime:
                return
            store[key] = {"ranges": merged[:_COVERAGE_MAX_RANGES], "mtime": mtime}
            # 批量下载时逐个落盘会放大磁盘开销：短时间内合并写入，
            # 进程内以内存记录为准（任务结束时调用 flush_coverage 兜底）
            now = time.monotonic()
            if now - _COVERAGE_LAST_FLUSH.get(str(self.cache_dir), 0.0) >= 1.0:
                _flush_coverage(self.cache_dir, store)
                _COVERAGE_LAST_FLUSH[str(self.cache_dir)] = now

    def flush_coverage(self) -> None:
        """把内存中的已确认区间记录强制落盘。"""

        with _COVERAGE_LOCK:
            _flush_coverage(self.cache_dir, _coverage_store(self.cache_dir))
            _COVERAGE_LAST_FLUSH[str(self.cache_dir)] = time.monotonic()

    def _coverage_confirmed(self, path: Path, start: date, end: date) -> bool:
        """判断 ``[start, end]`` 是否已被数据源确认过（可直接信任本地缓存）。"""

        store = _coverage_store(self.cache_dir)
        with _COVERAGE_LOCK:
            entry = store.get(path.name)
        if not entry:
            return False
        try:
            if path.stat().st_mtime != entry.get("mtime"):
                # 缓存文件被重写/替换过，旧记录不再可信
                return False
        except OSError:
            return False
        s, e = start.isoformat(), end.isoformat()
        return any(low <= s and e <= high for low, high in entry.get("ranges", []))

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
            try:
                old = pd.read_parquet(path)
                old["datetime"] = pd.to_datetime(old["datetime"])
                df = pd.concat([old, df], ignore_index=True)
            except Exception as exc:  # noqa: BLE001 - 损坏文件降级为重写
                logger.warning("缓存文件 %s 损坏（%s），将清除后重写", path.name, exc)
                try:
                    path.unlink()
                except OSError:
                    pass
        df = df.drop_duplicates(subset=["datetime"]).sort_values("datetime")
        # 确保所有数值列长度一致（防止上游返回 ragged rows 导致 pyarrow 写 parquet 崩）
        for col in STANDARD_COLUMNS:
            if col not in df.columns:
                df[col] = 0.0
        df = df[STANDARD_COLUMNS].copy()
        df.to_parquet(path, index=False)


# ---------------------------------------------------------------- 区间工具
def _merge_ranges(ranges: list[list[str]]) -> list[list[str]]:
    """合并有重叠或相接的日期区间，返回按起点排序的新列表。"""

    ordered = sorted(([lo, hi] for lo, hi in ranges if lo <= hi), key=lambda item: item[0])
    merged: list[list[str]] = []
    for lo, hi in ordered:
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1][1] = hi
            continue
        merged.append([lo, hi])
    return merged


def _hull_covers(spans: list[tuple[date, date]], start: date, end: date) -> bool:
    """若干区间合并后是否能连续覆盖 ``[start, end]``。"""

    merged = _merge_ranges([[lo.isoformat(), hi.isoformat()] for lo, hi in spans])
    s, e = start.isoformat(), end.isoformat()
    return any(lo <= s and e <= hi for lo, hi in merged)


def _coverage_store(cache_dir: Path) -> dict[str, dict[str, Any]]:
    """读取（并缓存）某个缓存目录的已确认区间表。

    表结构：``{文件名: {"ranges": [[start, end], ...], "mtime": 文件修改时间}}``；
    早期版本只存区间列表，读取时兼容转换（视为已过期，下次记录时补齐时间）。
    """

    key = str(Path(cache_dir).resolve())
    with _COVERAGE_LOCK:
        store = _COVERAGE_STATE.get(key)
        if store is not None:
            return store
        store = {}
        try:
            raw = json.loads((Path(cache_dir) / _COVERAGE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            for name, value in raw.items():
                if isinstance(value, list):
                    pairs, mtime = value, 0.0
                elif isinstance(value, dict):
                    pairs, mtime = value.get("ranges") or [], float(value.get("mtime") or 0.0)
                else:
                    continue
                merged = _merge_ranges(
                    [list(item) for item in pairs if isinstance(item, list) and len(item) == 2]
                )
                if merged:
                    store[name] = {"ranges": merged, "mtime": mtime}
        _COVERAGE_STATE[key] = store
        return store


def _flush_coverage(cache_dir: Path, store: dict[str, dict[str, Any]]) -> None:
    """把已确认区间表落盘（调用方需持有锁）。

    先写临时文件再原子替换：多个回测进程并行时，若直接覆盖写，
    其他进程可能读到截断的 JSON（解析失败会丢掉全部已确认区间）。
    """

    try:
        target = Path(cache_dir)
        target.mkdir(parents=True, exist_ok=True)
        path = target / _COVERAGE_FILE
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        logger.debug("已确认区间记录写入失败: %s", cache_dir, exc_info=True)
