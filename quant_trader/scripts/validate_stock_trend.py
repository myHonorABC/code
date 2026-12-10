"""个股趋势突破策略全方位验证。

用法::

    python scripts/validate_stock_trend.py --workers 6

覆盖：
- 参数敏感性：突破/出场周期、ATR 止损、持仓数、市场过滤；
- 标的池：沪深300 vs 中证500；
- 成本压力：滑点 2/5/10bp；
- 起点敏感性：2017/2018/2020/2022；
- 随机剔除 10% 标的（3 个随机种子）；
- 滚动 walk-forward：按过去 3 年 Calmar 选参，持有下一年。

结果写入 ``reports/stock_trend_validation.csv``。
"""

from __future__ import annotations

import argparse
import json
import random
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

TRAIN_END = date(2022, 12, 31)
TEST_START = date(2023, 1, 1)
DEFAULT_START = date(2017, 9, 18)
END = date(2026, 12, 10)

BASE_PARAMS = {
    "index_symbol": "000300.SH",
    "entry_days": 20,
    "exit_days": 10,
    "atr_days": 14,
    "atr_stop": 2.0,
    "max_positions": 10,
    "weight": 0.9,
    "ma_days": 200,
    "use_market_filter": "true",
}
BASE_COST = {
    "commission_rate": 0.00025,
    "min_commission": 5.0,
    "stamp_tax_rate": 0.0005,
    "transfer_fee_rate": 0.00001,
    "slippage_bps": 2.0,
}


def load_universe(name: str) -> list[str]:
    path = ROOT / "configs" / name
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def period_stats(equity: pd.Series) -> dict:
    """按净值切片计算区间收益、年化、夏普、回撤。"""

    if len(equity) < 2:
        return {
            "ret": 0.0,
            "ann": 0.0,
            "sharpe": 0.0,
            "mdd": 0.0,
            "calmar": 0.0,
        }
    total = float(equity.iloc[-1] / equity.iloc[0] - 1.0)
    years = len(equity) / 242.0
    annual = (1.0 + total) ** (1.0 / years) - 1.0 if years > 0 else 0.0
    daily = equity.pct_change().dropna()
    vol = float(daily.std() * np.sqrt(242.0)) if not daily.empty else 0.0
    sharpe = float(daily.mean() * 242.0 / vol) if vol > 0 else 0.0
    drawdown = equity / equity.cummax() - 1.0
    mdd = float(-drawdown.min())
    return {
        "ret": total,
        "ann": annual,
        "sharpe": sharpe,
        "mdd": mdd,
        "calmar": annual / mdd if mdd > 0 else 0.0,
    }


def evaluate(task: tuple) -> dict:
    name, universe_name, params, cost, start, benchmark, exclude_seed = task
    cfg = load_config(ROOT / "configs/stock_trend.yaml")
    universe = load_universe(universe_name)
    index_symbol = params.get("index_symbol", "000300.SH")
    if exclude_seed is not None:
        rnd = random.Random(exclude_seed)
        universe = [
            symbol
            for symbol in universe
            if symbol == index_symbol or rnd.random() >= 0.1
        ]
    cfg.universe = universe
    cfg.strategy_params = dict(params)
    cfg.cost = type(cfg.cost)(**cost)
    cfg.start_date = start
    cfg.end_date = END
    cfg.benchmark = benchmark
    cfg.benchmarks = [benchmark]

    calendar = TradeCalendar(cfg.data.cache_dir)
    result = BacktestEngine(cfg, calendar=calendar, cache_read_only=True).run()
    equity = result.equity_curve
    if equity.empty:
        return {"name": name, "error": "empty equity"}

    full = compute_metrics(equity, result.trades, cfg.initial_capital)
    train = equity[equity.index <= pd.Timestamp(TRAIN_END)]
    test = equity[equity.index >= pd.Timestamp(TEST_START)]
    train_stats = period_stats(train)
    test_stats = period_stats(test)

    yearly = {}
    year_end = equity.resample("YE").last()
    for index, value in year_end.items():
        year = index.year
        previous = equity[equity.index < pd.Timestamp(date(year, 1, 1))]
        base = float(previous.iloc[-1]) if not previous.empty else 1.0
        yearly[f"y{year}"] = float(value / base - 1.0)

    cost_total = float(sum(t.total_cost for t in result.trades))
    row = {
        "name": name,
        "universe": universe_name,
        "start": start.isoformat(),
        "params": json.dumps(params, ensure_ascii=False),
        "cost": json.dumps(cost, ensure_ascii=False),
        "full_ret": full.total_return,
        "full_ann": full.annual_return,
        "full_sharpe": full.sharpe,
        "full_mdd": full.max_drawdown,
        "full_calmar": full.calmar,
        "win_rate": full.win_rate,
        "trades": full.trade_count,
        "turnover": full.turnover,
        "cost_total": cost_total,
        "train_ann": train_stats["ann"],
        "train_sharpe": train_stats["sharpe"],
        "train_mdd": train_stats["mdd"],
        "train_calmar": train_stats["calmar"],
        "test_ann": test_stats["ann"],
        "test_sharpe": test_stats["sharpe"],
        "test_mdd": test_stats["mdd"],
        "test_calmar": test_stats["calmar"],
    }
    row.update(yearly)
    return row


def build_tasks() -> list[tuple]:
    tasks: list[tuple] = []
    base = dict(BASE_PARAMS)

    variants = [
        ("P_base", base),
        ("P_entry10", {**base, "entry_days": 10}),
        ("P_entry40", {**base, "entry_days": 40}),
        ("P_entry55", {**base, "entry_days": 55}),
        ("P_exit5", {**base, "exit_days": 5}),
        ("P_exit20", {**base, "exit_days": 20}),
        ("P_atr15", {**base, "atr_stop": 1.5}),
        ("P_atr30", {**base, "atr_stop": 3.0}),
        ("P_pos5", {**base, "max_positions": 5}),
        ("P_pos15", {**base, "max_positions": 15}),
        ("P_nofilter", {**base, "use_market_filter": "false"}),
        ("P_classic", {**base, "entry_days": 55, "exit_days": 20, "atr_stop": 3.0}),
    ]
    for name, params in variants:
        tasks.append(
            (name, "hs300_universe.txt", params, BASE_COST, DEFAULT_START, "000300.SH", None)
        )

    csi_params = {**base, "index_symbol": "000905.SH"}
    csi_variants = [
        ("C_base", csi_params),
        ("C_entry55", {**csi_params, "entry_days": 55}),
        ("C_atr30", {**csi_params, "atr_stop": 3.0}),
        ("C_pos5", {**csi_params, "max_positions": 5}),
    ]
    for name, params in csi_variants:
        tasks.append(
            (name, "universe_000905.txt", params, BASE_COST, DEFAULT_START, "000905.SH", None)
        )

    for name, slippage in (("S_slip5", 5.0), ("S_slip10", 10.0)):
        cost = {**BASE_COST, "slippage_bps": slippage}
        tasks.append(
            (name, "hs300_universe.txt", base, cost, DEFAULT_START, "000300.SH", None)
        )

    for name, start in (
        ("T_2018", date(2018, 1, 2)),
        ("T_2020", date(2020, 1, 2)),
        ("T_2022", date(2022, 1, 4)),
    ):
        tasks.append(
            (name, "hs300_universe.txt", base, BASE_COST, start, "000300.SH", None)
        )

    for seed in (1, 2, 3):
        tasks.append(
            (f"R_seed{seed}", "hs300_universe.txt", base, BASE_COST, DEFAULT_START, "000300.SH", seed)
        )
    return tasks


def walk_forward(frame: pd.DataFrame) -> None:
    """按过去 3 年 Calmar 选参，持有下一年，输出滚动结果。"""

    params = frame[frame["name"].str.startswith("P_")].copy()
    years = list(range(2017, 2027))
    for year in years:
        if f"y{year}" not in params.columns:
            params[f"y{year}"] = np.nan

    picks: list[dict] = []
    for year in range(2020, 2027):
        prior = [year - 3, year - 2, year - 1]
        best_name = None
        best_calmar = -np.inf
        best_ret = 0.0
        for _, row in params.iterrows():
            rets = [row[f"y{p}"] for p in prior]
            if any(pd.isna(value) for value in rets):
                continue
            path = np.cumprod([1.0] + [1.0 + value for value in rets])
            drawdown = (path / np.maximum.accumulate(path) - 1.0).min()
            annual = path[-1] ** (1.0 / 3.0) - 1.0
            calmar = annual / (-drawdown) if drawdown < 0 else 0.0
            if calmar > best_calmar:
                best_calmar = calmar
                best_name = row["name"]
                best_ret = float(row[f"y{year}"])
        picks.append(
            {
                "year": year,
                "selected": best_name,
                "trailing_calmar": best_calmar,
                "return": best_ret,
            }
        )

    if not picks:
        return
    wf = pd.DataFrame(picks)
    wf["equity"] = (1.0 + wf["return"]).cumprod()
    baseline = params[params["name"] == "P_base"].iloc[0]
    baseline_returns = [float(baseline[f"y{year}"]) for year in wf["year"]]
    baseline_equity = float(np.prod([1.0 + value for value in baseline_returns]))
    print("\n滚动 walk-forward（过去 3 年 Calmar 选参）:")
    print(wf.to_string(index=False, formatters={"trailing_calmar": "{:.3f}".format, "return": "{:.2%}".format}))
    print(f"walk-forward 累计: {wf['equity'].iloc[-1] - 1.0:.2%}")
    print(f"固定基线同期累计: {baseline_equity - 1.0:.2%}")


def main() -> None:
    parser = argparse.ArgumentParser(description="个股趋势突破全方位验证")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    tasks = build_tasks()
    print(f"验证场景: {len(tasks)} 个，并行进程: {args.workers}", flush=True)

    rows: list[dict] = []
    with ProcessPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(evaluate, task): task[0] for task in tasks}
        for future in as_completed(futures):
            name = futures[future]
            try:
                row = future.result()
            except Exception as exc:  # noqa: BLE001 - 单个场景失败不影响整体
                print(f"[warn] {name} 失败: {exc}", flush=True)
                continue
            if "error" in row:
                print(f"[warn] {name} 跳过: {row['error']}", flush=True)
                continue
            rows.append(row)
            print(
                f"[{len(rows)}/{len(tasks)}] {name} "
                f"收益 {row.get('full_ret', 0):.2%} "
                f"夏普 {row.get('full_sharpe', 0):.3f} "
                f"回撤 {row.get('full_mdd', 0):.2%}",
                flush=True,
            )

    frame = pd.DataFrame(rows)
    out = ROOT / "reports"
    out.mkdir(parents=True, exist_ok=True)
    frame.to_csv(out / "stock_trend_validation.csv", index=False, encoding="utf-8-sig")

    columns = [
        "name",
        "universe",
        "full_ret",
        "full_ann",
        "full_sharpe",
        "full_mdd",
        "train_sharpe",
        "test_sharpe",
        "trades",
        "cost_total",
    ]
    print("\n全部场景（按全期夏普排序）:")
    print(frame[columns].sort_values("full_sharpe", ascending=False).to_string(index=False))
    print(f"\n结果已写入: {out / 'stock_trend_validation.csv'}")

    walk_forward(frame)


if __name__ == "__main__":
    main()
