"""白马策略：沪深300 vs 中证500 对照。

用法::

    python scripts/compare_white_horse_universe.py
"""

from __future__ import annotations

import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import load_config  # noqa: E402
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402

START = date(2017, 9, 18)
END = date(2026, 12, 10)


def read_universe(name: str) -> list[str]:
    path = ROOT / "configs" / name
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]


def evaluate(task: tuple) -> dict:
    name, universe_file, index_symbol = task
    cfg = load_config(ROOT / "configs" / "white_horse.yaml")
    cfg.universe = read_universe(universe_file)
    cfg.start_date = START
    cfg.end_date = END
    cfg.benchmark = index_symbol
    cfg.benchmarks = [index_symbol]
    cfg.strategy_params = {
        **cfg.strategy_params,
        "index_symbol": index_symbol,
        "fundamental_dir": "data_fundamentals_pit",
    }

    result = BacktestEngine(
        cfg,
        calendar=TradeCalendar(cfg.data.cache_dir),
        cache_read_only=True,
    ).run()
    equity = result.equity_curve
    metrics = compute_metrics(equity, result.trades, cfg.initial_capital)
    test = equity[equity.index >= pd.Timestamp(date(2023, 1, 1))]
    test_ret = float(test.iloc[-1] / test.iloc[0] - 1.0) if len(test) > 1 else 0.0
    test_dd = float(-(test / test.cummax() - 1.0).min()) if len(test) > 1 else 0.0

    yearly = {}
    year_end = equity.resample("YE").last()
    for index, value in year_end.items():
        year = index.year
        previous = equity[equity.index < pd.Timestamp(date(year, 1, 1))]
        base = float(previous.iloc[-1]) if not previous.empty else 1.0
        yearly[f"y{year}"] = float(value / base - 1.0)

    row = {
        "name": name,
        "universe": universe_file,
        "total_return": metrics.total_return,
        "annual_return": metrics.annual_return,
        "sharpe": metrics.sharpe,
        "max_drawdown": metrics.max_drawdown,
        "calmar": metrics.calmar,
        "win_rate": metrics.win_rate,
        "trades": metrics.trade_count,
        "turnover": metrics.turnover,
        "cost_total": float(sum(t.total_cost for t in result.trades)),
        "test_return": test_ret,
        "test_mdd": test_dd,
    }
    row.update(yearly)
    return row


def main() -> None:
    tasks = [
        ("HS300", "hs300_universe.txt", "000300.SH"),
        ("CSI500", "universe_000905.txt", "000905.SH"),
    ]
    rows = []
    with ProcessPoolExecutor(max_workers=2) as executor:
        futures = {executor.submit(evaluate, task): task[0] for task in tasks}
        for future in as_completed(futures):
            name = futures[future]
            try:
                row = future.result()
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] {name} 失败: {exc}", flush=True)
                continue
            rows.append(row)
            print(
                f"{name}: 收益 {row['total_return']:.2%} 夏普 {row['sharpe']:.3f} "
                f"回撤 {row['max_drawdown']:.2%}",
                flush=True,
            )

    frame = pd.DataFrame(rows)
    out = ROOT / "reports" / "white_horse_hs300_vs_csi500.csv"
    frame.to_csv(out, index=False, encoding="utf-8-sig")
    columns = [
        "name",
        "total_return",
        "annual_return",
        "sharpe",
        "max_drawdown",
        "calmar",
        "win_rate",
        "trades",
        "cost_total",
        "test_return",
        "test_mdd",
    ]
    print("\n对照结果：")
    print(frame[columns].to_string(index=False))
    print(f"\n已写入 {out}")


if __name__ == "__main__":
    main()
