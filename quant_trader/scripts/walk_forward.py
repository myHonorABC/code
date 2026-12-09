"""Walk-forward 验证：固定 2 年训练窗 + 季度滚动 + 参数平滑。

每个季度作为独立的样本外测试段；按 ``--reopt-quarters`` 指定间隔在训练窗上
重新选参，并用 ``--switch-gain`` 做参数平滑（新参数只有在训练期收益比当前
参数高出该阈值时才切换，避免参数来回跳变）。

用法示例::

    python scripts/walk_forward.py --strategy momentum \
        --start 2024-01-01 --end 2026-12-08 \
        --lookbacks 20,60,120 --rebalances 20,40

输出每个季度的样本外收益、当期使用的参数，以及整体复合收益。
"""

from __future__ import annotations

import argparse
import calendar
import math
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.config import BacktestConfig, load_config  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402


def quarter_end(day: date) -> date:
    month = ((day.month - 1) // 3) * 3 + 3
    return date(day.year, month, calendar.monthrange(day.year, month)[1])


def minus_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 2 月 29 日
        return day.replace(year=day.year - years, day=28)


def run_backtest(cfg: BacktestConfig, start: date, end: date, params: dict) -> float:
    """回测 [start, end]，并返回该区间内的收益率。

    多带约 400 个自然日的数据作为指标预热，避免短窗口内均线/动量数据不足
    导致完全不下单；收益只按 ``start`` 之后的净值计算。
    """

    warm_start = max(cfg.start_date, start - timedelta(days=400))
    trial = cfg.model_copy(deep=True)
    trial.start_date = warm_start
    trial.end_date = end
    trial.benchmark = ""
    trial.benchmarks = []
    trial.strategy_params = dict(params)
    result = BacktestEngine(trial).run()
    equity = result.equity_curve
    if equity.empty:
        return 0.0
    window = equity[equity.index >= pd.Timestamp(start)]
    if window.empty:
        return 0.0
    base = float(window.iloc[0])
    final = float(equity.iloc[-1])
    return final / base - 1.0 if base else 0.0


def parse_list(raw: str) -> list[int]:
    return [int(item.strip()) for item in raw.split(",") if item.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(description="季度滚动 walk-forward 验证")
    parser.add_argument("--config", default="configs/dual_ma.yaml")
    parser.add_argument("--strategy", default="momentum")
    parser.add_argument("--start", default="2024-01-01")
    parser.add_argument("--end", default="2026-12-08")
    parser.add_argument("--train-years", type=int, default=2)
    parser.add_argument("--lookbacks", default="20,60,120")
    parser.add_argument("--rebalances", default="20,40")
    parser.add_argument("--max-positions", type=int, default=10)
    parser.add_argument("--weight", type=float, default=0.95)
    parser.add_argument("--reopt-quarters", type=int, default=4)
    parser.add_argument("--switch-gain", type=float, default=0.10)
    args = parser.parse_args()

    cfg = load_config(ROOT / args.config)
    cfg.strategy = args.strategy

    base = {
        "max_positions": args.max_positions,
        "weight": args.weight,
        "index_symbol": "000300.SH",
        "index_ma": 200,
        "use_index_filter": True,
    }
    grid = [
        {**base, "lookback": lb, "rebalance_days": rb}
        for lb in parse_list(args.lookbacks)
        for rb in parse_list(args.rebalances)
    ]

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    current = None
    quarter = 0
    returns: list[float] = []

    print(
        f"{'quarter':10s} {'test_range':24s} {'return':>9s} {'params':>22s}",
        flush=True,
    )

    test_start = start
    while test_start <= end:
        test_end = min(quarter_end(test_start), end)
        train_end = test_start - timedelta(days=1)
        train_start = max(cfg.start_date, minus_years(test_start, args.train_years))

        reopt = current is None or quarter % max(1, args.reopt_quarters) == 0
        if reopt:
            best_params = None
            best_return = -math.inf
            for params in grid:
                try:
                    value = run_backtest(cfg, train_start, train_end, params)
                except Exception as exc:  # noqa: BLE001 - 单组失败不影响整体
                    print(f"  [warn] 训练失败 {params}: {exc}", flush=True)
                    continue
                if value > best_return:
                    best_return = value
                    best_params = params
            if best_params is None:
                print("训练期没有任何可用组合，终止", flush=True)
                return
            if current is not None:
                current_return = run_backtest(cfg, train_start, train_end, current)
                if best_return - current_return < args.switch_gain:
                    best_params = current  # 参数平滑：提升不足则不切换
            current = best_params

        test_return = run_backtest(cfg, test_start, test_end, current)
        returns.append(test_return)
        label = f"{current['lookback']}/{current['rebalance_days']}"
        print(
            f"{test_start.isoformat():10s} {test_start.isoformat() + '~' + test_end.isoformat():24s} "
            f"{test_return*100:8.2f}% {'lb=' + label:>22s}",
            flush=True,
        )

        test_start = test_end + timedelta(days=1)
        quarter += 1

    if returns:
        compound = math.prod(1 + r for r in returns) - 1
        years = max((end - start).days / 365.25, 1e-9)
        annual = (1 + compound) ** (1 / years) - 1
        print("=" * 60)
        print(f"季度样本外复合收益: {compound*100:.2f}%  年化: {annual*100:.2f}%  "
              f"正收益季度: {sum(1 for r in returns if r > 0)}/{len(returns)}")


if __name__ == "__main__":
    main()
