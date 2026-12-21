"""起点敏感性回测：同一策略在多个起始日期上回测，量化收益极差。

用于排查"策略收益高度依赖回测起点"的问题：对每个配置文件生成若干等距起点，
分别回测后汇总中位数 / 均值 / 标准差 / 极差，并输出逐起点明细 CSV。

用法::

    # 基线：不预热（warmup_days=0）
    python scripts/start_sensitivity.py -c configs/industry_rotation.yaml \
        -c configs/momentum.yaml --count 11 --warmup 0

    # 对照：启用 400 个交易日预热
    python scripts/start_sensitivity.py -c configs/industry_rotation.yaml \
        -c configs/momentum.yaml --count 11 --warmup 400

    # 相位平均（新）：按 rebalance_days 生成整数个相位起点，摊平相位漂移
    python scripts/start_sensitivity.py -c configs/industry_rotation.yaml \
        -c configs/momentum.yaml --phase-average --warmup 400

    # 并行（2 进程，只读缓存，避免并发写冲突）
    python scripts/start_sensitivity.py -c configs/industry_rotation.yaml --jobs 2

输出：控制台汇总 + ``reports/start_sensitivity.csv`` 明细。
"""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import BacktestConfig, load_config  # noqa: E402
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402


def generate_starts(
    base: date,
    end: date,
    count: int,
    min_years: float,
    calendar: TradeCalendar,
) -> list[date]:
    """在 [base, end - min_years] 之间等距生成 ``count`` 个交易日起点。"""

    latest = end - timedelta(days=int(min_years * 365))
    if latest <= base:
        raise ValueError(
            f"回测区间过短：起点 {base} 到 {end} 扣除 {min_years} 年后无可用起点"
        )
    if count <= 1:
        return [base]
    span = (latest - base).days
    starts: list[date] = []
    for i in range(count):
        offset = round(span * i / (count - 1))
        raw = base + timedelta(days=offset)
        if raw > end:
            break
        snapped = calendar.next_trading_day(raw) if not calendar.is_trading_day(raw) else raw
        day = snapped or raw
        if day <= end and day not in starts:
            starts.append(day)
    return starts


def generate_phase_starts(
    base: date,
    end: date,
    rebalance_days: int,
    min_years: float,
    calendar: TradeCalendar,
) -> list[date]:
    """按 ``rebalance_days`` 周期生成 ``rebalance_days`` 个相位起点。

    对每个整数 ``phase in [0, rebalance_days)``，找到第一个交易日 ``start_phase``
    使得回测起点落在相位 ``phase`` 上（即 ``(busday_count(base, start_phase) + phase)
    % rebalance_days == 0``）。这样每个相位各有一个起点，跑完后取中位数即摊平
    离散相位漂移的影响。

    如果某个相位没有对应的交易日起点（回测区间不够长）则跳过。
    """

    latest = end - timedelta(days=int(min_years * 365))
    if latest <= base or rebalance_days <= 1:
        return [base]

    # 构造已排序的交易日列表（缓存比直接算 busday_count 快）
    all_dates: list[date] = []
    raw = base
    while raw <= latest:
        if calendar.is_trading_day(raw):
            all_dates.append(raw)
        raw += timedelta(days=1)

    if not all_dates:
        return [base]

    starts: list[date] = []
    # 找一个相位锚点：base 起第一个交易日的 "全局相位"
    # 简单做法：遍历 rebalance_days 个相位，对每个 phase 在交易日列表里找
    # 第一个满足 (idx + phase) % rebalance_days == 0 的 start
    for phase in range(rebalance_days):
        for idx, d in enumerate(all_dates):
            if (idx + phase) % rebalance_days == 0:
                # 确认不会重复
                if d not in starts:
                    starts.append(d)
                break

    starts.sort()
    return starts


def run_one(payload: tuple[dict, int | None, bool]) -> dict:
    """单个（配置, 起点）回测；返回指标字典，异常时带 error 字段。"""

    raw_config, warmup, read_only = payload
    try:
        cfg = BacktestConfig(**raw_config)
        if warmup is not None:
            cfg.warmup_days = warmup
        calendar = TradeCalendar(cfg.data.cache_dir)
        engine = BacktestEngine(cfg, calendar=calendar, cache_read_only=read_only)
        result = engine.run()
        metrics = compute_metrics(result.equity_curve, result.trades, cfg.initial_capital)
        bench = None
        if result.benchmark is not None and not result.benchmark.empty:
            bench = float(result.benchmark.iloc[-1] - 1.0)
        return {
            "strategy": cfg.strategy,
            "start_date": cfg.start_date.isoformat(),
            "end_date": cfg.end_date.isoformat(),
            "warmup_days": cfg.warmup_days,
            "total_return": metrics.total_return,
            "annual_return": metrics.annual_return,
            "sharpe": metrics.sharpe,
            "max_drawdown": metrics.max_drawdown,
            "calmar": metrics.calmar,
            "win_rate": metrics.win_rate,
            "trade_count": metrics.trade_count,
            "turnover": metrics.turnover,
            "final_value": metrics.final_value,
            "benchmark_return": bench,
        }
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return {
            "strategy": raw_config.get("strategy", "?"),
            "start_date": raw_config.get("start_date", "?"),
            "error": f"{type(exc).__name__}: {exc}",
        }


def summarize(rows: list[dict]) -> None:
    """按策略打印起点分布汇总。"""

    groups: dict[str, list[dict]] = {}
    for row in rows:
        if "error" in row:
            continue
        groups.setdefault(row["strategy"], []).append(row)

    print("\n" + "=" * 100)
    print(
        f"{'策略':<18}{'起点数':>6}{'年化中位':>10}{'年化均值':>10}"
        f"{'年化极差':>10}{'年化标准差':>11}{'夏普中位':>10}"
        f"{'回撤中位':>10}{'胜起点':>8}"
    )
    for strategy, items in groups.items():
        annual = [r["annual_return"] for r in items]
        sharpes = [r["sharpe"] for r in items]
        mdds = [r["max_drawdown"] for r in items]
        wins = sum(1 for r in items if r["total_return"] > 0)
        print(
            f"{strategy:<18}{len(items):>6}{statistics.median(annual):>10.2%}"
            f"{statistics.mean(annual):>10.2%}"
            f"{max(annual) - min(annual):>10.2%}"
            f"{(statistics.stdev(annual) if len(annual) > 1 else 0.0):>11.2%}"
            f"{statistics.median(sharpes):>10.2f}"
            f"{statistics.median(mdds):>10.2%}"
            f"{wins}/{len(items):>4}"
        )
    print("=" * 100)


def main() -> None:
    parser = argparse.ArgumentParser(description="回测起点敏感性分析")
    parser.add_argument(
        "-c",
        "--config",
        action="append",
        required=True,
        help="YAML 配置文件路径，可重复传入多个（每个策略一个）",
    )
    parser.add_argument("--count", type=int, default=11, help="起点数量（默认 11）")
    parser.add_argument(
        "--min-years",
        type=float,
        default=3.0,
        help="最后一个起点距回测结束至少保留的年数（默认 3）",
    )
    parser.add_argument(
        "--warmup",
        type=int,
        default=None,
        help="覆盖配置里的 warmup_days；不传则沿用配置文件",
    )
    parser.add_argument(
        "--out",
        default=str(ROOT / "reports" / "start_sensitivity.csv"),
        help="明细 CSV 输出路径",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="并行进程数（默认 1；大于 1 时使用只读缓存）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印起点，不回测")
    parser.add_argument(
        "--phase-average",
        action="store_true",
        help="相位平均模式：按 rebalance_days 生成完整周期的相位起点，"
        "跑完后取中位数摊平离散相位漂移；回测次数 = sum(rebalance_days for each config)",
    )
    args = parser.parse_args()

    payloads: list[tuple[dict, int | None, bool]] = []
    plan: dict[str, list[date]] = {}
    for config_path in args.config:
        cfg = load_config(config_path)
        calendar = TradeCalendar(cfg.data.cache_dir)

        if args.phase_average:
            phase_starts = generate_phase_starts(
                cfg.start_date, cfg.end_date,
                cfg.strategy_params.get("rebalance_days", 20),
                args.min_years, calendar,
            )
            plan[cfg.strategy] = phase_starts
            print(
                f"{cfg.strategy}: 相位平均 {len(phase_starts)} 个起点 "
                f"[rebalance_days={cfg.strategy_params.get('rebalance_days', 20)}] "
                f"{phase_starts[0]} ~ {phase_starts[-1]}"
            )
        else:
            starts = generate_starts(
                cfg.start_date, cfg.end_date, args.count, args.min_years, calendar
            )
            plan[cfg.strategy] = starts
            print(f"{cfg.strategy}: {len(starts)} 个起点 {starts[0]} ~ {starts[-1]}")
            phase_starts = starts

        for start in phase_starts:
            raw = cfg.model_dump(mode="json")
            raw["start_date"] = start.isoformat()
            payloads.append((raw, args.warmup, args.jobs > 1))

    if args.dry_run:
        for strategy, starts in plan.items():
            print(f"  {strategy}: {', '.join(d.isoformat() for d in starts)}")
        return

    rows: list[dict] = []
    if args.jobs > 1:
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(run_one, item): item for item in payloads}
            for i, future in enumerate(as_completed(futures), 1):
                row = future.result()
                rows.append(row)
                status = (
                    f"失败：{row['error']}"
                    if "error" in row
                    else f"年化 {row['annual_return']:.2%} | 夏普 {row['sharpe']:.2f}"
                    f" | 回撤 {row['max_drawdown']:.2%}"
                )
                print(
                    f"[{i}/{len(payloads)}] {row['strategy']} {row['start_date']} {status}"
                )
    else:
        for i, item in enumerate(payloads, 1):
            row = run_one(item)
            rows.append(row)
            status = (
                f"失败：{row['error']}"
                if "error" in row
                else f"年化 {row['annual_return']:.2%} | 夏普 {row['sharpe']:.2f}"
                f" | 回撤 {row['max_drawdown']:.2%}"
            )
            print(f"[{i}/{len(payloads)}] {row['strategy']} {row['start_date']} {status}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "strategy",
        "start_date",
        "end_date",
        "warmup_days",
        "total_return",
        "annual_return",
        "sharpe",
        "max_drawdown",
        "calmar",
        "win_rate",
        "trade_count",
        "turnover",
        "final_value",
        "benchmark_return",
        "error",
    ]
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"\n明细已写入: {out}")

    summarize(rows)


if __name__ == "__main__":
    main()
