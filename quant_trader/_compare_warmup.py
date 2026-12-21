"""对比 warmup_days=0 vs 400 自然日的回测差异。"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import BacktestConfig, load_config  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402

CONFIGS = [
    ("行业轮动", "configs/industry_rotation.yaml"),
    ("动量", "configs/momentum.yaml"),
    ("多因子", "configs/multi_factor.yaml"),
    ("双均线", "configs/dual_ma.yaml"),
    ("价值RSRS", "configs/value_rsrs.yaml"),
]

WARMUP_VARIANTS = [("无预热 (warmup_days=0)", 0), ("400日预热 (warmup_days=400)", 400)]


def run(cfg: BacktestConfig) -> dict:
    engine = BacktestEngine(cfg)
    result = engine.run()
    equity = result.equity_curve
    metrics = compute_metrics(equity, result.trades, cfg.initial_capital).to_dict()
    # 小数 → 百分比
    return {
        "total_return": metrics["total_return"] * 100,
        "annual_return": metrics["annual_return"] * 100,
        "sharpe": float(metrics["sharpe"]),
        "max_drawdown": metrics["max_drawdown"] * 100,
        "trades": len(result.trades),
    }


def main():
    rows = []
    for label, path in CONFIGS:
        cfg_orig = load_config(path)
        print(f"\n=== {label} ({path}) ===")
        for warmup_label, warmup_days in WARMUP_VARIANTS:
            cfg = cfg_orig.model_copy(update={"warmup_days": warmup_days})
            m = run(cfg)
            row = {"策略": label, "预热": warmup_label, "warmup_days": warmup_days, **m}
            rows.append(row)
            print(
                f"  {warmup_label:25s} → 总收益 {m['total_return']:+.2f}% | "
                f"年化 {m['annual_return']:+.2f}% | 夏普 {m['sharpe']:.3f} | "
                f"最大回撤 {m['max_drawdown']:.2f}% | 交易 {m['trades']} 笔"
            )

    # 汇总表格
    print("\n" + "=" * 110)
    print(f"{'策略':<10} {'预热':<25} {'总收益%':>10} {'年化%':>10} {'夏普':>8} {'最大回撤%':>10} {'笔数':>6}")
    print("-" * 110)
    for row in rows:
        print(
            f"{row['策略']:<10} {row['预热']:<25} "
            f"{row['total_return']:>10.2f} {row['annual_return']:>10.2f} "
            f"{row['sharpe']:>8.3f} {row['max_drawdown']:>10.2f} {row['trades']:>6}"
        )

    # 差异对比（warmup400 - warmup0）
    print("\n" + "=" * 110)
    print("差异（400日预热 − 无预热），正号表示预热更好")
    print(f"{'策略':<10} {'总收益Δpp':>10} {'年化Δpp':>10} {'夏普Δ':>10} {'回撤Δpp':>10} {'笔数Δ':>8}")
    print("-" * 110)
    for i in range(0, len(rows), 2):
        a, b = rows[i], rows[i + 1]
        print(
            f"{a['策略']:<10} "
            f"{b['total_return'] - a['total_return']:>+10.2f} "
            f"{b['annual_return'] - a['annual_return']:>+10.2f} "
            f"{b['sharpe'] - a['sharpe']:>+10.3f} "
            f"{b['max_drawdown'] - a['max_drawdown']:>+10.2f} "
            f"{b['trades'] - a['trades']:>+8d}"
        )

    # 保存 CSV
    out = ROOT / "reports" / "warmup_comparison.csv"
    out.parent.mkdir(exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"\nCSV 已写出: {out}")


if __name__ == "__main__":
    main()
