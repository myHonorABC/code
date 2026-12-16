"""创业板 50（399673）历史成分动态回测 · 全策略对比。

- 成分时间轴：``data_cache/cyb50_membership.json``（以当前 50 只为锚点反推，
  缺失期按"无调整"处理）；
- 规则：成分调出后**不清仓**，持仓继续按策略原有逻辑卖出；调出股票不再进入选股池，
  新开仓只允许当日成分股；调入股票从生效日起进入选股池；
- 区间 2014-06-06 ~ 2026-12-10，统一成本与风控。

分阶段执行::

    python scripts/compare_cyb50_dynamic.py --stage data
    python scripts/compare_cyb50_dynamic.py --stage fund
    python scripts/compare_cyb50_dynamic.py --stage backtest
"""

from __future__ import annotations

import argparse
import bisect
import json
import sys
import traceback
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import BacktestConfig  # noqa: E402
from quant_trader.data.cache import DataCache  # noqa: E402
from quant_trader.data.sources import XueQiuSource  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402
from quant_trader.strategy.membership import (  # noqa: E402
    IndexMembership,
    MembershipFilterStrategy,
)

START = date(2014, 6, 6)
END = date(2026, 12, 10)
INDEX = "399673.SZ"
UNIVERSE_FILE = ROOT / "configs" / "cyb50_dynamic_399673.txt"
MEMBERSHIP_FILE = ROOT / "data_cache" / "cyb50_membership.json"
REPORT = ROOT / "reports" / "创业板50动态成分全策略对比.html"
QUARTERS = 50  # 2014Q2 ~ 2026Q3

# 旧规则（调出即次日开盘清仓）的总收益，用于对比
PREV_RETURNS = {
    "stock_trend": 8.4005,
    "mean_reversion": 1.1138,
    "value_rsrs": 4.7852,
    "livermore": 3.3636,
    "industry_rotation": 2.9073,
    "momentum": 2.7124,
    "dual_ma": 1.8618,
    "multi_factor": 2.1900,
    "graham_growth": 0.8892,
    "white_horse": -0.1805,
}

STRATEGIES: list[tuple[str, dict]] = [
    ("dual_ma", {"index_symbol": INDEX, "short": 5, "long": 90, "max_positions": 10,
                 "index_ma": 200, "weight": 0.9}),
    ("momentum", {"index_symbol": INDEX, "lookback": 20, "max_positions": 10,
                  "rebalance_days": 20, "index_ma": 200, "weight": 0.9}),
    ("mean_reversion", {"index_symbol": INDEX, "window": 10, "entry_z": 1.5,
                        "exit_z": -0.3, "trend_ma": 60, "max_positions": 10,
                        "index_ma": 200, "weight": 0.9}),
    ("stock_trend", {"index_symbol": INDEX, "entry_days": 55, "exit_days": 20,
                     "atr_days": 14, "atr_stop": 3.0, "max_positions": 10,
                     "weight": 0.9, "ma_days": 200, "use_market_filter": "true"}),
    ("livermore", {"index_symbol": INDEX, "entry_days": 55, "exit_days": 20,
                   "trend_ma": 200, "stop_loss_pct": 0.10, "add_profit_pct": 0.05,
                   "initial_weight": 0.5, "max_positions": 10, "weight": 0.95,
                   "ma_days": 200, "use_market_filter": "true"}),
    ("white_horse", {"index_symbol": INDEX, "exclude_board": True,
                     "num_stock_bull": 8, "num_stock_bear": 4, "pool_depth": 50,
                     "momentum_days": 25, "momentum_cap": 0.15,
                     "momentum_cap_bear": 0.105, "min_r_sq": 0.4,
                     "drop_low": 0.3, "drop_high": 0.05, "temperature_window": 220,
                     "ma_short": 100, "ma_long": 200, "cold_threshold": 0.2,
                     "hot_threshold_bull": 0.5, "hot_threshold_bear": 0.9,
                     "fundamental_dir": "data_fundamentals_pit"}),
    ("multi_factor", {"index_symbol": INDEX, "fundamental_dir": "data_fundamentals_pit",
                      "num_stocks": 20, "rebalance_days": 20, "momentum_days": 120,
                      "momentum_skip": 0, "vol_days": 60, "w_value": 0.40,
                      "w_quality": 0.25, "w_growth": 0.10, "w_momentum": 0.15,
                      "w_lowvol": 0.10, "ma_days": 200, "use_market_filter": "false",
                      "weight": 0.95}),
    ("graham_growth", {"index_symbol": INDEX, "fundamental_dir": "data_fundamentals_pit",
                       "num_stocks": 10, "rebalance_days": 20, "growth_cap": 30.0,
                       "growth_floor": 0.0, "min_roe": 8.0, "min_ratio": 1.0,
                       "max_pe": 0.0, "weight": 0.95, "ma_days": 200,
                       "use_market_filter": "true"}),
    ("value_rsrs", {"index_symbol": INDEX, "fundamental_dir": "data_fundamentals_pit",
                    "n_days": 18, "m_days": 1100, "threshold_mode": "adaptive",
                    "buy_quantile": 0.75, "sell_quantile": 0.15,
                    "threshold_window": 1100, "min_samples": 250,
                    "min_abs_threshold": 0.2, "max_abs_threshold": 1.5,
                    "stock_num": 10, "weight": 0.9}),
    ("industry_rotation", {"index_symbol": INDEX, "momentum_days": 20,
                           "rebalance_days": 20, "top_n": 3, "weight": 0.95,
                           "ma_days": 200, "use_market_filter": "true"}),
]


def universe_symbols() -> list[str]:
    return [
        line.strip()
        for line in UNIVERSE_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def stage_data() -> None:
    symbols = universe_symbols()
    source = XueQiuSource()
    cache = DataCache("data_cache")
    print(f"开始下载行情：{len(symbols)} 个标的 | {START} ~ {END}")
    failed: list[str] = []
    for i, symbol in enumerate(symbols, 1):
        try:
            result = cache.update(source, symbol, START, END, "qfq")
            status = f"新增 {result['fetched']} 条" if result["fetched"] else "已最新"
            print(f"  [{i}/{len(symbols)}] {symbol}：{status}，共 {result['total']} 条")
        except Exception as exc:  # noqa: BLE001
            failed.append(symbol)
            print(f"  [{i}/{len(symbols)}] {symbol} 失败：{type(exc).__name__}: {exc}")
    print(f"行情下载完成，失败 {len(failed)} 个：{failed}")


def stage_fund() -> None:
    from quant_trader.data.fundamentals_fetch import fetch_all

    attempted_path = ROOT / "data_fundamentals_pit" / "attempted_periods.json"
    if attempted_path.exists():
        payload = json.loads(attempted_path.read_text(encoding="utf-8"))
        if payload.pop("399673", None) is not None:
            attempted_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print("已清除 399673 的已尝试期次")
    stats = fetch_all(
        out_dir="data_fundamentals_pit",
        universe_file=UNIVERSE_FILE,
        quarters=QUARTERS,
        end=END,
        index_code="399673",
        log=print,
    )
    print(f"基本面更新完成：{stats}")


def _config(strategy: str, params: dict) -> BacktestConfig:
    return BacktestConfig(
        start_date=START,
        end_date=END,
        initial_capital=1_000_000.0,
        benchmark=INDEX,
        benchmarks=[INDEX],
        universe=universe_symbols(),
        strategy=strategy,
        strategy_params=params,
        data={"source": "xueqiu", "cache_dir": "data_cache", "adjust": "qfq"},
        cost={
            "commission_rate": 0.00025,
            "min_commission": 5.0,
            "stamp_tax_rate": 0.0005,
            "transfer_fee_rate": 0.00001,
            "slippage_bps": 2.0,
        },
        risk={
            "max_position_pct": 0.3,
            "max_total_position_pct": 1.0,
            "max_drawdown_stop": 1.0,
            "drawdown_cooldown_days": 20,
            "stop_loss_pct": None,
            "take_profit_pct": None,
        },
        report_dir="reports",
    )


def stage_backtest() -> None:
    membership = IndexMembership.from_file(MEMBERSHIP_FILE)
    rows: list[dict] = []
    bench_return = 0.0
    for strategy, params in STRATEGIES:
        print(f"\n=== 运行 {strategy} ===")
        try:
            engine = BacktestEngine(_config(strategy, params))
            engine.strategy = MembershipFilterStrategy(engine.strategy, membership)
            result = engine.run()
            if result.benchmark is not None and not result.benchmark.empty:
                bench_return = float(result.benchmark.iloc[-1] - 1.0)
            metrics = compute_metrics(result.equity_curve, result.trades, 1_000_000.0)
            rows.append(
                {
                    "strategy": strategy,
                    "total": metrics.total_return,
                    "annual": metrics.annual_return,
                    "sharpe": metrics.sharpe,
                    "mdd": metrics.max_drawdown,
                    "win": metrics.win_rate,
                    "trades": metrics.trade_count,
                    "leftover": engine.strategy.leftover_days,
                    "prev": PREV_RETURNS.get(strategy, 0.0),
                }
            )
            print(
                f"  总收益 {metrics.total_return:.2%} | 年化 {metrics.annual_return:.2%}"
                f" | 夏普 {metrics.sharpe:.2f} | 回撤 {metrics.max_drawdown:.2%}"
                f" | 胜率 {metrics.win_rate:.2%} | 笔数 {metrics.trade_count}"
                f" | 调出后保留 {engine.strategy.leftover_days} 持仓日"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  {strategy} 失败：{type(exc).__name__}: {exc}")
            traceback.print_exc()
            rows.append({"strategy": strategy, "error": f"{type(exc).__name__}: {exc}"})

    rows.sort(key=lambda r: r.get("sharpe", -99), reverse=True)
    print("\n" + "=" * 108)
    print(f"创业板50 动态成分（基准 399673.SZ {bench_return:+.2%}）")
    print(f"{'排名':<4}{'策略':<18}{'旧规则':>10}{'新规则':>10}{'变化':>10}{'年化':>9}{'夏普':>7}{'回撤':>9}{'胜率':>8}{'笔数':>7}{'保留持仓日':>10}")
    for i, r in enumerate(rows, 1):
        if "error" in r:
            print(f"{i:<4}{r['strategy']:<18}  失败：{r['error']}")
            continue
        print(
            f"{i:<4}{r['strategy']:<18}{r['prev']:>10.2%}{r['total']:>10.2%}"
            f"{r['total'] - r['prev']:>10.2%}{r['annual']:>9.2%}"
            f"{r['sharpe']:>7.2f}{r['mdd']:>9.2%}{r['win']:>8.2%}"
            f"{r['trades']:>7}{r['leftover']:>10}"
        )
    _write_html(rows, bench_return)


def _write_html(rows: list[dict], bench_return: float) -> None:
    trs = []
    for i, r in enumerate(rows, 1):
        if "error" in r:
            trs.append(
                f"<tr><td>{i}</td><td>{r['strategy']}</td>"
                f"<td colspan='7' style='text-align:left;color:#c0392b'>运行失败：{r['error']}</td></tr>"
            )
            continue
        cls = ' class="top"' if i <= 3 else ""
        delta = r["total"] - r["prev"]
        trs.append(
            f"<tr{cls}><td>{i}</td><td>{r['strategy']}</td>"
            f"<td>{r['prev']:+.2%}</td><td>{r['total']:+.2%}</td>"
            f"<td class='{'up' if delta >= 0 else 'down'}'>{delta:+.2%}</td>"
            f"<td>{r['annual']:.2%}</td>"
            f"<td>{r['sharpe']:.2f}</td><td>{r['mdd']:.2%}</td>"
            f"<td>{r['win']:.2%}</td><td>{r['trades']}</td>"
            f"<td>{r['leftover']}</td></tr>"
        )
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" /><title>创业板50 动态成分 · 全策略对比</title>
<style>
 body{{margin:0;padding:32px 28px 48px;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f7f8fa;color:#202124}}
 h1{{font-size:22px;margin:0 0 6px}} .sub{{color:#5f6368;font-size:13px;margin-bottom:20px;line-height:1.8}}
 .card{{background:#fff;border:1px solid #e6e8eb;border-radius:10px;padding:18px 20px;margin-bottom:16px}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 th,td{{padding:9px 10px;text-align:right;border-bottom:1px solid #f0f1f3}}
 th{{color:#5f6368;background:#fafbfc;font-weight:600}} th:nth-child(-n+2),td:nth-child(-n+2){{text-align:left}}
 tr.top{{background:#eef8f0}} tr.top td{{font-weight:600;color:#0b7a3b}}
 td.up{{color:#0b7a3b}} td.down{{color:#c0392b}}
 .note{{font-size:12.5px;color:#5f6368;line-height:1.9;margin-top:12px}}
 code{{background:#f1f3f5;padding:1px 4px;border-radius:3px;font-size:12px}}
</style></head><body>
<h1>创业板50（399673）动态成分 · 全策略对比</h1>
<div class="sub">区间 2014-06-06 ~ 2026-12-10｜基准 创业板50 买入持有 {bench_return:+.2%}｜统一成本与风控<br />
成分按公告调样日切换：调出股票不再进入选股池、已持仓不清仓（按策略原逻辑卖出），调入当日进入选股池；缺失期次按"无调整"处理。</div>
<div class="card"><table><thead><tr><th>#</th><th>策略</th><th>旧规则</th><th>新规则</th><th>变化</th><th>年化</th><th>夏普</th><th>最大回撤</th><th>胜率</th><th>笔数</th><th>调出后保留(持仓日)</th></tr></thead>
<tbody>{''.join(trs)}</tbody></table>
<div class="note">新规则：调出成分不再强制清仓，持仓按策略自身逻辑（止损/信号/调仓）卖出；调出后禁止再买入，候选池仅当日成分。<br />
「旧规则」为调出次日开盘清仓；「保留持仓日」为调出后仍持有该股的持仓日累计。成分时间轴以 2026-12-14 最新 50 只为锚点反推，2014-2019 部分期次缺失或仅部分披露；2020 年起与公告一致。<br />
退市股票（千山退、腾邦退、暴风科技等）行情不可得，期间不参与交易；本轮未叠加 ST 过滤。</div>
</div></body></html>"""
    REPORT.write_text(html, encoding="utf-8")
    print(f"\n对比报告已生成: {REPORT}")


def main() -> None:
    parser = argparse.ArgumentParser(description="创业板50 动态成分全策略对比")
    parser.add_argument("--stage", choices=["data", "fund", "backtest", "all"], default="all")
    args = parser.parse_args()
    if args.stage in {"data", "all"}:
        stage_data()
    if args.stage in {"fund", "all"}:
        stage_fund()
    if args.stage in {"backtest", "all"}:
        stage_backtest()


if __name__ == "__main__":
    main()
