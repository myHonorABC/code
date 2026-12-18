"""行业龙头动态股票池 · 10 策略对比（20 / 50 / 100 / 200 只 × 5 套龙头定义）。

与 ``random_universe_compare.py`` 的 ``leader`` 模式相比，本脚本更贴近实盘：

- **行业分类用申万一级**（``data_industry/sw_members.csv``，31 个行业，全市场 5224 只），
  避免新浪行业把"其它行业/次新股"当行业、以及借壳后分类不更新的问题；
- **龙头的定义是综合打分**，不再只看总市值：行业内对
  「总市值 / 净利润 / ROE / 净利润增速」四个因子做百分位打分后加权，
  权重由 5 套方案给出（S1 市值主导 → S5 质量主导），每套方案抽一次，
  对应"每个规模选 5 次"；
- **龙头会被定期重新检测**：每年首个交易日（2017~2026）按当期可见数据
  （PIT 基本面 + 当日市值）重算各行业龙头，生成成分时间轴
  ``data_cache/leader_dyn_{size}_{idx}_membership.json``；
  调出龙头的持仓不强制清仓，但不再允许新开仓（与指数动态成分口径一致）；
- **行业尽量分散**：行业按容量均分配额，剩余名额继续轮转，凑满规模；
- 区间 2017-01-01 ~ 2026-12-10，统一成本与风控，10 个策略仅用默认参数，
  ``index_symbol`` 统一为沪深300（用于大盘过滤与基本面路径）。

分阶段执行::

    python scripts/leader_dynamic_compare.py --stage marketcap
    python scripts/leader_dynamic_compare.py --stage samples
    python scripts/leader_dynamic_compare.py --stage backtest --workers 8
    python scripts/leader_dynamic_compare.py --stage report
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import traceback
import urllib.parse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path

# 多进程回测时限制 BLAS 线程，避免每进程再开满线程导致内存耗尽
for _key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_key, "1")

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import BacktestConfig  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402
from quant_trader.leader.pool import (  # noqa: E402
    POOL_LISTED_BY,
    POOL_MIN_BARS,
    SCHEMES,
    SIZES,
    LeaderPoolSpec,
    build_pool,
    load_pool_data,
)

CACHE_DIR = ROOT / "data_cache"
CAP_FILE = CACHE_DIR / "stock_marketcap.json"
SW_MEMBERS = ROOT / "data_industry" / "sw_members.csv"
SAMPLE_FILE = CACHE_DIR / "leader_dynamic_samples.json"
RESULT_FILE = ROOT / "reports" / "行业龙头动态股票池多策略对比.json"
REPORT = ROOT / "reports" / "行业龙头动态股票池多策略对比.html"
RANDOM_RESULT = ROOT / "reports" / "随机股票池多策略对比.json"
#: 基准（沪深300）实际覆盖起始日，报告里用于标注
BENCH_FIRST = ""

START = date(2017, 1, 1)
END = date(2026, 12, 10)
ANCHOR = date(2016, 12, 30)
INDEX = "000300.SH"
INITIAL_CAPITAL = 1_000_000.0
SEED_BASE = 20261216
#: 龙头重检频率：annual=每年 / semi=每半年（1 月 + 7 月首个交易日）
DETECT = "annual"
#: 调出龙头是否强制清仓
FORCE_SELL = False
#: 自定义标签（写入样本/结果/报告文件名与成分时间轴文件名）
TAG = ""
#: 长周期模式：不限制上市年份、按检测日动态分配行业配额
LONG_HISTORY = False
#: 长周期模式下的最少历史交易日（约 1 年）
LONG_MIN_BARS = 250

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

# ---------------------------------------------------------------- 股票池与数据
def stage_marketcap() -> None:
    """雪球补齐缺失的总市值（一次一只，结果落盘）。"""

    from quant_trader.leader.pool import cached_symbols, load_marketcap, sw_map

    sector, _ = sw_map(SW_MEMBERS)
    caps = load_marketcap(CACHE_DIR)
    missing = [s for s in cached_symbols(CACHE_DIR) if s in sector and not caps.get(s)]
    if not missing:
        print("总市值已齐全，跳过")
        return
    from quant_trader.data.sources import XueQiuSource, to_xueqiu_symbol

    source = XueQiuSource()
    fetched: dict[str, float] = {}
    for i, symbol in enumerate(missing, 1):
        params = urllib.parse.urlencode(
            {"symbol": to_xueqiu_symbol(symbol), "extend": "detail"}
        )
        try:
            payload = source._request(f"{source.QUOTE_URL}?{params}")  # noqa: SLF001
            quote = (payload.get("data") or {}).get("quote") or {}
            value = float(quote.get("market_capital") or 0.0)
        except Exception as exc:  # noqa: BLE001
            print(f"  [{i}/{len(missing)}] {symbol} 失败：{type(exc).__name__}: {exc}")
            continue
        if value > 0:
            fetched[symbol] = value
        if i % 50 == 0 or i == len(missing):
            print(f"  [{i}/{len(missing)}] {symbol} 完成", flush=True)
    existing = json.loads(CAP_FILE.read_text(encoding="utf-8")) if CAP_FILE.exists() else {}
    existing.update(fetched)
    CAP_FILE.write_text(json.dumps(existing, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"市值补齐：新增 {len(fetched)} 只，累计 {len(existing)} 只 → {CAP_FILE}")


def stage_samples(detect: str = "annual", force: bool = False) -> dict:
    if SAMPLE_FILE.exists() and not force:
        payload = json.loads(SAMPLE_FILE.read_text(encoding="utf-8"))
        print(f"样本文件已存在：{SAMPLE_FILE}（--force 可重建）")
        return payload

    pool_data = load_pool_data(CACHE_DIR, log=print)
    samples: dict[str, list[dict]] = {}
    rebalance_days: list[str] = []
    for size in SIZES:
        entries: list[dict] = []
        for idx, (label, weights) in enumerate(SCHEMES, 1):
            spec = LeaderPoolSpec(
                size=size,
                scheme=idx,
                detect=detect,
                start=START,
                end=END,
                anchor=ANCHOR,
                seed=SEED_BASE,
                listed_by=None if LONG_HISTORY else POOL_LISTED_BY,
                min_bars=LONG_MIN_BARS if LONG_HISTORY else POOL_MIN_BARS,
                dynamic_slots=LONG_HISTORY,
            )
            result = build_pool(spec, root=ROOT, pool_data=pool_data)
            rebalance_days = result["rebalance_days"]
            union = sorted({s for members in result["members"].values() for s in members})
            entries.append(
                {
                    "size": size,
                    "sample": idx,
                    "scheme": label,
                    "weights": list(weights),
                    "membership": result["file"],
                    "union": union,
                    "industries": result["industries"],
                    "members": result["members"],
                    "churn": result["churn"],
                }
            )
            print(
                f"{size:>3}只 样本{idx} {label:<8s} 并集 {len(union):>3d} 只 | "
                f"行业 {result['industry_count']:>2d} 个 | "
                f"期末 {len(result['members'][result['end_period']]):>3d} 只 | "
                f"年均换出 {result['churn_avg']:.1f} 只（{result['churn_rate']:.1%}）"
            )
        samples[str(size)] = entries

    payload = {
        "meta": {
            "start": START.isoformat(),
            "end": END.isoformat(),
            "index": INDEX,
            "anchor": ANCHOR.isoformat(),
            "seed_base": SEED_BASE,
            "sizes": list(SIZES),
            "classification": "申万一级",
            "detect": detect,
            "schemes": [{"name": name, "weights": list(w)} for name, w in SCHEMES],
            "rebalance_days": rebalance_days,
        },
        "samples": samples,
    }
    SAMPLE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"样本与成分时间轴已生成：{SAMPLE_FILE}")
    return payload


# ---------------------------------------------------------------- 回测
def _config(
    union: list[str],
    strategy: str,
    params: dict,
    membership: str,
    force_sell: bool,
    start: date,
    end: date,
) -> BacktestConfig:
    # start/end 必须由任务显式传入：Windows 下多进程 spawn 后子进程的模块级
    # START/END 会回到默认值（2017 起点），否则长周期回测会悄悄退化为短区间。
    return BacktestConfig(
        start_date=start,
        end_date=end,
        initial_capital=INITIAL_CAPITAL,
        benchmark=INDEX,
        benchmarks=[INDEX],
        universe=list(union),
        membership_file=membership,
        membership_force_sell=force_sell,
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


def _run_task(task: tuple) -> dict:
    size, sample, strategy, params, union, membership, force_sell, start, end = task
    logging.getLogger("quant_trader").setLevel(logging.ERROR)
    started = time.perf_counter()
    try:
        config = _config(union, strategy, params, membership, force_sell, start, end)
        result = BacktestEngine(config, cache_read_only=True).run()
        metrics = compute_metrics(result.equity_curve, result.trades, INITIAL_CAPITAL)
        return {
            "size": size,
            "sample": sample,
            "strategy": strategy,
            "total": metrics.total_return,
            "annual": metrics.annual_return,
            "sharpe": metrics.sharpe,
            "mdd": metrics.max_drawdown,
            "win": metrics.win_rate,
            "trades": metrics.trade_count,
            "seconds": round(time.perf_counter() - started, 1),
        }
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return {
            "size": size,
            "sample": sample,
            "strategy": strategy,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _benchmark_return() -> float:
    """基准区间收益；指数数据覆盖不足时按实际可用区间计算（报告里会标注）。"""

    global BENCH_FIRST
    path = CACHE_DIR / "000300_SH_qfq_xueqiu.parquet"
    if not path.exists():
        return 0.0
    frame = pd.read_parquet(path)
    stamps = pd.to_datetime(frame["datetime"])
    mask = (stamps >= pd.Timestamp(START)) & (stamps <= pd.Timestamp(END))
    close = frame.loc[mask, "close"]
    if len(close):
        BENCH_FIRST = stamps[mask].iloc[0].date().isoformat()
        return float(close.iloc[-1] / close.iloc[0] - 1.0)
    return 0.0


def stage_backtest(
    workers: int,
    sizes: list[int],
    force: bool = False,
    max_tasks: int = 0,
    detect: str = "annual",
) -> None:
    payload = stage_samples(detect)
    entries = {int(size): payload["samples"][str(size)] for size in sizes}

    tasks: list[tuple] = []
    for size in sizes:
        for entry in entries[size]:
            for strategy, params in STRATEGIES:
                tasks.append(
                    (
                        size,
                        entry["sample"],
                        strategy,
                        params,
                        entry["union"],
                        str(ROOT / entry["membership"]),
                        FORCE_SELL,
                        START,
                        END,
                    )
                )

    if RESULT_FILE.exists() and not force:
        results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))["results"]
        done = {(r["size"], r["sample"], r["strategy"]) for r in results if "total" in r}
        tasks = [t for t in tasks if (t[0], t[1], t[2]) not in done]
        print(f"断点续跑：已完成 {len(done)} 组，剩余 {len(tasks)} 组")
    else:
        results = []

    if max_tasks > 0:
        tasks = tasks[:max_tasks]
        print(f"本批只跑 {len(tasks)} 组（--max-tasks）")

    print(f"开始回测：{len(tasks)} 组 | 并发 {workers} | 区间 {START} ~ {END}")
    started = time.perf_counter()
    finished = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_run_task, task): task for task in tasks}
        for future in as_completed(futures):
            row = future.result()
            results.append(row)
            finished += 1
            if "error" in row:
                print(
                    f"[{finished}/{len(tasks)}] {row['size']}只 样本{row['sample']} "
                    f"{row['strategy']} 失败：{row['error']}",
                    flush=True,
                )
            else:
                print(
                    f"[{finished}/{len(tasks)}] {row['size']}只 样本{row['sample']} "
                    f"{row['strategy']:<16s} 收益 {row['total']:+8.2%} "
                    f"夏普 {row['sharpe']:5.2f} 回撤 {row['mdd']:6.2%} "
                    f"笔数 {row['trades']:4d} | {row['seconds']:.0f}s",
                    flush=True,
                )
            if finished % 3 == 0 or finished == len(tasks):
                RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
                RESULT_FILE.write_text(
                    json.dumps(
                        {"meta": payload["meta"], "results": results},
                        ensure_ascii=False,
                        indent=1,
                    ),
                    encoding="utf-8",
                )
    elapsed = time.perf_counter() - started
    print(f"回测结束：{len(results)} 条，用时 {elapsed / 60:.1f} 分钟")

    results.sort(key=lambda r: (r["size"], r["sample"], r["strategy"]))
    RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
    RESULT_FILE.write_text(
        json.dumps({"meta": payload["meta"], "results": results}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    if max_tasks > 0:
        return
    _report(payload, results, sizes)


# ---------------------------------------------------------------- 报告
def _aggregate(results: list[dict], sizes: list[int]) -> dict:
    agg: dict[tuple[int, str], list[dict]] = {}
    for row in results:
        if "error" in row or row["size"] not in sizes:
            continue
        agg.setdefault((row["size"], row["strategy"]), []).append(row)
    out: dict[tuple[int, str], dict] = {}
    for key, rows in agg.items():
        totals = [r["total"] for r in rows]
        out[key] = {
            "samples": len(rows),
            "mean_total": sum(totals) / len(totals),
            "best": max(totals),
            "worst": min(totals),
            "mean_sharpe": sum(r["sharpe"] for r in rows) / len(rows),
            "mean_mdd": sum(r["mdd"] for r in rows) / len(rows),
            "mean_win": sum(r["win"] for r in rows) / len(rows),
            "mean_trades": sum(r["trades"] for r in rows) / len(rows),
            "positive": sum(1 for v in totals if v > 0),
            "totals": totals,
        }
    return out


def _random_baseline() -> dict[str, float]:
    if not RANDOM_RESULT.exists():
        return {}
    payload = json.loads(RANDOM_RESULT.read_text(encoding="utf-8"))
    bucket: dict[str, list[float]] = {}
    for row in payload.get("results", []):
        if "total" in row:
            bucket.setdefault(row["strategy"], []).append(row["total"])
    return {k: sum(v) / len(v) for k, v in bucket.items() if v}


def _report(payload: dict, results: list[dict], sizes: list[int]) -> None:
    summary = _aggregate(results, sizes)
    bench = _benchmark_return()
    bench_note = f"（基准自 {BENCH_FIRST} 起）" if BENCH_FIRST and BENCH_FIRST > START.isoformat() else ""
    data_notes: list[str] = []
    if START < date(2014, 6, 30):
        data_notes.append("2014 年之前无 PIT 年报数据，早期龙头打分退化为市值单因子（S1~S5 等价）")
    data_notes.append("行情缓存只含当前仍上市的股票，早期年份存在幸存者偏差，收益偏乐观")
    data_note = "<br />注：" + "；".join(data_notes) if data_notes else ""
    random_base = _random_baseline()
    strategies = [name for name, _ in STRATEGIES]
    schemes = [name for name, _ in SCHEMES]

    overall: list[tuple[str, float]] = []
    for strategy in strategies:
        values = [
            summary[(size, strategy)]["mean_total"]
            for size in sizes
            if (size, strategy) in summary
        ]
        overall.append((strategy, sum(values) / len(values) if values else float("-inf")))
    overall.sort(key=lambda kv: kv[1], reverse=True)
    rank = {name: i + 1 for i, (name, _) in enumerate(overall)}

    def _cell(value: float) -> str:
        color = "#0b7a3b" if value >= 0 else "#c0392b"
        return f"<td style='color:{color}'>{value:+.2%}</td>"

    summary_rows = []
    for strategy, avg in overall:
        cells = []
        sharpes, mdds = [], []
        for size in sizes:
            row = summary.get((size, strategy))
            if not row:
                cells.append("<td>—</td>")
                continue
            cells.append(_cell(row["mean_total"]))
            sharpes.append(row["mean_sharpe"])
            mdds.append(row["mean_mdd"])
        base = random_base.get(strategy)
        base_cell = f"<td>{base:+.2%}</td>" if base is not None else "<td>—</td>"
        summary_rows.append(
            f"<tr><td>{rank[strategy]}</td><td>{strategy}</td>{''.join(cells)}"
            f"<td><b>{avg:+.2%}</b></td>"
            f"<td>{sum(sharpes) / len(sharpes):.2f}</td>"
            f"<td>{sum(mdds) / len(mdds):.2%}</td>{base_cell}</tr>"
        )

    scheme_rows = []
    for idx, scheme in enumerate(schemes, 1):
        cells = []
        for size in sizes:
            values = [
                row["total"]
                for row in results
                if "total" in row and row["size"] == size and row["sample"] == idx
            ]
            cells.append(_cell(sum(values) / len(values)) if values else "<td>—</td>")
        scheme_rows.append(f"<tr><td>{scheme}</td>{''.join(cells)}</tr>")

    detail_tables = []
    for size in sizes:
        head = "".join(f"<th>{name}</th>" for name in schemes)
        rows = []
        ordered = sorted(
            strategies,
            key=lambda name: summary.get((size, name), {}).get("mean_total", -9),
            reverse=True,
        )
        for strategy in ordered:
            data = summary.get((size, strategy))
            if not data:
                rows.append(f"<tr><td>{strategy}</td><td colspan='11'>无有效结果</td></tr>")
                continue
            cells = "".join(_cell(value) for value in data["totals"])
            rows.append(
                f"<tr><td>{strategy}</td>{cells}"
                f"<td><b>{data['mean_total']:+.2%}</b></td>"
                f"<td>{data['mean_sharpe']:.2f}</td>"
                f"<td>{data['mean_mdd']:.2%}</td>"
                f"<td>{data['mean_win']:.2%}</td>"
                f"<td>{data['mean_trades']:.0f}</td>"
                f"<td>{data['positive']}/{data['samples']}</td></tr>"
            )
        detail_tables.append(
            f"<h2>{size} 只股票池</h2><div class='card'><table><thead><tr><th>策略</th>{head}"
            f"<th>均值</th><th>夏普</th><th>回撤</th><th>胜率</th><th>笔数</th>"
            f"<th>正收益</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        )

    churn_rows = []
    for size in sizes:
        for entry in payload["samples"][str(size)]:
            churn = entry["churn"]
            removed = sum(len(item["removed"]) for item in churn)
            periods = max(len(churn), 1)
            avg_pool = sum(len(v) for v in entry["members"].values()) / len(entry["members"])
            churn_rows.append(
                f"<tr><td>{size}</td><td>{entry['scheme']}</td>"
                f"<td>{len(entry['industries'])}</td><td>{len(entry['union'])}</td>"
                f"<td>{avg_pool:.1f}</td><td>{removed / periods:.1f}</td>"
                f"<td>{removed / periods / max(avg_pool, 1):.1%}</td></tr>"
            )

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<title>行业龙头动态股票池 · 10 策略对比</title>
<style>
 body{{margin:0;padding:32px 28px 48px;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f7f8fa;color:#202124}}
 h1{{font-size:22px;margin:0 0 6px}} h2{{font-size:17px;margin:26px 0 10px}}
 .sub{{color:#5f6368;font-size:13px;margin-bottom:18px;line-height:1.8}}
 .card{{background:#fff;border:1px solid #e6e8eb;border-radius:10px;padding:16px 18px;margin-bottom:14px;overflow-x:auto}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 th,td{{padding:8px 10px;text-align:right;border-bottom:1px solid #f0f1f3;white-space:nowrap}}
 th{{color:#5f6368;background:#fafbfc;font-weight:600}}
 th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){{text-align:left}}
 .note{{font-size:12.5px;color:#5f6368;line-height:1.9;margin-top:10px}}
 code{{background:#f1f3f5;padding:1px 4px;border-radius:3px;font-size:12px}}
</style></head><body>
<h1>行业龙头动态股票池 · 10 策略对比</h1>
<div class="sub">区间 {START} ~ {END}｜基准 沪深300 买入持有 {bench:+.2%}{bench_note}｜初始资金 {INITIAL_CAPITAL:,.0f}｜统一成本与风控<br />
行业分类：申万一级（31 个）；龙头定义：行业内对「总市值 / 净利润 / ROE / 净利润增速」做百分位打分后加权，
S1 市值主导 → S5 质量主导；<br />
{'每年' if payload['meta']['detect'] == 'annual' else '每半年'}首个交易日按当期可见数据（历史每日总市值 + PIT 年报基本面）重新检测龙头，
共 {len(payload['meta']['rebalance_days'])} 次；调出龙头的持仓不强制清仓，但禁止新开仓（与指数动态成分同口径）。{data_note}</div>
<div class="card"><table><thead><tr><th>#</th><th>策略</th>
{''.join(f'<th>{size} 只</th>' for size in sizes)}<th>四档平均</th><th>平均夏普</th><th>平均回撤</th><th>随机池均值</th></tr></thead>
<tbody>{''.join(summary_rows)}</tbody></table>
<div class="note">单元格为各规模下 5 套龙头定义的平均总收益；"随机池均值"取自同区间同成本的随机股票池对比结果，用于衡量"选龙头"是否真的加分。</div>
</div>

<h2>龙头定义敏感性（10 策略平均收益）</h2>
<div class="card"><table><thead><tr><th>龙头定义</th>
{''.join(f'<th>{size} 只</th>' for size in sizes)}</tr></thead>
<tbody>{''.join(scheme_rows)}</tbody></table>
<div class="note">权重越偏市值，越接近传统"大市值龙头"；越偏质量，越接近"高 ROE / 高增长龙头"。</div>
</div>
{''.join(detail_tables)}

<h2>龙头更替统计（每年重新检测的结果）</h2>
<div class="card"><table><thead><tr><th>规模</th><th>龙头定义</th><th>覆盖行业</th><th>并集只数</th>
<th>平均在册</th><th>年均换出只数</th><th>年均换出比例</th></tr></thead>
<tbody>{''.join(churn_rows)}</tbody></table>
<div class="note">"年均换出比例" = 每年被新龙头替换掉的只数 / 在册只数，可直接回答"行业龙头到底换得多不多"。</div>
</div>
<div class="note">股票池来自本地已缓存日线的 A 股（剔除指数、ETF、B 股、ST/退市），要求 2023-06 前上市且 2026-09 后仍有行情，共覆盖 31 个申万一级行业；<br />
10 个策略全部使用代码默认参数，未针对龙头池调参；单票仓位上限 30%，无个股止损止盈，回撤熔断关闭。</div>
</body></html>"""
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(html, encoding="utf-8")
    print(f"报告已生成：{REPORT}")

    print("\n" + "=" * 96)
    header = "".join(f"{size:>10}" for size in sizes)
    print(f"{'策略':<18}{header}{'四档平均':>10}{'随机池':>10}{'夏普':>8}")
    for strategy, avg in overall:
        cells = []
        for size in sizes:
            row = summary.get((size, strategy))
            cells.append(f"{row['mean_total']:>9.2%}" if row else f"{'—':>10}")
        sharpes = [
            summary[(size, strategy)]["mean_sharpe"]
            for size in sizes
            if (size, strategy) in summary
        ]
        base = random_base.get(strategy, float("nan"))
        print(
            f"{strategy:<18}{''.join(cells)}{avg:>10.2%}{base:>10.2%}"
            f"{(sum(sharpes) / len(sharpes) if sharpes else 0.0):>8.2f}"
        )


def stage_report(detect: str = "annual") -> None:
    if not RESULT_FILE.exists():
        raise FileNotFoundError(f"未找到回测结果：{RESULT_FILE}")
    results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))["results"]
    payload = stage_samples(detect)
    sizes = [size for size in SIZES if any(r["size"] == size for r in results)]
    _report(payload, results, sizes)


def main() -> None:
    global DETECT, FORCE_SELL, SAMPLE_FILE, RESULT_FILE, REPORT
    global START, END, ANCHOR, TAG, LONG_HISTORY

    parser = argparse.ArgumentParser(description="行业龙头动态股票池 · 10 策略对比")
    parser.add_argument(
        "--stage",
        choices=["marketcap", "samples", "backtest", "report", "all"],
        default="all",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--max-tasks", type=int, default=0, help="单批最多回测组数，0 表示不限")
    parser.add_argument("--sizes", default="20,50,100,200")
    parser.add_argument(
        "--detect", choices=["annual", "semi"], default="annual", help="龙头重检频率"
    )
    parser.add_argument(
        "--force-sell", action="store_true", help="调出龙头次日强制清仓"
    )
    parser.add_argument("--start", default="", help="回测开始日期，如 2000-01-01")
    parser.add_argument("--end", default="", help="回测结束日期，如 2026-12-10")
    parser.add_argument("--anchor", default="", help="首个龙头检测日（默认开始日前一天）")
    parser.add_argument("--tag", default="", help="输出标签，如 2000（文件名后缀）")
    parser.add_argument(
        "--long-history",
        action="store_true",
        help="长周期模式：不限上市年份、按检测日动态分配行业配额、上市满 1 年即可参选",
    )
    args = parser.parse_args()

    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    invalid = [size for size in sizes if size not in SIZES]
    if invalid:
        raise ValueError(f"不支持的规模 {invalid}，可选 {list(SIZES)}")

    DETECT = args.detect
    FORCE_SELL = bool(args.force_sell)
    TAG = args.tag.strip()
    LONG_HISTORY = bool(args.long_history)
    if args.start:
        START = date.fromisoformat(args.start)
    if args.end:
        END = date.fromisoformat(args.end)
    if args.anchor:
        ANCHOR = date.fromisoformat(args.anchor)
    suffix = ""
    if args.detect == "semi":
        suffix += "_semi"
    if args.force_sell:
        suffix += "_fs"
    if TAG:
        suffix += f"_{TAG}"
    if suffix:
        SAMPLE_FILE = CACHE_DIR / f"leader_dynamic_samples{suffix}.json"
        RESULT_FILE = ROOT / "reports" / f"行业龙头动态股票池多策略对比{suffix}.json"
        REPORT = ROOT / "reports" / f"行业龙头动态股票池多策略对比{suffix}.html"

    if args.stage in {"marketcap", "all"}:
        stage_marketcap()
    if args.stage in {"samples", "all"}:
        stage_samples(DETECT, force=args.force)
    if args.stage in {"backtest", "all"}:
        stage_backtest(
            args.workers,
            sizes,
            force=args.force,
            max_tasks=args.max_tasks,
            detect=DETECT,
        )
    if args.stage == "report":
        stage_report(DETECT)


if __name__ == "__main__":
    main()
