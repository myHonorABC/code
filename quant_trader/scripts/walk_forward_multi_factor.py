"""多因子指数增强的 walk-forward 验证。

训练窗 2 年、测试窗 1 年，逐年向前滚动；每个训练窗在参数网格上按卡玛比率
（年化收益 / 最大回撤）选参，并做参数平滑：新参数只有在训练窗卡玛比当前参数
高出 10% 以上时才切换。

输出每个测试年的样本外收益、当期参数，以及拼接后的样本外指标；同时给出
固定参数在同一测试区间上的对照结果。

用法::

    python scripts/walk_forward_multi_factor.py
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.config import load_config  # noqa: E402
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402

TRADING_DAYS = 242


def minus_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def plus_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def metrics(nav: pd.Series) -> dict[str, float]:
    returns = nav.pct_change().dropna()
    if returns.empty:
        return {"total": 0.0, "annual": 0.0, "sharpe": 0.0, "mdd": 0.0, "calmar": 0.0}
    total = float(nav.iloc[-1] - 1)
    years = max(len(returns) / TRADING_DAYS, 1e-9)
    annual = float((1 + total) ** (1 / years) - 1)
    vol = float(returns.std() * np.sqrt(TRADING_DAYS))
    sharpe = float(returns.mean() * TRADING_DAYS / vol) if vol > 0 else 0.0
    mdd = float(-(nav / nav.cummax() - 1).min())
    calmar = annual / mdd if mdd > 0 else 0.0
    return {"total": total, "annual": annual, "sharpe": sharpe, "mdd": mdd, "calmar": calmar}


def run_window(
    cfg,
    calendar: TradeCalendar,
    start: date,
    end: date,
    params: dict,
) -> pd.Series | None:
    """回测并在 ``start`` 处归一化，返回样本窗口净值。"""

    trial = cfg.model_copy(deep=True)
    trial.strategy_params = dict(params)
    trial.benchmark = ""
    trial.benchmarks = []
    warm = max(cfg.start_date, start - timedelta(days=400))
    trial.start_date = warm
    trial.end_date = end
    result = BacktestEngine(trial, calendar=calendar, cache_read_only=True).run()
    equity = result.equity_curve
    if equity.empty:
        return None
    window = equity[equity.index >= pd.Timestamp(start)]
    if len(window) < 2:
        return None
    return window / window.iloc[0]


def label(params: dict) -> str:
    return f"md={params['momentum_days']} value={params['w_value']:.2f}"


def main() -> None:
    parser = argparse.ArgumentParser(description="多因子指数增强 walk-forward 验证")
    parser.add_argument("--config", default="configs/multi_factor.yaml")
    parser.add_argument("--start", default="2019-09-18", help="样本外起点（之前为初始训练窗）")
    parser.add_argument("--end", default="2026-12-10")
    parser.add_argument("--train-years", type=int, default=2)
    parser.add_argument("--switch-gain", type=float, default=0.10)
    args = parser.parse_args()

    cfg = load_config(ROOT / args.config)
    calendar = TradeCalendar(ROOT / "data_cache")
    base = dict(cfg.strategy_params)

    grid = []
    for md in (60, 120, 150):
        for w_value, w_quality in ((0.25, 0.30), (0.40, 0.25)):
            item = dict(base)
            item.update(
                momentum_days=md,
                w_value=w_value,
                w_quality=w_quality,
            )
            grid.append(item)

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    current: dict | None = None
    segments: list[tuple[str, pd.Series]] = []
    switches = 0
    fold = 0

    test_start = start
    while test_start <= end:
        test_end = min(plus_years(test_start, 1) - timedelta(days=1), end)
        train_end = test_start - timedelta(days=1)
        train_start = max(cfg.start_date, minus_years(test_start, args.train_years))

        scores: dict[tuple, float] = {}
        best_params = None
        best_score = -math.inf
        for params in grid:
            nav = run_window(cfg, calendar, train_start, train_end, params)
            if nav is None:
                continue
            score = metrics(nav)["calmar"]
            scores[tuple(sorted(params.items()))] = score
            if score > best_score:
                best_score = score
                best_params = params
        if best_params is None:
            print("训练期无可用参数组合，终止", flush=True)
            return
        if current is not None:
            current_score = scores.get(tuple(sorted(current.items())), -math.inf)
            if best_score < current_score * (1 + args.switch_gain):
                best_params = current
            elif best_params != current:
                switches += 1
        current = best_params

        nav = run_window(cfg, calendar, test_start, test_end, current)
        if nav is None:
            print(f"{test_start} ~ {test_end} 无样本外数据，跳过", flush=True)
        else:
            segments.append((f"{test_start}~{test_end}", nav))
            item = metrics(nav)
            print(
                f"fold {fold} | {test_start} ~ {test_end} | 收益 {item['total']:>7.2%} "
                f"夏普 {item['sharpe']:>5.2f} 回撤 {item['mdd']:>6.2%} | "
                f"参数 {label(current)} | 训练卡玛 {best_score:.2f}",
                flush=True,
            )

        test_start = test_end + timedelta(days=1)
        fold += 1

    if not segments:
        print("没有生成任何样本外区间", flush=True)
        return

    oos_parts = []
    for _, nav in segments:
        oos_parts.append(nav.pct_change().dropna())
    oos_returns = pd.concat(oos_parts)
    oos_nav = (1 + oos_returns).cumprod()
    wf = metrics(oos_nav)

    fixed = dict(base)
    fixed_nav = run_window(cfg, calendar, start, end, fixed)

    print("=" * 74)
    print(
        f"walk-forward 样本外 | 总收益 {wf['total']:>8.2%} 年化 {wf['annual']:>6.2%} "
        f"夏普 {wf['sharpe']:>5.2f} 回撤 {wf['mdd']:>6.2%} 卡玛 {wf['calmar']:>5.2f} "
        f"| 换参 {switches} 次"
    )
    if fixed_nav is not None:
        fm = metrics(fixed_nav)
        print(
            f"固定参数同区间     | 总收益 {fm['total']:>8.2%} 年化 {fm['annual']:>6.2%} "
            f"夏普 {fm['sharpe']:>5.2f} 回撤 {fm['mdd']:>6.2%} 卡玛 {fm['calmar']:>5.2f}"
        )

    out_dir = ROOT / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = pd.DataFrame({"date": oos_nav.index, "nav": oos_nav.to_numpy()})
    out.to_csv(out_dir / "walk_forward_multi_factor.csv", index=False, encoding="utf-8-sig")
    print(f"已保存: {out_dir / 'walk_forward_multi_factor.csv'}")


if __name__ == "__main__":
    main()
