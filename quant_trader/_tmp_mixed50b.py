"""临时脚本：全市场重选 50 只行业分散个股（不限本地缓存），并跑全部策略对比。"""

from __future__ import annotations

import csv
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

UNIVERSE_FILE = ROOT / "configs" / "mixed50b_universe.txt"
OLD_FILE = ROOT / "configs" / "mixed50_universe.txt"

START = date(2017, 9, 18)
END = date(2026, 12, 10)

CASES = [
    ("dual_ma", "双均线", "configs/dual_ma.yaml"),
    ("momentum", "动量轮动", "configs/momentum.yaml"),
    ("mean_reversion", "均值回归", "configs/mean_reversion.yaml"),
    ("stock_trend", "个股趋势突破", "configs/stock_trend.yaml"),
    ("multi_factor", "多因子指数增强", "configs/multi_factor.yaml"),
    ("value_rsrs", "价值 RSRS", "configs/value_rsrs.yaml"),
    ("white_horse", "白马攻防", "configs/white_horse.yaml"),
    ("graham_growth", "格雷厄姆成长股", "configs/graham_growth.yaml"),
    ("livermore", "利弗莫尔突破", "configs/livermore.yaml"),
]


def suffix(code: str) -> str:
    if code.startswith("6"):
        return ".SH"
    if code.startswith(("4", "8", "92")):
        return ".BJ"
    return ".SZ"


def build_universe() -> list[str]:
    """按申万一级行业 + 市值代理（PB×净资产）分散选股，排除上一批 50 只。"""

    old = {line.strip() for line in OLD_FILE.read_text(encoding="utf-8").splitlines() if line.strip()}
    snap = sorted((ROOT / "data_fundamentals_pit").glob("fundamentals_*.csv"))[-1]
    fund = pd.read_csv(snap, dtype={"code": str})
    fund["code"] = fund["code"].str.zfill(6)
    fund = fund[(fund["net_profit"] > 0) & (fund["roa"] > 0) & (fund["pb_ratio"] > 0)]
    fund["mcap"] = fund["pb_ratio"] * fund["net_profit"] / (fund["roa"] / 100.0)
    cap = dict(zip(fund["code"], fund["mcap"]))

    by_industry: dict[str, list[tuple[float, str, str]]] = defaultdict(list)
    with (ROOT / "data_industry" / "sw_members.csv").open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            code = row["code"].zfill(6)
            name = row["name"]
            if code.startswith(("4", "8", "92")):
                continue
            if "ST" in name.upper() or "退" in name:
                continue
            symbol = f"{code}{suffix(code)}"
            if symbol in old or code not in cap:
                continue
            by_industry[row["industry_name"]].append((cap[code], symbol, name))

    picked: list[tuple[str, str, str]] = []
    leftovers: list[tuple[float, str, str, str]] = []
    for industry in sorted(by_industry):
        items = sorted(by_industry[industry], reverse=True)
        for item in items[:2]:
            picked.append((industry, item[1], item[2]))
        for item in items[2:]:
            leftovers.append((item[0], item[1], item[2], industry))

    if len(picked) < 50:
        for _, symbol, name, industry in sorted(leftovers, reverse=True)[: 50 - len(picked)]:
            picked.append((industry, symbol, name))

    picked = picked[:50]
    picked.sort(key=lambda item: (item[0], item[1]))
    UNIVERSE_FILE.write_text("\n".join(s for _, s, _ in picked) + "\n", encoding="utf-8")
    print(f"[universe] {len(picked)} 只 / {len({p[0] for p in picked})} 个行业（快照 {snap.name}）", flush=True)
    for industry, symbol, name in picked:
        print(f"  {industry:<6} {symbol} {name}", flush=True)
    return [s for _, s, _ in picked]


def run_one(case: tuple[str, str, str]) -> dict:
    from quant_trader.analysis.metrics import compute_metrics
    from quant_trader.config import load_config
    from quant_trader.data.trade_calendar import TradeCalendar
    from quant_trader.engine.engine import BacktestEngine

    name, label, path = case
    symbols = [s for s in UNIVERSE_FILE.read_text(encoding="utf-8").splitlines() if s.strip()]
    cfg = load_config(ROOT / path).model_copy(
        update={"universe": symbols, "start_date": START, "end_date": END}
    )
    engine = BacktestEngine(cfg, calendar=TradeCalendar(cfg.data.cache_dir))
    result = engine.run()
    m = compute_metrics(result.equity_curve, result.trades, cfg.initial_capital)
    bench = (
        float(result.benchmark.iloc[-1] - 1.0)
        if result.benchmark is not None and not result.benchmark.empty
        else float("nan")
    )
    row = {
        "name": name,
        "label": label,
        "total_return": m.total_return,
        "annual_return": m.annual_return,
        "sharpe": m.sharpe,
        "max_drawdown": m.max_drawdown,
        "win_rate": m.win_rate,
        "trades": m.trade_count,
        "bench": bench,
    }
    print(
        f"[done] {label:<8} | 收益 {row['total_return']:+.2%} 年化 {row['annual_return']:.2%} "
        f"夏普 {row['sharpe']:.2f} 回撤 {row['max_drawdown']:.2%} 胜率 {row['win_rate']:.2%} "
        f"笔数 {row['trades']}",
        flush=True,
    )
    return row


def build_html(rows: list[dict], symbols: list[str]) -> str:
    rows = sorted(rows, key=lambda r: r["sharpe"], reverse=True)
    body = []
    for rank, row in enumerate(rows, 1):
        cls = ' class="top"' if rank <= 3 else ""
        body.append(
            f"<tr{cls}><td>{rank}</td><td>{row['label']}</td><td>{row['total_return']:+.2%}</td>"
            f"<td>{row['annual_return']:.2%}</td><td>{row['sharpe']:.2f}</td>"
            f"<td>{row['max_drawdown']:.2%}</td><td>{row['win_rate']:.2%}</td>"
            f"<td>{row['trades']}</td><td>{row['total_return'] - row['bench']:+.2%}</td></tr>"
        )
    bench = rows[0]["bench"] if rows else float("nan")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" /><title>全市场重选 50 只 · 全策略对比</title>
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
<h1>全市场重选 50 只行业分散个股 · 全策略对比</h1>
<div class="sub">标的池 <code>configs/mixed50b_universe.txt</code>（{len(symbols)} 只，覆盖申万一级行业，每行业至多 2 只，按市值代理排序，已排除上一批 50 只）<br />
区间 2017-09-18 ~ 2026-12-10｜统一成本与风控｜基准 沪深300（买入持有 {bench:+.2%}）｜按夏普排序，绿色为前三。</div>
<div class="card"><table><thead><tr><th>#</th><th>策略</th><th>总收益</th><th>年化</th><th>夏普</th><th>最大回撤</th><th>胜率</th><th>笔数</th><th>超额</th></tr></thead>
<tbody>{''.join(body)}</tbody></table>
<div class="note">生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}。各策略使用默认参数，未针对该池调优；行业轮动基于 ETF 未纳入；为当前存续股票，仍存在幸存者偏差。</div>
</div></body></html>"""


def main() -> None:
    symbols = build_universe()

    # 先单线程跑一个策略，顺带把缺失行情下载进缓存，避免并行写缓存竞争
    print("[warmup] 双均线（同时补齐行情缓存）…", flush=True)
    warm = run_one(CASES[0])
    rows = [warm]
    rest = CASES[1:]

    print(f"[parallel] 其余 {len(rest)} 个策略（3 进程）…", flush=True)
    with ProcessPoolExecutor(max_workers=3) as pool:
        rows.extend(pool.map(run_one, rest))

    out = ROOT / "reports" / "混合50B全策略对比.html"
    out.write_text(build_html(rows, symbols), encoding="utf-8")
    print(f"[saved] {out}", flush=True)


if __name__ == "__main__":
    main()
