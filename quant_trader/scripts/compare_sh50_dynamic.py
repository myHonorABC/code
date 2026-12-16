"""上证 50（000016）历史成分动态回测 · 全策略对比。

- 成分时间轴：``data_cache/sh50_membership.json``，由 baostock
  ``query_sz50_stocks(date=...)`` 按上证50 公告调样生效日（每年 6 月、12 月
  第二个星期五之后的交易日）拉取真实历史名单，每期 50 只；
- 规则：成分调出后不清仓，持仓继续按策略原有逻辑卖出；调出股票不再进入选股池，
  新开仓只允许当日成分股；调入股票从生效日起进入选股池；
- 区间 2017-09-18 ~ 2026-12-10，统一成本与风控；
- 各策略仅使用自身代码默认参数，仅指定指数代码。

注意：真实历史成分包含已调出、部分已退市的股票，行情缺失的标的会被引擎跳过，
其影响体现在报告中。

分阶段执行::

    python scripts/compare_sh50_dynamic.py --stage membership   # 拉取真实成分
    python scripts/compare_sh50_dynamic.py --stage data         # 补下载并集行情
    python scripts/compare_sh50_dynamic.py --stage backtest
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from datetime import date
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

START = date(2017, 9, 18)
END = date(2026, 12, 10)
INDEX = "000016.SH"
UNIVERSE_FILE = ROOT / "configs" / "universe_000016.txt"
MEMBERSHIP_FILE = ROOT / "data_cache" / "sh50_membership.json"
REPORT = ROOT / "reports" / "上证50动态成分全策略对比.html"

#: 上证50 调样生效日（6 月/12 月第二个星期五之后的第一个交易日）
REBALANCE_DATES: list[str] = [
    "2017-09-18",
    "2017-12-11",
    "2018-06-11",
    "2018-12-17",
    "2019-06-17",
    "2019-12-16",
    "2020-06-15",
    "2020-12-14",
    "2021-06-15",
    "2021-12-13",
    "2022-06-13",
    "2022-12-12",
    "2023-06-12",
    "2023-12-11",
    "2024-06-17",
    "2024-12-16",
    "2025-06-16",
    "2025-12-15",
    "2026-06-15",
    "2026-12-14",
]

# 各策略仅使用自身代码默认参数，仅指定指数代码
STRATEGIES: list[tuple[str, dict]] = [
    ("dual_ma", {"index_symbol": INDEX}),
    ("momentum", {"index_symbol": INDEX}),
    ("mean_reversion", {"index_symbol": INDEX}),
    ("stock_trend", {"index_symbol": INDEX}),
    ("livermore", {"index_symbol": INDEX}),
    ("white_horse", {"index_symbol": INDEX}),
    ("multi_factor", {"index_symbol": INDEX}),
    ("graham_growth", {"index_symbol": INDEX}),
    ("value_rsrs", {"index_symbol": INDEX}),
    ("industry_rotation", {"index_symbol": INDEX}),
]


def universe_symbols() -> list[str]:
    return [
        line.strip()
        for line in UNIVERSE_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith(INDEX)
    ]


def all_symbols() -> list[str]:
    """回测所需标的：有成分时间轴时取并集，否则退回当前成分。"""

    if MEMBERSHIP_FILE.exists():
        return IndexMembership.from_file(MEMBERSHIP_FILE).union()
    return universe_symbols()


def stage_data() -> None:
    symbols = [INDEX, *all_symbols()]
    source = XueQiuSource()
    cache = DataCache(str(ROOT / "data_cache"))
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


def _fetch_members(day: str, retries: int = 3) -> list[str]:
    """从 baostock 拉取该日期生效的上证50 成分（真实历史名单）。"""

    import baostock as bs

    last: Exception | None = None
    for _ in range(retries):
        rs = bs.query_sz50_stocks(date=day)
        if rs.error_code != "0":
            last = RuntimeError(f"{day} 查询失败：{rs.error_msg}")
            continue
        codes: list[str] = []
        while rs.next():
            # baostock 返回 sh.600000，转换为项目统一写法 600000.SH
            market, _, code = str(rs.get_row_data()[1]).partition(".")
            codes.append(f"{code}.{market.upper()}")
        if len(codes) == 50:
            return sorted(codes)
        last = RuntimeError(f"{day} 返回 {len(codes)} 只成分（应为 50 只）")
    raise RuntimeError(str(last))


def stage_membership() -> None:
    import baostock as bs

    login = bs.login()
    if login.error_code != "0":
        raise RuntimeError(f"baostock 登录失败：{login.error_msg}")
    raw: dict[str, list[str]] = {}
    prev: set[str] | None = None
    try:
        for day in REBALANCE_DATES:
            members = _fetch_members(day)
            raw[day] = members
            if prev is None:
                print(f"{day}：{len(members)} 只")
            else:
                current = set(members)
                print(
                    f"{day}：{len(members)} 只"
                    f"（调入 {len(current - prev)}，调出 {len(prev - current)}）"
                )
            prev = set(members)
    finally:
        bs.logout()

    MEMBERSHIP_FILE.parent.mkdir(parents=True, exist_ok=True)
    MEMBERSHIP_FILE.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    union = sorted(set().union(*raw.values()))
    print(f"成分时间轴已生成：{MEMBERSHIP_FILE}")
    print(f"历史并集标的：{len(union)} 只（当前成分 {len(universe_symbols())} 只）")
    missing = [s for s in union if s not in set(universe_symbols())]
    print(f"已调出/非当前成分：{len(missing)} 只，需通过 --stage data 补齐行情")


def _config(strategy: str, params: dict) -> BacktestConfig:
    return BacktestConfig(
        start_date=START,
        end_date=END,
        initial_capital=1_000_000.0,
        benchmark=INDEX,
        benchmarks=[INDEX],
        universe=IndexMembership.from_file(MEMBERSHIP_FILE).union(),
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
    print("\n" + "=" * 100)
    print(f"上证50 动态成分（基准 000016.SH 买入持有 {bench_return:+.2%}）")
    print(
        f"{'排名':<4}{'策略':<18}{'总收益':>10}{'年化':>9}{'夏普':>7}"
        f"{'回撤':>9}{'胜率':>8}{'笔数':>7}{'保留持仓日':>10}"
    )
    for i, r in enumerate(rows, 1):
        if "error" in r:
            print(f"{i:<4}{r['strategy']:<18}  失败：{r['error']}")
            continue
        print(
            f"{i:<4}{r['strategy']:<18}{r['total']:>10.2%}{r['annual']:>9.2%}"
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
        trs.append(
            f"<tr{cls}><td>{i}</td><td>{r['strategy']}</td>"
            f"<td>{r['total']:+.2%}</td><td>{r['annual']:.2%}</td>"
            f"<td>{r['sharpe']:.2f}</td><td>{r['mdd']:.2%}</td>"
            f"<td>{r['win']:.2%}</td><td>{r['trades']}</td>"
            f"<td>{r['leftover']}</td></tr>"
        )
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" /><title>上证50 动态成分 · 全策略对比</title>
<style>
 body{{margin:0;padding:32px 28px 48px;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f7f8fa;color:#202124}}
 h1{{font-size:22px;margin:0 0 6px}} .sub{{color:#5f6368;font-size:13px;margin-bottom:20px;line-height:1.8}}
 .card{{background:#fff;border:1px solid #e6e8eb;border-radius:10px;padding:18px 20px;margin-bottom:16px}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 th,td{{padding:9px 10px;text-align:right;border-bottom:1px solid #f0f1f3}}
 th{{color:#5f6368;background:#fafbfc;font-weight:600}} th:nth-child(-n+2),td:nth-child(-n+2){{text-align:left}}
 tr.top{{background:#eef8f0}} tr.top td{{font-weight:600;color:#0b7a3b}}
 .note{{font-size:12.5px;color:#5f6368;line-height:1.9;margin-top:12px}}
 code{{background:#f1f3f5;padding:1px 4px;border-radius:3px;font-size:12px}}
</style></head><body>
<h1>上证50（000016）动态成分 · 全策略对比</h1>
<div class="sub">区间 {START} ~ {END}｜基准 上证50 买入持有 {bench_return:+.2%}｜统一成本与风控｜全部策略使用代码默认参数<br />
成分按公告调样日切换：调出股票不再进入选股池、已持仓不清仓（按策略原逻辑卖出），调入当日进入选股池；缺失期次按"无调整"处理。</div>
<div class="card"><table><thead><tr><th>#</th><th>策略</th><th>总收益</th><th>年化</th><th>夏普</th><th>最大回撤</th><th>胜率</th><th>笔数</th><th>调出后保留(持仓日)</th></tr></thead>
<tbody>{''.join(trs)}</tbody></table>
<div class="note">期别按上证50 公告调样生效日（每年 6 月、12 月第二个星期五之后的交易日）划分，成分名单由 baostock <code>query_sz50_stocks</code> 按日期拉取，每期 50 只真实历史成分。<br />
历史并集中已调出、行情缺失的标的会被引擎跳过，期间不参与交易；本轮未叠加 ST 过滤。</div>
</div></body></html>"""
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(html, encoding="utf-8")
    print(f"\n对比报告已生成: {REPORT}")


def main() -> None:
    parser = argparse.ArgumentParser(description="上证50 动态成分全策略对比")
    parser.add_argument(
        "--stage",
        choices=["data", "membership", "backtest", "all"],
        default="all",
    )
    args = parser.parse_args()
    if args.stage in {"membership", "all"}:
        stage_membership()
    if args.stage in {"data", "all"}:
        stage_data()
    if args.stage in {"backtest", "all"}:
        stage_backtest()


if __name__ == "__main__":
    main()
