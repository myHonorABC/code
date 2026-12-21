"""批量补齐所有 membership 池的预热行情。

从覆盖率最低的池开始逐一下载。后台运行，进度每 30 秒打印一次。
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.data.cache import DataCache, _coverage_store  # noqa: E402
from quant_trader.data.sources import get_data_source  # noqa: E402


def pool_coverage(path: Path, store: dict, warmup_days: int = 400) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    symbols = sorted({s for vals in raw.values() if isinstance(vals, list) for s in vals})
    if not raw or not symbols:
        return {"coverage": 0.0, "union_count": 0, "covered_count": 0, "missing": []}
    pool_start = min(raw.keys())
    warmup_end = date.fromisoformat(str(pool_start)) - timedelta(days=1)
    warmup_start = warmup_end - timedelta(days=warmup_days)
    covered, missing = [], []
    for sym in symbols:
        ex = "SH" if sym.endswith(".SH") else "SZ"
        code = sym.replace(".SH", "").replace(".SZ", "")
        ckey = f"{code}_{ex}_qfq_xueqiu.parquet"
        entry = store.get(ckey)
        hit = False
        if entry:
            for rs, re_ in entry.get("ranges", []):
                if date.fromisoformat(re_) >= warmup_start and date.fromisoformat(rs) <= warmup_end:
                    hit = True
                    break
        (covered if hit else missing).append(sym)
    return {
        "coverage": round(len(covered) / len(symbols), 4),
        "union_count": len(symbols),
        "covered_count": len(covered),
        "warmup_start": warmup_start.isoformat(),
        "warmup_end": warmup_end.isoformat(),
        "missing": missing,
    }


def main() -> None:
    cache_dir = ROOT / "data_cache"
    store = _coverage_store(cache_dir)

    pools = sorted(cache_dir.glob("*_membership.json"))
    print(f"扫描到 {len(pools)} 个池")

    # 先看每个池的覆盖率
    plan = []  # [(path, coverage_info)]
    for path in pools:
        info = pool_coverage(path, store)
        if info["coverage"] >= 0.999:
            continue  # 已经全覆盖，跳过
        plan.append((path, info))
    # 从低到高排序，先补齐最缺的
    plan.sort(key=lambda x: x[1]["coverage"])
    print(f"需要补齐的池: {len(plan)} 个")
    for path, info in plan[:10]:
        print(f"  {path.name:55s} {info['coverage']*100:>5.1f}%  缺 {len(info['missing']):>4d} 只  预热 {info['warmup_start']}~{info['warmup_end']}")
    if len(plan) > 10:
        print(f"  ... 还有 {len(plan)-10} 个")

    # 统计总共要下多少只
    union = set()
    for path, info in plan:
        union.update(info["missing"])
    print(f"\n需要下载的唯一标的: {len(union)} 个（去重后）")

    # 初始化 source / cache
    source = get_data_source("xueqiu", token="", cache_dir=str(cache_dir))
    cache = DataCache(str(cache_dir))

    ok, fail = 0, 0
    all_symbols = sorted(union)
    total = len(all_symbols)
    print(f"\n开始下载（xueqiu, qfq, 400 天）...")

    import time
    t0 = time.time()
    for i, symbol in enumerate(all_symbols, 1):
        try:
            cache.update(source, symbol, date(2015, 1, 1), date(2017, 1, 1), "qfq")
            ok += 1
        except Exception as exc:  # noqa: BLE001
            fail += 1
            print(f"  [{i}/{total}] FAIL {symbol}: {exc}")
        if i % 50 == 0 or i == total:
            elapsed = time.time() - t0
            rate = i / elapsed if elapsed > 0 else 0
            eta = (total - i) / rate if rate > 0 else 0
            print(f"  [{i}/{total}] ok={ok} fail={fail} | {rate:.1f}/s | ETA {eta/60:.1f} min")

    cache.flush_coverage()
    t1 = time.time()
    print(f"\n下载完成: {ok} 成功 / {fail} 失败 | 耗时 {(t1-t0)/60:.1f} 分钟")

    # 重新计算每个池的覆盖率
    store = _coverage_store(cache_dir)
    print("\n=== 补齐后覆盖率 ===")
    improved = 0
    for path, info in plan:
        new_info = pool_coverage(path, store)
        delta = (new_info["coverage"] - info["coverage"]) * 100
        if delta > 0:
            improved += 1
        print(f"  {path.name:55s} {info['coverage']*100:>5.1f}% → {new_info['coverage']*100:>5.1f}%  (Δ{delta:+.1f}pp)")
    print(f"\n覆盖率提升的池: {improved}/{len(plan)}")


if __name__ == "__main__":
    main()
