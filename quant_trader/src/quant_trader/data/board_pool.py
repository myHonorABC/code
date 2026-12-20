"""板块池（市值前 N）与静态抽样池（固定种子）的重建。

文件名约定：
- ``board_{板块}_{只数}_membership.json``，如 ``board_cyb_50_membership.json``
- ``static_{只数}_s{种子}_membership.json``，如 ``static_20_s7_membership.json``

板块池按「第二个周一」在 6 月 / 12 月重排，静态池只在起始日抽样一次。
市值口径取 ``data_cache/marketcap_hist/{code}_{market}.parquet`` 的 ``total_mv``。
"""

from __future__ import annotations

import bisect
import calendar
import json
import random
import re
from datetime import date
from pathlib import Path
from typing import Any, Callable

import pandas as pd

#: 板块前缀 → (中文名, 代码前缀)。``csi`` 表示沪深全市场（不含北证）。
BOARD_PREFIXES: dict[str, tuple[str, tuple[str, ...]]] = {
    "cyb": ("创业板", ("300", "301")),
    "star": ("科创板", ("688", "689")),
    "sh_main": ("沪市主板", ("60",)),
    "sz_main": ("深市主板", ("00",)),
    "bj": ("北证", ("92", "8", "4")),
    "csi": ("沪深全市场", ("00", "30", "60", "68")),
}

_MARKET_SUFFIX = {"SH": ".SH", "SZ": ".SZ", "BJ": ".BJ"}

#: 各市场真实股票代码前缀（用于剔除市值缓存里混入的指数 / 重复标的，如 000001.SH）
_STOCK_PREFIXES: dict[str, tuple[str, ...]] = {
    "SH": ("60", "688", "689"),
    "SZ": ("00", "30"),
    "BJ": ("92", "8", "4"),
}


def _is_stock(symbol: str) -> bool:
    code, _, market = symbol.partition(".")
    return code.startswith(_STOCK_PREFIXES.get(market, ()))


#: 新建池（文件尚不存在）时的首个期别，与项目其他成分时间轴保持一致
DEFAULT_START = date(2017, 9, 18)

BOARD_FILE_RE = re.compile(r"^board_(?P<board>[a-z_]+)_(?P<size>\d+)_membership$")
STATIC_FILE_RE = re.compile(r"^static_(?P<size>\d+)_s(?P<seed>\d+)_membership$")


def parse_pool_stem(stem: str) -> dict[str, Any] | None:
    """解析池文件名，返回重建所需的规格；无法识别时返回 None。"""

    board = BOARD_FILE_RE.match(stem)
    if board and board.group("board") in BOARD_PREFIXES:
        name, prefixes = BOARD_PREFIXES[board.group("board")]
        return {
            "kind": "board",
            "board": board.group("board"),
            "label": f"{name}市值池{board.group('size')}只",
            "prefixes": prefixes,
            "size": int(board.group("size")),
        }
    static = STATIC_FILE_RE.match(stem)
    if static:
        return {
            "kind": "static",
            "label": f"静态抽样{static.group('size')}只（种子 {static.group('seed')}）",
            "size": int(static.group("size")),
            "seed": int(static.group("seed")),
        }
    return None


def _second_monday(year: int, month: int) -> date:
    mondays = [
        date(year, month, day)
        for day in range(1, calendar.monthrange(year, month)[1] + 1)
        if date(year, month, day).weekday() == 0
    ]
    return mondays[1]


def _semi_dates(start: date, end: date) -> list[date]:
    """start ~ end 之间的 6 月 / 12 月第二个周一。"""

    out: list[date] = []
    for year in range(start.year, end.year + 1):
        for month in (6, 12):
            day = _second_monday(year, month)
            if start <= day <= end:
                out.append(day)
    return out


def _load_caps(cache_dir: Path) -> dict[str, tuple[list, list]]:
    """一次性读入全部市值序列（code → (日期列表, 市值列表)），避免逐期重复读盘。"""

    out: dict[str, tuple[list, list]] = {}
    for path in (cache_dir / "marketcap_hist").glob("*.parquet"):
        try:
            code, market = path.stem.split("_", 1)
            df = pd.read_parquet(path, columns=["datetime", "total_mv"]).sort_values(
                "datetime"
            )
        except (OSError, ValueError):
            continue
        if df.empty:
            continue
        symbol = f"{code}{_MARKET_SUFFIX.get(market, '.' + market)}"
        out[symbol] = (df["datetime"].tolist(), df["total_mv"].tolist())
    return out


def _snapshot(caps: dict[str, tuple[list, list]], day: date) -> dict[str, float]:
    """某交易日之前最近一次的总市值快照（code → 市值，带市场后缀）。"""

    moment = pd.Timestamp(day)
    out: dict[str, float] = {}
    for symbol, (dates, values) in caps.items():
        index = bisect.bisect_right(dates, moment) - 1
        if index >= 0:
            out[symbol] = float(values[index])
    return out


def _top(pool: dict[str, float], prefixes: tuple[str, ...], size: int) -> list[str]:
    ranked = sorted(
        (
            (symbol, cap)
            for symbol, cap in pool.items()
            if _is_stock(symbol) and symbol.split(".")[0].startswith(prefixes)
        ),
        key=lambda item: item[1],
        reverse=True,
    )
    return [symbol for symbol, _ in ranked[:size]]


def rebuild(
    pool_path: Path,
    cache_dir: Path,
    today: date,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """按文件名规格重建池文件；有变化才写回。"""

    say = log or (lambda _msg: None)
    spec = parse_pool_stem(pool_path.stem)
    if spec is None:
        raise ValueError(f"无法识别的池文件名：{pool_path.name}")
    try:
        existing: dict[str, list[str]] = json.loads(pool_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = {}
    dates = sorted(existing)
    start = date.fromisoformat(dates[0]) if dates else DEFAULT_START
    caps = _load_caps(cache_dir)

    if spec["kind"] == "static":
        pool = _snapshot(caps, start)
        pool_day = start
        universe = sorted(symbol for symbol in pool if _is_stock(symbol))
        if len(universe) < spec["size"]:
            raise ValueError(
                f"可用于抽样的股票（{len(universe)} 只）少于目标只数 {spec['size']}，"
                "请先下载市值数据"
            )
        picked = random.Random(spec["seed"]).sample(universe, spec["size"])
        rebuilt = {start.isoformat(): sorted(picked)}
        changed = rebuilt != existing
        if changed:
            pool_path.write_text(
                json.dumps(rebuilt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        say(f"静态抽样：{'已重抽' if changed else '抽样结果未变'}（市值截至 {pool_day}）")
        return {
            "changed": changed,
            "kind": "static",
            "label": spec["label"],
            "periods": 1,
            "count": len(picked),
            "added": [],
            "removed": [],
        }

    # 板块池：保留已有期别，按规则补到最新
    plan = list(dates) + [
        day.isoformat()
        for day in _semi_dates((date.fromisoformat(dates[-1]) if dates else start), today)
        if day.isoformat() not in existing
    ]
    if not dates:
        plan = [start.isoformat()] + [d.isoformat() for d in _semi_dates(start, today)]

    rebuilt: dict[str, list[str]] = {}
    for text in plan:
        day = date.fromisoformat(text)
        pool = _snapshot(caps, day)
        picked = _top(pool, spec["prefixes"], spec["size"])
        if not picked:
            say(f"跳过 {text}：该板块无可用市值数据")
            continue
        if len(picked) < spec["size"]:
            say(f"{text}：可用股票不足，实际 {len(picked)} / {spec['size']} 只")
        rebuilt[text] = picked

    if not rebuilt:
        raise ValueError("未能生成任何期别，请先执行行情 / 市值下载")

    last_before = dates[-1] if dates else ""
    changed = rebuilt != existing
    if changed:
        pool_path.write_text(
            json.dumps(rebuilt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    latest = sorted(rebuilt)[-1]
    before = set(existing.get(last_before, []))
    after = set(rebuilt[latest])
    say(
        f"板块池：{'已重建' if changed else '成分未变'}，共 {len(rebuilt)} 期，"
        f"最后期别 {latest} {len(after)} 只"
    )
    return {
        "changed": changed,
        "kind": "board",
        "label": spec["label"],
        "periods": len(rebuilt),
        "new_date": latest,
        "count": len(after),
        "added": sorted(after - before),
        "removed": sorted(before - after),
    }
