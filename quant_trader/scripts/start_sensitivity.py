"""独立空仓起点敏感性：P0 零预热与 P1 仅行情预热，不做参数搜索。"""

from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
import sys
from datetime import date
from numbers import Integral, Real
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

SUMMARY_METRICS = ("total_return", "annual_return", "sharpe", "max_drawdown")
GROUPS = (("A", "P0_zero_warmup"), ("B", "P1_market_data_warmup"))


def iso_date(raw: str) -> date:
    try:
        value = date.fromisoformat(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("日期必须为 YYYY-MM-DD") from None
    if value.isoformat() != raw:
        raise argparse.ArgumentTypeError("日期必须为 YYYY-MM-DD")
    return value


def start_dates(raw: str) -> list[date]:
    values = sorted({iso_date(item.strip()) for item in raw.split(",")})
    if len(values) < 2:
        raise argparse.ArgumentTypeError("--starts 至少需要两个不同起点")
    return values


def positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("必须为正整数") from None
    if value <= 0:
        raise argparse.ArgumentTypeError("必须为正整数")
    return value


def json_safe(value):
    """非有限指标明确记为 null，不让 NaN/Infinity 进入 JSON。"""
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Real):
        return float(value) if math.isfinite(value) else None
    return value


def summarize(values: list[float | None]) -> dict:
    valid = all(value is not None and math.isfinite(value) for value in values)
    result = {"count": len(values), "all_finite": valid}
    if not valid:
        result.update(dict.fromkeys(("mean", "median", "range", "std")))
        return result
    result.update(
        mean=statistics.mean(values),
        median=statistics.median(values),
        range=max(values) - min(values),
        std=statistics.pstdev(values),
    )
    return json_safe(result)


def run_trial(base, start: date, end: date, warmup_days: int, read_only: bool) -> dict:
    from quant_trader.analysis.metrics import compute_metrics
    from quant_trader.data.trade_calendar import TradeCalendar
    from quant_trader.engine.engine import BacktestEngine

    trial = base.model_copy(deep=True)
    trial.start_date = start
    trial.end_date = end
    # 必须使用引擎正式预热能力，不将交易起点前移后再切收益。
    trial.warmup_days = warmup_days
    engine = BacktestEngine(
        trial,
        calendar=TradeCalendar(trial.data.cache_dir),
        cache_read_only=read_only,
    )
    result = engine.run()
    snapshots = sorted(result.snapshots, key=lambda item: item.datetime)
    if not snapshots:
        raise ValueError("回测没有有效快照")
    first_dt = snapshots[0].datetime
    last_dt = snapshots[-1].datetime
    if any(not start <= item.datetime.date() <= end for item in snapshots):
        raise ValueError("快照越出交易区间")
    equity = result.equity_curve
    if equity.empty or not all(math.isfinite(float(value)) for value in equity):
        raise ValueError("净值曲线为空或包含非有限数值")
    metrics = json_safe(
        compute_metrics(equity, result.trades, trial.initial_capital).to_dict()
    )
    signal_times = [order.created_at for order in result.orders if order.created_at is not None]
    trade_times = [trade.datetime for trade in result.trades]
    if any(not start <= stamp.date() <= end for stamp in signal_times + trade_times):
        raise ValueError("委托或成交越出交易区间")

    # 仅访问现有 context/feed；bars_before 按指定时间查询，运行结束后仍可复核。
    feed = engine._ctx.feed
    history = {symbol: int(feed.bars_before(symbol, first_dt)) for symbol in feed.symbols}
    has_positions = all(hasattr(snapshot, "positions") for snapshot in snapshots)
    empty_days = None
    if has_positions:
        by_day = {}
        for snapshot in snapshots:
            empty = all(position.quantity == 0 for position in snapshot.positions.values())
            day = snapshot.datetime.date()
            by_day[day] = by_day.get(day, True) and empty
        empty_days = sum(by_day.values())

    return {
        "requested_start": start.isoformat(),
        "requested_end": end.isoformat(),
        "warmup_days": warmup_days,
        "metrics": metrics,
        "first_signal_date": min(signal_times).date().isoformat() if signal_times else None,
        "first_trade_date": min(trade_times).date().isoformat() if trade_times else None,
        "actual_start": first_dt.date().isoformat(),
        "actual_end": last_dt.date().isoformat(),
        "snapshot_days": len({snapshot.datetime.date() for snapshot in snapshots}),
        "snapshot_count": len(snapshots),
        "empty_position_days": empty_days,
        "first_bar_datetime": first_dt.isoformat(),
        "first_bar_history_bars": history,
    }


def run_experiment(args) -> dict:
    from quant_trader.config import BacktestConfig, load_config

    if "warmup_days" not in BacktestConfig.model_fields:
        raise RuntimeError("需要支持 warmup_days 的配置和引擎")
    configurations = []
    for index, config_path in enumerate(args.config, start=1):
        base = load_config(ROOT / config_path)
        runs = {group: [] for group, _ in GROUPS}
        paired = []
        for start in args.starts:
            for group, _ in GROUPS:
                runs[group].append(
                    run_trial(
                        base, start, args.end,
                        0 if group == "A" else args.warmup_days,
                        args.read_only_cache,
                    )
                )
            a = runs["A"][-1]["metrics"]
            b = runs["B"][-1]["metrics"]
            paired.append({
                "start": start.isoformat(),
                "B_minus_A": {
                    key: b[key] - a[key] if a[key] is not None and b[key] is not None else None
                    for key in SUMMARY_METRICS
                },
            })
        configurations.append({
            "config_id": index,
            "config_file": str(config_path),
            "strategy": base.strategy,
            "groups": {
                group: {
                    "label": label,
                    "runs": runs[group],
                    "statistics": {
                        key: summarize([run["metrics"][key] for run in runs[group]])
                        for key in SUMMARY_METRICS
                    },
                }
                for group, label in GROUPS
            },
            "paired_differences": paired,
            "paired_difference_statistics": {
                key: summarize([pair["B_minus_A"][key] for pair in paired])
                for key in SUMMARY_METRICS
            },
        })
    return json_safe({
        "metadata": {
            "experiment": "independent_flat_start_sensitivity",
            "starts": [start.isoformat() for start in args.starts],
            "common_end": args.end.isoformat(),
            "warmup_days": args.warmup_days,
            "warmup_unit": "calendar_days",
            "read_only_cache": args.read_only_cache,
            "read_only_cache_scope": "引擎行情缓存；TradeCalendar 与正式 CLI 一致",
            "design": "共同终点、不同持有期；每组每起点独立空仓启动，非连续切窗，不拼接净值。",
            "parameters": "沿用各配置，不调参；只覆盖起止日期与 warmup_days。",
            "warmup": "A/P0 为 0；B/P1 仅加载 N 个自然日历史行情，不延续账户或策略运行状态。",
            "statistics_scope": "每配置每组跨起点统计；配对差值为同起点 B-A。",
            "range_definition": "max - min",
            "std_ddof": 0,
            "nonfinite_policy": "非有限指标记 null；任一项非有限则对应统计全部记 null，不丢弃样本。",
            "first_signal_definition": "orders.created_at 最早日期，包含未成交或被拒委托；不是策略内部原始信号。",
            "first_bar_definition": "首个已处理 bar（首份账户快照时刻），不是预热区间首日。",
            "history_definition": "该时刻各 feed.symbols 的 bars_before，包含当根，不推断首次可交易日。",
            "empty_position_days_definition": "当天所有快照均无非零 quantity 持仓；结构不支持时为 null。",
            "metrics_definition": "直接使用 compute_metrics，不切片、不重新定义年化口径。",
        },
        "configurations": configurations,
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", action="append", required=True, help="YAML 配置，可重复")
    parser.add_argument("--starts", type=start_dates, required=True, help="逗号分隔的至少两个 ISO 日期")
    parser.add_argument("--end", type=iso_date, required=True, help="所有起点共用终点 YYYY-MM-DD")
    parser.add_argument("--warmup-days", type=positive_int, default=400, help="B 组行情预热自然日，默认 400")
    parser.add_argument("--output", type=Path, required=True, help="全部成功后写入的 JSON 路径")
    parser.add_argument("--read-only-cache", action="store_true", help="仅使用引擎已有行情缓存")
    args = parser.parse_args()
    if any(start > args.end for start in args.starts):
        parser.error("所有起点必须不晚于 --end")

    # 库异常可能携带带 token 的请求 URL；不转存原始异常、配置或日志。
    previous_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        payload = run_experiment(args)
        encoded = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded + "\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - 命令边界隐藏可能携带凭据的库异常
        raise SystemExit(
            f"起点对照失败（{type(exc).__name__}），已终止；"
            "请检查配置、日期、缓存及引擎 warmup_days 支持。为保护凭据不显示原始异常。"
        ) from None
    finally:
        logging.disable(previous_disable)


if __name__ == "__main__":
    main()
