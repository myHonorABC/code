"""把可更新池的起始期别统一到 2016 年最后一期。

用法::

    PYTHONPATH=src python scripts/trim_pool_start.py            # 预览
    PYTHONPATH=src python scripts/trim_pool_start.py --apply    # 落盘并重建并集
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_CACHE = ROOT / "data_cache"
CONFIGS = ROOT / "configs"

#: 成分时间轴文件名前缀 → 指数代码（与 web.service.MEMBERSHIP_PREFIX_CODES 保持一致）
PREFIX_CODES = {
    "cyb50": "399673",
    "sh50": "000016",
    "star50": "000688",
    "hs300": "000300",
    "zz500": "000905",
    "zz800": "000906",
    "zz1000": "000852",
    "sh180": "000010",
    "bj50": "899050",
}


def union_path(stem: str) -> Path | None:
    if not stem.endswith("_membership"):
        return None
    prefix = stem[: -len("_membership")]
    code = PREFIX_CODES.get(prefix)
    if code is None:
        return None
    return CONFIGS / f"{prefix}_dynamic_{code}.txt"


def main(apply: bool) -> None:
    from quant_trader.data.pool_maintenance import trim_start_at_year_end

    files = sorted(DATA_CACHE.glob("*_membership.json"))
    total_removed = 0
    for path in files:
        result = trim_start_at_year_end(
            path,
            log=(lambda message: print("  ", message)) if apply else None,
        )
        if not apply and result["removed"]:
            print(
                f"{path.name}: 将删除 {result['removed']} 期，"
                f"起始改为 {result['cutoff']}（剩余 {result['periods']} 期）"
            )
        total_removed += result["removed"]
        if apply:
            target = union_path(path.stem)
            if target is not None:
                data = json.loads(path.read_text(encoding="utf-8"))
                symbols = sorted({s for members in data.values() for s in members})
                target.write_text("\n".join(symbols) + "\n", encoding="utf-8")
                print(f"   并集 {len(symbols)} 只 -> {target.name}")
    print(f"{'已裁剪' if apply else '待裁剪'} {len(files)} 个池文件，共 {total_removed} 期")


if __name__ == "__main__":
    main("--apply" in sys.argv)
