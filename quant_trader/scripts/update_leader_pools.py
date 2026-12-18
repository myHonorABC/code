"""定期更新行业龙头池（更新模式，可挂 Windows 计划任务）。

对每套预设参数重新识别龙头，与现有成分时间轴对比：

- 有调整 → 改写 ``data_cache/leader_*_membership.json`` 并刷新登记表；
- 无调整 → 文件与登记表都保持原状，只在日志里记「无变化」。

默认同时更新年度池与半年度池各 20 套（20/50/100/200 只 × S1~S5）。
计划任务配置为每天 18:00 触发，脚本自身只在 1 月 / 7 月上旬真正执行重检
（覆盖"仅窗口期运行"的约束，机器漏跑一天也能在次日补上）；手动补跑加 ``--force``。

    python scripts/update_leader_pools.py                 # 年度 + 半年度
    python scripts/update_leader_pools.py --detect annual # 只更新年度池
    python scripts/update_leader_pools.py --force         # 忽略时间窗立即更新
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.leader.pool import (  # noqa: E402
    SCHEMES,
    SIZES,
    LeaderPoolSpec,
    build_pool,
    load_pool_data,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="按更新模式重建行业龙头池")
    parser.add_argument("--detect", choices=["annual", "semi", "both"], default="both")
    parser.add_argument("--sizes", default=",".join(str(size) for size in SIZES))
    parser.add_argument("--start", default="2000-01-01")
    parser.add_argument("--end", default="", help="默认今天")
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略 1 月 / 7 月上旬的重检窗口限制（手动补跑用）",
    )
    args = parser.parse_args()

    today = date.today()
    if not args.force and not (today.month in (1, 7) and today.day <= 10):
        print(
            f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 不在 1 月 / 7 月上旬的龙头重检窗口内，"
            "本次跳过（如需立即更新加 --force）"
        )
        return 0

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end) if args.end else today
    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    detects = ["annual", "semi"] if args.detect == "both" else [args.detect]

    print(
        f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 龙头池更新开始 | "
        f"区间 {start} ~ {end} | {', '.join(detects)}"
    )
    pool_data = load_pool_data(log=print, listed_by=None, min_bars=250)

    changed: list[dict] = []
    unchanged = 0
    for detect in detects:
        for size in sizes:
            for idx, _ in enumerate(SCHEMES, 1):
                spec = LeaderPoolSpec(
                    size=size,
                    scheme=idx,
                    detect=detect,
                    start=start,
                    end=end,
                    listed_by=None,
                    min_bars=250,
                    dynamic_slots=True,
                )
                result = build_pool(spec, root=ROOT, pool_data=pool_data)
                if result["changed"]:
                    changed.append(result)
                else:
                    unchanged += 1

    print(
        f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 更新完成："
        f"{len(changed)} 套有变化，{unchanged} 套无变化"
    )
    for item in changed:
        periods = ", ".join(item["added_periods"]) or "-"
        print(
            f"  - {item['name']} | {item['periods']} 期 | 新增期别 {periods} | "
            f"调入 {len(item['added'])} 只 / 调出 {len(item['removed'])} 只"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - 计划任务需要把失败写进日志
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 更新失败：{type(exc).__name__}: {exc}")
        raise
