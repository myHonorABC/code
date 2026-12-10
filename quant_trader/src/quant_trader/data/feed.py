"""数据馈送（DataFeed）。

负责按回测区间加载多标的行情，构建统一的时间轴，并在回测过程中
按时间推进逐根吐出 ``Bar``。引擎通过它获取当前时刻的行情。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Callable, Iterator

import pandas as pd

from quant_trader.data.cache import DataCache
from quant_trader.data.models import Bar
from quant_trader.data.sources import DataSource

logger = logging.getLogger(__name__)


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
        self._timeline: list[datetime] = []
        self._load()

    def _load(self) -> None:
        all_times: set[datetime] = set()
        skipped: list[str] = []
        total = max(len(self.symbols), 1)
        if self._log:
            self._log(
                f"行情加载：{len(self.symbols)} 个标的 | {self.start} ~ {self.end} | "
                f"源 {self.source.name} | 复权 {self.adjust} | 缓存 {self.cache.cache_dir}"
            )
        for index, sym in enumerate(self.symbols, 1):
            if self._progress:
                # 数据加载占总进度的 5% ~ 60%，逐只上报便于前端展示
                self._progress(0.05 + 0.55 * (index - 1) / total, f"加载行情 {sym}（{index}/{total}）")
            try:
                df = self.cache.load(
                    self.source,
                    sym,
                    self.start,
                    self.end,
                    self.adjust,
                    self.use_cache,
                    read_only=self.read_only_cache,
                )
            except Exception as exc:  # noqa: BLE001 - 单标的失败不应中断整体回测
                logger.warning("标的 %s 行情加载失败，已跳过: %s", sym, exc)
                if self._log:
                    reason = f"{type(exc).__name__}: {exc}"
                    if len(reason) > 200:
                        reason = reason[:200] + "…"
                    self._log(f"[{sym}] 行情加载失败，已跳过：{reason}")
                skipped.append(sym)
                continue
            if df.empty:
                logger.warning("标的 %s 在 %s ~ %s 无行情数据，已跳过", sym, self.start, self.end)
                if self._log:
                    self._log(f"[{sym}] 无行情数据，已跳过（区间内为空）")
                skipped.append(sym)
                continue
            df = df.set_index("datetime").sort_index()
            # 用前收盘价推算涨跌停价，供撮合器做涨跌停约束
            board_pct = _limit_pct(sym)
            pct = pd.Series(board_pct, index=df.index)
            periods = self.st_periods.get(sym.upper(), [])
            if board_pct == 0.10 and periods:
                # 沪深主板在风险警示期间为 5%
                st_mask = pd.Series(False, index=df.index)
                for st_start, st_end in periods:
                    st_mask |= (df.index >= pd.Timestamp(st_start)) & (
                        df.index <= pd.Timestamp(st_end)
                    )
                pct[st_mask] = 0.05
            # 首行没有前收盘，limit_* 为 NaN；get_bar 将其转为 None，
            # 撮合器按“无涨跌停限制”处理，不能用 ffill/bfill 伪造前收
            prev_close = df["close"].shift(1)
            df["limit_up"] = (prev_close * (1 + pct)).round(2)
            df["limit_down"] = (prev_close * (1 - pct)).round(2)
            self._data[sym] = df
            all_times.update(df.index.to_pydatetime())
            if self._log and (index % 25 == 0 or index == total):
                self._log(
                    f"加载进度 {index}/{total}：可用 {len(self._data)} 个，跳过 {len(skipped)} 个"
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
                "共 %d 个标的行情加载失败，本次回测仅使用 %d 个标的，结果可能失真",
                len(skipped),
                len(self._data),
            )

    @property
    def timeline(self) -> list[datetime]:
        return self._timeline

    def get_bar(self, symbol: str, dt: datetime) -> Bar | None:
        """获取某标的某时刻的 K 线。"""

        df = self._data.get(symbol)
        if df is None or dt not in df.index:
            return None
        row = df.loc[dt]
        limit_up = row["limit_up"]
        limit_down = row["limit_down"]
        return Bar(
            symbol=symbol,
            datetime=dt,
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row["volume"]),
            amount=float(row.get("amount", 0.0)),
            limit_up=None if pd.isna(limit_up) else float(limit_up),
            limit_down=None if pd.isna(limit_down) else float(limit_down),
        )

    def get_history(self, symbol: str, dt: datetime, window: int) -> pd.DataFrame:
        """获取截至 dt（含）的最近 window 根 K 线，供策略计算指标。"""

        df = self._data.get(symbol)
        if df is None:
            return pd.DataFrame()
        end = df.index.searchsorted(dt, side="right")
        return df.iloc[max(0, end - window):end]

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
