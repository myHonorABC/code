"""数据源适配器。

采用适配器模式，将不同数据源（Tushare / AkShare / CSV）统一为返回
``pandas.DataFrame`` 的接口，列名标准化为：
``datetime, open, high, low, close, volume, amount``。

具体第三方库采用惰性导入，未安装时给出清晰提示，不影响框架其他部分。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from pathlib import Path

import pandas as pd

STANDARD_COLUMNS = ["datetime", "open", "high", "low", "close", "volume", "amount"]


class DataSource(ABC):
    """数据源抽象基类。"""

    @abstractmethod
    def get_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        adjust: str = "qfq",
    ) -> pd.DataFrame:
        """获取日线数据，返回标准列 DataFrame。"""
        raise NotImplementedError


def _normalize(df: pd.DataFrame, dt_col: str) -> pd.DataFrame:
    """标准化列名与类型。"""

    df = df.rename(columns={dt_col: "datetime"})
    for col in STANDARD_COLUMNS:
        if col not in df.columns:
            df[col] = 0.0
    df = df[STANDARD_COLUMNS].copy()
    df["datetime"] = pd.to_datetime(df["datetime"])
    numeric = ["open", "high", "low", "close", "volume", "amount"]
    df[numeric] = df[numeric].apply(pd.to_numeric, errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return df


class TushareSource(DataSource):
    """Tushare 数据源。"""

    def __init__(self, token: str | None = None) -> None:
        try:
            import tushare as ts  # type: ignore
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise ImportError("未安装 tushare，请执行: pip install tushare") from exc
        if token:
            ts.set_token(token)
        self._pro = ts.pro_api()

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        adj = "" if adjust == "none" else adjust
        df = self._pro.daily(
            ts_code=symbol,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
        if df is None or df.empty:
            return pd.DataFrame(columns=STANDARD_COLUMNS)
        df = df.rename(columns={"trade_date": "datetime", "vol": "volume"})
        df["datetime"] = pd.to_datetime(df["datetime"], format="%Y%m%d")
        # tushare 返回倒序，统一升序
        df = df.sort_values("datetime")
        if adj:
            df = self._apply_adjust(df, symbol, start, end, adj)
        return _normalize(df, "datetime")

    def _apply_adjust(
        self, df: pd.DataFrame, symbol: str, start: date, end: date, adj: str
    ) -> pd.DataFrame:  # pragma: no cover - 需真实接口
        try:
            factors = self._pro.adj_factor(
                ts_code=symbol,
                start_date=start.strftime("%Y%m%d"),
                end_date=end.strftime("%Y%m%d"),
            )
            if factors is None or factors.empty:
                return df
            factors = factors.rename(columns={"trade_date": "datetime"})
            factors["datetime"] = pd.to_datetime(factors["datetime"], format="%Y%m%d")
            df = df.merge(factors[["datetime", "adj_factor"]], on="datetime", how="left")
            df["adj_factor"] = df["adj_factor"].ffill().bfill()
            base = df["adj_factor"].iloc[-1] if adj == "qfq" else df["adj_factor"].iloc[0]
            ratio = df["adj_factor"] / base
            for col in ["open", "high", "low", "close"]:
                df[col] = df[col] * ratio
        except Exception:
            pass
        return df


class AkShareSource(DataSource):
    """AkShare 数据源。"""

    def __init__(self, token: str | None = None) -> None:
        try:
            import akshare as ak  # type: ignore
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise ImportError("未安装 akshare，请执行: pip install akshare") from exc
        self._ak = ak

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        adj = "" if adjust == "none" else adjust
        df = self._ak.stock_zh_a_hist(
            symbol=symbol.split(".")[0],
            period="daily",
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
            adjust=adj,
        )
        if df is None or df.empty:
            return pd.DataFrame(columns=STANDARD_COLUMNS)
        df = df.rename(
            columns={
                "日期": "datetime",
                "开盘": "open",
                "最高": "high",
                "最低": "low",
                "收盘": "close",
                "成交量": "volume",
                "成交额": "amount",
            }
        )
        return _normalize(df, "datetime")


class CSVSource(DataSource):
    """本地 CSV 数据源，用于离线回测与测试。

    约定文件名：``{cache_dir}/{symbol}.csv``，需含标准列。
    """

    def __init__(self, cache_dir: str = "data_cache") -> None:
        self.cache_dir = Path(cache_dir)

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        path = self.cache_dir / f"{symbol}.csv"
        if not path.exists():
            raise FileNotFoundError(f"CSV 数据不存在: {path}")
        df = pd.read_csv(path)
        df = _normalize(df, "datetime")
        mask = (df["datetime"].dt.date >= start) & (df["datetime"].dt.date <= end)
        return df.loc[mask].reset_index(drop=True)


def get_data_source(name: str, token: str | None = None, cache_dir: str = "data_cache") -> DataSource:
    """数据源工厂。"""

    name = name.lower()
    if name == "tushare":
        return TushareSource(token=token)
    if name == "akshare":
        return AkShareSource(token=token)
    if name == "csv":
        return CSVSource(cache_dir=cache_dir)
    raise ValueError(f"未知数据源: {name}")
