"""抓取申万一级行业指数日线，落到 data_cache/industry_index/。

用途：构造「行业动量 / 行业景气」类因子（个股所属行业的近期强弱），
这类信息与个股层面的价值、质量、成长、动量因子不同源，属于正交数据。

接口：akshare ``index_first_info_sw``（行业清单）+ ``index_hist_sw``（日线，含全历史）。
增量策略：本地已有文件时只追加缺失日期，避免重复下载。
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = PROJECT_ROOT / "data_cache" / "industry_index"

COLUMN_MAP = {
    "日期": "datetime",
    "收盘": "close",
    "开盘": "open",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
    "成交额": "amount",
}


def _load_local(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    frame = pd.read_parquet(path)
    frame["datetime"] = pd.to_datetime(frame["datetime"])
    return frame


def fetch(symbol: str, out_dir: Path, log=print) -> Path | None:
    import akshare as ak

    try:
        raw = ak.index_hist_sw(symbol=symbol, period="day")
    except Exception as exc:  # noqa: BLE001
        log(f"  {symbol} 抓取失败：{type(exc).__name__} {exc}")
        return None
    frame = raw.rename(columns=COLUMN_MAP)
    if "datetime" not in frame.columns:
        log(f"  {symbol} 返回列异常：{list(raw.columns)}")
        return None
    frame = frame[["datetime", "open", "high", "low", "close", "volume", "amount"]]
    frame["datetime"] = pd.to_datetime(frame["datetime"])
    frame = frame.sort_values("datetime").drop_duplicates("datetime")

    path = out_dir / f"{symbol}.parquet"
    local = _load_local(path)
    if not local.empty:
        last = local["datetime"].max()
        fresh = frame[frame["datetime"] > last]
        if fresh.empty:
            log(f"  {symbol} 已是最新（{last.date()}）")
            return path
        frame = pd.concat([local, fresh], ignore_index=True).drop_duplicates("datetime")
        log(f"  {symbol} 追加 {len(fresh)} 行 → {frame['datetime'].max().date()}")
    else:
        log(f"  {symbol} 新增 {len(frame)} 行（{frame['datetime'].min().date()} ~ {frame['datetime'].max().date()}）")
    out_dir.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取申万一级行业指数日线")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--sleep", type=float, default=0.3, help="每次请求间隔秒数")
    args = parser.parse_args(argv)

    import akshare as ak

    info = ak.index_first_info_sw()
    codes = [str(code).strip().split(".")[0] for code in info.iloc[:, 0].tolist()]
    names = [str(name).strip() for name in info.iloc[:, 1].tolist()]
    print(f"申万一级行业 {len(codes)} 个，输出目录 {args.out}")
    out_dir = Path(args.out)
    ok = 0
    for code, name in zip(codes, names):
        print(f"[{code} {name}]")
        if fetch(code, out_dir) is not None:
            ok += 1
        time.sleep(max(args.sleep, 0.0))
    print(f"完成：成功 {ok}/{len(codes)}，数据截至 {date.today()}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
