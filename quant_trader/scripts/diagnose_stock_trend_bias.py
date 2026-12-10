"""个股趋势突破：幸存者偏差快速诊断。

不依赖历史成分股名单，先做四个低成本对照：

1. ``base``：当前 301 只沪深300；
2. ``listed_pre2017``：只保留 2017-09 前已有行情的股票，剔除之后才上市的新增成分；
3. ``drop_worst10``：在成熟股票中剔除全期收益最差的 10%；
4. ``drop_worst20``：同上，剔除最差 20%；
5. ``union``：沪深300 + 中证500 并集，检验股票池扩大后的表现。

用法::

    python scripts/diagnose_stock_trend_bias.py --workers 5

结果写入 ``reports/stock_trend_bias_diag.csv``。
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import load_config  # noqa: E402
from quant_trader.data.cache import DataCache  # noqa: E402
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402

START = date(2017, 9, 18)
END = date(2026, 12, 10)
TRAIN_END = date(2022, 12, 31)
TEST_START = date(2023, 1, 1)
MATURE_CUTOFF = pd.Timestamp("2017-09-30")


def read_universe(name: str) -> list[str]:
    path = ROOT / "configs" / name
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def period_stats(equity: pd.Series) -> dict:
    if len(equity) < 2:
        return {"ann": 0.0, "sharpe": 0.0, "mdd": 0.0}
    total = float(equity.iloc[-1] / equity.iloc[0] - 1.0)
    years = len(equity) / 242.0
    annual = (1.0 + total) ** (1.0 / years) - 1.0 if years > 0 else 0.0
    daily = equity.pct_change().dropna()
    vol = float(daily.std() * np.sqrt(242.0)) if not daily.empty else 0.0
    sharpe = float(daily.mean() * 242.0 / vol) if vol > 0 else 0.0
    mdd = float(-(equity / equity.cummax() - 1.0).min())
    return {"ann": annual, "sharpe": sharpe, "mdd": mdd}


def build_universes() -> dict[str, list[str]]:
    cache = DataCache(ROOT / "data_cache")
    hs300 = read_universe("hs300_universe.txt")
    csi500 = read_universe("universe_000905.txt")

    first_dates: dict[str, pd.Timestamp] = {}
    returns: dict[str, float] = {}
    for symbol in hs300:
        frame = cache.load_cached(symbol)
        if frame.empty:
            continue
        first_dates[symbol] = frame["datetime"].iloc[0]
        if len(frame) >= 2:
            returns[symbol] = float(frame["close"].iloc[-1] / frame["close"].iloc[0] - 1.0)

    mature = [
        symbol
        for symbol in hs300
        if symbol in first_dates and first_dates[symbol] <= MATURE_CUTOFF
    ]
    ranked = sorted(
        [symbol for symbol in mature if symbol in returns],
        key=lambda symbol: returns[symbol],
    )

    def drop_bottom(ratio: float) -> list[str]:
        count = int(len(ranked) * ratio)
        removed = set(ranked[:count])
        return [symbol for symbol in hs300 if symbol not in removed]

    universes = {
        "base": hs300,
        "listed_pre2017": [s for s in hs300 if s in mature],
        "drop_worst10": drop_bottom(0.10),
        "drop_worst20": drop_bottom(0.20),
        "union": list(dict.fromkeys(hs300 + csi500)),
    }
    for name, symbols in universes.items():
        print(f"{name}: {len(symbols)} 只", flush=True)
    return universes


def evaluate(task: tuple) -> dict:
    name, universe = task
    cfg = load_config(ROOT / "configs/stock_trend.yaml")
    cfg.universe = universe
    cfg.start_date = START
    cfg.end_date = END
    cfg.benchmark = "000300.SH"
    cfg.benchmarks = ["000300.SH"]

    result = BacktestEngine(
        cfg,
        calendar=TradeCalendar(cfg.data.cache_dir),
        cache_read_only=True,
    ).run()
    equity = result.equity_curve
    metrics = compute_metrics(equity, result.trades, cfg.initial_capital)
    train = period_stats(equity[equity.index <= pd.Timestamp(TRAIN_END)])
    test = period_stats(equity[equity.index >= pd.Timestamp(TEST_START)])

    yearly = {}
    year_end = equity.resample("YE").last()
    for index, value in year_end.items():
        year = index.year
        previous = equity[equity.index < pd.Timestamp(date(year, 1, 1))]
        base = float(previous.iloc[-1]) if not previous.empty else 1.0
        yearly[f"y{year}"] = float(value / base - 1.0)

    row = {
        "name": name,
        "symbols": len(universe),
        "full_ret": metrics.total_return,
        "full_ann": metrics.annual_return,
        "full_sharpe": metrics.sharpe,
        "full_mdd": metrics.max_drawdown,
        "trades": metrics.trade_count,
        "win_rate": metrics.win_rate,
        "turnover": metrics.turnover,
        "cost_total": float(sum(t.total_cost for t in result.trades)),
        "train_sharpe": train["sharpe"],
        "test_sharpe": test["sharpe"],
        "test_mdd": test["mdd"],
    }
    row.update(yearly)
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description="个股趋势突破幸存者偏差诊断")
    parser.add_argument("--workers", type=int, default=5)
    args = parser.parse_args()

    universes = build_universes()
    print("开始回测…", flush=True)
    rows: list[dict] = []
    with ProcessPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(evaluate, (name, symbols)): name
            for name, symbols in universes.items()
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                row = future.result()
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] {name} 失败: {exc}", flush=True)
                continue
            rows.append(row)
            print(
                f"[{len(rows)}/{len(universes)}] {name} "
                f"收益 {row['full_ret']:.2%} 夏普 {row['full_sharpe']:.3f} "
                f"回撤 {row['full_mdd']:.2%}",
                flush=True,
            )

    frame = pd.DataFrame(rows)
    out = ROOT / "reports" / "stock_trend_bias_diag.csv"
    frame.to_csv(out, index=False, encoding="utf-8-sig")
    columns = [
        "name",
        "symbols",
        "full_ret",
        "full_ann",
        "full_sharpe",
        "full_mdd",
        "train_sharpe",
        "test_sharpe",
        "trades",
        "cost_total",
    ]
    print("\n诊断结果：")
    print(frame[columns].to_string(index=False))
    print(f"\n已写入 {out}")


if __name__ == "__main__":
    main()
