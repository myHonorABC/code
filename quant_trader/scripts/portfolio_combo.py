"""多因子指数增强 + 白马攻防的组合分析。

分别回测两条策略，按日收益对齐后：

- 计算两条策略的相关系数；
- 在 0~100% 权重网格（步长 5%）上搜索夏普与卡玛最优的组合；
- 输出单策略与候选组合的指标，并保存净值图与指标 CSV。

用法::

    python scripts/portfolio_combo.py
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from quant_trader.config import load_config  # noqa: E402
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402

TRADING_DAYS = 242


def metrics(returns: pd.Series) -> dict[str, float]:
    if returns.empty:
        return {"total": 0.0, "annual": 0.0, "vol": 0.0, "sharpe": 0.0, "mdd": 0.0, "calmar": 0.0}
    equity = (1 + returns).cumprod()
    total = float(equity.iloc[-1] - 1)
    years = max(len(returns) / TRADING_DAYS, 1e-9)
    annual = float((1 + total) ** (1 / years) - 1)
    vol = float(returns.std() * np.sqrt(TRADING_DAYS))
    sharpe = float(returns.mean() * TRADING_DAYS / vol) if vol > 0 else 0.0
    mdd = float(-(equity / equity.cummax() - 1).min())
    calmar = annual / mdd if mdd > 0 else 0.0
    return {
        "total": total,
        "annual": annual,
        "vol": vol,
        "sharpe": sharpe,
        "mdd": mdd,
        "calmar": calmar,
    }


def run(path: Path, calendar: TradeCalendar) -> pd.Series:
    cfg = load_config(path)
    result = BacktestEngine(cfg, calendar=calendar, cache_read_only=True).run()
    equity = result.equity_curve
    equity.name = cfg.strategy
    return equity


def main() -> None:
    calendar = TradeCalendar(ROOT / "data_cache")
    multi = run(ROOT / "configs" / "multi_factor.yaml", calendar)
    horse = run(ROOT / "configs" / "white_horse.yaml", calendar)

    frame = pd.concat([multi, horse], axis=1, join="inner").dropna()
    frame = frame / frame.iloc[0]
    returns = frame.pct_change().dropna()
    correlation = float(returns["multi_factor"].corr(returns["white_horse"]))

    rows = []
    for step in range(0, 101, 5):
        weight = step / 100.0
        combo = weight * returns["multi_factor"] + (1 - weight) * returns["white_horse"]
        item = metrics(combo)
        item.update({"weight_multi": weight, "weight_horse": 1 - weight})
        rows.append(item)
    table = pd.DataFrame(rows)

    multi_metrics = metrics(returns["multi_factor"])
    horse_metrics = metrics(returns["white_horse"])
    best_sharpe = table.loc[table["sharpe"].idxmax()]
    best_calmar = table.loc[table["calmar"].idxmax()]

    print(f"对齐区间: {frame.index[0].date()} ~ {frame.index[-1].date()}  ({len(returns)} 个交易日)")
    print(f"日收益相关系数: {correlation:.3f}")
    print("=" * 74)
    for label, item in (("多因子", multi_metrics), ("白马", horse_metrics)):
        print(
            f"{label:>4} | 年化 {item['annual']:>6.2%} 波动 {item['vol']:>6.2%} "
            f"夏普 {item['sharpe']:>5.2f} 回撤 {item['mdd']:>6.2%} 卡玛 {item['calmar']:>5.2f}"
        )
    print("=" * 74)
    for label, item in (("夏普最优", best_sharpe), ("卡玛最优", best_calmar)):
        print(
            f"{label} | 多因子 {item['weight_multi']:.0%} / 白马 {item['weight_horse']:.0%} | "
            f"年化 {item['annual']:>6.2%} 夏普 {item['sharpe']:>5.2f} "
            f"回撤 {item['mdd']:>6.2%} 卡玛 {item['calmar']:>5.2f}"
        )

    print("\n权重 15% 步长的组合表现：")
    sample = table[table["weight_multi"].isin([0.0, 0.15, 0.3, 0.45, 0.6, 0.75, 0.9, 1.0])]
    for _, item in sample.iterrows():
        print(
            f"  多因子 {item['weight_multi']:.0%} | 年化 {item['annual']:>6.2%} "
            f"夏普 {item['sharpe']:>5.2f} 回撤 {item['mdd']:>6.2%} 卡玛 {item['calmar']:>5.2f}"
        )

    out_dir = ROOT / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(out_dir / "portfolio_combo_metrics.csv", index=False, encoding="utf-8-sig")

    fig, ax = plt.subplots(figsize=(11, 6))
    ax.plot(frame.index, frame["multi_factor"], label="Multi-factor")
    ax.plot(frame.index, frame["white_horse"], label="White horse")
    best_weight = float(best_sharpe["weight_multi"])
    combo_equity = (
        (1 + best_weight * returns["multi_factor"] + (1 - best_weight) * returns["white_horse"])
        .cumprod()
    )
    ax.plot(combo_equity.index, combo_equity, label=f"Combo {best_weight:.0%}/{1 - best_weight:.0%}")
    ax.set_title("Multi-factor vs White horse (normalized)")
    ax.set_ylabel("NAV")
    ax.legend()
    ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(out_dir / "portfolio_combo.png", dpi=130)
    print(f"\n已保存: {out_dir / 'portfolio_combo_metrics.csv'}")
    print(f"已保存: {out_dir / 'portfolio_combo.png'}")


if __name__ == "__main__":
    main()
