"""消融矩阵：同一组策略 × 同一组起点 × 不同 warmup 口径，量化冷启动贡献。

模式:
  python _ablation.py preflight  → 只打印预热覆盖率，不跑回测
  python _ablation.py            → 正常跑 A/B 两组消融

A 组 = warmup_days=0（现状）
B 组 = warmup_days=400（仅预热）
"""
from __future__ import annotations

import csv
import json
import statistics
import sys
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import BacktestConfig, load_config  # noqa: E402
from quant_trader.data.cache import _coverage_store  # noqa: E402
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402
from scripts.start_sensitivity import generate_starts, run_one  # noqa: E402

# --- 7 个策略：4 个对起点敏感 + 3 个天然稳的对照组 ---
CONFIGS = [
    # 敏感组
    ("industry_rotation", "configs/industry_rotation.yaml", "leader100_s3"),
    ("momentum", "configs/momentum.yaml", "leader100_s3"),
    ("multi_factor", "configs/multi_factor.yaml", "leader100_s3"),
    ("graham_growth", "configs/graham_growth.yaml", "cyb50"),
    # 对照组（无离散相位或有 hold_buffer）
    ("dual_ma", "configs/dual_ma.yaml", "cyb50"),
    ("value_rsrs", "configs/value_rsrs.yaml", "cyb50"),
    ("mean_reversion", "configs/mean_reversion.yaml", "cyb50"),
]

WARMUP_GROUPS = [("A_无预热", 0), ("B_400日预热", 400)]
COUNT = 11
MIN_YEARS = 3.0


def _pool_coverage_json(membership_path: Path, warmup_days: int = 400, adjust: str = "qfq", cache_dir: Path | None = None) -> dict:
    """给定池文件，返回预热区间覆盖率统计。"""
    payload = json.loads(membership_path.read_text(encoding="utf-8"))
    union: set[str] = set()
    for key, symbols in payload.items():
        if not key.startswith(("20", "19")):
            continue
        union.update(str(s) for s in symbols)
    if not union:
        return {"union_count": 0, "coverage": 0.0}

    pool_start = min(payload.keys())
    pool_start_date = date.fromisoformat(str(pool_start))
    warmup_end = pool_start_date - timedelta(days=1)
    warmup_start = warmup_end - timedelta(days=warmup_days)

    cache_dir = cache_dir or (ROOT / "data_cache")
    store = _coverage_store(cache_dir)
    covered = 0
    for symbol in union:
        exchange = "SH" if symbol.endswith(".SH") else "SZ"
        code = symbol.replace(".SH", "").replace(".SZ", "")
        candidates = [f"{code}_{exchange}_{adjust}_xueqiu.parquet"]
        hit = False
        for ckey in candidates:
            entry = store.get(ckey)
            if not entry:
                continue
            for rs, re_ in entry.get("ranges", []):
                rs_d, re_d = date.fromisoformat(rs), date.fromisoformat(re_)
                if re_d >= warmup_start and rs_d <= warmup_end:
                    hit = True
                    break
            if hit:
                break
        if hit:
            covered += 1
    return {
        "union_count": len(union),
        "covered": covered,
        "coverage": round(covered / len(union), 4),
        "warmup_start": warmup_start.isoformat(),
        "warmup_end": warmup_end.isoformat(),
    }


def preflight() -> None:
    """只打印预热覆盖率，不跑回测。"""
    cache_dir = ROOT / "data_cache"
    # 找出所有 membership 文件
    membership_files = sorted(cache_dir.glob("*_membership.json"))
    # 也检查 board_* 命名
    for board in sorted(cache_dir.glob("board_*_membership.json")):
        if board not in membership_files:
            membership_files.append(board)

    print("=" * 100)
    print(f"预热覆盖率 Preflight（warmup_days=400, qfq 后复权）")
    print("=" * 100)
    print(f"{'池文件':<55s} {'并集':>6s} {'已覆盖':>6s} {'覆盖率':>8s} {'预热区间':<24s}")
    print("-" * 100)
    for mf in membership_files:
        cov = _pool_coverage_json(mf, 400, "qfq", cache_dir)
        pct = f"{cov['coverage']*100:.1f}%" if cov['union_count'] else "—"
        warmup_range = f"{cov.get('warmup_start','')}~{cov.get('warmup_end','')}"
        tag = ""
        if cov['union_count'] and cov['coverage'] < 0.7:
            tag = " ⚠️"
        elif cov['union_count'] and cov['coverage'] >= 0.95:
            tag = " ✓"
        print(f"{mf.name:<55s} {cov['union_count']:>6d} {cov['covered']:>6d} {pct:>8s} {warmup_range:<24s}{tag}")

    # 汇总
    low_cov = [mf for mf in membership_files if _pool_coverage_json(mf, 400, "qfq", cache_dir).get("coverage", 1) < 0.7]
    print("-" * 100)
    if low_cov:
        print(f"⚠️  有 {len(low_cov)} 个池覆盖率 < 70%，建议先补齐预热行情再消融")
    else:
        print("✓ 所有池覆盖率 ≥ 70%，可直接跑消融")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "preflight":
        preflight()
        return
    # 为每个策略生成起点（A/B 组共享同一份起点，保证可比性）
    strategy_starts: dict[str, list[date]] = {}
    for name, path, pool in CONFIGS:
        cfg = load_config(path)
        cal = TradeCalendar(cfg.data.cache_dir)
        starts = generate_starts(cfg.start_date, cfg.end_date, COUNT, MIN_YEARS, cal)
        strategy_starts[name] = starts
        print(f"{name:18s} | {pool:14s} | {len(starts)} starts | {starts[0]} ~ {starts[-1]}")

    # 构建 payloads：每个策略 × 每个起点 × 每个 warmup
    payloads = []
    for name, path, pool in CONFIGS:
        cfg = load_config(path)
        for start in strategy_starts[name]:
            raw = cfg.model_dump(mode="json")
            raw["start_date"] = start.isoformat()
            for group_label, warmup in WARMUP_GROUPS:
                payload = (raw, warmup, True)  # read_only=True for parallel
                payloads.append((group_label, name, payload))

    print(f"\n总任务数: {len(payloads)}（{len(CONFIGS)} 策略 × {COUNT} 起点 × {len(WARMUP_GROUPS)} 组）")
    print("开始回测（2 进程并行，只读缓存）...\n")

    # 2 进程并行
    rows = []
    done = 0
    with ProcessPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(run_one, p[2]): p for p in payloads}
        for fut in as_completed(futures):
            group_label, name, _ = futures[fut]
            row = fut.result()
            row["group"] = group_label
            row["strategy"] = name
            rows.append(row)
            done += 1
            if "error" in row:
                print(f"[{done}/{len(payloads)}] FAIL {group_label} {name} {row.get('start_date','?')}: {row['error']}")
            else:
                print(f"[{done}/{len(payloads)}] {group_label} {name:18s} {row['start_date']} | annual {row['annual_return']:+.2%} sharpe {row['sharpe']:.2f}")

    # --- 明细 CSV ---
    out_dir = ROOT / "reports"
    out_dir.mkdir(exist_ok=True)
    detail_path = out_dir / "ablation_detail.csv"
    fields = ["group", "strategy", "start_date", "warmup_days",
              "total_return", "annual_return", "sharpe", "max_drawdown",
              "calmar", "win_rate", "trade_count", "turnover", "benchmark_return", "error"]
    with open(detail_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"\n明细 CSV: {detail_path}")

    # --- 汇总：按 (group, strategy) 聚合 ---
    from collections import defaultdict
    agg = defaultdict(list)
    for r in rows:
        if "error" in r:
            continue
        agg[(r["group"], r["strategy"])].append(r)

    def _stats(vals):
        """返回 (median, mean, min, max, range, stdev)，全部年化口径。"""
        if not vals:
            return (0,) * 6
        return (statistics.median(vals), statistics.mean(vals),
                min(vals), max(vals),
                max(vals) - min(vals),
                statistics.stdev(vals) if len(vals) > 1 else 0.0)

    # 打印汇总表
    print("\n" + "=" * 140)
    print("消融汇总：A 组（warmup=0）vs B 组（warmup=400）")
    print("=" * 140)

    header = (f"{'策略':18s} {'组':12s} {'起点':>4s}"
              f"{'年化中位':>10s} {'年化均值':>10s} {'年化极差':>10s} {'年化标准差':>11s}"
              f"{'夏普中位':>10s} {'回撤中位':>10s} {'胜率':>6s} {'交易中位':>10s}")
    print(header)
    print("-" * 140)

    # 按策略排序
    strategy_order = [name for name, _, _ in CONFIGS]
    for strat in strategy_order:
        for group_label, _ in WARMUP_GROUPS:
            items = agg.get((group_label, strat), [])
            if not items:
                print(f"{strat:18s} {group_label:12s} {'(无数据)':>40s}")
                continue
            annual = [r["annual_return"] for r in items]
            sharpes = [r["sharpe"] for r in items]
            mdds = [r["max_drawdown"] for r in items]
            trades = [r["trade_count"] for r in items]
            wins = sum(1 for r in items if r["total_return"] > 0)
            med, _, lo, hi, rng, std = _stats(annual)
            print(
                f"{strat:18s} {group_label:12s} {len(items):>4d}"
                f"{med:>10.2%}{statistics.mean(annual):>10.2%}{rng:>10.2%}{std:>11.2%}"
                f"{statistics.median(sharpes):>10.2f}{statistics.median(mdds):>10.2%}"
                f"{wins:>3d}/{len(items):<3d}{statistics.median(trades):>10.0f}"
            )

    # --- 差异对比表（B - A）---
    print("\n" + "=" * 140)
    print("冷启动贡献（B - A）：正号表示预热更好")
    print("=" * 140)
    diff_header = (f"{'策略':18s} {'年化极差Δpp':>12s} {'年化标准差Δpp':>13s}"
                   f"{'年化中位Δpp':>12s} {'夏普中位Δ':>10s} {'回撤中位Δpp':>13s}"
                   f"{'胜率Δ':>8s} {'交易中位Δ':>12s}")
    print(diff_header)
    print("-" * 140)
    for strat in strategy_order:
        a_items = agg.get(("A_无预热", strat), [])
        b_items = agg.get(("B_400日预热", strat), [])
        if not a_items or not b_items:
            continue
        def _get(items, key, fn):
            return fn([r[key] for r in items])
        a_annual = [r["annual_return"] for r in a_items]
        b_annual = [r["annual_return"] for r in b_items]
        a_sharpe = [r["sharpe"] for r in a_items]
        b_sharpe = [r["sharpe"] for r in b_items]
        a_mdd = [r["max_drawdown"] for r in a_items]
        b_mdd = [r["max_drawdown"] for r in b_items]
        a_trades = [r["trade_count"] for r in a_items]
        b_trades = [r["trade_count"] for r in b_items]
        a_rng = max(a_annual) - min(a_annual)
        b_rng = max(b_annual) - min(b_annual)
        a_std = statistics.stdev(a_annual) if len(a_annual) > 1 else 0
        b_std = statistics.stdev(b_annual) if len(b_annual) > 1 else 0
        a_win = sum(1 for r in a_items if r["total_return"] > 0)
        b_win = sum(1 for r in b_items if r["total_return"] > 0)
        print(
            f"{strat:18s}"
            f"{(b_rng - a_rng) * 100:>+12.2f}"
            f"{(b_std - a_std) * 100:>+13.2f}"
            f"{(statistics.median(b_annual) - statistics.median(a_annual)) * 100:>+12.2f}"
            f"{(statistics.median(b_sharpe) - statistics.median(a_sharpe)):>+10.3f}"
            f"{(statistics.median(b_mdd) - statistics.median(a_mdd)) * 100:>+13.2f}"
            f"{b_win - a_win:>+8d}"
            f"{statistics.median(b_trades) - statistics.median(a_trades):>+12.0f}"
        )

    # --- 冷启动贡献汇总 ---
    print("\n" + "=" * 140)
    print("冷启动贡献总结")
    print("=" * 140)
    total_range_reduction = 0
    total_std_reduction = 0
    count = 0
    for strat in strategy_order:
        a_items = agg.get(("A_无预热", strat), [])
        b_items = agg.get(("B_400日预热", strat), [])
        if not a_items or not b_items:
            continue
        a_annual = [r["annual_return"] for r in a_items]
        b_annual = [r["annual_return"] for r in b_items]
        a_rng = max(a_annual) - min(a_annual)
        b_rng = max(b_annual) - min(b_annual)
        a_std = statistics.stdev(a_annual) if len(a_annual) > 1 else 0
        b_std = statistics.stdev(b_annual) if len(b_annual) > 1 else 0
        rng_drop_pct = (a_rng - b_rng) / a_rng * 100 if a_rng > 0 else 0
        std_drop_pct = (a_std - b_std) / a_std * 100 if a_std > 0 else 0
        print(f"  {strat:18s} | 极差 {a_rng*100:>7.2f}pp → {b_rng*100:>7.2f}pp (降 {rng_drop_pct:>5.1f}%)"
              f" | 标准差 {a_std*100:>6.2f}pp → {b_std*100:>6.2f}pp (降 {std_drop_pct:>5.1f}%)")
        total_range_reduction += rng_drop_pct
        total_std_reduction += std_drop_pct
        count += 1
    if count:
        print(f"\n  平均极差下降: {total_range_reduction / count:.1f}%")
        print(f"  平均标准差下降: {total_std_reduction / count:.1f}%")


if __name__ == "__main__":
    main()
