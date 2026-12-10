"""价值选股 + RSRS 策略参数优化（粗网格 + 训练/测试分割）。

用法::

    python scripts/optimize_value_rsrs.py --workers 6

训练期 2017-09-18 ~ 2022-12-31 用于选参，测试期 2023-01-01 ~ 2026-12-10
只用于验证，不参与选择。结果写入 ``reports/value_rsrs_opt.csv``。
"""

from __future__ import annotations

import argparse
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
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402

TRAIN_START = date(2017, 9, 18)
TRAIN_END = date(2022, 12, 31)
TEST_START = date(2023, 1, 1)
TEST_END = date(2026, 12, 10)


def build_grid(refine: bool = False) -> list[dict]:
    base = {
        "index_symbol": "000300.SH",
        "n_days": 18,
        "m_days": 1100,
        "buy_threshold": 0.7,
        "sell_threshold": -0.7,
        "stock_num": 10,
        "weight": 0.9,
        "fundamental_dir": "data_fundamentals",
    }
    if refine:
        # 首轮最优 N=10、阈值 ±0.5 位于网格边界，向两侧扩展确认
        grid: list[dict] = []
        for n in (6, 8, 12):
            for threshold in (0.3, 0.4, 0.6):
                grid.append(
                    {
                        **base,
                        "n_days": n,
                        "buy_threshold": threshold,
                        "sell_threshold": -threshold,
                    }
                )
        for stock_num in (8, 12):
            grid.append(
                {
                    **base,
                    "n_days": 10,
                    "buy_threshold": 0.5,
                    "sell_threshold": -0.5,
                    "stock_num": stock_num,
                }
            )
        return grid

    grid: list[dict] = []
    for n in (10, 18, 26):
        for buy, sell in ((0.5, -0.5), (0.7, -0.7), (0.9, -0.9)):
            grid.append({**base, "n_days": n, "buy_threshold": buy, "sell_threshold": sell})
    for stock_num in (5, 15):
        grid.append({**base, "stock_num": stock_num})
    for m in (600, 900):
        grid.append({**base, "m_days": m})
    grid.append({**base, "sell_threshold": -0.5})

    unique: list[dict] = []
    seen: set[tuple] = set()
    for item in grid:
        key = tuple(sorted(item.items()))
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def slice_stats(equity: pd.Series, start: date, end: date) -> dict:
    sub = equity[(equity.index >= pd.Timestamp(start)) & (equity.index <= pd.Timestamp(end))]
    if len(sub) < 2:
        return {"ret": 0.0, "ann": 0.0, "mdd": 0.0, "sharpe": 0.0, "calmar": 0.0}
    rebased = sub / float(sub.iloc[0])
    total = float(rebased.iloc[-1] - 1.0)
    years = len(rebased) / 242.0
    annual = (1 + total) ** (1 / years) - 1 if years > 0 else 0.0
    mdd = float(-(rebased / rebased.cummax() - 1.0).min())
    daily = rebased.pct_change().dropna()
    vol = float(daily.std() * np.sqrt(242)) if len(daily) > 1 else 0.0
    sharpe = float(daily.mean() * 242 / vol) if vol > 0 else 0.0
    return {
        "ret": total,
        "ann": annual,
        "mdd": mdd,
        "sharpe": sharpe,
        "calmar": annual / mdd if mdd > 0 else 0.0,
    }


def evaluate(params: dict) -> dict:
    cfg = load_config(ROOT / "configs/value_rsrs.yaml")
    cfg.strategy_params = dict(params)
    cfg.benchmark = ""
    cfg.benchmarks = []
    calendar = TradeCalendar(cfg.data.cache_dir)
    result = BacktestEngine(cfg, calendar=calendar, cache_read_only=True).run()
    equity = result.equity_curve
    if equity.empty:
        return {"params": params, "error": "empty equity"}
    full = compute_metrics(equity, result.trades, cfg.initial_capital)
    train = slice_stats(equity, TRAIN_START, TRAIN_END)
    test = slice_stats(equity, TEST_START, TEST_END)
    return {
        "params": params,
        "full_ret": full.total_return,
        "full_ann": full.annual_return,
        "full_sharpe": full.sharpe,
        "full_mdd": full.max_drawdown,
        "full_calmar": full.calmar,
        "trades": full.trade_count,
        "train_ret": train["ret"],
        "train_ann": train["ann"],
        "train_mdd": train["mdd"],
        "train_sharpe": train["sharpe"],
        "train_calmar": train["calmar"],
        "test_ret": test["ret"],
        "test_ann": test["ann"],
        "test_mdd": test["mdd"],
        "test_sharpe": test["sharpe"],
        "test_calmar": test["calmar"],
    }


def label(params: dict) -> str:
    return (
        f"N={params['n_days']},M={params['m_days']},"
        f"th={params['buy_threshold']:g}/{params['sell_threshold']:g},"
        f"num={params['stock_num']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="value_rsrs 参数粗网格优化")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--refine", action="store_true", help="在首轮最优参数附近细化搜索")
    args = parser.parse_args()

    grid = build_grid(refine=args.refine)
    print(f"候选组合: {len(grid)} 个，并行进程: {args.workers}", flush=True)

    rows: list[dict] = []
    with ProcessPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(evaluate, params): params for params in grid}
        for done, future in enumerate(as_completed(futures), 1):
            params = futures[future]
            try:
                row = future.result()
            except Exception as exc:  # noqa: BLE001 - 单组失败不中断
                print(f"[{done}/{len(grid)}] 失败 {label(params)}: {exc}", flush=True)
                continue
            rows.append(row)
            print(
                f"[{done}/{len(grid)}] {label(params)} | "
                f"训练 Calmar {row['train_calmar']:.2f} 收益 {row['train_ret']:.2%} | "
                f"测试 收益 {row['test_ret']:.2%} 回撤 {row['test_mdd']:.2%}",
                flush=True,
            )

    if not rows:
        print("没有任何组合成功", flush=True)
        return

    frame = pd.DataFrame(rows)
    frame["label"] = frame["params"].map(label)
    frame = frame.sort_values(
        ["train_calmar", "test_ret"], ascending=False
    ).reset_index(drop=True)
    out_dir = ROOT / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_name = "value_rsrs_opt_refine.csv" if args.refine else "value_rsrs_opt.csv"
    csv_path = out_dir / csv_name
    frame.to_csv(csv_path, index=False, encoding="utf-8-sig")

    pd.set_option("display.width", 200)
    cols = [
        "label",
        "train_ret",
        "train_mdd",
        "train_sharpe",
        "train_calmar",
        "test_ret",
        "test_mdd",
        "test_sharpe",
        "full_ret",
        "full_mdd",
        "full_sharpe",
        "trades",
    ]
    show = frame[cols].copy()
    for col in cols[1:-1]:
        show[col] = show[col].map(lambda v: f"{v:.3f}")
    print("\n按训练期 Calmar 排序：", flush=True)
    print(show.head(15).to_string(index=False), flush=True)
    print(f"\n结果已写入 {csv_path}", flush=True)


if __name__ == "__main__":
    main()
