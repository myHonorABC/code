"""抓取全部缓存股票的历史每日总市值（百度估值接口，单位亿元 → 元）。

产出 ``data_cache/marketcap_hist/{code}_{market}.parquet``，每只一个文件，
天然支持断点续跑：已存在且非空的文件直接跳过。

    python scripts/fetch_history_marketcap.py            # 增量抓取
    python scripts/fetch_history_marketcap.py --workers 4
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT / "data_cache"
OUT_DIR = CACHE_DIR / "marketcap_hist"
_NAME_RE = re.compile(r"^(\d{6})_(SH|SZ|BJ)_qfq_xueqiu\.parquet$")


def cached_symbols() -> list[str]:
    symbols: list[str] = []
    for path in CACHE_DIR.glob("*_qfq_xueqiu.parquet"):
        match = _NAME_RE.match(path.name)
        if match:
            symbols.append(f"{match.group(1)}.{match.group(2)}")
    return sorted(symbols)


def fetch_one(symbol: str) -> tuple[str, int, str]:
    """抓单只，返回 (symbol, 行数, 错误信息)。"""

    code, _, market = symbol.partition(".")
    out = OUT_DIR / f"{code}_{market}.parquet"
    if out.exists() and out.stat().st_size > 0:
        return symbol, -1, ""
    import akshare as ak

    last_error = ""
    for attempt in range(3):
        try:
            frame = ak.stock_zh_valuation_baidu(
                symbol=code, indicator="总市值", period="全部"
            )
            if frame is None or frame.empty:
                return symbol, 0, "空数据"
            frame = frame.rename(columns={"date": "datetime", "value": "total_mv"})
            frame["datetime"] = pd.to_datetime(frame["datetime"])
            frame["total_mv"] = pd.to_numeric(frame["total_mv"], errors="coerce") * 1e8
            frame = frame.dropna(subset=["total_mv"]).sort_values("datetime")
            frame = frame[frame["total_mv"] > 0]
            if frame.empty:
                return symbol, 0, "无有效市值"
            frame.to_parquet(out, index=False)
            return symbol, len(frame), ""
        except Exception as exc:  # noqa: BLE001
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.5 + attempt)
    return symbol, 0, last_error


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="只抓前 N 只，调试用")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    symbols = cached_symbols()
    if args.limit:
        symbols = symbols[: args.limit]
    todo = [
        s
        for s in symbols
        if not (OUT_DIR / f"{s.split('.')[0]}_{s.split('.')[1]}.parquet").exists()
    ]
    print(f"缓存股票 {len(symbols)} 只，待抓取 {len(todo)} 只，并发 {args.workers}", flush=True)

    failed: list[tuple[str, str]] = []
    started = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(fetch_one, s): s for s in todo}
        for i, future in enumerate(as_completed(futures), 1):
            try:
                symbol, rows, error = future.result()
            except Exception as exc:  # noqa: BLE001
                symbol, rows, error = futures[future], 0, traceback.format_exc()
            if error:
                failed.append((symbol, error))
            if i % 50 == 0 or i == len(todo):
                cost = time.time() - started
                print(
                    f"  [{i}/{len(todo)}] 成功 {i - len(failed)}，失败 {len(failed)}，"
                    f"耗时 {cost:.0f}s",
                    flush=True,
                )
    if failed:
        print("失败清单（前 30）:")
        for symbol, error in failed[:30]:
            print(f"  {symbol} {error}")
    print(f"完成：共 {len(todo)} 只，失败 {len(failed)} 只 → {OUT_DIR}", flush=True)


if __name__ == "__main__":
    main()
