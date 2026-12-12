"""按实际公告日加载逐股 PIT 基本面数据。

数据由 ``scripts/fetch_fundamentals.py`` 预先抓取，回测过程不联网。

文件约定::

    data_fundamentals_pit/fundamentals_YYYY-MM-DD.csv
    code,report_end,announce_date,pb_ratio,roa,inc_return,profit_yoy,cash_flow_ratio,net_profit

文件名中的日期是该文件的报告期，每只股票每个报告期一行。``announce_date``
为实际披露日，公告次日才对策略可见；每只股票独立使用当时已披露的最新报告期，
不使用统一快照日期。
"""

from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

REQUIRED_COLUMNS = [
    "pb_ratio",
    "roa",
    "inc_return",
    "profit_yoy",
    "cash_flow_ratio",
    "net_profit",
]

PIT_FILE_PREFIX = "fundamentals_"
_PIT_NAME_RE = re.compile(r"^fundamentals_(\d{4}-\d{2}-\d{2})\.csv$")


def bare_code(code: str) -> str:
    """统一股票代码为 6 位数字。"""

    value = str(code).strip().upper().split(".")[0]
    return value.zfill(6) if value.isdigit() else value


class FundamentalStore:
    """按交易日返回每只股票当时已公告的最新一期基本面。"""

    def __init__(
        self,
        directory: str | Path = "data_fundamentals_pit",
        index_code: str | None = None,
    ) -> None:
        self.directory = Path(directory)
        code = str(index_code).strip() if index_code is not None else ""
        self.index_code = bare_code(code) if code else None
        self._rows: list = []
        self._dates: list[date] = []
        self._cursor = 0
        self._last_dt: date | None = None
        self._report_ends: dict[str, pd.Timestamp] = {}
        self._values: dict[str, dict[str, float]] = {}
        self._current = self._empty_frame()
        self._load_all()

    @staticmethod
    def _empty_frame() -> pd.DataFrame:
        frame = pd.DataFrame(columns=REQUIRED_COLUMNS)
        frame.index = pd.Index([], name="code")
        return frame

    def _reset_cursor(self) -> None:
        self._cursor = 0
        self._report_ends.clear()
        self._values.clear()
        self._current = self._empty_frame()

    def _load_all(self) -> None:
        if not self.directory.exists():
            logger.warning("基本面目录不存在: %s（策略将无法选股）", self.directory)
            return
        frames: list[pd.DataFrame] = []
        for path in sorted(self.directory.glob(f"{PIT_FILE_PREFIX}*.csv")):
            match = _PIT_NAME_RE.search(path.name)
            if match is None:
                continue
            try:
                df = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
            except (ValueError, OSError, pd.errors.ParserError) as exc:
                logger.warning("跳过无效基本面文件 %s: %s", path.name, exc)
                continue
            required = {"code", "announce_date", *REQUIRED_COLUMNS}
            missing = sorted(required - set(df.columns))
            if missing:
                logger.warning("基本面文件缺少列 %s: %s", missing, path.name)
                continue
            if "report_end" not in df.columns:
                df["report_end"] = match.group(1)
            frames.append(df)
        if not frames:
            logger.warning("基本面目录没有可用的报告期文件: %s（策略将无法选股）", self.directory)
            return
        df = pd.concat(frames, ignore_index=True)
        df["code"] = df["code"].map(bare_code)
        df["report_end"] = pd.to_datetime(df["report_end"], errors="coerce")
        df["announce_date"] = pd.to_datetime(df["announce_date"], errors="coerce")
        df = df.dropna(subset=["code", "report_end", "announce_date"])
        for col in REQUIRED_COLUMNS:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df["available_date"] = df["announce_date"] + pd.Timedelta(days=1)
        self._dates = sorted({value.date() for value in df["announce_date"]})

        columns = ["code", "report_end", "available_date", *REQUIRED_COLUMNS]
        df = df.drop_duplicates(subset=["code", "report_end"], keep="last")
        records = df[columns].sort_values(["available_date", "report_end"], kind="stable")
        self._rows = list(records.itertuples(index=False))

    def latest(self, dt: date) -> pd.DataFrame:
        """返回 ``dt`` 当日可见的数据；公告日当天仍不可见。

        顺序回测时用游标增量推进，没有新公告时复用同一个 DataFrame；若调用
        日期回退则重建游标，保证结果与调用顺序无关。
        """

        if self._last_dt is not None and dt < self._last_dt:
            self._reset_cursor()
        self._last_dt = dt
        timestamp = pd.Timestamp(dt)
        changed = False
        while self._cursor < len(self._rows):
            row = self._rows[self._cursor]
            if row.available_date > timestamp:
                break
            current_end = self._report_ends.get(row.code)
            if current_end is None or row.report_end >= current_end:
                self._report_ends[row.code] = row.report_end
                self._values[row.code] = {
                    col: getattr(row, col) for col in REQUIRED_COLUMNS
                }
                changed = True
            self._cursor += 1
        if changed:
            self._current = pd.DataFrame.from_dict(
                self._values, orient="index", columns=REQUIRED_COLUMNS
            ).sort_index()
            self._current.index.name = "code"
        return self._current

    @property
    def dates(self) -> list[date]:
        """已加载记录的实际公告日期。"""

        return list(self._dates)
