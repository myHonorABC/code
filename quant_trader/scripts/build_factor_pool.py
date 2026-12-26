"""按多因子适配画像构建动态股票池（默认半年检）。

筛选逻辑全部落在调仓日可得的 PIT 快照上，不使用未来信息：

1. 硬门槛：净利润 > 0、PB > 0、ROA / 增速 / 现金流非空；总市值不低于 ``--min-mv`` 亿；
   上市满 2 年（由行情缓存起始日判断，保证 60 日动量与 60 日波动可算）。
2. 适配打分（池内百分位）：ROA 35% + 净利同比 20% + 营收同比 15% + 低 PB 20% + 现金流质量 10%。
   实证画像显示多因子的超额来自「盈利强 + 增速不弱 + 相对便宜 + 非微盘」，故按此排序。
3. 取前 ``--size`` 只作为下一期成分，调仓频率默认每年 6 月末与 12 月末。

用法::

    python scripts/build_factor_pool.py --out data_cache/factor_dyn_100_6m_membership.json
    python scripts/build_factor_pool.py --size 100 --min-mv 100 --start 2016-12-01
"""

from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data_cache"


def load_universe() -> dict[str, str]:
    """有行情缓存的标的及其行情起始日（用于上市年限判断）。"""

    index_file = CACHE / ".data_index.json"
    meta = json.loads(index_file.read_text(encoding="utf-8"))
    universe: dict[str, str] = {}
    for name, info in meta.items():
        # 000001_SZ_qfq_xueqiu.parquet -> 000001.SZ
        parts = name.split("_")
        if len(parts) < 4:
            continue
        symbol = f"{parts[0]}.{parts[1]}"
        start = info.get("start")
        if start:
            universe[symbol] = start
    return universe


def rebalance_dates(days: list[str], start: date, end: date) -> list[str]:
    """每年 6 月末与 12 月末的最后一个交易日。"""

    picked: list[str] = []
    for stamp in days:
        day = date.fromisoformat(stamp)
        if day < start or day > end:
            continue
        if day.month not in (6, 12):
            continue
        if picked and picked[-1][:7] == stamp[:7]:
            picked[-1] = stamp
        else:
            picked.append(stamp)
    return picked


def market_cap(symbol: str, day: date, cache: dict[str, pd.DataFrame]) -> float:
    key = symbol.replace(".", "_")
    frame = cache.get(key)
    if frame is None:
        path = CACHE / "marketcap_hist" / f"{key}.parquet"
        if not path.exists():
            cache[key] = pd.DataFrame()
            return float("nan")
        frame = pd.read_parquet(path)
        frame["datetime"] = pd.to_datetime(frame["datetime"]).dt.date
        frame = frame.sort_values("datetime")
        cache[key] = frame
    if frame.empty:
        return float("nan")
    sub = frame[frame["datetime"] <= day]
    return float(sub["total_mv"].iloc[-1]) / 1e8 if not sub.empty else float("nan")


def build(
    out_path: Path,
    size: int = 100,
    min_mv: float = 100.0,
    start: date = date(2016, 12, 1),
    end: date = date(2026, 12, 31),
    min_listed_days: int = 730,
    mode: str = "score",
) -> dict[str, list[str]]:
    universe = load_universe()
    by_code = {bare_code(symbol): symbol for symbol in universe}
    calendar = json.loads((CACHE / "trade_calendar.json").read_text(encoding="utf-8"))
    dates = rebalance_dates(calendar["days"], start, end)
    store = FundamentalStore(str(ROOT / "data_fundamentals_pit"), index_code="000300")
    mv_cache: dict[str, pd.DataFrame] = {}
    members: dict[str, list[str]] = {}

    for stamp in dates:
        day = date.fromisoformat(stamp)
        snap = store.latest(day)
        if snap.empty:
            print(f"[warn] {stamp} 无基本面快照，跳过")
            continue
        frame = snap.copy()
        frame = frame[
            (frame["pb_ratio"] > 0)
            & (frame["net_profit"] > 0)
            & frame["roa"].notna()
            & frame["profit_yoy"].notna()
            & frame["inc_return"].notna()
            & frame["cash_flow_ratio"].notna()
        ]
        rows: list[dict] = []
        for code in frame.index:
            symbol = by_code.get(code)
            if symbol is None:
                continue
            listed_from = date.fromisoformat(universe[symbol])
            if (day - listed_from).days < min_listed_days:
                continue
            cap = market_cap(symbol, day, mv_cache)
            if not np.isfinite(cap) or cap < min_mv:
                continue
            item = frame.loc[code]
            rows.append(
                {
                    "symbol": symbol,
                    "roa": float(item["roa"]),
                    "profit_yoy": float(np.clip(item["profit_yoy"], -50.0, 100.0)),
                    "inc_return": float(np.clip(item["inc_return"], -50.0, 100.0)),
                    "pb": float(item["pb_ratio"]),
                    "cash_flow_ratio": float(item["cash_flow_ratio"]),
                    "mv": cap,
                }
            )
        if not rows:
            print(f"[warn] {stamp} 候选为空，跳过")
            continue
        frame = pd.DataFrame(rows)
        if mode == "random":
            # 中性抽样：只用结构性门槛决定候选，不按因子排序，
            # 否则会把因子得分最高的股票全部提前挑走、消掉池内的因子离散度
            rng = np.random.default_rng(int(stamp.replace("-", "")))
            frame["score"] = rng.random(len(frame))
        else:
            frame["score"] = (
                0.35 * frame["roa"].rank(pct=True)
                + 0.20 * frame["profit_yoy"].rank(pct=True)
                + 0.15 * frame["inc_return"].rank(pct=True)
                + 0.20 * (1.0 - frame["pb"].rank(pct=True))
                + 0.10 * frame["cash_flow_ratio"].rank(pct=True)
            )
        picked = frame.sort_values("score", ascending=False).head(size)
        members[stamp] = picked["symbol"].tolist()
        print(
            f"{stamp} 候选 {len(frame)} 只 → 取 {len(picked)} 只 | "
            f"中位市值 {picked['mv'].median():.0f} 亿 | 中位 PB {picked['pb'].median():.2f} | "
            f"中位 ROA {picked['roa'].median():.1f}"
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(members, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已写出 {out_path}（{len(members)} 期）")
    return members


def main() -> None:
    parser = argparse.ArgumentParser(description="构建多因子适配动态股票池")
    parser.add_argument(
        "--out",
        default=str(CACHE / "factor_dyn_100_6m_membership.json"),
        help="输出成分文件",
    )
    parser.add_argument("--size", type=int, default=100, help="每期成分股数量")
    parser.add_argument("--min-mv", type=float, default=100.0, help="最小总市值（亿元）")
    parser.add_argument("--start", default="2016-12-01", help="起始日期")
    parser.add_argument("--end", default="2026-12-31", help="结束日期")
    parser.add_argument(
        "--mode",
        choices=["score", "random"],
        default="score",
        help="score=按适配打分排序取前 N；random=仅结构门槛后中性抽样",
    )
    args = parser.parse_args()
    build(
        Path(args.out),
        size=args.size,
        min_mv=args.min_mv,
        start=date.fromisoformat(args.start),
        end=date.fromisoformat(args.end),
        mode=args.mode,
    )


if __name__ == "__main__":
    main()
