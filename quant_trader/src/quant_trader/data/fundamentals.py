"""基本面数据快照加载。

数据由 ``scripts/fetch_fundamentals.py`` 预先抓取为季度快照 CSV，回测时
按日期读取最近一期，避免回测过程联网。

文件约定::

    data_fundamentals/fundamentals_YYYY-MM-DD.csv
    code,pb_ratio,roa,inc_return,profit_yoy,cash_flow_ratio,net_profit

- ``code``：6 位股票代码（也兼容 ``000001.SZ`` 形式，内部统一为 6 位）
- ``roa``：净资产收益率（akshare 无 ROA 时的替代口径，见抓取脚本说明）
- ``inc_return``：营业收入同比增速（%）
- ``profit_yoy``：净利润同比增速（%）
- ``cash_flow_ratio``：每股经营现金流 / 每股收益
- ``net_profit``：净利润（元），用于剔除亏损公司

快照日期使用“报告期 + 45 天”作为可用日期，避免用到尚未公告的财报。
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

_NAME_RE = re.compile(r"fundamentals_(\d{4}-\d{2}-\d{2})\.csv$")


def bare_code(code: str) -> str:
    """统一股票代码为 6 位数字。"""

    value = str(code).strip().upper().split(".")[0]
    return value.zfill(6) if value.isdigit() else value


class FundamentalStore:
    """按日期读取最近一期基本面快照。"""

    def __init__(self, directory: str | Path = "data_fundamentals") -> None:
        self.directory = Path(directory)
        # [(快照日期, DataFrame(index=6 位代码))]
        self._snapshots: list[tuple[date, pd.DataFrame]] = []
        self._load_all()

    def _load_all(self) -> None:
        if not self.directory.exists():
            logger.warning("基本面目录不存在: %s（策略将无法选股）", self.directory)
            return
        for path in sorted(self.directory.glob("fundamentals_*.csv")):
            match = _NAME_RE.search(path.name)
            if match is None:
                continue
            try:
                snapshot_date = date.fromisoformat(match.group(1))
                df = pd.read_csv(path)
            except (ValueError, OSError, pd.errors.ParserError) as exc:
                logger.warning("跳过无效基本面文件 %s: %s", path.name, exc)
                continue
            if "code" not in df.columns:
                logger.warning("基本面文件缺少 code 列: %s", path.name)
                continue
            df = df.set_index(df["code"].map(bare_code))
            df = df.drop(columns=["code"], errors="ignore")
            for col in REQUIRED_COLUMNS:
                if col not in df.columns:
                    df[col] = float("nan")
            df = df[REQUIRED_COLUMNS].apply(pd.to_numeric, errors="coerce")
            self._snapshots.append((snapshot_date, df))
        self._snapshots.sort(key=lambda item: item[0])

    def latest(self, dt: date) -> pd.DataFrame:
        """返回 ``dt`` 之前（含）最近一期快照，没有则返回空表。"""

        chosen: pd.DataFrame | None = None
        for snapshot_date, df in self._snapshots:
            if snapshot_date <= dt:
                chosen = df
            else:
                break
        if chosen is None:
            return pd.DataFrame(columns=REQUIRED_COLUMNS)
        return chosen

    @property
    def dates(self) -> list[date]:
        return [snapshot_date for snapshot_date, _ in self._snapshots]
