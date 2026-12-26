"""构建动量适配的动态股票池（板块池 ``board_mom_*``，可在 Web 端「更新成分」增量重建）。

动量策略赚的是横截面「强者续强」，池子需要「够宽 + 能成交 + 行业不扎堆」，规则为：

1. 硬门槛：本地有行情缓存的 A 股（沪市 60/688/689、深市 00/30），
   上市满 365 天，总市值不低于 40 亿，且市值快照与调样日相距不超过 120 天
   （长期停牌 / 已退市标的剔除）；
2. 按总市值从大到小填充前 N 只（默认 300），单一申万一级行业最多 5%（即 15 只），
   行业上限是该池最关键的参数（3% / 4% / 5% / 8% / 10% 五档实测年化
   10.6% / 12.8% / 12.9% / 11.0% / 11.0%，5% 附近最优），行业映射缺失的标的再加 6 只上限；
3. 每半年（6 月 / 12 月第二个周一）按当期 PIT 市值快照重排，动态成分降低幸存者偏差；
   输出名用 ``board_mom_y_{只数}_membership.json`` 时改为年度重排（每年 6 月第二个周一）。

选样逻辑与 Web 端「更新成分」共用 ``quant_trader.data.board_pool._momentum_top``，
本脚本只负责按给定起点生成/补齐 ``board_mom[_y]_{只数}_membership.json``。

用法::

    python scripts/build_momentum_pool.py
    python scripts/build_momentum_pool.py --out data_cache/board_mom_200_membership.json
    python scripts/build_momentum_pool.py --out data_cache/board_mom_y_300_membership.json
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.data.board_pool import rebuild  # noqa: E402

CACHE = ROOT / "data_cache"


def build(out_path: Path, start: date, today: date | None = None) -> dict[str, Any]:
    result = rebuild(
        out_path,
        CACHE,
        today or date.today(),
        log=print,
        start=start,
    )
    label = result.get("label") or out_path.stem
    print(
        f"{label}：共 {result.get('periods')} 期，最新期别 "
        f"{result.get('new_date') or result.get('start') or ''}（{result.get('count')} 只）"
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="构建动量适配动态股票池（board_mom）")
    parser.add_argument(
        "--out",
        default=str(CACHE / "board_mom_300_membership.json"),
        help="输出成分文件（文件名需符合 board_mom_{只数}_membership）",
    )
    parser.add_argument(
        "--start", default="2016-12-12", help="首期调样日（仅文件尚无期别时生效）"
    )
    args = parser.parse_args()
    build(Path(args.out), date.fromisoformat(args.start))


if __name__ == "__main__":
    main()
