"""池成分时间轴的维护工具。

目前只提供一件事：把时间轴的起始期别统一到某年最后一期（默认 2016 年），
用于剔除早期重建不准的成分；并给出需要同步重建的并集文件路径。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable


def trim_start_at_year_end(
    membership_file: str | Path,
    *,
    year: int = 2016,
    log: Callable[[str], None] | None = None,
) -> dict:
    """删除早于 ``year`` 年最后一期的所有期别；文件未变化时不写入。

    返回值含 ``cutoff``（该年最后一期）、``removed``（删除的期数）、
    ``periods``（剩余期数）。若整份时间轴都在该年之后，则 ``cutoff`` 为空、不改动。
    """

    log = log or (lambda _message: None)
    path = Path(membership_file)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"file": path.name, "cutoff": "", "removed": 0, "periods": 0}
    if not isinstance(raw, dict) or not raw:
        return {"file": path.name, "cutoff": "", "removed": 0, "periods": 0}

    year_end = f"{year}-12-31"
    cutoff = max((day for day in raw if day <= year_end), default="")
    if not cutoff:
        return {"file": path.name, "cutoff": "", "removed": 0, "periods": len(raw)}
    removed = sorted(day for day in raw if day < cutoff)
    if not removed:
        return {
            "file": path.name,
            "cutoff": cutoff,
            "removed": 0,
            "periods": len(raw),
        }
    for day in removed:
        raw.pop(day)
    path.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    log(
        f"{path.name}：裁剪 {len(removed)} 期（{removed[0]} ~ {removed[-1]}），"
        f"起始期别改为 {cutoff}，剩余 {len(raw)} 期"
    )
    return {
        "file": path.name,
        "cutoff": cutoff,
        "removed": len(removed),
        "periods": len(raw),
    }
