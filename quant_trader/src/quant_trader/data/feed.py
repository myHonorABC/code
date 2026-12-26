"""数据馈送（DataFeed）。

负责按回测区间加载多标的行情，构建统一的时间轴，并在回测过程中
按时间推进逐根吐出 ``Bar``。引擎通过它获取当前时刻的行情。
"""

from __future__ import annotations

import logging
import math
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import Callable

import numpy as np
import pandas as pd

from quant_trader.data.cache import DataCache
from quant_trader.data.models import Bar
from quant_trader.data.sources import DataSource

logger = logging.getLogger(__name__)

#: 行情加载并发数：读 Parquet 与（必要时）联网回源都是 I/O 等待，
#: 并发加载可把数百个标的的加载时间压缩到原来的几分之一。
LOAD_WORKERS = 8

#: 撮合需要的数值列，加载后一次性转成 numpy 数组供逐根取数使用
_BAR_COLUMNS = ("open", "high", "low", "close", "volume", "amount", "limit_up", "limit_down")


def _limit_pct(symbol: str) -> float:
    """按板块返回涨跌停幅度：北交所 30%，创业板/科创板 20%，其余 10%。"""

    code = symbol.split(".")[0]
    upper = symbol.upper()
    if upper.endswith(".BJ") or code.startswith(("4", "8")):
        return 0.30
    if upper.endswith(".SZ") and code.startswith(("300", "301")):
        return 0.20
    if upper.endswith(".SH") and code.startswith(("688", "689")):
        return 0.20
    return 0.10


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
        st_periods: dict[str, list[tuple[date, date]]] | None = None,
        progress: Callable[[float, str], None] | None = None,
        log: Callable[[str], None] | None = None,
        read_only_cache: bool = False,
    ) -> None:
        self.source = source
        self.symbols = symbols
        self.start = start
        self.end = end
        self.adjust = adjust
        self.cache = DataCache(cache_dir)
        self.use_cache = use_cache
        self.read_only_cache = read_only_cache
        self.st_periods = {s.upper(): v for s, v in (st_periods or {}).items()}
        self._progress = progress
        self._log = log
        # symbol -> DataFrame(index=datetime)
        self._data: dict[str, pd.DataFrame] = {}
        # symbol -> 纯 datetime 列表（bisect 定位窗口区间，远快于 DatetimeIndex 逐元素装箱）
        self._stamps: dict[str, list[datetime]] = {}
        # symbol -> {datetime: 行号}，供逐根取数 O(1) 命中
        self._pos: dict[str, dict[datetime, int]] = {}
        # symbol -> {列名: numpy 数组}，避免逐根调用 pandas 标量访问
        self._arrays: dict[str, dict[str, np.ndarray]] = {}
        # (统计类型, symbol, 窗口) -> 全序列滚动结果，按需计算并复用
        self._rolling: dict[tuple[str, str, int], np.ndarray] = {}
        self._timeline: list[datetime] = []
        #: 共享行情时本相位允许看到的最早日期；None 表示不额外截断。
        #: 多相位回测只在交易起点上不同，若直接共享一份更早的行情，窗口不足的
        #: 边界会变化并改变策略信号，因此用可见起点还原「各自加载」的视野。
        self.visible_from: date | None = None
        self._visible_row: dict[str, int] | None = None
        self._load()

    def set_visible_from(self, day: date | None) -> None:
        """设置可见的最早日期（共享行情时使用）。``None`` 表示不截断。"""

        self.visible_from = day
        if day is None:
            self._visible_row = None
            return
        stamp = pd.Timestamp(day).to_pydatetime()
        self._visible_row = {
            symbol: bisect_left(stamps, stamp) for symbol, stamps in self._stamps.items()
        }

    def _visible(self, symbol: str) -> int:
        if not self._visible_row:
            return 0
        return self._visible_row.get(symbol, 0)

    def _load(self) -> None:
        all_times: set[datetime] = set()
        skipped: list[str] = []
        total = max(len(self.symbols), 1)
        done = 0
        if self._log:
            self._log(
                f"行情加载：{len(self.symbols)} 个标的 | {self.start} ~ {self.end} | "
                f"源 {self.source.name} | 复权 {self.adjust} | 缓存 {self.cache.cache_dir}"
            )
        workers = min(LOAD_WORKERS, total)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="qt-feed") as pool:
            futures = {pool.submit(self._load_one, sym): sym for sym in self.symbols}
            for future in as_completed(futures):
                sym = futures[future]
                done += 1
                if self._progress:
                    # 数据加载占总进度的 5% ~ 60%，逐只上报便于前端展示
                    self._progress(
                        0.05 + 0.55 * (done - 1) / total,
                        f"加载行情 {sym}（{done}/{total}）",
                    )
                try:
                    frame = future.result()
                except Exception as exc:  # noqa: BLE001 - 单标的失败不应中断整体回测
                    logger.warning("标的 %s 行情加载失败，已跳过: %s", sym, exc)
                    if self._log:
                        reason = f"{type(exc).__name__}: {exc}"
                        if len(reason) > 200:
                            reason = reason[:200] + "…"
                        self._log(f"[{sym}] 行情加载失败，已跳过：{reason}")
                    skipped.append(sym)
                    continue
                if frame is None:
                    logger.warning(
                        "标的 %s 在 %s ~ %s 无行情数据，已跳过", sym, self.start, self.end
                    )
                    if self._log:
                        self._log(f"[{sym}] 无行情数据，已跳过（区间内为空）")
                    skipped.append(sym)
                    continue
                self._data[sym] = frame
                stamps = frame.index.to_pydatetime()
                self._stamps[sym] = list(stamps)
                self._pos[sym] = {dt: i for i, dt in enumerate(stamps)}
                self._arrays[sym] = {
                    col: frame[col].to_numpy(dtype="float64") for col in _BAR_COLUMNS
                }
                all_times.update(stamps)
                if self._log and (done % 25 == 0 or done == total):
                    self._log(
                        f"加载进度 {done}/{total}：可用 {len(self._data)} 个，"
                        f"跳过 {len(skipped)} 个"
                    )
        self._timeline = sorted(all_times)
        if self._log:
            if skipped:
                preview = "、".join(skipped[:20])
                suffix = f" 等 {len(skipped)} 个" if len(skipped) > 20 else ""
                self._log(
                    f"行情加载完成：可用 {len(self._data)} 个，跳过 {len(skipped)} 个"
                    f"（{preview}{suffix}）"
                )
                self._log("提示：缺失标的可在「数据下载」页补齐行情后重试")
            else:
                self._log(
                    f"行情加载完成：{len(self._data)} 个标的，"
                    f"{len(self._timeline)} 个交易日"
                )
        if skipped:
            logger.warning(
                "共 %d 个标的在回测区间内无可用行情，已跳过；"
                "本次回测使用其余 %d 个标的，结果不包含已跳过标的",
                len(skipped),
                len(self._data),
            )

    def _load_one(self, sym: str) -> pd.DataFrame | None:
        """加载单个标的并补齐涨跌停价列；空数据返回 None。

        该方法在线程池中并发执行，因此不直接修改共享状态。
        """

        df = self.cache.load(
            self.source,
            sym,
            self.start,
            self.end,
            self.adjust,
            self.use_cache,
            read_only=self.read_only_cache,
        )
        if df.empty:
            return None
        frame = df.set_index("datetime").sort_index()
        for col in _BAR_COLUMNS:
            if col not in frame.columns:
                frame[col] = 0.0 if col not in {"limit_up", "limit_down"} else np.nan
        # 用前收盘价推算涨跌停价，供撮合器做涨跌停约束
        board_pct = _limit_pct(sym)
        pct = pd.Series(board_pct, index=frame.index)
        periods = self.st_periods.get(sym.upper(), [])
        if board_pct == 0.10 and periods:
            # 沪深主板在风险警示期间为 5%
            st_mask = pd.Series(False, index=frame.index)
            for st_start, st_end in periods:
                st_mask |= (frame.index >= pd.Timestamp(st_start)) & (
                    frame.index <= pd.Timestamp(st_end)
                )
            pct[st_mask] = 0.05
        # 首行没有前收盘，limit_* 为 NaN；get_bar 将其转为 None，
        # 撮合器按“无涨跌停限制”处理，不能用 ffill/bfill 伪造前收
        prev_close = frame["close"].shift(1)
        frame["limit_up"] = (prev_close * (1 + pct)).round(2)
        frame["limit_down"] = (prev_close * (1 - pct)).round(2)
        return frame

    @property
    def timeline(self) -> list[datetime]:
        return self._timeline

    def get_bar(self, symbol: str, dt: datetime) -> Bar | None:
        """获取某标的某时刻的 K 线。"""

        pos = self._pos.get(symbol)
        if pos is None:
            return None
        row = pos.get(dt)
        if row is None:
            return None
        return self.bar_at(symbol, dt, row)

    def bar_at(self, symbol: str, dt: datetime, row: int) -> Bar:
        """按行号构建 K 线（已知该行存在，供逐日批量取数复用）。"""

        values = self._arrays[symbol]
        limit_up = values["limit_up"][row]
        limit_down = values["limit_down"][row]
        visible = self._visible_row
        if visible is not None and row == visible.get(symbol, 0):
            # 单独加载时该标的的首个可见 K 线没有前收盘，涨跌停按无限制处理
            limit_up = float("nan")
            limit_down = float("nan")
        return Bar(
            symbol=symbol,
            datetime=dt,
            open=float(values["open"][row]),
            high=float(values["high"][row]),
            low=float(values["low"][row]),
            close=float(values["close"][row]),
            volume=float(values["volume"][row]),
            amount=float(values["amount"][row]),
            limit_up=None if math.isnan(limit_up) else float(limit_up),
            limit_down=None if math.isnan(limit_down) else float(limit_down),
        )

    def get_history(self, symbol: str, dt: datetime, window: int) -> pd.DataFrame:
        """获取截至 dt（含）的最近 window 根 K 线，供策略计算指标。"""

        frame = self._data.get(symbol)
        if frame is None:
            return pd.DataFrame()
        end = bisect_right(self._stamps[symbol], dt)
        return frame.iloc[max(self._visible(symbol), end - window):end]

    def close_window(self, symbol: str, dt: datetime, window: int) -> np.ndarray | None:
        """截至 dt（含）最近 ``window`` 根收盘价；数据不足返回 ``None``。

        返回数组视图（不复制），供只需收盘价的策略避免构建 DataFrame。
        """

        arrays = self._arrays.get(symbol)
        if arrays is None or window <= 0:
            return None
        row = self._pos[symbol].get(dt)
        if row is None or row + 1 - window < self._visible(symbol):
            return None
        return arrays["close"][row + 1 - window : row + 1]

    # ------------------------------------------------------------ 指标快取
    def bars_before(self, symbol: str, dt: datetime) -> int:
        """截至 dt（含）累计有多少根 K 线，等价于 ``len(get_history(...))`` 的上限。"""

        stamps = self._stamps.get(symbol)
        if stamps is None:
            return 0
        return max(0, bisect_right(stamps, dt) - self._visible(symbol))

    def stamp_back(self, symbol: str, dt: datetime, back: int) -> datetime | None:
        """dt（含）向前数 ``back`` 根的交易日；越界返回 None。"""

        stamps = self._stamps.get(symbol)
        if stamps is None:
            return None
        row = bisect_right(stamps, dt)
        if row - self._visible(symbol) <= back:
            return None
        return stamps[row - 1 - back]

    def close_array(self, symbol: str) -> np.ndarray | None:
        arrays = self._arrays.get(symbol)
        if arrays is None:
            return None
        start = self._visible(symbol)
        return arrays["close"] if start == 0 else arrays["close"][start:]

    def field_window(self, symbol: str, dt: datetime, field: str, window: int) -> np.ndarray | None:
        """截至 dt（含）最近 ``window`` 根的某一字段数组（high/low/open/close/volume）。"""
        arrays = self._arrays.get(symbol)
        if arrays is None or window <= 0 or field not in arrays:
            return None
        row = self._pos[symbol].get(dt)
        if row is None or row + 1 - window < self._visible(symbol):
            return None
        return arrays[field][row + 1 - window : row + 1]

    def value_at(self, symbol: str, dt: datetime, kind: str, window: int) -> float | None:
        """当日滚动统计值（``mean`` / ``std``），与 pandas ``rolling`` 语义一致。

        整段序列只算一次并缓存，逐日调用退化为一次数组取值，
        避免每个标的每天都重建 ``Series`` 再 ``rolling``。
        """

        start_row = self._visible(symbol)
        key = (kind, symbol, window, start_row)
        series = self._rolling.get(key)
        if series is None:
            arrays = self._arrays.get(symbol)
            if arrays is None or window <= 0:
                return None
            close = arrays["close"][start_row:]
            rolling = pd.Series(close).rolling(window)
            series = (rolling.mean() if kind == "mean" else rolling.std()).to_numpy()
            self._rolling[key] = series
        row = self._pos[symbol].get(dt)
        if row is None:
            return None
        index = row - start_row
        if index < 0 or index >= series.size:
            return None
        value = series[index]
        return None if math.isnan(value) else float(value)

    def change(self, symbol: str, dt: datetime, window: int) -> float | None:
        """截至 dt 的 ``window`` 日区间收益，等价于 ``close[-1] / close[-(window+1)] - 1``。"""

        close = self.close_array(symbol)
        if close is None or window <= 0:
            return None
        row = self._pos[symbol].get(dt)
        if row is None:
            return None
        index = row - self._visible(symbol)
        if index < window or index >= close.size:
            return None
        base = close[index - window]
        if base <= 0 or math.isnan(base):
            return None
        return float(close[index] / base - 1.0)

    def count_tradable_days(self, symbols: list[str], start: date) -> int:
        """统计 ``start``（含）之后至少有一个给定标的有行情的天数。

        仅用于进度条的分母，逐日构建 ``Bar`` 再判断太慢，这里直接用各标的的
        时间戳集合求并集，不构造任何 K 线对象。
        """

        stamps: set[datetime] = set()
        for symbol in symbols:
            position = self._pos.get(symbol)
            if position:
                stamps.update(position)
        if not stamps:
            return 0
        visible = self.visible_from
        count = 0
        for dt in stamps:
            day = dt.date()
            if day < start:
                continue
            if visible is not None and day < visible:
                continue
            count += 1
        return count

    def iter_bars(self) -> Iterator[tuple[datetime, DayBars]]:
        """按时间轴逐根迭代，返回 (时间, 当日行情视图)。

        当日行情是 ``DayBars``：先只算出当天有行情的标的与行号，K 线本身在被
        访问时才构建。回测每天都会取全池行情，但真正用到的往往只有持仓与候选
        的十几只，按需构建能把这一环节的开销降一个数量级。
        """

        positions = [self._pos.get(sym) for sym in self.symbols]
        symbols = list(self.symbols)
        visible = self.visible_from
        for dt in self._timeline:
            if visible is not None and dt.date() < visible:
                continue
            rows: dict[str, int] = {}
            for symbol, position in zip(symbols, positions):
                if position is None:
                    continue
                row = position.get(dt)
                if row is not None:
                    rows[symbol] = row
            if rows:
                yield dt, DayBars(self, dt, rows)


class DayBars(Mapping[str, Bar]):
    """某一交易日的行情视图：按标的取用时才构建 ``Bar``。

    只读映射，键为当天有行情的标的（顺序与 ``DataFeed.symbols`` 一致）。
    ``restrict()`` 返回共享同一份已构建缓存的新视图，供成分/ST 过滤使用，
    避免为了收窄标的集合而把当天所有 K 线都实例化。
    """

    __slots__ = ("_feed", "_dt", "_rows", "_built")

    def __init__(
        self,
        feed: DataFeed,
        dt: datetime,
        rows: dict[str, int],
        built: dict[str, Bar] | None = None,
    ) -> None:
        self._feed = feed
        self._dt = dt
        self._rows = rows
        self._built: dict[str, Bar] = {} if built is None else built

    def __getitem__(self, symbol: str) -> Bar:
        bar = self._built.get(symbol)
        if bar is None:
            bar = self._feed.bar_at(symbol, self._dt, self._rows[symbol])
            self._built[symbol] = bar
        return bar

    def __iter__(self) -> Iterator[str]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    def __contains__(self, symbol: object) -> bool:
        return symbol in self._rows

    def get(self, symbol: str, default: Bar | None = None) -> Bar | None:
        if symbol not in self._rows:
            return default
        return self[symbol]

    def restrict(self, symbols: set[str] | list[str]) -> DayBars:
        """只保留给定标的的视图，与当前视图共享已构建的 K 线缓存。"""

        keep = symbols if isinstance(symbols, (set, frozenset)) else set(symbols)
        rows = {s: r for s, r in self._rows.items() if s in keep}
        return DayBars(self._feed, self._dt, rows, self._built)


def restrict_bars(
    bars: Mapping[str, Bar], symbols: set[str] | list[str]
) -> Mapping[str, Bar]:
    """按标的集合收窄当日行情；``DayBars`` 返回轻量视图，普通字典照常复制。"""

    if isinstance(bars, DayBars):
        return bars.restrict(symbols)
    keep = symbols if isinstance(symbols, (set, frozenset)) else set(symbols)
    return {s: b for s, b in bars.items() if s in keep}
