"""深证主板随机 50 只 · 叠加 ST + 预警期过滤后的全策略对比。

过滤规则：
- 公告提示「可能被实施风险警示」即进入预警期（默认 120 天）；
- 预警期内或正式 ST 期间，持仓当日收盘提交卖单、次日开盘清仓；
- 当日选股池同步剔除，后续调仓用非 ST 股票补足数量。

ST/预警状态由东方财富「风险提示」公告重建（见 ``quant_trader.data.st_status``）。
基线为未加过滤的同一标的池、同一参数结果（``reports/深证随机50全策略对比.html``）。

用法::

    python scripts/compare_sz50_st_filter.py
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.data.st_status import STTimeline, fetch_st_events  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402
from quant_trader.strategy.st_filter import STFilterStrategy  # noqa: E402

import compare_sz50_random as base  # noqa: E402

REPORT = ROOT / "reports" / "深证随机50-ST预警过滤对比.html"
ST_CACHE = ROOT / "data_cache" / "st_events_sz50_warn.json"

# 未加过滤的基线（来自 reports/深证随机50全策略对比.html）
BASELINE = {
    "multi_factor": 0.9945,
    "value_rsrs": 0.4476,
    "white_horse": 0.2742,
    "stock_trend": 0.2780,
    "graham_growth": 0.2394,
    "mean_reversion": 0.0851,
    "livermore": -0.1131,
    "momentum": -0.1684,
    "dual_ma": -0.3044,
    "industry_rotation": -0.4275,
}

# 仅按「正式 ST」过滤的结果（来自 reports/深证随机50-ST过滤对比.html）
PREV_FILTERED = {
    "multi_factor": 0.9578,
    "value_rsrs": 0.3685,
    "white_horse": 0.2710,
    "stock_trend": 0.1360,
    "graham_growth": 0.1022,
    "mean_reversion": 0.0674,
    "industry_rotation": -0.2795,
    "livermore": -0.1428,
    "dual_ma": -0.2354,
    "momentum": -0.2729,
}


def main() -> None:
    symbols = [s for s in base.universe_symbols() if s != base.INDEX]
    print(f"抓取 {len(symbols)} 只股票的 ST 事件（缓存: {ST_CACHE}）")
    events = fetch_st_events(symbols, ST_CACHE)
    timeline = STTimeline(events)

    print("\n== 回测期内出现 ST / 预警的股票 ==")
    st_stocks = []
    for symbol in symbols:
        periods = timeline.st_periods(symbol)
        if not periods:
            continue
        st_stocks.append(symbol)
        desc = "；".join(
            f"{start} ~ {end or '至今'}" for start, end in periods
        )
        print(f"  {symbol}: {desc}")
    print(f"合计 {len(st_stocks)} 只股票在历史上出现过 ST")

    rows: list[dict] = []
    bench_return = 0.0
    for strategy, params in base.STRATEGIES:
        print(f"\n=== 运行 {strategy}（ST 过滤）===")
        try:
            engine = BacktestEngine(base._config(strategy, params))
            engine.strategy = STFilterStrategy(engine.strategy, timeline)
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
                    "baseline": BASELINE.get(strategy, 0.0),
                    "prev": PREV_FILTERED.get(strategy, 0.0),
                    "liquidations": engine.strategy.liquidations,
                }
            )
            print(
                f"  总收益 {metrics.total_return:.2%}"
                f"（基线 {BASELINE.get(strategy, 0.0):+.2%}，仅ST {PREV_FILTERED.get(strategy, 0.0):+.2%}）"
                f" | 年化 {metrics.annual_return:.2%} | 夏普 {metrics.sharpe:.2f}"
                f" | 回撤 {metrics.max_drawdown:.2%} | 胜率 {metrics.win_rate:.2%}"
                f" | 笔数 {metrics.trade_count} | 强平 {engine.strategy.liquidations} 次"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  {strategy} 失败：{type(exc).__name__}: {exc}")
            traceback.print_exc()
            rows.append({"strategy": strategy, "error": f"{type(exc).__name__}: {exc}"})

    rows.sort(key=lambda r: r.get("sharpe", -99), reverse=True)
    print("\n" + "=" * 110)
    print(f"深证主板随机 50 只 · ST + 预警期过滤（基准 399001.SZ {bench_return:+.2%}）")
    print(
        f"{'排名':<4}{'策略':<18}{'基线':>10}{'仅ST':>10}{'ST+预警':>10}{'较仅ST':>10}"
        f"{'年化':>9}{'夏普':>7}{'回撤':>9}{'胜率':>8}{'笔数':>7}{'强平':>6}"
    )
    for i, r in enumerate(rows, 1):
        if "error" in r:
            print(f"{i:<4}{r['strategy']:<18}  失败：{r['error']}")
            continue
        print(
            f"{i:<4}{r['strategy']:<18}{r['baseline']:>10.2%}{r['prev']:>10.2%}"
            f"{r['total']:>10.2%}{r['total'] - r['prev']:>10.2%}{r['annual']:>9.2%}"
            f"{r['sharpe']:>7.2f}{r['mdd']:>9.2%}{r['win']:>8.2%}"
            f"{r['trades']:>7}{r['liquidations']:>6}"
        )
    _write_html(rows, bench_return, st_stocks)


def _write_html(rows: list[dict], bench_return: float, st_stocks: list[str]) -> None:
    trs = []
    for i, r in enumerate(rows, 1):
        if "error" in r:
            trs.append(
                f"<tr><td>{i}</td><td>{r['strategy']}</td>"
                f"<td colspan='9' style='text-align:left;color:#c0392b'>运行失败：{r['error']}</td></tr>"
            )
            continue
        delta = r["total"] - r["prev"]
        cls = ' class="top"' if i <= 3 else ""
        trs.append(
            f"<tr{cls}><td>{i}</td><td>{r['strategy']}</td>"
            f"<td>{r['baseline']:+.2%}</td><td>{r['prev']:+.2%}</td>"
            f"<td>{r['total']:+.2%}</td>"
            f"<td class='{'up' if delta >= 0 else 'down'}'>{delta:+.2%}</td>"
            f"<td>{r['annual']:.2%}</td><td>{r['sharpe']:.2f}</td>"
            f"<td>{r['mdd']:.2%}</td><td>{r['win']:.2%}</td>"
            f"<td>{r['trades']}</td><td>{r['liquidations']}</td></tr>"
        )
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" /><title>深证随机 50 只 · ST 预警过滤对比</title>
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
<h1>深证主板随机 50 只 · ST + 预警期过滤对比</h1>
<div class="sub">标的池 <code>configs/sz50_random_399001.txt</code>｜区间 2017-09-18 ~ 2026-12-10｜基准 深证成指 {bench_return:+.2%}<br />
过滤规则：公告提示「可能被实施风险警示」即进入预警期（默认 120 天），持仓次日开盘清仓、选股池剔除；正式 ST 与解除按公告日推进。</div>
<div class="card"><table><thead><tr><th>#</th><th>策略</th><th>基线</th><th>仅ST</th><th>ST+预警</th><th>较仅ST</th><th>年化</th><th>夏普</th><th>最大回撤</th><th>胜率</th><th>笔数</th><th>强平</th></tr></thead>
<tbody>{''.join(trs)}</tbody></table>
<div class="note">ST/预警状态由东方财富「风险提示」公告重建：实施/撤销风险警示按公告次日生效，「可能被实施」公告触发 120 天预警期（期间正式实施则无缝转 ST，撤销则提前结束）。<br />
抽样 50 只中有 {len(st_stocks)} 只出现过 ST 或预警。「较仅ST」为叠加预警期后相对仅 ST 过滤的变化；强平次数为触发清仓的交易日数。</div>
</div></body></html>"""
    REPORT.write_text(html, encoding="utf-8")
    print(f"\n对比报告已生成: {REPORT}")


if __name__ == "__main__":
    main()
