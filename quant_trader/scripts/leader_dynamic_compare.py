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
import math
import random
import re
import sys
import time
import traceback
import urllib.parse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402
from quant_trader.config import BacktestConfig  # noqa: E402
from quant_trader.engine.engine import BacktestEngine  # noqa: E402
from quant_trader.strategy.base import is_index_symbol  # noqa: E402

CACHE_DIR = ROOT / "data_cache"
SINA_FILE = CACHE_DIR / "stock_industry.json"
CAP_FILE = CACHE_DIR / "stock_marketcap.json"
SW_MEMBERS = ROOT / "data_industry" / "sw_members.csv"
FUND_DIR = ROOT / "data_fundamentals_pit"
SAMPLE_FILE = CACHE_DIR / "leader_dynamic_samples.json"
RESULT_FILE = ROOT / "reports" / "行业龙头动态股票池多策略对比.json"
REPORT = ROOT / "reports" / "行业龙头动态股票池多策略对比.html"
RANDOM_RESULT = ROOT / "reports" / "随机股票池多策略对比.json"

START = date(2017, 1, 1)
END = date(2026, 12, 10)
ANCHOR = date(2016, 12, 30)
INDEX = "000300.SH"
INITIAL_CAPITAL = 1_000_000.0
SIZES = (20, 50, 100, 200)
SEED_BASE = 20261216

#: 5 套龙头定义，权重顺序 =（总市值, 净利润, ROE, 净利润增速）
SCHEMES = [
    ("S1 市值主导", (0.70, 0.15, 0.10, 0.05)),
    ("S2 偏市值", (0.55, 0.20, 0.15, 0.10)),
    ("S3 均衡", (0.45, 0.25, 0.20, 0.10)),
    ("S4 偏盈利", (0.35, 0.30, 0.25, 0.10)),
    ("S5 质量主导", (0.25, 0.25, 0.30, 0.20)),
]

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


# ---------------------------------------------------------------- 股票池与数据
def _is_common_stock(symbol: str) -> bool:
    code, _, market = symbol.partition(".")
    if is_index_symbol(symbol):
        return False
    if code.startswith("9") or code.startswith("2"):
        return False  # B 股
    if market == "SH":
        return code.startswith(("60", "68"))
    if market == "SZ":
        return code.startswith(("00", "30"))
    if market == "BJ":
        return code.startswith(("43", "83", "87", "88", "92"))
    return False


def _sw_map() -> tuple[dict[str, str], dict[str, str]]:
    """申万一级行业分类：symbol -> 行业名 / 股票名。"""

    frame = pd.read_csv(SW_MEMBERS, dtype={"code": str})
    sector: dict[str, str] = {}
    names: dict[str, str] = {}
    for code, name, industry in zip(frame["code"], frame["name"], frame["industry_name"]):
        code = str(code).zfill(6)
        market = "SH" if code.startswith(("6", "9")) else ("BJ" if code.startswith(("4", "8")) else "SZ")
        symbol = f"{code}.{market}"
        sector[symbol] = str(industry).strip()
        names[symbol] = str(name).replace(" ", "")
    return sector, names


def load_marketcap() -> dict[str, float]:
    """当前总市值（元）：新浪行业快照（万元 → 元）+ 雪球补齐。"""

    caps: dict[str, float] = {}
    if SINA_FILE.exists():
        sina = json.loads(SINA_FILE.read_text(encoding="utf-8"))
        for symbol, meta in sina.items():
            value = meta.get("mktcap") or 0.0
            if value > 0:
                caps[symbol] = float(value) * 1e4
    if CAP_FILE.exists():
        extra = json.loads(CAP_FILE.read_text(encoding="utf-8"))
        for symbol, value in extra.items():
            if value:
                caps[symbol] = float(value)
    return caps


def _cached_symbols() -> list[str]:
    symbols: list[str] = []
    for path in CACHE_DIR.glob("*_qfq_xueqiu.parquet"):
        match = _NAME_RE.match(path.name)
        if match is None:
            continue
        symbol = f"{match.group(1)}.{match.group(2)}"
        if _is_common_stock(symbol):
            symbols.append(symbol)
    return sorted(symbols)


def stage_marketcap() -> None:
    """雪球补齐缺失的总市值（一次一只，结果落盘）。"""

    sector, names = _sw_map()
    caps = load_marketcap()
    missing = [s for s in _cached_symbols() if s in sector and not caps.get(s)]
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


def load_pool() -> tuple[dict, dict[str, list[str]], dict[str, float]]:
    """申万行业映射 + 按行业归集的可用股票池 + 当前总市值。"""

    sector, names = _sw_map()
    caps = load_marketcap()
    by_industry: dict[str, list[str]] = {}
    meta: dict[str, dict] = {}
    dropped = 0
    for symbol in _cached_symbols():
        industry = sector.get(symbol)
        name = names.get(symbol, "")
        if not industry or not name:
            dropped += 1
            continue
        if "ST" in name.upper() or "退" in name:
            dropped += 1
            continue
        code, _, market = symbol.partition(".")
        path = CACHE_DIR / f"{code}_{market}_qfq_xueqiu.parquet"
        try:
            frame = pd.read_parquet(path, columns=["datetime"])
        except Exception:  # noqa: BLE001
            dropped += 1
            continue
        if frame.empty:
            dropped += 1
            continue
        stamps = pd.to_datetime(frame["datetime"])
        if stamps.min().date() > date(2023, 6, 30) or stamps.max().date() < date(2026, 9, 1):
            dropped += 1
            continue
        if len(stamps) < 800:
            dropped += 1
            continue
        by_industry.setdefault(industry, []).append(symbol)
        meta[symbol] = {"name": name, "industry": industry}
    print(
        f"股票池：{sum(len(v) for v in by_industry.values())} 只 / "
        f"{len(by_industry)} 个申万一级行业（剔除 {dropped} 只）"
    )
    return meta, by_industry, caps


def load_prices(symbols: list[str]) -> pd.DataFrame:
    """前复权收盘价面板（index=交易日, columns=股票），停牌日按前值填充。"""

    series: dict[str, pd.Series] = {}
    for symbol in symbols:
        code, _, market = symbol.partition(".")
        path = CACHE_DIR / f"{code}_{market}_qfq_xueqiu.parquet"
        frame = pd.read_parquet(path, columns=["datetime", "close"])
        values = pd.Series(
            frame["close"].to_numpy(dtype=float),
            index=pd.to_datetime(frame["datetime"]).to_numpy(),
        )
        series[symbol] = values[~values.index.duplicated(keep="last")]
    panel = pd.DataFrame(series).sort_index()
    return panel.ffill()


def load_fundamentals() -> dict[str, list[tuple[pd.Timestamp, float, float, float]]]:
    """逐股 PIT 基本面：[(公告日, ROE, 净利润, 净利润同比), ...] 按公告日升序。"""

    records: dict[str, list[tuple[pd.Timestamp, float, float, float]]] = {}
    files = sorted(FUND_DIR.glob("fundamentals_*.csv"))
    for path in files:
        match = re.search(r"fundamentals_(\d{4}-\d{2}-\d{2})\.csv", path.name)
        if match is None:
            continue
        try:
            df = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
        except Exception:  # noqa: BLE001
            continue
        if "announce_date" not in df.columns:
            df["announce_date"] = match.group(1)
        report_end = pd.to_datetime(df.get("report_end", match.group(1)), errors="coerce")
        announce = pd.to_datetime(df["announce_date"], errors="coerce")
        roe = pd.to_numeric(df.get("roa"), errors="coerce")
        profit = pd.to_numeric(df.get("net_profit"), errors="coerce")
        growth = pd.to_numeric(df.get("profit_yoy"), errors="coerce")
        for code, ann, end, r, p, g in zip(
            df["code"].astype(str).str.zfill(6), announce, report_end, roe, profit, growth
        ):
            if pd.isna(ann) or pd.isna(end):
                continue
            records.setdefault(code, []).append(
                (
                    ann,
                    float(r) if pd.notna(r) else float("nan"),
                    float(p) if pd.notna(p) else float("nan"),
                    float(g) if pd.notna(g) else float("nan"),
                )
            )
    for items in records.values():
        items.sort(key=lambda item: item[0])
    print(f"基本面：{len(records)} 只股票，{len(files)} 个报告期文件")
    return records


def _snapshot(records: dict, day: pd.Timestamp) -> dict[str, tuple[float, float, float]]:
    """当日可见（公告日 <= day）的最新一期基本面。"""

    snapshot: dict[str, tuple[float, float, float]] = {}
    for code, items in records.items():
        latest = None
        for ann, r, p, g in items:
            if ann > day:
                break
            latest = (r, p, g)
        if latest is not None:
            snapshot[code] = latest
    return snapshot


def _pct_rank(values: dict[str, float]) -> dict[str, float]:
    """百分位打分（0~1），缺失值不参与。"""

    valid = {k: v for k, v in values.items() if v is not None and math.isfinite(v)}
    n = len(valid)
    if n == 0:
        return {}
    if n == 1:
        return {next(iter(valid)): 1.0}
    ordered = sorted(valid.items(), key=lambda kv: kv[1])
    ranks: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and ordered[j + 1][1] == ordered[i][1]:
            j += 1
        pct = (i + j) / 2 / (n - 1)
        for k in range(i, j + 1):
            ranks[ordered[k][0]] = pct
        i = j + 1
    return ranks


# ---------------------------------------------------------------- 龙头检测
def _rebalance_days(panel: pd.DataFrame) -> list[pd.Timestamp]:
    stamps = pd.DatetimeIndex(panel.index)
    days: list[pd.Timestamp] = []
    earlier = stamps[stamps <= pd.Timestamp(ANCHOR)]
    days.append(earlier[-1] if len(earlier) else stamps[0])
    for year in range(2017, END.year + 1):
        later = stamps[stamps >= pd.Timestamp(date(year, 1, 1))]
        if len(later) == 0:
            break
        if later[0] > days[-1]:
            days.append(later[0])
    return days


def _industry_rankings(
    day: pd.Timestamp,
    by_industry: dict[str, list[str]],
    panel: pd.DataFrame,
    records: dict,
    caps: dict[str, float],
    weights: tuple[float, float, float, float],
) -> dict[str, list[str]]:
    """当日各行业按综合得分排序的龙头名单（第一名在前）。"""

    row = panel.loc[day]
    last = panel.iloc[-1]
    snapshot = _snapshot(records, day)
    cap_now: dict[str, float] = {}
    for symbol in row.index:
        price = row[symbol]
        close_now = last[symbol]
        mktcap_now = caps.get(symbol, 0.0)
        if not math.isfinite(price) or not math.isfinite(close_now) or close_now <= 0:
            continue
        if mktcap_now <= 0:
            continue
        # 股本近似恒定：当前市值 / 当前价 × 历史价 = 历史市值
        cap_now[symbol] = mktcap_now / close_now * float(price)

    w_cap, w_profit, w_roe, w_growth = weights
    rankings: dict[str, list[str]] = {}
    for industry, members in by_industry.items():
        pool = [s for s in members if s in cap_now]
        if not pool:
            continue
        cap_rank = _pct_rank({s: cap_now[s] for s in pool})
        profit_rank = _pct_rank(
            {s: snapshot.get(s.split(".")[0], (float("nan"),) * 3)[1] for s in pool}
        )
        roe_rank = _pct_rank(
            {s: snapshot.get(s.split(".")[0], (float("nan"),) * 3)[0] for s in pool}
        )
        growth_rank = _pct_rank(
            {s: snapshot.get(s.split(".")[0], (float("nan"),) * 3)[2] for s in pool}
        )
        score = {
            s: (
                w_cap * cap_rank.get(s, 0.0)
                + w_profit * profit_rank.get(s, 0.0)
                + w_roe * roe_rank.get(s, 0.0)
                + w_growth * growth_rank.get(s, 0.0)
            )
            for s in pool
        }
        rankings[industry] = sorted(pool, key=lambda s: (-score[s], -cap_now[s]))
    return rankings


def _slot_allocation(size: int, by_industry: dict[str, list[str]], seed: int) -> dict[str, int]:
    """行业配额：按行业容量均分，剩余名额继续轮转分配，凑满规模且行业分散。"""

    rng = random.Random(seed)
    industries = sorted(by_industry)
    capacity = {industry: len(by_industry[industry]) for industry in industries}
    size = min(size, sum(capacity.values()))
    slots = {industry: 0 for industry in industries}
    remaining = size
    while remaining > 0:
        available = [i for i in industries if slots[i] < capacity[i]]
        if not available:
            break
        rng.shuffle(available)
        take = max(1, remaining // len(available))
        for industry in available:
            if remaining <= 0:
                break
            add = min(take, capacity[industry] - slots[industry], remaining)
            slots[industry] += add
            remaining -= add
    return slots


def stage_samples(force: bool = False) -> dict:
    if SAMPLE_FILE.exists() and not force:
        payload = json.loads(SAMPLE_FILE.read_text(encoding="utf-8"))
        print(f"样本文件已存在：{SAMPLE_FILE}（--force 可重建）")
        return payload

    meta, by_industry, caps = load_pool()
    symbols = sorted(meta)
    panel = load_prices(symbols)
    records = load_fundamentals()
    days = _rebalance_days(panel)
    print(f"龙头检测日：{len(days)} 个（{days[0].date()} ~ {days[-1].date()}）")

    samples: dict[str, list[dict]] = {}
    for size in SIZES:
        entries: list[dict] = []
        for idx, (label, weights) in enumerate(SCHEMES, 1):
            rankings = {
                day: _industry_rankings(day, by_industry, panel, records, caps, weights)
                for day in days
            }
            slots = _slot_allocation(size, by_industry, SEED_BASE + size * 31 + idx)
            membership: dict[str, list[str]] = {}
            for day in days:
                picked: list[str] = []
                for industry in sorted(slots):
                    need = slots[industry]
                    if need <= 0:
                        continue
                    picked.extend(rankings[day].get(industry, [])[:need])
                membership[day.date().isoformat()] = sorted(picked)

            union = sorted({s for members in membership.values() for s in members})
            ordered_days = sorted(membership)
            churn: list[dict] = []
            for prev, cur in zip(ordered_days, ordered_days[1:]):
                before, after = set(membership[prev]), set(membership[cur])
                churn.append(
                    {
                        "date": cur,
                        "added": sorted(after - before),
                        "removed": sorted(before - after),
                        "kept": len(before & after),
                    }
                )
            industries_used = sorted({meta[s]["industry"] for s in union if s in meta})
            path = CACHE_DIR / f"leader_dyn_{size}_{idx}_membership.json"
            path.write_text(
                json.dumps(membership, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            entries.append(
                {
                    "size": size,
                    "sample": idx,
                    "scheme": label,
                    "weights": list(weights),
                    "membership": str(path.relative_to(ROOT)),
                    "union": union,
                    "industries": industries_used,
                    "members": membership,
                    "churn": churn,
                }
            )
            removed = sum(len(item["removed"]) for item in churn)
            periods = max(len(churn), 1)
            avg_pool = sum(len(v) for v in membership.values()) / len(membership)
            print(
                f"{size:>3}只 样本{idx} {label:<8s} 并集 {len(union):>3d} 只 | "
                f"行业 {len(industries_used):>2d} 个 | 期末 {len(membership[ordered_days[-1]]):>3d} 只 | "
                f"年均换出 {removed / periods:.1f} 只（{removed / periods / max(avg_pool, 1):.1%}）"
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
            "schemes": [{"name": name, "weights": list(w)} for name, w in SCHEMES],
            "rebalance_days": [d.date().isoformat() for d in days],
        },
        "samples": samples,
    }
    SAMPLE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"样本与成分时间轴已生成：{SAMPLE_FILE}")
    return payload


# ---------------------------------------------------------------- 回测
def _config(union: list[str], strategy: str, params: dict, membership: str) -> BacktestConfig:
    return BacktestConfig(
        start_date=START,
        end_date=END,
        initial_capital=INITIAL_CAPITAL,
        benchmark=INDEX,
        benchmarks=[INDEX],
        universe=list(union),
        membership_file=membership,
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
    size, sample, strategy, params, union, membership = task
    logging.getLogger("quant_trader").setLevel(logging.ERROR)
    started = time.perf_counter()
    try:
        config = _config(union, strategy, params, membership)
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
    path = CACHE_DIR / "000300_SH_qfq_xueqiu.parquet"
    if not path.exists():
        return 0.0
    frame = pd.read_parquet(path)
    stamps = pd.to_datetime(frame["datetime"])
    mask = (stamps >= pd.Timestamp(START)) & (stamps <= pd.Timestamp(END))
    close = frame.loc[mask, "close"]
    return float(close.iloc[-1] / close.iloc[0] - 1.0) if len(close) else 0.0


def stage_backtest(workers: int, sizes: list[int], force: bool = False) -> None:
    payload = stage_samples()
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
                    )
                )

    if RESULT_FILE.exists() and not force:
        results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))["results"]
        done = {(r["size"], r["sample"], r["strategy"]) for r in results if "total" in r}
        tasks = [t for t in tasks if (t[0], t[1], t[2]) not in done]
        print(f"断点续跑：已完成 {len(done)} 组，剩余 {len(tasks)} 组")
    else:
        results = []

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
            if finished % 10 == 0:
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
<div class="sub">区间 {START} ~ {END}｜基准 沪深300 买入持有 {bench:+.2%}｜初始资金 {INITIAL_CAPITAL:,.0f}｜统一成本与风控<br />
行业分类：申万一级（31 个）；龙头定义：行业内对「总市值 / 净利润 / ROE / 净利润增速」做百分位打分后加权，
S1 市值主导 → S5 质量主导；<br />
每年首个交易日按当期可见数据（PIT 基本面 + 当日市值）重新检测龙头，共 {len(payload['meta']['rebalance_days'])} 次；
调出龙头的持仓不强制清仓，但禁止新开仓（与指数动态成分同口径）。</div>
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


def stage_report() -> None:
    if not RESULT_FILE.exists():
        raise FileNotFoundError(f"未找到回测结果：{RESULT_FILE}")
    results = json.loads(RESULT_FILE.read_text(encoding="utf-8"))["results"]
    payload = stage_samples()
    sizes = [size for size in SIZES if any(r["size"] == size for r in results)]
    _report(payload, results, sizes)


def main() -> None:
    parser = argparse.ArgumentParser(description="行业龙头动态股票池 · 10 策略对比")
    parser.add_argument(
        "--stage",
        choices=["marketcap", "samples", "backtest", "report", "all"],
        default="all",
    )
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--sizes", default="20,50,100,200")
    args = parser.parse_args()

    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    invalid = [size for size in sizes if size not in SIZES]
    if invalid:
        raise ValueError(f"不支持的规模 {invalid}，可选 {list(SIZES)}")

    if args.stage in {"marketcap", "all"}:
        stage_marketcap()
    if args.stage in {"samples", "all"}:
        stage_samples(force=args.force)
    if args.stage in {"backtest", "all"}:
        stage_backtest(args.workers, sizes, force=args.force)
    if args.stage == "report":
        stage_report()


if __name__ == "__main__":
    main()
