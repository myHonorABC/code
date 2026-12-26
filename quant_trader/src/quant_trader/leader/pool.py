"""行业龙头动态股票池：申万一级行业内综合打分识别龙头。

龙头不是简单地取"市值最大的几只"，而是在每个申万一级行业内对

    总市值 / 净利润 / ROE / 净利润增速

四个因子做百分位打分后加权（权重由 S1 市值主导 → S5 质量主导 五套方案给出），
再按行业容量分配名额，凑成指定规模，保证行业尽量分散。

龙头会按固定频率重新检测（每年 / 每半年首个交易日），检测时只使用当日可见数据
（PIT 年报基本面 + 当日价格折算的历史市值），产出成分时间轴
``data_cache/leader_*_membership.json``，可直接作为回测的标的池。
"""

from __future__ import annotations

import json
import math
import random
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import pandas as pd

from quant_trader.strategy.base import is_index_symbol

PROJECT_ROOT = Path(__file__).resolve().parents[3]
CACHE_DIR = PROJECT_ROOT / "data_cache"
SINA_FILE = CACHE_DIR / "stock_industry.json"
CAP_FILE = CACHE_DIR / "stock_marketcap.json"
SW_MEMBERS = PROJECT_ROOT / "data_industry" / "sw_members.csv"
FUND_DIR = PROJECT_ROOT / "data_fundamentals_pit"
REGISTRY_NAME = "leader_pools.json"

#: 常用股票池规模
SIZES = (20, 50, 100, 200)

#: 5 套龙头定义，权重顺序 =（总市值, 净利润, ROE, 净利润增速）
SCHEMES: list[tuple[str, tuple[float, float, float, float]]] = [
    ("S1 市值主导", (0.70, 0.15, 0.10, 0.05)),
    ("S2 偏市值", (0.55, 0.20, 0.15, 0.10)),
    ("S3 均衡", (0.45, 0.25, 0.20, 0.10)),
    ("S4 偏盈利", (0.35, 0.30, 0.25, 0.10)),
    ("S5 质量主导", (0.25, 0.25, 0.30, 0.20)),
]

#: 龙头重检频率：annual = 每年首个交易日；semi = 每半年（1 月 + 7 月）首个交易日；
#: biennial = 每两年首个交易日（只在锚点年起算的偶数年重排）
DETECT_LABELS = {
    "annual": "年度重检",
    "semi": "半年度重检",
    "biennial": "两年重检",
    "m18": "1.5 年重检",
}
DETECT_CHOICES = ("annual", "semi", "biennial", "m18")

#: 入池过滤：上市够早、最新行情够新、K 线够多，避免次新股噪声
POOL_MIN_LAST_BAR = date(2026, 9, 1)
POOL_MIN_BARS = 800
POOL_LISTED_BY = date(2023, 6, 30)

#: 历史每日总市值缓存目录（``marketcap_hist/{code}_{market}.parquet``）
HIST_CAP_DIR = "marketcap_hist"

_NAME_RE = re.compile(r"^(\d{6})_(SH|SZ|BJ)_qfq_xueqiu\.parquet$")

_REGISTRY_LOCK = threading.Lock()


@dataclass
class LeaderPoolSpec:
    """一次龙头池生成的完整参数。"""

    size: int = 20
    scheme: int = 3
    weights: tuple[float, float, float, float] | None = None
    detect: str = "annual"
    start: date = date(2017, 1, 1)
    end: date = date(2026, 12, 10)
    anchor: date | None = None
    seed: int = 20261216
    output: str = ""
    #: 候选集限定板块（空 = 全市场；取值见 ``data.board_pool.BOARD_PREFIXES``，
    #: 如 cyb / star / bj），用于生成"某板块内的 S3 均衡池"
    board: str = ""
    #: 只允许在该日期之前上市的股票入池（None 表示不限制，适合长周期回测）
    listed_by: date | None = POOL_LISTED_BY
    #: 检测时点前至少需要的交易日数量（决定"不算次新股"的门槛）
    min_bars: int = POOL_MIN_BARS
    #: 行业配额是否按每个检测日的实际可用股票动态分配（长周期与早期样本必需）
    dynamic_slots: bool = False

    # -------------------------------------------------------------- 派生属性
    def resolved_weights(self) -> tuple[float, float, float, float]:
        if self.weights:
            total = sum(float(w) for w in self.weights)
            if total <= 0:
                raise ValueError("龙头权重之和必须大于 0")
            return tuple(float(w) / total for w in self.weights)  # type: ignore[return-value]
        if not 1 <= int(self.scheme) <= len(SCHEMES):
            raise ValueError(f"龙头定义只能是 1~{len(SCHEMES)} 或自定义权重")
        return SCHEMES[int(self.scheme) - 1][1]

    @property
    def scheme_label(self) -> str:
        if self.weights:
            return "自定义权重"
        return SCHEMES[int(self.scheme) - 1][0]

    def resolved_anchor(self) -> date:
        """首个检测日：默认取开始日之前的最后一个交易日所在日期。"""

        return self.anchor or (self.start - timedelta(days=1))

    def resolved_output(self) -> str:
        """成分时间轴文件名（强制 ``*_membership.json`` 结尾，便于下拉识别）。"""

        name = Path(str(self.output or "").strip()).name
        if not name:
            base = (
                f"leader_custom_{self.size}"
                if self.weights
                else f"leader_dyn_{self.size}_{int(self.scheme)}"
            )
            if self.detect == "semi":
                base += "_semi"
            elif self.detect == "biennial":
                base += "_biennial"
            elif self.detect == "m18":
                base += "_m18"
            name = f"{base}_membership.json"
        if not name.lower().endswith(".json"):
            name += ".json"
        if not name.lower().endswith("_membership.json"):
            name = f"{name[: -len('.json')]}_membership.json"
        return name


# ------------------------------------------------------------------ 股票池数据
def _cache_dir(root: Path | str | None) -> Path:
    return Path(root).resolve() / "data_cache" if root else CACHE_DIR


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


def sw_map(sw_members: Path = SW_MEMBERS) -> tuple[dict[str, str], dict[str, str]]:
    """申万一级行业分类：symbol -> 行业名 / 股票名。"""

    frame = pd.read_csv(sw_members, dtype={"code": str})
    sector: dict[str, str] = {}
    names: dict[str, str] = {}
    for code, name, industry in zip(frame["code"], frame["name"], frame["industry_name"]):
        code = str(code).zfill(6)
        market = "SH" if code.startswith(("6", "9")) else ("BJ" if code.startswith(("4", "8")) else "SZ")
        symbol = f"{code}.{market}"
        sector[symbol] = str(industry).strip()
        names[symbol] = str(name).replace(" ", "")
    return sector, names


def load_marketcap(cache: Path = CACHE_DIR) -> dict[str, float]:
    """当前总市值（元）：新浪行业快照（万元 → 元）+ 雪球补齐。"""

    caps: dict[str, float] = {}
    sina_file = cache / SINA_FILE.name
    if sina_file.exists():
        sina = json.loads(sina_file.read_text(encoding="utf-8"))
        for symbol, meta in sina.items():
            value = meta.get("mktcap") or 0.0
            if value > 0:
                caps[symbol] = float(value) * 1e4
    cap_file = cache / CAP_FILE.name
    if cap_file.exists():
        extra = json.loads(cap_file.read_text(encoding="utf-8"))
        for symbol, value in extra.items():
            if value:
                caps[symbol] = float(value)
    return caps


def load_marketcap_history(cache: Path = CACHE_DIR) -> dict[str, pd.Series]:
    """逐只历史每日总市值（元），symbol -> 按日期升序的 Series。

    数据来自 ``data_cache/marketcap_hist/{code}_{market}.parquet``
    （百度估值接口抓取，抓取脚本 ``scripts/fetch_history_marketcap.py``）。
    缺失时返回空字典，调用方回退到"当前市值 / 当前价 × 历史价"的近似口径。
    """

    result: dict[str, pd.Series] = {}
    hist_dir = Path(cache) / HIST_CAP_DIR
    if not hist_dir.is_dir():
        return result
    for path in hist_dir.glob("*.parquet"):
        parts = path.stem.split("_")
        if len(parts) != 2:
            continue
        try:
            frame = pd.read_parquet(path)
        except Exception:  # noqa: BLE001 - 单只损坏不影响整体
            continue
        if frame.empty or "datetime" not in frame.columns or "total_mv" not in frame.columns:
            continue
        values = pd.Series(
            frame["total_mv"].to_numpy(dtype=float),
            index=pd.to_datetime(frame["datetime"]),
        )
        result[f"{parts[0]}.{parts[1]}"] = values[
            ~values.index.duplicated(keep="last")
        ].sort_index()
    return result


def cached_symbols(cache: Path = CACHE_DIR) -> list[str]:
    """本地已缓存日线的 A 股普通股票列表。"""

    symbols: list[str] = []
    for path in cache.glob("*_qfq_xueqiu.parquet"):
        match = _NAME_RE.match(path.name)
        if match is None:
            continue
        symbol = f"{match.group(1)}.{match.group(2)}"
        if _is_common_stock(symbol):
            symbols.append(symbol)
    return sorted(symbols)


def load_pool(
    cache: Path = CACHE_DIR,
    sw_members: Path | None = None,
    *,
    listed_by: date | None = POOL_LISTED_BY,
    min_bars: int = POOL_MIN_BARS,
    min_last_bar: date = POOL_MIN_LAST_BAR,
    log: Callable[[str], None] | None = None,
) -> tuple[dict[str, dict], dict[str, list[str]], dict[str, float]]:
    """申万行业映射 + 按行业归集的可用股票池 + 当前总市值。"""

    log = log or (lambda message: None)
    sector_file = Path(sw_members) if sw_members else cache.parent / "data_industry" / "sw_members.csv"
    if not sector_file.exists():
        sector_file = SW_MEMBERS
    sector, names = sw_map(sector_file)
    caps = load_marketcap(cache)
    by_industry: dict[str, list[str]] = {}
    meta: dict[str, dict] = {}
    dropped = 0
    for symbol in cached_symbols(cache):
        industry = sector.get(symbol)
        name = names.get(symbol, "")
        if not industry or not name:
            dropped += 1
            continue
        if "ST" in name.upper() or "退" in name:
            dropped += 1
            continue
        code, _, market = symbol.partition(".")
        path = cache / f"{code}_{market}_qfq_xueqiu.parquet"
        try:
            frame = pd.read_parquet(path, columns=["datetime"])
        except Exception:  # noqa: BLE001 - 单只股票损坏不影响整体
            dropped += 1
            continue
        if frame.empty:
            dropped += 1
            continue
        stamps = pd.to_datetime(frame["datetime"])
        if listed_by is not None and stamps.min().date() > listed_by:
            dropped += 1
            continue
        if stamps.max().date() < min_last_bar:
            dropped += 1
            continue
        if len(stamps) < min_bars:
            dropped += 1
            continue
        by_industry.setdefault(industry, []).append(symbol)
        meta[symbol] = {"name": name, "industry": industry}
    total = sum(len(members) for members in by_industry.values())
    log(f"股票池：{total} 只 / {len(by_industry)} 个申万一级行业（剔除 {dropped} 只）")
    return meta, by_industry, caps


def load_prices(symbols: list[str], cache: Path = CACHE_DIR) -> pd.DataFrame:
    """前复权收盘价面板（index=交易日, columns=股票），停牌日按前值填充。"""

    series: dict[str, pd.Series] = {}
    for symbol in symbols:
        code, _, market = symbol.partition(".")
        path = cache / f"{code}_{market}_qfq_xueqiu.parquet"
        frame = pd.read_parquet(path, columns=["datetime", "close"])
        values = pd.Series(
            frame["close"].to_numpy(dtype=float),
            index=pd.to_datetime(frame["datetime"]).to_numpy(),
        )
        series[symbol] = values[~values.index.duplicated(keep="last")]
    panel = pd.DataFrame(series).sort_index()
    return panel.ffill()


def load_fundamentals(
    fund_dir: Path = FUND_DIR,
    *,
    log: Callable[[str], None] | None = None,
) -> dict[str, list[tuple[pd.Timestamp, float, float, float]]]:
    """逐股 PIT 年报基本面：[(公告日, ROE, 净利润, 净利润同比), ...] 按公告日升序。

    只取年报（报告期 12-31），避免季报累计口径不同导致的排名噪声，
    也让"行业龙头"的判断基于完整年度经营结果。
    """

    log = log or (lambda message: None)
    records: dict[str, list[tuple[pd.Timestamp, float, float, float]]] = {}
    files = sorted(Path(fund_dir).glob("fundamentals_*.csv"))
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
            if pd.isna(ann) or pd.isna(end) or end.month != 12:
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
    log(f"基本面：{len(records)} 只股票，{len(files)} 个报告期文件")
    return records


# ------------------------------------------------------------------ 龙头检测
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


def _rebalance_days(
    panel: pd.DataFrame,
    start: date,
    end: date,
    anchor: date,
    detect: str,
) -> list[pd.Timestamp]:
    """检测日：锚点日 + 区间内每年 / 每半年 / 每两年 / 每 18 个月的首个交易日。"""

    stamps = pd.DatetimeIndex(panel.index)
    days: list[pd.Timestamp] = []
    earlier = stamps[stamps <= pd.Timestamp(anchor)]
    if len(earlier):
        days.append(earlier[-1])
    elif len(stamps):
        days.append(stamps[0])
    if detect == "m18":
        # 锚点所在月起，每 18 个月的首个交易日
        targets: list[tuple[int, int]] = []
        base = anchor.year * 12 + anchor.month - 1
        step_index = 0
        while True:
            index = base + 18 * step_index
            year, month0 = divmod(index, 12)
            if year > end.year:
                break
            if year >= start.year:
                targets.append((year, month0 + 1))
            step_index += 1
    else:
        months = (1, 7) if detect == "semi" else (1,)
        step = 2 if detect == "biennial" else 1
        targets = [
            (year, month)
            for year in range(start.year, end.year + 1)
            if not (year - anchor.year) % step
            for month in months
        ]
    for year, month in targets:
        later = stamps[stamps >= pd.Timestamp(date(year, month, 1))]
        if len(later) == 0:
            continue
        day = later[0]
        if day > pd.Timestamp(end):
            continue
        if days and day <= days[-1]:
            continue
        days.append(day)
    return days


def _industry_rankings(
    day: pd.Timestamp,
    day_pos: int,
    by_industry: dict[str, list[str]],
    panel: pd.DataFrame,
    records: dict,
    caps: dict[str, float],
    caps_hist: dict[str, pd.Series],
    weights: tuple[float, float, float, float],
    first_pos: dict[str, int],
    min_bars: int,
) -> dict[str, list[str]]:
    """当日各行业按综合得分排序的龙头名单（第一名在前）。

    总市值优先用历史每日市值序列 as-of 当日；缺失（如北交所无历史市值）
    时回退为"当前市值 / 当前价 × 历史价"的近似。检测时点前不足
    ``min_bars`` 个交易日的股票视为次新股，不参与龙头评选。
    """

    row = panel.loc[day]
    last = panel.iloc[-1]
    snapshot = _snapshot(records, day)
    cap_day: dict[str, float] = {}
    for symbol in row.index:
        price = float(row[symbol])
        if not math.isfinite(price):
            continue
        if day_pos - first_pos.get(symbol, day_pos) < min_bars:
            continue
        series = caps_hist.get(symbol)
        value = float("nan")
        if series is not None and len(series):
            value = float(series.asof(day))
        if not math.isfinite(value) or value <= 0:
            close_now = float(last[symbol])
            mktcap_now = caps.get(symbol, 0.0)
            if mktcap_now > 0 and math.isfinite(close_now) and close_now > 0:
                # 股本近似恒定：当前市值 / 当前价 × 历史价 = 历史市值
                value = mktcap_now / close_now * price
        if math.isfinite(value) and value > 0:
            cap_day[symbol] = value

    w_cap, w_profit, w_roe, w_growth = weights
    nan3 = (float("nan"),) * 3
    rankings: dict[str, list[str]] = {}
    for industry, members in by_industry.items():
        pool = [s for s in members if s in cap_day]
        if not pool:
            continue
        cap_rank = _pct_rank({s: cap_day[s] for s in pool})
        profit_rank = _pct_rank({s: snapshot.get(s.split(".")[0], nan3)[1] for s in pool})
        roe_rank = _pct_rank({s: snapshot.get(s.split(".")[0], nan3)[0] for s in pool})
        growth_rank = _pct_rank({s: snapshot.get(s.split(".")[0], nan3)[2] for s in pool})
        score = {
            s: (
                w_cap * cap_rank.get(s, 0.0)
                + w_profit * profit_rank.get(s, 0.0)
                + w_roe * roe_rank.get(s, 0.0)
                + w_growth * growth_rank.get(s, 0.0)
            )
            for s in pool
        }
        rankings[industry] = sorted(pool, key=lambda s: (-score[s], -cap_day[s]))
    return rankings


def _slots_from_capacity(size: int, capacity: dict[str, int], seed: int) -> dict[str, int]:
    """按行业容量均分配额，剩余名额继续轮转，凑满规模且行业分散。"""

    rng = random.Random(seed)
    industries = sorted(capacity)
    capacity = {industry: max(int(capacity[industry]), 0) for industry in industries}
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


def _slot_allocation(size: int, by_industry: dict[str, list[str]], seed: int) -> dict[str, int]:
    """行业配额：按行业容量均分，剩余名额继续轮转分配，凑满规模且行业分散。"""

    return _slots_from_capacity(
        size, {industry: len(members) for industry, members in by_industry.items()}, seed
    )


# ------------------------------------------------------------------ 生成与登记
def pool_label(size: int, scheme_label: str, detect: str) -> str:
    """下拉框展示名。"""

    return f"行业龙头{size}只（{scheme_label}·{DETECT_LABELS.get(detect, detect)}）"


def _filter_board(
    pool_data: tuple, board: str, log: Callable[[str], None] | None = None
) -> tuple:
    """把选池候选集限制在指定板块（创业板 / 科创板 / 北证等）。

    板块前缀直接取自 ``data.board_pool.BOARD_PREFIXES``，与板块市值池共用一套
    口径；``board`` 为空时原样返回，即维持全市场选股。
    """

    if not board:
        return pool_data
    from quant_trader.data.board_pool import BOARD_PREFIXES

    if board not in BOARD_PREFIXES:
        raise ValueError(f"未知板块 {board}，可选：{'、'.join(BOARD_PREFIXES)}")
    label, prefixes = BOARD_PREFIXES[board]
    meta, by_industry, caps, panel, records, caps_hist = pool_data
    keep = {
        symbol for symbol in panel.columns if symbol.partition(".")[0].startswith(prefixes)
    }
    if not keep:
        raise ValueError(f"板块 {label} 在本地行情缓存里没有可用标的")
    if log:
        log(f"候选集限定为{label}：{len(keep)} 只（全市场 {len(panel.columns)} 只）")
    filtered_industry = {
        industry: [s for s in symbols if s in keep]
        for industry, symbols in by_industry.items()
    }
    return (
        {s: v for s, v in meta.items() if s in keep},
        {k: v for k, v in filtered_industry.items() if v},
        {s: v for s, v in caps.items() if s in keep},
        panel[[s for s in panel.columns if s in keep]],
        records,
        {s: v for s, v in caps_hist.items() if s in keep},
    )


def load_pool_data(
    cache: Path = CACHE_DIR,
    *,
    listed_by: date | None = POOL_LISTED_BY,
    min_bars: int = POOL_MIN_BARS,
    log: Callable[[str], None] | None = None,
) -> tuple[
    dict[str, dict],
    dict[str, list[str]],
    dict[str, float],
    pd.DataFrame,
    dict,
    dict[str, pd.Series],
]:
    """一次性载入选池所需的全部数据（股票池、市值、价格面板、PIT 基本面）。

    批量生成多套参数时复用同一份数据，避免重复读盘。
    返回的最后一个元素是历史每日总市值序列（可能为空，缺该数据时回退近似）。
    """

    meta, by_industry, caps = load_pool(
        cache, listed_by=listed_by, min_bars=min_bars, log=log
    )
    if not meta:
        raise ValueError("本地没有可用的行情缓存，请先下载 A 股日线数据")
    panel = load_prices(sorted(meta), cache)
    records = load_fundamentals(Path(cache).parent / "data_fundamentals_pit", log=log)
    caps_hist = load_marketcap_history(cache)
    hit = sum(1 for symbol in meta if symbol in caps_hist)
    if log:
        log(f"历史市值：{hit}/{len(meta)} 只命中，其余回退为价格×股本近似")
    return meta, by_industry, caps, panel, records, caps_hist


def build_pool(
    spec: LeaderPoolSpec,
    *,
    root: Path | str | None = None,
    pool_data: tuple | None = None,
    log: Callable[[str], None] | None = None,
    progress: Callable[[float, str | None], None] | None = None,
) -> dict:
    """按参数生成龙头成分时间轴并登记到 ``leader_pools.json``。

    返回的字典包含规模、方案、行业覆盖、并集、换出统计与完整成员明细，
    可直接用于回测（``membership_file`` 指向生成的 JSON）。
    """

    log = log or (lambda message: None)
    set_progress = progress or (lambda value, message=None: None)

    if spec.detect not in DETECT_CHOICES:
        raise ValueError(f"龙头重检频率只能是 {DETECT_CHOICES}")
    if int(spec.size) <= 0:
        raise ValueError("股票数量必须大于 0")
    if spec.end < spec.start:
        raise ValueError("结束日期不能早于开始日期")

    weights = spec.resolved_weights()
    anchor = spec.resolved_anchor()
    cache = _cache_dir(root)

    if pool_data is None:
        set_progress(0.02, "扫描本地行情与行业分类")
        pool_data = load_pool_data(
            cache, listed_by=spec.listed_by, min_bars=spec.min_bars, log=log
        )
    pool_data = _filter_board(pool_data, spec.board, log)
    meta, by_industry, caps, panel, records, caps_hist = pool_data

    set_progress(0.46, "确定龙头检测日")
    days = _rebalance_days(panel, spec.start, spec.end, anchor, spec.detect)
    if not days:
        raise ValueError("区间内没有可用的龙头检测日，请检查起止日期与行情缓存")
    log(
        f"检测日 {len(days)} 个（{days[0].date()} ~ {days[-1].date()}），"
        f"方案 {spec.scheme_label}，权重 {tuple(round(w, 2) for w in weights)}"
    )

    size = int(spec.size)
    capacity = sum(len(members) for members in by_industry.values())
    if size > capacity:
        log(f"股票池容量不足：需求 {size} 只，实际按 {capacity} 只生成")
        size = capacity
    slots = _slot_allocation(size, by_industry, spec.seed + size * 31 + int(spec.scheme))

    # 检测日之前需要满足的最少交易日数（用于剔除次新股）
    first_pos: dict[str, int] = {}
    for symbol in panel.columns:
        valid = panel[symbol].notna().to_numpy()
        if valid.any():
            first_pos[symbol] = int(valid.argmax())
    positions = {day: int(panel.index.get_loc(day)) for day in days}

    membership: dict[str, list[str]] = {}
    total = len(days)
    for index, day in enumerate(days, 1):
        # 长周期模式：本地行情恰好从回测起点开始，"上市满一年"无从判断，
        # 此时门槛不超过当日可用历史长度，避免起始一两年出现空池
        bars_required = spec.min_bars
        if spec.listed_by is None:
            bars_required = min(spec.min_bars, positions[day])
        rankings = _industry_rankings(
            day,
            positions[day],
            by_industry,
            panel,
            records,
            caps,
            caps_hist,
            weights,
            first_pos,
            bars_required,
        )
        day_slots = slots
        if spec.dynamic_slots:
            day_slots = _slots_from_capacity(
                size,
                {industry: len(symbols) for industry, symbols in rankings.items()},
                spec.seed + size * 31 + int(spec.scheme),
            )
        picked: list[str] = []
        for industry in sorted(day_slots):
            need = day_slots[industry]
            if need <= 0:
                continue
            picked.extend(rankings.get(industry, [])[:need])
        membership[day.date().isoformat()] = sorted(picked)
        set_progress(0.46 + 0.48 * index / total, f"龙头检测 {day.date()}")

    out_name = spec.resolved_output()
    out_path = cache / out_name
    existing = _read_membership(out_path)
    changed = existing != membership
    diff = _membership_diff(existing, membership)
    if changed:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(membership, ensure_ascii=False, indent=1), encoding="utf-8"
        )

    ordered = sorted(membership)
    churn: list[dict] = []
    for prev, cur in zip(ordered, ordered[1:]):
        before, after = set(membership[prev]), set(membership[cur])
        churn.append(
            {
                "date": cur,
                "added": sorted(after - before),
                "removed": sorted(before - after),
                "kept": len(before & after),
            }
        )
    union = sorted({symbol for members in membership.values() for symbol in members})
    industries_used = sorted({meta[s]["industry"] for s in union if s in meta})
    avg_members = sum(len(v) for v in membership.values()) / max(len(membership), 1)
    removed_total = sum(len(item["removed"]) for item in churn)
    churn_avg = removed_total / max(len(churn), 1)

    entry: dict = {
        "name": out_name,
        "label": pool_label(size, spec.scheme_label, spec.detect),
        "size": size,
        "scheme": int(spec.scheme),
        "scheme_label": spec.scheme_label,
        "weights": [round(w, 4) for w in weights],
        "board": spec.board,
        "detect": spec.detect,
        "detect_label": DETECT_LABELS[spec.detect],
        "start": spec.start.isoformat(),
        "end": spec.end.isoformat(),
        "listed_by": spec.listed_by.isoformat() if spec.listed_by else "",
        "min_bars": int(spec.min_bars),
        "dynamic_slots": bool(spec.dynamic_slots),
        "periods": len(membership),
        "start_period": ordered[0] if ordered else "",
        "end_period": ordered[-1] if ordered else "",
        "industries": industries_used,
        "industry_count": len(industries_used),
        "union_count": len(union),
        "avg_members": round(avg_members, 1),
        "churn_avg": round(churn_avg, 1),
        "churn_rate": round(churn_avg / max(avg_members, 1), 4),
        "churn": churn,
    }
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    registered = _registry_entry(out_name, cache)
    if changed or registered is None:
        entry["created_at"] = (registered or {}).get("created_at") or now
        entry["updated_at"] = now
        _upsert_registry(entry, cache)
    else:
        # 龙头名单没有调整：登记表与成分时间轴都保持原状
        entry["created_at"] = registered.get("created_at") or now
        entry["updated_at"] = registered.get("updated_at") or entry["created_at"]

    set_progress(0.99, "写入成分时间轴")
    status = "无变化" if not changed else ("已生成" if not existing else "已更新")
    log(
        f"{status}：{out_name} | {entry['periods']} 期 | "
        f"覆盖行业 {entry['industry_count']} 个 | 并集 {entry['union_count']} 只 | "
        f"平均在册 {entry['avg_members']:.1f} 只 | "
        f"年均换出 {entry['churn_avg']:.1f} 只（{entry['churn_rate']:.1%}）"
    )
    if changed:
        if existing:
            bits = []
            if diff["added_periods"]:
                bits.append(f"新增期别 {', '.join(diff['added_periods'])}")
            if diff["removed_periods"]:
                bits.append(f"删除期别 {len(diff['removed_periods'])} 个")
            if diff["history_changed"]:
                bits.append(f"历史期别调整 {len(diff['history_changed'])} 个")
            log(
                "调整明细："
                + ("；".join(bits) or "成分有调整")
                + f"（最后期别调入 {len(diff['added'])} 只、调出 {len(diff['removed'])} 只）"
            )
        else:
            log(f"首次生成：{out_name}（{entry['periods']} 期）")
    else:
        log(
            f"龙头名单与现有时间轴一致，文件未改动（最后期别 {entry['end_period']}）"
        )

    result = dict(entry)
    result["file"] = f"data_cache/{out_name}"
    result["members"] = membership
    result["rebalance_days"] = [day.date().isoformat() for day in days]
    result["changed"] = changed
    result.update(diff)
    return result


def extend_pool(
    spec: LeaderPoolSpec,
    output: str | Path,
    *,
    root: Path | str | None = None,
    log: Callable[[str], None] | None = None,
) -> dict:
    """在既有成分时间轴上追加缺失的检测期，历史期别不重算。

    与 ``build_pool`` 使用同一套行业内打分与配额规则，但只计算
    ``最后期别 + 1 天 ~ spec.end`` 之间的新检测日，避免重算历史导致名单漂移。
    """

    log = log or (lambda message: None)
    cache = _cache_dir(root)
    path = Path(output)
    if not path.is_absolute():
        path = cache / path.name
    existing = _read_membership(path)
    if not existing:
        return {"added": [], "file": str(path), "reason": "无历史时间轴"}
    last_day = date.fromisoformat(max(existing))
    if spec.end <= last_day:
        return {"added": [], "file": str(path), "reason": "已是最新"}

    meta, by_industry, caps, panel, records, caps_hist = load_pool_data(
        cache, listed_by=spec.listed_by, min_bars=spec.min_bars, log=log
    )
    days = [
        day
        for day in _rebalance_days(
            panel, last_day + timedelta(days=1), spec.end, last_day, spec.detect
        )
        if day.date() > last_day
    ]
    if not days:
        return {"added": [], "file": str(path), "reason": "区间内无新检测日"}

    weights = spec.resolved_weights()
    size = int(spec.size)
    capacity = sum(len(members) for members in by_industry.values())
    if size > capacity:
        log(f"股票池容量不足：需求 {size} 只，实际按 {capacity} 只生成")
        size = capacity
    slots = _slot_allocation(size, by_industry, spec.seed + size * 31 + int(spec.scheme))

    first_pos: dict[str, int] = {}
    for symbol in panel.columns:
        valid = panel[symbol].notna().to_numpy()
        if valid.any():
            first_pos[symbol] = int(valid.argmax())
    positions = {day: int(panel.index.get_loc(day)) for day in days}

    added: dict[str, list[str]] = {}
    for day in days:
        bars_required = spec.min_bars
        if spec.listed_by is None:
            bars_required = min(spec.min_bars, positions[day])
        rankings = _industry_rankings(
            day,
            positions[day],
            by_industry,
            panel,
            records,
            caps,
            caps_hist,
            weights,
            first_pos,
            bars_required,
        )
        day_slots = slots
        if spec.dynamic_slots:
            day_slots = _slots_from_capacity(
                size,
                {industry: len(symbols) for industry, symbols in rankings.items()},
                spec.seed + size * 31 + int(spec.scheme),
            )
        picked: list[str] = []
        for industry in sorted(day_slots):
            need = day_slots[industry]
            if need <= 0:
                continue
            picked.extend(rankings.get(industry, [])[:need])
        added[day.date().isoformat()] = sorted(picked)

    merged = dict(existing)
    merged.update(added)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    _refresh_registry(path.name, merged, meta, spec, cache)
    log(
        f"龙头池补检完成：{path.name} 新增 {len(added)} 期（{', '.join(sorted(added))}），"
        f"最后期别 {max(merged)}"
    )
    return {"added": sorted(added), "file": str(path), "last": max(merged)}


def _refresh_registry(
    name: str,
    membership: dict[str, list[str]],
    meta: dict[str, dict],
    spec: LeaderPoolSpec,
    cache: Path,
) -> None:
    """把补检后的期数、覆盖范围写回 ``leader_pools.json`` 的同名条目。"""

    entry = _registry_entry(name, cache)
    if entry is None:
        return
    ordered = sorted(membership)
    union = sorted({s for members in membership.values() for s in members})
    industries = sorted(
        {meta[s]["industry"] for s in union if s in meta and meta[s].get("industry")}
    )
    churn: list[dict] = []
    for prev, cur in zip(ordered, ordered[1:]):
        before, after = set(membership[prev]), set(membership[cur])
        churn.append(
            {
                "date": cur,
                "added": sorted(after - before),
                "removed": sorted(before - after),
                "count": len(after),
            }
        )
    avg_members = sum(len(membership[day]) for day in ordered) / max(len(ordered), 1)
    removed_total = sum(len(item["removed"]) for item in churn)
    churn_avg = removed_total / max(len(churn), 1)
    entry.update(
        {
            "periods": len(ordered),
            "start_period": ordered[0],
            "end_period": ordered[-1],
            "union_count": len(union),
            "industries": industries,
            "industry_count": len(industries),
            "avg_members": round(avg_members, 1),
            "churn_avg": round(churn_avg, 1),
            "churn_rate": round(churn_avg / max(avg_members, 1), 4),
            "churn": churn,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    _upsert_registry(entry, cache)


def ensure_pool_current(
    membership_file: str | Path,
    *,
    root: Path | str | None = None,
    log: Callable[[str], None] | None = None,
) -> dict:
    """确保龙头池已覆盖当前年份：过期则按原参数补检新年份的期别。

    非龙头池（无登记信息）或已是最新时直接返回，不做任何写入。
    """

    log = log or (lambda message: None)
    cache = _cache_dir(root)
    path = Path(membership_file)
    if not path.is_absolute():
        candidate = PROJECT_ROOT / path
        path = candidate if candidate.exists() else cache / path.name
    if not path.exists():
        return {"skipped": "文件不存在", "file": str(path)}
    entry = _registry_entry(path.name, cache)
    if not entry or not entry.get("size"):
        return {"skipped": "非龙头池", "file": str(path)}
    existing = _read_membership(path)
    if not existing:
        return {"skipped": "无期别", "file": str(path)}

    last_day = date.fromisoformat(max(existing))
    today = date.today()
    detect = str(entry.get("detect") or "annual")
    boundary = date(today.year, 7 if detect == "semi" and today.month >= 7 else 1, 1)
    if last_day >= boundary:
        return {"skipped": "已是最新", "file": str(path), "last": last_day.isoformat()}

    spec = LeaderPoolSpec(
        size=int(entry["size"]),
        scheme=int(entry.get("scheme") or 1),
        detect=detect,
        start=last_day + timedelta(days=1),
        end=today,
        anchor=last_day,
        listed_by=date.fromisoformat(str(entry["listed_by"])) if entry.get("listed_by") else None,
        min_bars=int(entry.get("min_bars") or POOL_MIN_BARS),
        dynamic_slots=bool(entry.get("dynamic_slots")),
        output=path.name,
        board=str(entry.get("board") or ""),
    )
    log(f"龙头池 {path.name} 最后期别 {last_day}，早于本期边界 {boundary}，开始补检…")
    return extend_pool(spec, path, root=root, log=log)


def update_pool(
    membership_file: str | Path,
    *,
    root: Path | str | None = None,
    log: Callable[[str], None] | None = None,
    progress: Callable[[float, str], None] | None = None,
) -> dict:
    """按登记表里的原参数重算整条成分时间轴（前端「更新成分」）。

    与 ``ensure_pool_current`` 只补检新年份不同，这里按原有规模、方案、重检频率、
    上市门槛等参数从头检测每一期，用于行情与财报更新后刷新历史龙头。
    """

    log = log or (lambda message: None)
    cache = _cache_dir(root)
    path = Path(membership_file)
    if not path.is_absolute():
        candidate = PROJECT_ROOT / path
        path = candidate if candidate.exists() else cache / path.name
    if not path.exists():
        raise FileNotFoundError(f"池文件不存在: {path.name}")
    entry = _registry_entry(path.name, cache)
    if not entry or not entry.get("size"):
        raise ValueError(f"{path.name} 不是行业龙头池，无法按龙头参数更新")

    existing = _read_membership(path)
    scheme = int(entry.get("scheme") or 3)
    weights = (
        tuple(float(w) for w in entry["weights"])
        if scheme == 0 and entry.get("weights")
        else None
    )
    # 覆盖区间以现有时间轴为准：更新只刷新已有期别，不额外向前扩张历史
    start = (
        date.fromisoformat(min(existing))
        if existing
        else (
            date.fromisoformat(str(entry["start"]))
            if entry.get("start")
            else date(2017, 1, 1)
        )
    )
    spec = LeaderPoolSpec(
        size=int(entry["size"]),
        scheme=scheme,
        weights=weights,
        detect=str(entry.get("detect") or "annual"),
        start=start,
        end=date.today(),
        seed=int(entry.get("seed") or 20261216),
        output=path.name,
        board=str(entry.get("board") or ""),
        listed_by=date.fromisoformat(str(entry["listed_by"]))
        if entry.get("listed_by")
        else None,
        min_bars=int(entry.get("min_bars") or POOL_MIN_BARS),
        dynamic_slots=bool(entry.get("dynamic_slots")),
    )
    log(
        f"按原参数重算 {path.name}：{spec.size} 只 / {spec.scheme_label} / "
        f"{DETECT_LABELS.get(spec.detect, spec.detect)}，区间 {spec.start} ~ {spec.end}"
    )
    return build_pool(spec, root=root, log=log, progress=progress)


# ------------------------------------------------------------------ 已生成的池
def _read_membership(path: Path) -> dict[str, list[str]]:
    """读取现有成分时间轴；不存在或损坏时返回空字典。"""

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(day): sorted({str(s) for s in members}) for day, members in raw.items()}


def _membership_diff(old: dict, new: dict) -> dict:
    """新旧时间轴的差异：新增/删除期别、历史期别调整、最后期别调入调出。"""

    old_days, new_days = sorted(old), sorted(new)
    added_periods = [day for day in new_days if day not in old]
    removed_periods = [day for day in old_days if day not in new]
    history_changed = [day for day in new_days if day in old and old[day] != new[day]]
    added: list[str] = []
    removed: list[str] = []
    if new_days:
        last = new_days[-1]
        if last in old:
            base = set(old[last])
        elif old_days:
            base = set(old[old_days[-1]])
        else:
            base = set()
        current = set(new[last])
        added = sorted(current - base)
        removed = sorted(base - current)
    return {
        "added_periods": added_periods,
        "removed_periods": removed_periods,
        "history_changed": history_changed,
        "added": added,
        "removed": removed,
    }


def _registry_path(cache: Path) -> Path:
    return cache / REGISTRY_NAME


def _read_registry(cache: Path) -> dict:
    path = _registry_path(cache)
    try:
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                return payload
    except (OSError, ValueError):
        pass
    return {"pools": []}


def _registry_entry(name: str, cache: Path) -> dict | None:
    """登记表中同名龙头池的旧条目（无则 None）。"""

    for item in _read_registry(cache).get("pools") or []:
        if item.get("name") == name:
            return item
    return None


def _upsert_registry(entry: dict, cache: Path) -> None:
    with _REGISTRY_LOCK:
        registry = _read_registry(cache)
        pools = [item for item in registry.get("pools") or [] if item.get("name") != entry["name"]]
        pools.insert(0, entry)
        payload = {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "pools": pools,
        }
        path = _registry_path(cache)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def list_pools(root: Path | str | None = None) -> dict:
    """列出已登记且文件仍存在的龙头池（最新的在前）。"""

    cache = _cache_dir(root)
    items: list[dict] = []
    for entry in _read_registry(cache).get("pools") or []:
        # 板块限定的 S3 池（如创业板50）在「板块池」页签展示，不重复出现在龙头池
        if str(entry.get("board") or "").strip():
            continue
        name = str(entry.get("name") or "")
        path = cache / name
        if not name or not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        item = {k: v for k, v in entry.items() if k != "churn"}
        item["name"] = name
        item["periods"] = len(raw)
        item["start_period"] = min(raw) if raw else ""
        item["end_period"] = max(raw) if raw else ""
        items.append(item)
    items.sort(
        key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
        reverse=True,
    )
    return {"items": items}
