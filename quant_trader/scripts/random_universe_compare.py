"""多策略对比：20 / 50 / 100 / 200 只，各抽 5 次，跑 10 个策略。

两种选股模式（``--mode``）：

- ``random``：全池行业分层随机抽样，代表"随便选股"；
- ``leader``：各行业按总市值排序，从行业前列中轮转抽取，代表"选行业龙头"。

规则：

- 股票池：``data_cache`` 中已有前复权日线的 A 股，剔除指数、ETF、ST/退市，
  并要求 2020 年底前上市、2026-09 后仍有行情（保证样本期内可交易）；
- 行业分散：行业轮转抽样——每轮从每个行业各取 1 只，直到凑满规模；
- 每个规模独立抽 5 次（固定随机种子，可复现）；
- 区间 2017-01-01 ~ 2026-12-10，统一成本与风控，10 个策略仅用默认参数，
  ``index_symbol`` 统一设为沪深300（用于大盘过滤与基本面路径）。

分阶段执行::

    python scripts/random_universe_compare.py --stage industry        # 拉取行业/市值
    python scripts/random_universe_compare.py --mode leader --stage samples
    python scripts/random_universe_compare.py --mode leader --stage backtest
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import random
import re
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import BacktestConfig  # noqa: E402
from quant_trader.data.fundamentals import FundamentalStore, bare_code  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402
from quant_trader.strategy.base import is_index_symbol  # noqa: E402

CACHE_DIR = ROOT / "data_cache"
INDUSTRY_FILE = CACHE_DIR / "stock_industry.json"

#: 两种选股模式的产物路径与标题
MODE_FILES = {
    "random": {
        "samples": CACHE_DIR / "random_universe_samples.json",
        "result": ROOT / "reports" / "随机股票池多策略对比.json",
        "report": ROOT / "reports" / "随机股票池多策略对比.html",
        "title": "随机股票池",
        "start": date(2017, 1, 1),
    },
    "leader": {
        "samples": CACHE_DIR / "leader_universe_samples.json",
        "result": ROOT / "reports" / "行业龙头股票池多策略对比.json",
        "report": ROOT / "reports" / "行业龙头股票池多策略对比.html",
        "title": "行业龙头股票池",
        "start": date(2017, 1, 1),
    },
    # 每年初按 PIT 基本面还原市值、重新排序取龙头（2017 年初数据覆盖不足，从 2018 年起）
    "leader_pit": {
        "samples": CACHE_DIR / "leader_pit_samples.json",
        "result": ROOT / "reports" / "行业龙头PIT股票池多策略对比.json",
        "report": ROOT / "reports" / "行业龙头PIT股票池多策略对比.html",
        "title": "行业龙头（每年初市值重排）",
        "start": date(2018, 1, 1),
    },
}
MEMBER_DIR = CACHE_DIR / "leader_pit_membership"
MODE = "random"
SAMPLE_FILE = MODE_FILES[MODE]["samples"]
RESULT_FILE = MODE_FILES[MODE]["result"]
REPORT = MODE_FILES[MODE]["report"]
MODE_TITLE = MODE_FILES[MODE]["title"]

START = date(2017, 1, 1)
END = date(2026, 12, 10)
INDEX = "000300.SH"
INITIAL_CAPITAL = 1_000_000.0
SIZES = (20, 50, 100, 200)
SAMPLES_PER_SIZE = 5
SEED_BASE = 20261216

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

_NAME_RE = re.compile(r"^(\d{6})_(SH|SZ|BJ)_qfq_xueqiu\.parquet$")


# ---------------------------------------------------------------- 股票池与行业
def _is_common_stock(symbol: str) -> bool:
    """是否为可交易的 A 股个股（排除指数、ETF、基金等）。"""

    code, _, market = symbol.partition(".")
    if is_index_symbol(symbol):
        return False
    if market == "SH":
        return code.startswith(("60", "68"))
    if market == "SZ":
        return code.startswith(("00", "30"))
    if market == "BJ":
        return code.startswith(("43", "83", "87", "88", "92"))
    return False


def stage_industry(force: bool = False) -> dict:
    """用新浪行业板块拉取个股行业分类与总市值，落盘缓存。"""

    if INDUSTRY_FILE.exists() and not force:
        data = json.loads(INDUSTRY_FILE.read_text(encoding="utf-8"))
        if all("mktcap" in meta for meta in list(data.values())[:50]):
            print(f"行业映射已存在：{INDUSTRY_FILE}（{len(data)} 只，跳过拉取）")
            return data
        print("行业映射缺少总市值字段，重新拉取", flush=True)

    import akshare as ak

    sectors = ak.stock_sector_spot(indicator="新浪行业")
    mapping: dict[str, dict] = {}
    for _, row in sectors.iterrows():
        label = str(row["label"])
        industry = str(row["板块"])
        detail = ak.stock_sector_detail(sector=label)
        for _, item in detail.iterrows():
            raw = str(item.get("symbol") or "").lower()
            code = str(item.get("code") or raw[-6:]).zfill(6)
            if raw.startswith("sh"):
                market = "SH"
            elif raw.startswith("bj"):
                market = "BJ"
            else:
                market = "SZ"
            symbol = f"{code}.{market}"
            try:
                mktcap = float(item.get("mktcap") or 0.0)
            except (TypeError, ValueError):
                mktcap = 0.0
            mapping[symbol] = {
                "name": str(item.get("name") or ""),
                "industry": industry,
                "mktcap": mktcap,
            }
        print(f"  {industry}：{len(detail)} 只", flush=True)

    INDUSTRY_FILE.write_text(
        json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"行业映射已生成：{INDUSTRY_FILE}（{len(mapping)} 只，{len(sectors)} 个行业）")
    return mapping


def _price_span(path: Path) -> tuple[date, date, int] | None:
    try:
        frame = pd.read_parquet(path, columns=["datetime"])
    except Exception:  # noqa: BLE001 - 损坏缓存跳过
        return None
    if frame.empty:
        return None
    stamps = pd.to_datetime(frame["datetime"])
    return stamps.min().date(), stamps.max().date(), len(stamps)


def _pool_by_industry(industry_map: dict) -> dict[str, list[str]]:
    """按行业归集可用股票池，并打印过滤统计。"""

    by_industry: dict[str, list[str]] = {}
    no_industry = 0
    st_skipped = 0
    weak = 0
    total = 0
    for path in sorted(CACHE_DIR.glob("*_qfq_xueqiu.parquet")):
        match = _NAME_RE.match(path.name)
        if match is None:
            continue
        symbol = f"{match.group(1)}.{match.group(2)}"
        if not _is_common_stock(symbol):
            continue
        total += 1
        meta = industry_map.get(symbol)
        if meta is None:
            no_industry += 1
            continue
        name = meta["name"]
        if "ST" in name.upper() or "退" in name:
            st_skipped += 1
            continue
        span = _price_span(path)
        if span is None:
            weak += 1
            continue
        first, last, rows = span
        if first > date(2020, 12, 31) or last < date(2026, 9, 1) or rows < 1200:
            weak += 1
            continue
        by_industry.setdefault(meta["industry"], []).append(symbol)

    print(
        f"个股池：候选 {total} 只 | 无行业分类 {no_industry} 只 | ST/退市 {st_skipped} 只 | "
        f"上市过晚或行情不足 {weak} 只 | 最终 {sum(len(v) for v in by_industry.values())} 只，"
        f"{len(by_industry)} 个行业"
    )
    return by_industry


# ---------------------------------------------------------------- 抽样
def _stratified_sample(
    by_industry: dict[str, list[str]], size: int, seed: int
) -> list[str]:
    """行业分层轮转抽样：每轮从各行业各取 1 只，保证行业尽量分散。"""

    rng = random.Random(seed)
    buckets = {industry: members[:] for industry, members in by_industry.items()}
    for members in buckets.values():
        rng.shuffle(members)
    order = sorted(buckets)
    rng.shuffle(order)

    picked: list[str] = []
    while len(picked) < size:
        advanced = False
        for industry in order:
            bucket = buckets[industry]
            if not bucket:
                continue
            picked.append(bucket.pop())
            advanced = True
            if len(picked) >= size:
                break
        if not advanced:
            break
    return sorted(picked)


def _industry_rank_maps(
    by_industry: dict[str, list[str]], industry_map: dict
) -> dict[str, int]:
    """行业内按总市值从大到小的名次（1 = 行业内市值第一）。"""

    ranks: dict[str, int] = {}
    for industry, members in by_industry.items():
        ordered = sorted(
            members,
            key=lambda symbol: industry_map.get(symbol, {}).get("mktcap") or 0.0,
            reverse=True,
        )
        ranks.update({symbol: i + 1 for i, symbol in enumerate(ordered)})
    return ranks


def _leader_sample(
    by_industry: dict[str, list[str]], industry_map: dict, size: int, seed: int
) -> list[str]:
    """行业龙头抽样：各行业取市值前列为候选，再按行业轮转抽取。"""

    quota = math.ceil(size / len(by_industry))
    window = quota + 1  # 候选窗口略大于配额，兼顾"龙头"与样本多样性
    rng = random.Random(seed)
    buckets: dict[str, list[str]] = {}
    for industry, members in by_industry.items():
        ranked = sorted(
            members,
            key=lambda symbol: industry_map.get(symbol, {}).get("mktcap") or 0.0,
            reverse=True,
        )[:window]
        rng.shuffle(ranked)
        buckets[industry] = ranked
    order = sorted(buckets)
    rng.shuffle(order)

    picked: list[str] = []
    while len(picked) < size:
        advanced = False
        for industry in order:
            bucket = buckets[industry]
            if not bucket:
                continue
            picked.append(bucket.pop())
            advanced = True
            if len(picked) >= size:
                break
        if not advanced:
            break
    return sorted(picked)


# ---------------------------------------------------------------- PIT 龙头（每年初市值重排）
_STORE: FundamentalStore | None = None


def _fundamental_store() -> FundamentalStore:
    global _STORE
    if _STORE is None:
        _STORE = FundamentalStore("data_fundamentals_pit")
    return _STORE


def _cap_by_code(day: date) -> dict[str, float]:
    """按当日可见的 PIT 基本面还原总市值：PB × 净资产，净资产 = 净利润 / ROE。"""

    frame = _fundamental_store().latest(day)
    if frame.empty:
        return {}
    caps: dict[str, float] = {}
    for code, row in frame.iterrows():
        pb = float(row["pb_ratio"]) if pd.notna(row["pb_ratio"]) else 0.0
        roa = float(row["roa"]) if pd.notna(row["roa"]) else 0.0
        profit = float(row["net_profit"]) if pd.notna(row["net_profit"]) else 0.0
        if pb <= 0 or roa <= 0 or profit <= 0:
            continue
        caps[bare_code(str(code))] = pb * profit / (roa / 100.0)
    return caps


def _pit_leader_timeline(
    by_industry: dict[str, list[str]], size: int, seed: int, year_starts: list[date]
) -> dict[str, list[str]]:
    """每年初按市值重排行业内龙头，生成"日期 → 成分"时间轴。"""

    timeline: dict[str, list[str]] = {}
    for day in year_starts:
        caps = _cap_by_code(day)
        ranked_by_industry: dict[str, list[str]] = {}
        for industry, members in by_industry.items():
            ranked = [s for s in members if bare_code(s) in caps]
            ranked.sort(key=lambda s: caps[bare_code(s)], reverse=True)
            if ranked:
                ranked_by_industry[industry] = ranked
        if not ranked_by_industry:
            continue
        quota = math.ceil(size / len(ranked_by_industry))
        window = quota + 1
        rng = random.Random(seed + day.year * 1000)
        buckets: dict[str, list[str]] = {}
        for industry, ranked in ranked_by_industry.items():
            pool = ranked[:window]
            rng.shuffle(pool)
            buckets[industry] = pool
        order = sorted(buckets)
        rng.shuffle(order)
        picked: list[str] = []
        while len(picked) < size:
            advanced = False
            for industry in order:
                bucket = buckets[industry]
                if not bucket:
                    continue
                picked.append(bucket.pop())
                advanced = True
                if len(picked) >= size:
                    break
            if not advanced:
                break
        if len(picked) < size:
            raise RuntimeError(
                f"{day} 可用龙头不足：需要 {size} 只，仅取到 {len(picked)} 只"
            )
        timeline[day.isoformat()] = sorted(picked)
    return timeline


def _stage_pit_samples(force: bool = False) -> dict:
    if SAMPLE_FILE.exists() and not force:
        data = json.loads(SAMPLE_FILE.read_text(encoding="utf-8"))
        print(f"PIT 龙头样本已存在：{SAMPLE_FILE}（--force 可重建）")
        return data

    industry_map = stage_industry()
    by_industry = _pool_by_industry(industry_map)
    if not by_industry:
        raise RuntimeError("股票池为空，请先补齐行情与行业数据")
    year_starts = [date(year, 1, 1) for year in range(START.year, END.year + 1)]
    MEMBER_DIR.mkdir(parents=True, exist_ok=True)

    samples: dict[str, list[dict]] = {}
    for size in SIZES:
        entries: list[dict] = []
        for i in range(SAMPLES_PER_SIZE):
            seed = SEED_BASE + size * 7 + i
            timeline = _pit_leader_timeline(by_industry, size, seed, year_starts)
            path = MEMBER_DIR / f"size{size}_s{i + 1}.json"
            path.write_text(
                json.dumps(timeline, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            union = sorted({s for members in timeline.values() for s in members})
            entries.append(
                {
                    "membership_file": str(path),
                    "universe": union,
                    "periods": len(timeline),
                }
            )
            print(
                f"  {size}只 样本{i + 1}：{len(timeline)} 个年度成分，并集 {len(union)} 只",
                flush=True,
            )
        samples[str(size)] = entries

    payload = {
        "meta": {
            "mode": MODE,
            "start": START.isoformat(),
            "end": END.isoformat(),
            "index": INDEX,
            "seed_base": SEED_BASE,
            "samples_per_size": SAMPLES_PER_SIZE,
            "ranking": "每年初 PIT 市值 = PB × 净利润 / ROE",
        },
        "industries": sorted(by_industry),
        "pool": {industry: sorted(members) for industry, members in by_industry.items()},
        "samples": samples,
    }
    SAMPLE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"PIT 龙头样本已生成：{SAMPLE_FILE}")
    return payload


def stage_samples(force: bool = False) -> dict:
    if MODE == "leader_pit":
        return _stage_pit_samples(force)
    if SAMPLE_FILE.exists() and not force:
        data = json.loads(SAMPLE_FILE.read_text(encoding="utf-8"))
        print(f"样本文件已存在：{SAMPLE_FILE}（--force 可重建）")
        return data

    industry_map = stage_industry()
    by_industry = _pool_by_industry(industry_map)
    if not by_industry:
        raise RuntimeError("股票池为空，请先补齐行情与行业数据")

    samples: dict[str, list[list[str]]] = {}
    rank_map = _industry_rank_maps(by_industry, industry_map) if MODE == "leader" else {}
    for size in SIZES:
        drawn: list[list[str]] = []
        for i in range(SAMPLES_PER_SIZE):
            seed = SEED_BASE + size * 7 + i
            if MODE == "leader":
                symbols = _leader_sample(by_industry, industry_map, size, seed)
            else:
                symbols = _stratified_sample(by_industry, size, seed)
            if len(symbols) < size:
                raise RuntimeError(f"股票池不足：需要 {size} 只，仅取到 {len(symbols)} 只")
            drawn.append(symbols)
        samples[str(size)] = drawn
        print(f"{size} 只：{SAMPLES_PER_SIZE} 个样本已生成", flush=True)

    payload = {
        "meta": {
            "mode": MODE,
            "start": START.isoformat(),
            "end": END.isoformat(),
            "index": INDEX,
            "seed_base": SEED_BASE,
            "samples_per_size": SAMPLES_PER_SIZE,
        },
        "industries": sorted(by_industry),
        "pool": {industry: sorted(members) for industry, members in by_industry.items()},
        "samples": samples,
    }
    SAMPLE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    # 抽样质量：行业覆盖数、最大行业占比、行业内市值名次
    for size, drawn in samples.items():
        for i, symbols in enumerate(drawn, 1):
            counts: dict[str, int] = {}
            for symbol in symbols:
                counts[industry_map[symbol]["industry"]] = (
                    counts.get(industry_map[symbol]["industry"], 0) + 1
                )
            share = max(counts.values()) / len(symbols)
            if i == 1 or i == len(drawn):
                text = f"  {size}只 样本{i}：{len(counts)} 个行业，最大行业占比 {share:.0%}"
                if rank_map:
                    ranks = [rank_map.get(symbol, 0) for symbol in symbols]
                    text += (
                        f"，行业内市值名次 均值 {sum(ranks) / len(ranks):.1f}"
                        f" / 最大 {max(ranks)}"
                    )
                print(text)
    print(f"样本文件已生成：{SAMPLE_FILE}")
    return payload


# ---------------------------------------------------------------- 回测
def _config(
    symbols: list[str], strategy: str, params: dict, membership_file: str | None = None
) -> BacktestConfig:
    return BacktestConfig(
        start_date=START,
        end_date=END,
        initial_capital=INITIAL_CAPITAL,
        benchmark=INDEX,
        benchmarks=[INDEX],
        universe=list(symbols),
        membership_file=membership_file,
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
    size, sample_idx, strategy, params, symbols, membership_file = task
    logging.getLogger("quant_trader").setLevel(logging.ERROR)
    started = time.perf_counter()
    try:
        engine = BacktestEngine(
            _config(symbols, strategy, params, membership_file), cache_read_only=True
        )
        result = engine.run()
        metrics = compute_metrics(result.equity_curve, result.trades, INITIAL_CAPITAL)
        return {
            "size": size,
            "sample": sample_idx,
            "strategy": strategy,
            "total": metrics.total_return,
            "annual": metrics.annual_return,
            "sharpe": metrics.sharpe,
            "mdd": metrics.max_drawdown,
            "win": metrics.win_rate,
            "trades": metrics.trade_count,
            "seconds": round(time.perf_counter() - started, 1),
        }
    except Exception as exc:  # noqa: BLE001 - 单次失败不影响整体
        traceback.print_exc()
        return {
            "size": size,
            "sample": sample_idx,
            "strategy": strategy,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _benchmark_return() -> float:
    path = CACHE_DIR / "000300_SH_qfq_xueqiu.parquet"
    if not path.exists():
        return 0.0
    frame = pd.read_parquet(path)
    stamps = pd.to_datetime(frame["datetime"])
    mask = (stamps >= pd.Timestamp(START)) & (stamps <= pd.Timestamp(END))
    close = frame.loc[mask, "close"]
    if close.empty:
        return 0.0
    return float(close.iloc[-1] / close.iloc[0] - 1.0)


def stage_backtest(workers: int, sizes: list[int], force: bool = False) -> None:
    payload = stage_samples()
    samples = payload["samples"]

    tasks: list[tuple] = []
    for size in sizes:
        for i, entry in enumerate(samples[str(size)], 1):
            if MODE == "leader_pit":
                symbols = entry["universe"]
                membership = entry["membership_file"]
            else:
                symbols = entry
                membership = None
            for strategy, params in STRATEGIES:
                tasks.append((size, i, strategy, params, symbols, membership))

    if RESULT_FILE.exists() and not force:
        results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))["results"]
        done = {
            (r["size"], r["sample"], r["strategy"])
            for r in results
            if "total" in r
        }
        tasks = [t for t in tasks if (t[0], t[1], t[2]) not in done]
        print(f"断点续跑：已完成 {len(done)} 组，剩余 {len(tasks)} 组")
    else:
        results = []

    def _save() -> None:
        RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
        RESULT_FILE.write_text(
            json.dumps(
                {"meta": payload["meta"], "results": results},
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )

    print(f"开始批量回测：{len(tasks)} 组 | 并发 {workers} | 区间 {START} ~ {END}")
    started = time.perf_counter()
    finished = 0
    try:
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
                # 增量落盘：进程被系统终止时可断点续跑
                if finished % 5 == 0:
                    _save()
    finally:
        _save()
    elapsed = time.perf_counter() - started
    print(f"批量回测结束：{len(results)} 条记录，用时 {elapsed / 60:.1f} 分钟")

    results.sort(key=lambda r: (r["size"], r["sample"], r["strategy"]))
    _save()
    _report(results, samples, sizes)


def stage_report() -> None:
    """仅根据已有回测结果重建报告（不重跑回测）。"""

    if not RESULT_FILE.exists():
        raise FileNotFoundError(f"未找到回测结果：{RESULT_FILE}，请先执行 --stage backtest")
    results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))["results"]
    present = {row["size"] for row in results}
    sizes = [size for size in SIZES if size in present]
    payload = stage_samples()
    _report(results, payload["samples"], sizes)


# ---------------------------------------------------------------- 汇总与报告
def _aggregate(results: list[dict], sizes: list[int]) -> dict:
    agg: dict[tuple[int, str], dict] = {}
    for row in results:
        if row["size"] not in sizes:
            continue
        key = (row["size"], row["strategy"])
        bucket = agg.setdefault(key, {"ok": [], "errors": []})
        if "error" in row:
            bucket["errors"].append(row)
        else:
            bucket["ok"].append(row)

    summary: dict[tuple[int, str], dict] = {}
    for key, bucket in agg.items():
        ok = bucket["ok"]
        if not ok:
            summary[key] = {"samples": 0, "errors": len(bucket["errors"])}
            continue
        totals = [r["total"] for r in ok]
        summary[key] = {
            "samples": len(ok),
            "errors": len(bucket["errors"]),
            "mean_total": sum(totals) / len(totals),
            "median_total": sorted(totals)[len(totals) // 2],
            "best_total": max(totals),
            "worst_total": min(totals),
            "mean_annual": sum(r["annual"] for r in ok) / len(ok),
            "mean_sharpe": sum(r["sharpe"] for r in ok) / len(ok),
            "mean_mdd": sum(r["mdd"] for r in ok) / len(ok),
            "mean_win": sum(r["win"] for r in ok) / len(ok),
            "mean_trades": sum(r["trades"] for r in ok) / len(ok),
            "positive": sum(1 for value in totals if value > 0),
            "totals": totals,
        }
    return summary


def _report(results: list[dict], samples: dict, sizes: list[int]) -> None:
    summary = _aggregate(results, sizes)
    bench = _benchmark_return()
    strategies = [name for name, _ in STRATEGIES]

    # 策略整体排名：各规模平均收益的均值
    overall: list[tuple[str, float]] = []
    for strategy in strategies:
        values = [
            summary[(size, strategy)]["mean_total"]
            for size in sizes
            if summary.get((size, strategy), {}).get("samples")
        ]
        overall.append((strategy, sum(values) / len(values) if values else float("-inf")))
    overall.sort(key=lambda item: item[1], reverse=True)
    rank = {name: i + 1 for i, (name, _) in enumerate(overall)}

    def _cell(value: float) -> str:
        color = "#0b7a3b" if value >= 0 else "#c0392b"
        return f"<td style='color:{color}'>{value:+.2%}</td>"

    # 汇总表：策略 × 规模
    summary_rows = []
    for strategy, avg in overall:
        cells = []
        sharpes = []
        mdds = []
        for size in sizes:
            data = summary.get((size, strategy), {})
            if not data.get("samples"):
                cells.append("<td>—</td>")
                continue
            cells.append(_cell(data["mean_total"]))
            sharpes.append(data["mean_sharpe"])
            mdds.append(data["mean_mdd"])
        summary_rows.append(
            f"<tr><td>{rank[strategy]}</td><td>{strategy}</td>{''.join(cells)}"
            f"<td>{avg:+.2%}</td><td>{sum(sharpes) / len(sharpes):.2f}</td>"
            f"<td>{sum(mdds) / len(mdds):.2%}</td></tr>"
        )

    # 明细表：每个规模一张
    detail_tables = []
    for size in sizes:
        head = "".join(f"<th>样本{i}</th>" for i in range(1, SAMPLES_PER_SIZE + 1))
        rows = []
        ordered = sorted(
            strategies,
            key=lambda name: summary.get((size, name), {}).get("mean_total", -9),
            reverse=True,
        )
        for strategy in ordered:
            data = summary.get((size, strategy), {})
            if not data.get("samples"):
                rows.append(
                    f"<tr><td>{strategy}</td><td colspan='12'>无有效结果</td></tr>"
                )
                continue
            cells = "".join(_cell(value) for value in data["totals"])
            rows.append(
                f"<tr><td>{strategy}</td>{cells}"
                f"<td><b>{data['mean_total']:+.2%}</b></td>"
                f"<td>{data['median_total']:+.2%}</td>"
                f"<td>{data['mean_sharpe']:.2f}</td>"
                f"<td>{data['mean_mdd']:.2%}</td>"
                f"<td>{data['mean_win']:.2%}</td>"
                f"<td>{data['mean_trades']:.0f}</td>"
                f"<td>{data['positive']}/{data['samples']}</td></tr>"
            )
        detail_tables.append(
            f"<h2>{size} 只股票池</h2>"
            f"<div class='card'><table><thead><tr><th>策略</th>{head}"
            f"<th>平均</th><th>中位</th><th>平均夏普</th><th>平均回撤</th>"
            f"<th>平均胜率</th><th>平均笔数</th><th>正收益样本</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
        )

    if MODE == "leader_pit":
        sample_desc = (
            "抽样方式：每年年初用 PIT 基本面还原总市值（PB × 净利润 / ROE），各行业按市值取前列"
            "（候选窗口 = 每行业配额 + 1）后做行业轮转；成分每年重排一次，调出后不再买入，"
            "持仓按策略自身逻辑卖出。"
        )
    elif MODE == "leader":
        sample_desc = (
            "抽样方式：各行业按总市值排序取前列（候选窗口 = 每行业配额 + 1）后做行业轮转，优先行业龙头；"
            "5 个样本使用不同随机种子，可复现。"
        )
    else:
        sample_desc = (
            "抽样方式：按新浪行业分类做行业分层轮转抽样（每轮从每个行业各取 1 只），"
            "5 个样本使用不同随机种子，可复现。"
        )
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<title>{MODE_TITLE} · 多策略对比</title>
<style>
 body{{margin:0;padding:32px 28px 48px;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f7f8fa;color:#202124}}
 h1{{font-size:22px;margin:0 0 6px}} h2{{font-size:17px;margin:24px 0 10px}}
 .sub{{color:#5f6368;font-size:13px;margin-bottom:18px;line-height:1.8}}
 .card{{background:#fff;border:1px solid #e6e8eb;border-radius:10px;padding:16px 18px;margin-bottom:14px}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 th,td{{padding:8px 10px;text-align:right;border-bottom:1px solid #f0f1f3}}
 th{{color:#5f6368;background:#fafbfc;font-weight:600}}
 th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){{text-align:left}}
 .note{{font-size:12.5px;color:#5f6368;line-height:1.9;margin-top:10px}}
 code{{background:#f1f3f5;padding:1px 4px;border-radius:3px;font-size:12px}}
</style></head><body>
<h1>{MODE_TITLE} · 10 策略对比（20 / 50 / 100 / 200 只 × 各 5 次抽样）</h1>
<div class="sub">区间 {START} ~ {END}｜基准 沪深300 买入持有 {bench:+.2%}｜初始资金 {INITIAL_CAPITAL:,.0f}｜统一成本与风控<br />
{sample_desc}</div>
<div class="card"><table><thead><tr><th>#</th><th>策略</th>
{''.join(f'<th>{size} 只</th>' for size in sizes)}<th>四档平均</th><th>平均夏普</th><th>平均回撤</th></tr></thead>
<tbody>{''.join(summary_rows)}</tbody></table>
<div class="note">表中为各规模下 5 个样本的平均总收益；夏普与回撤为四档样本的平均值。</div>
</div>
{''.join(detail_tables)}
<div class="note">样本股票仅来自本地已缓存日线的 A 股（剔除指数、ETF、ST/退市），并要求 2020 年底前上市且 2026-09 后仍有行情；<br />
每档 5 次抽样相互独立，样本间可能有少量重复；全部策略仅使用代码默认参数，未针对随机池调参。</div>
</body></html>"""
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(html, encoding="utf-8")
    print(f"对比报告已生成：{REPORT}")

    # 控制台速览
    print("\n" + "=" * 92)
    header = "".join(f"{size:>10}" for size in sizes)
    print(f"{'策略':<18}{header}{'四档平均':>10}{'平均夏普':>9}")
    for strategy, avg in overall:
        cells = []
        for size in sizes:
            data = summary.get((size, strategy), {})
            cells.append(
                f"{data['mean_total']:>9.2%}" if data.get("samples") else f"{'—':>10}"
            )
        sharpe = summary.get((sizes[0], strategy), {}).get("mean_sharpe", 0.0)
        print(f"{strategy:<18}{''.join(cells)}{avg:>10.2%}{sharpe:>9.2f}")


def parse_sizes(raw: str) -> list[int]:
    values = [int(item.strip()) for item in raw.split(",") if item.strip()]
    invalid = [value for value in values if value not in SIZES]
    if invalid:
        raise ValueError(f"不支持的规模 {invalid}，可选 {list(SIZES)}")
    return values


def main() -> None:
    global MODE, SAMPLE_FILE, RESULT_FILE, REPORT, MODE_TITLE, START

    parser = argparse.ArgumentParser(description="随机/龙头股票池多策略对比")
    parser.add_argument(
        "--mode",
        choices=["random", "leader", "leader_pit"],
        default="random",
        help="random=全池随机；leader=当前市值龙头；leader_pit=每年初市值重排龙头",
    )
    parser.add_argument(
        "--stage",
        choices=["industry", "samples", "backtest", "report", "all"],
        default="all",
    )
    parser.add_argument("--force", action="store_true", help="重建缓存/重跑全部回测")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--sizes", default="20,50,100,200")
    args = parser.parse_args()

    MODE = args.mode
    files = MODE_FILES[MODE]
    START = files["start"]
    SAMPLE_FILE = files["samples"]
    RESULT_FILE = files["result"]
    REPORT = files["report"]
    MODE_TITLE = files["title"]

    sizes = parse_sizes(args.sizes)
    if args.stage in {"industry", "all"}:
        stage_industry(force=args.force)
    if args.stage in {"samples", "all"}:
        stage_samples(force=args.force)
    if args.stage in {"backtest", "all"}:
        stage_backtest(args.workers, sizes, force=args.force)
    if args.stage == "report":
        stage_report()


if __name__ == "__main__":
    main()
