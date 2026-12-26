"""Web 控制台业务层。

把 CLI 中的「下载数据」「运行回测」「生成报告」封装为可被 HTTP 层调用的
服务，同时负责 YAML 配置的读写、缓存与报告的列表展示，以及后台任务管理。

设计上不引入 Web 框架，仅依赖项目已有依赖（pandas / pydantic / matplotlib）。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import pandas as pd
import yaml
from pydantic import ValidationError

from quant_trader.analysis.metrics import (
    TRADING_DAYS,
    closed_trade_outcomes,
    compute_metrics,
)
from quant_trader.analysis.report import build_next_trade_plan, generate_report
from quant_trader.config import BacktestConfig, load_config
from quant_trader.data.cache import DataCache
from quant_trader.data.models import OrderStatus
from quant_trader.data.fundamentals_fetch import (
    PIT_FILE_PREFIX,
    _resolve_membership_union,
    fetch_all,
    get_constituents,
    refresh_membership,
    refresh_universe_file,
)
from quant_trader.data.sources import get_data_source
from quant_trader.data.trade_calendar import TradeCalendar
from quant_trader.engine.engine import (
    DEFAULT_TIMING_INDEX,
    BacktestCancelled,
    BacktestEngine,
    validate_backtest_window,
)
from quant_trader.paper.session import PaperSessionManager
from quant_trader.strategy import get_strategy  # noqa: F401  触发内置策略注册
from quant_trader.strategy.base import _REGISTRY
from quant_trader.web.strategy_docs import build_strategy_docs

# ---------------------------------------------------------------------------
# 成分股文件 / 成分时间轴文件 → 中文显示名（单一权威来源）
#
# 列表展示与后续生成共用：凡是匹配命名规则的文件都能自动拿到中文映射，
# 未知指数代码会回退到新浪指数行情查询，结果持久化到本地缓存，避免重复请求。
# 不在规则内、也查不到名称的文件保持原始路径显示，不会自造业务名。
# ---------------------------------------------------------------------------

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_INDEX_NAMES_CACHE = _PROJECT_ROOT / "data_cache" / "index_names.json"
_INDEX_NAME_LOCK = threading.Lock()

#: 主流指数代码 → 中文名称（权威标准名称，不随行情接口变动）。
INDEX_CODE_NAMES: dict[str, str] = {
    "000001": "上证指数",
    "000010": "上证180",
    "000016": "上证50",
    "000300": "沪深300",
    "000688": "科创50",
    "000852": "中证1000",
    "000905": "中证500",
    "000906": "中证800",
    "399001": "深证成指",
    "399006": "创业板指",
    "399330": "深证100",
    "399673": "创业板50",
    "899050": "北证50",
}

#: 特定成分股文件名（去扩展名）→ 中文显示名。
UNIVERSE_FILE_LABELS: dict[str, str] = {
    "hs300_universe": "沪深300",
    "universe_000016": "上证50",
    "universe_000688": "科创50",
    "universe_000905": "中证500",
    "universe_399673": "创业板50",
    "universe_899050": "北证50",
    "cyb50_dynamic_399673": "创业板50（399673）动态成分并集",
    "bj50_random_899050": "北证随机50（北证50 899050）",
    "star50_random_000688": "科创板随机50（科创50 000688）",
    "sh50_random_000001": "上证随机50（上证指数 000001）",
    "sz50_random_399001": "深证随机50（深证成指 399001）",
    "mixed50_universe": "混合50",
    "mixed50b_universe": "混合50（B）",
    "mixed50c_universe": "混合50（C）",
    "mixed50d_universe": "混合50（D）",
    "mixed50e_universe": "混合50（E）",
}

#: 成分时间轴文件名前缀 → 指数代码；新增 ``*_membership.json`` 按此前缀自动映射。
MEMBERSHIP_PREFIX_CODES: dict[str, str] = {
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

#: 自建池的中文显示名（按文件名去掉 ``_membership`` 后缀登记）；未登记的按文件名原样显示。
CUSTOM_POOL_LABELS: dict[str, str] = {
    "custom_s3_balance_50": "S3均衡50（自建·2017-09-18 选样后不再更新）",
    "custom_s3_balance_100": "S3均衡100（自建·2017-09-18 选样后不再更新）",
}

#: 龙头池生成的最早可用日期：财报与市值数据在此之前的覆盖不完整，过早生成会产生空成分
LEADER_POOL_DATA_FLOOR = date(2015, 1, 1)

#: 行情下载并发数：单标的下载几乎全是网络等待，并发可成倍缩短批量下载耗时
#: （取 6 是兼顾速度与行情源的限流阈值）
DOWNLOAD_WORKERS = 6

#: 回测前置体检的并发数（逐只读取 Parquet 首尾日期）
PREFLIGHT_WORKERS = 8

#: 体检缓存：按文件 (路径, mtime, size) 记住解析结果，连续回测时免重复读盘
#: 行情缓存额外包含回测区间，因为同一文件在不同区间下的结论不同
_PREFLIGHT_PRICE_CACHE: dict[tuple[str, int, int, str, str], tuple[str, str]] = {}
_FUND_FILE_CACHE: dict[tuple[str, int, int], dict[str, date | None]] = {}
_PREFLIGHT_CACHE_LOCK = threading.Lock()
_PREFLIGHT_CACHE_MAX = 4000

#: 各标的行情文件的首个交易日缓存：相位起点对齐时只关心「池内最早哪天有行情」
_FIRST_BAR_CACHE: dict[tuple[str, int, int], date | None] = {}


def _first_bar_date(path: Path) -> date | None:
    """读取单个行情文件的首个交易日（带 mtime 缓存）；文件缺失或损坏返回 None。"""

    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _PREFLIGHT_CACHE_LOCK:
        if key in _FIRST_BAR_CACHE:
            return _FIRST_BAR_CACHE[key]
    day: date | None = None
    try:
        frame = pd.read_parquet(path, columns=["datetime"])
        if not frame.empty:
            day = pd.to_datetime(frame["datetime"]).min().date()
    except (OSError, ValueError):
        day = None
    with _PREFLIGHT_CACHE_LOCK:
        if len(_FIRST_BAR_CACHE) >= _PREFLIGHT_CACHE_MAX:
            _FIRST_BAR_CACHE.clear()
        _FIRST_BAR_CACHE[key] = day
    return day


def _first_tradable_day(
    universe: list[str], cache_dir: str, adjust: str = "qfq", source: str = "xueqiu"
) -> date | None:
    """标的池内最早出现行情的那一天；池为空或无缓存时返回 None。

    引擎会跳过「当日没有任何可交易标的」的交易日，不会调用策略。若回测起点早于
    这个日期，所有相位都会被压缩到同一天开始计数，相位平均退化为单次回测。
    """

    if not universe:
        return None
    cache = DataCache(cache_dir)
    earliest: date | None = None
    for symbol in universe:
        day = _first_bar_date(cache._path(symbol, adjust, source))
        if day is None:
            continue
        if earliest is None or day < earliest:
            earliest = day
    return earliest


def align_phase_base(start: date, first_tradable: date | None) -> date:
    """相位基准起点不能早于池内首个可交易日，否则各相位会被引擎压到同一天。"""

    if first_tradable is not None and start < first_tradable:
        return first_tradable
    return start


def phase_start_dates(
    base: date, count: int, calendar: Any, end: date
) -> list[date]:
    """从 ``base`` 起连续生成 ``count`` 个交易日作为相位起点。"""

    starts: list[date] = []
    cursor = base
    while len(starts) < count and cursor <= end:
        if calendar.is_trading_day(cursor):
            starts.append(cursor)
        cursor += timedelta(days=1)
    return starts


def _fund_file_map(file: Path) -> dict[str, date | None]:
    """读取单个基本面报告期文件，返回 {6 位代码: 该文件内最早公告日}（带 mtime 缓存）。"""

    try:
        stat = file.stat()
    except OSError:
        return {}
    key = (str(file), stat.st_mtime_ns, stat.st_size)
    with _PREFLIGHT_CACHE_LOCK:
        cached = _FUND_FILE_CACHE.get(key)
    if cached is not None:
        return cached
    mapping: dict[str, date | None] = {}
    try:
        frame = pd.read_csv(
            file,
            usecols=["code", "announce_date"],
            dtype={"code": str},
            encoding="utf-8-sig",
        )
        stamps = pd.to_datetime(frame["announce_date"], errors="coerce")
        for code, stamp in zip(frame["code"].astype(str).str.zfill(6), stamps):
            day = None if pd.isna(stamp) else stamp.date()
            if day is None:
                mapping.setdefault(code, None)
                continue
            prev = mapping.get(code)
            if prev is None or day < prev:
                mapping[code] = day
    except (OSError, ValueError):
        mapping = {}
    with _PREFLIGHT_CACHE_LOCK:
        if len(_FUND_FILE_CACHE) >= _PREFLIGHT_CACHE_MAX:
            _FUND_FILE_CACHE.clear()
        _FUND_FILE_CACHE[key] = mapping
    return mapping

#: 相位平均的相位数量上限：每个相位都是一次完整回测，无上限会让任务长期占满线程
MAX_PHASE_COUNT = 60

#: 相位收益口径的中文标签（报告标题与提示文案统一取这里）
PHASE_MODE_LABELS = {
    "median": "中位净值",
    "mean": "等权平均",
    "vote": "多数投票",
    "weighted_vote": "绩效加权投票",
    "smooth_weighted_vote": "平滑绩效加权投票",
}
#: 快速绩效加权投票的冷启动要求
PHASE_WEIGHT_MIN_HISTORY = 60
PHASE_WEIGHT_MIN_CLOSED = 10
#: 平滑绩效加权：252 日滚动夏普/卡玛，60 日 EMA 逐渐靠拢目标权重
PHASE_SMOOTH_LOOKBACK = 252
PHASE_SMOOTH_DAYS = 60

#: 相位平均的默认参数：10 相位 + 多数投票（可用 YAML / 前端覆盖）
DEFAULT_PHASE_COUNT = 10
DEFAULT_PHASE_MODE = "vote"

#: 基本面陈旧判定：最新财报公告日距回测结束日超过该天数即提示数据可能没跟上
STALE_FUNDAMENTAL_DAYS = 200


#: 成分时间轴文件名前缀 → 指数中文名（离线兜底，优先于在线查询）。
MEMBERSHIP_PREFIX_NAMES: dict[str, str] = {
    "cyb50": "创业板50",
    "sh50": "上证50",
    "sh180_proxy": "上证180近似（沪深300沪市成分）",
    "sh180": "上证180",
    "star50": "科创50",
    "hs300": "沪深300",
    "zz500": "中证500",
    "zz800": "中证800",
    "zz1000": "中证1000",
    "bj50": "北证50",
}

#: 成分时间轴文件名（去扩展名）→ 对应指数代码。
MEMBERSHIP_INDEX_CODES: dict[str, str] = {
    f"{prefix}_membership": code for prefix, code in MEMBERSHIP_PREFIX_CODES.items()
}

#: 随机池前缀 → 市场中文名。
_RANDOM_MARKET_CN: dict[str, str] = {
    "bj": "北证",
    "star": "科创板",
    "sh": "上证",
    "sz": "深证",
}


def _load_index_name_cache() -> dict[str, str]:
    try:
        if _INDEX_NAMES_CACHE.exists():
            return json.loads(_INDEX_NAMES_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {}


def _save_index_name_cache(mapping: dict[str, str]) -> None:
    try:
        _INDEX_NAMES_CACHE.parent.mkdir(parents=True, exist_ok=True)
        _INDEX_NAMES_CACHE.write_text(
            json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


def _sina_index_map() -> dict[str, str]:
    """一次性拉取新浪指数行情，返回 {6位代码: 中文名}；失败返回空（不抛异常）。"""
    try:
        import akshare as ak

        df = ak.index_zh_spot_sina()
        out: dict[str, str] = {}
        code_col = "代码" if "代码" in df.columns else df.columns[0]
        name_col = "名称" if "名称" in df.columns else df.columns[1]
        for raw, name in zip(df[code_col].astype(str), df[name_col].astype(str)):
            bare = re.sub(r"^(sh|sz|bj)", "", raw.strip().lower())
            if bare and name.strip():
                out[bare] = name.strip()
        return out
    except Exception:  # noqa: BLE001 - 网络失败不应影响列表展示
        return {}


def resolve_index_name(code: str, *, use_network: bool = True) -> str | None:
    """指数代码 → 中文名。静态表 → 本地缓存 → 新浪行情（落盘）→ 中证接口。"""
    code = (code or "").strip()
    if not code:
        return None
    if code in INDEX_CODE_NAMES:
        return INDEX_CODE_NAMES[code]
    bare = code.lstrip("0") or "0"
    for key, value in INDEX_CODE_NAMES.items():
        if key.lstrip("0") == bare:
            return value

    cache = _load_index_name_cache()
    if code in cache:
        return cache[code]
    for key, value in cache.items():
        if key.lstrip("0") == bare:
            return value

    if not use_network:
        return None
    with _INDEX_NAME_LOCK:
        cache = _load_index_name_cache()
        if code in cache:
            return cache[code]
        sina = _sina_index_map()
        if sina:
            cache.update(sina)
            _save_index_name_cache(cache)
            if code in sina:
                return sina[code]
            for key, value in sina.items():
                if key.lstrip("0") == bare:
                    return value
        try:
            import akshare as ak

            df = ak.index_stock_cons_csindex(symbol=code)
            name = (
                str(df["指数名称"].iloc[0]).strip()
                if "指数名称" in df.columns and len(df)
                else ""
            )
            if name:
                cache[code] = name
                _save_index_name_cache(cache)
                return name
        except Exception:  # noqa: BLE001
            pass
    return None


def universe_file_label(stem: str) -> str | None:
    """成分股 txt 文件名（去扩展名）→ 中文显示名；无法识别返回 None。"""
    stem = (stem or "").strip()
    if stem in UNIVERSE_FILE_LABELS:
        return UNIVERSE_FILE_LABELS[stem]
    match = re.fullmatch(r"universe_(\d{6})", stem)
    if match:
        return resolve_index_name(match.group(1))
    match = re.fullmatch(r"(\w+)50_random_(\d{6})", stem)
    if match:
        market = _RANDOM_MARKET_CN.get(match.group(1).lower(), match.group(1))
        index_name = resolve_index_name(match.group(2)) or match.group(2)
        return f"{market}随机50（{index_name} {match.group(2)}）"
    match = re.fullmatch(r"mixed50([a-z]?)_universe", stem)
    if match:
        suffix = f"（{match.group(1).upper()}）" if match.group(1) else ""
        return f"混合50{suffix}"
    return None


def index_code_from_universe_file(stem_or_path: str) -> str | None:
    """从成分股文件名推断它对应的指数代码；非单一指数的文件返回 None。

    仅 ``hs300_universe`` 与 ``universe_{6位代码}`` 这类"指数成分股快照"文件
    可推断；随机池（*50_random_*）、混合池（mixed50*）、动态并集（*_dynamic_*）
    不是单一指数的当前成分，不在此更新。
    """

    stem = Path(stem_or_path).stem
    if stem == "hs300_universe":
        return "000300"
    match = re.fullmatch(r"universe_(\d{6})", stem)
    if match:
        return match.group(1)
    return None


def index_code_from_membership_file(stem_or_path: str) -> str | None:
    """从成分时间轴文件名推断对应指数代码；未登记的返回 None。"""

    stem = Path(stem_or_path).stem
    if stem in MEMBERSHIP_INDEX_CODES:
        return MEMBERSHIP_INDEX_CODES[stem]
    match = re.fullmatch(r"(\d{6})_membership", stem)
    return match.group(1) if match else None


def membership_file_label(stem: str) -> str | None:
    """成分时间轴文件名（去扩展名）→ 中文显示名。

    未登记的前缀也返回中文名：优先用本地前缀映射，其次在线查询指数名称，
    最后回退为前缀本身，保证下拉框不出现 ``data_cache/xxx_membership.json``。
    """

    stem = (stem or "").strip()
    match = re.fullmatch(r"(.+)_membership", stem)
    if not match:
        return None
    prefix = match.group(1)
    static_pool = re.fullmatch(r"static_(\d+)_s(\w+)", prefix)
    if static_pool:
        return f"静态随机池{static_pool.group(1)}只（种子{static_pool.group(2)}）"
    board_pool = re.fullmatch(r"board_([a-z_]+?)_(\d+)", prefix)
    if board_pool:
        if board_pool.group(1) == "mom":
            return f"动量大盘宽池{board_pool.group(2)}只（半年度重建）"
        if board_pool.group(1) == "mom_y":
            return f"动量年更宽池{board_pool.group(2)}只（年度重建）"
        if board_pool.group(1) == "mom_r":
            return f"动量年度池{board_pool.group(2)}只（年度重检·前一年动量）"
        board_name = {
            "sh_main": "上证主板", "sz_main": "深证主板", "cyb": "创业板",
            "star": "科创板", "bj": "北证", "csi": "全市场",
        }.get(board_pool.group(1), board_pool.group(1))
        return f"{board_name}市值池{board_pool.group(2)}只（半年度重建）"
    leader = re.fullmatch(
        r"leader_(?:dyn|custom)_(\d+)(?:_(\d+))?(_semi|_biennial|_m18)?", prefix
    )
    if leader:
        scheme = f"S{leader.group(2)}" if leader.group(2) else "自定义权重"
        detect = {
            "_semi": "半年度",
            "_biennial": "两年",
            "_m18": "1.5 年",
        }.get(leader.group(3) or "", "年度")
        return f"行业龙头{leader.group(1)}只（{scheme}·{detect}重检）"
    code = MEMBERSHIP_PREFIX_CODES.get(prefix)
    if code is None and re.fullmatch(r"\d{6}", prefix):
        code = prefix
    name = (
        MEMBERSHIP_PREFIX_NAMES.get(prefix)
        or (resolve_index_name(code) if code else None)
        or prefix.upper()
    )
    suffix = f"（{code}）" if code else ""
    return f"{name}{suffix}动态成分"


#: 前端展示用的策略元数据（参数默认值与取值范围）。
STRATEGY_META: list[dict[str, Any]] = [
    {
        "name": "dual_ma",
        "label": "双均线",
        "description": "短期均线上穿长期均线时买入，下穿时卖出；多标的时等权分散持有，并可选择指数趋势过滤。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {"name": "short", "label": "短均线周期", "default": 10, "min": 2, "max": 120, "step": 1},
            {"name": "long", "label": "长均线周期", "default": 20, "min": 3, "max": 250, "step": 1},
            {
                "name": "max_positions",
                "label": "最大持仓数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "index_ma",
                "label": "指数过滤均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.9,
                "min": 0.05,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "use_index_filter",
                "label": "启用指数过滤（true/false）",
                "type": "text",
                "default": "true",
            },
        ],
    },
    {
        "name": "momentum",
        "label": "动量",
        "description": "按过去 N 日收益排序，做多最强的若干只并定期再平衡；可选指数趋势过滤。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {"name": "lookback", "label": "动量回看天数", "default": 20, "min": 2, "max": 250, "step": 1},
            {
                "name": "momentum_skip",
                "label": "跳过最近交易日（0=不跳过）",
                "default": 0,
                "min": 0,
                "max": 60,
                "step": 1,
            },
            {
                "name": "max_positions",
                "label": "最大持仓数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "rebalance_days",
                "label": "调仓间隔（交易日）",
                "default": 20,
                "min": 1,
                "max": 120,
                "step": 1,
            },
            {
                "name": "index_ma",
                "label": "指数过滤均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.95,
                "min": 0.05,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "use_index_filter",
                "label": "启用指数过滤（true/false）",
                "type": "text",
                "default": "true",
            },
            {
                "name": "max_per_industry",
                "label": "单行业最多持仓数（0=不约束）",
                "default": 0,
                "min": 0,
                "max": 10,
                "step": 1,
            },
        ],
    },
    {
        "name": "mean_reversion",
        "label": "均值回归",
        "description": "价格低于均值一定标准差时买入，回归均值后卖出；多标的时等权分散持有。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {"name": "window", "label": "均线窗口", "default": 10, "min": 3, "max": 250, "step": 1},
            {
                "name": "entry_z",
                "label": "买入 Z 值阈值",
                "default": 2.0,
                "min": 0.2,
                "max": 5.0,
                "step": 0.1,
            },
            {
                "name": "exit_z",
                "label": "卖出 Z 值阈值",
                "default": -0.5,
                "min": -2.0,
                "max": 2.0,
                "step": 0.1,
            },
            {
                "name": "trend_ma",
                "label": "个股趋势均线（0 关闭）",
                "default": 60,
                "min": 0,
                "max": 250,
                "step": 10,
            },
            {
                "name": "stop_loss_pct",
                "label": "单笔止损比例（0 关闭）",
                "default": 0.08,
                "min": 0.0,
                "max": 0.3,
                "step": 0.01,
            },
            {
                "name": "max_positions",
                "label": "最大持仓数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "index_ma",
                "label": "指数过滤均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.9,
                "min": 0.05,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "use_index_filter",
                "label": "启用指数过滤（true/false）",
                "type": "text",
                "default": "true",
            },
        ],
    },
    {
        "name": "white_horse",
        "label": "白马攻防·动量增强",
        "description": "月度调仓：市场温度定仓位，基本面筛选白马股，加权动量过滤后等权持有。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "fundamental_dir",
                "label": "基本面目录",
                "default": "data_fundamentals_pit",
                "type": "text",
            },
            {
                "name": "exclude_board",
                "label": "剔除科创板/北交所 true/false",
                "default": "true",
                "type": "text",
            },
            {
                "name": "num_stock_bull",
                "label": "多头持仓数",
                "default": 12,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "num_stock_bear",
                "label": "空头持仓数",
                "default": 3,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "pool_depth",
                "label": "基本面初选池",
                "default": 80,
                "min": 5,
                "max": 200,
                "step": 1,
            },
            {
                "name": "momentum_days",
                "label": "动量窗口",
                "default": 40,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "momentum_cap",
                "label": "多头动量上限",
                "default": 0.25,
                "min": 0.0,
                "max": 2.0,
                "step": 0.005,
            },
            {
                "name": "momentum_cap_bear",
                "label": "空头动量上限",
                "default": 0.105,
                "min": 0.0,
                "max": 2.0,
                "step": 0.005,
            },
            {
                "name": "min_r_sq",
                "label": "最低 R²",
                "default": 0.3,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
        ],
    },
    {
        "name": "value_rsrs",
        "label": "价值选股·RSRS择时",
        "description": "PB 与 ROE 综合排名选股，指数 RSRS 右偏标准分择时；默认按指数自身信号分位数自适应买卖阈值。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "fundamental_dir",
                "label": "基本面目录",
                "default": "data_fundamentals_pit",
                "type": "text",
            },
            {
                "name": "n_days",
                "label": "RSRS 周期 N",
                "default": 18,
                "min": 5,
                "max": 60,
                "step": 1,
            },
            {
                "name": "m_days",
                "label": "标准化窗口 M",
                "default": 1100,
                "min": 100,
                "max": 1500,
                "step": 50,
            },
            {
                "name": "threshold_mode",
                "label": "阈值模式 adaptive/fixed",
                "default": "adaptive",
                "type": "text",
            },
            {
                "name": "buy_quantile",
                "label": "买入分位",
                "default": 0.75,
                "min": 0.5,
                "max": 0.95,
                "step": 0.01,
            },
            {
                "name": "sell_quantile",
                "label": "卖出分位",
                "default": 0.15,
                "min": 0.05,
                "max": 0.5,
                "step": 0.01,
            },
            {
                "name": "threshold_window",
                "label": "阈值窗口",
                "default": 1100,
                "min": 250,
                "max": 2200,
                "step": 50,
            },
            {
                "name": "min_samples",
                "label": "最少样本数",
                "default": 250,
                "min": 60,
                "max": 1100,
                "step": 10,
            },
            {
                "name": "buy_threshold",
                "label": "买入阈值",
                "default": 0.7,
                "min": -2.0,
                "max": 3.0,
                "step": 0.05,
            },
            {
                "name": "sell_threshold",
                "label": "卖出阈值",
                "default": -0.7,
                "min": -3.0,
                "max": 2.0,
                "step": 0.05,
            },
            {
                "name": "stock_num",
                "label": "持仓股票数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.9,
                "min": 0.05,
                "max": 0.95,
                "step": 0.05,
            },
        ],
    },
    {
        "name": "stock_trend",
        "label": "个股趋势突破",
        "description": "唐奇安通道突破入场，ATR 移动止损；沪深300 低于 MA200 时只出不进。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "entry_days",
                "label": "突破周期",
                "default": 20,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "exit_days",
                "label": "出场周期",
                "default": 20,
                "min": 3,
                "max": 60,
                "step": 1,
            },
            {
                "name": "atr_days",
                "label": "ATR 周期",
                "default": 14,
                "min": 5,
                "max": 60,
                "step": 1,
            },
            {
                "name": "atr_stop",
                "label": "ATR 止损倍数",
                "default": 3.0,
                "min": 0.5,
                "max": 6.0,
                "step": 0.1,
            },
            {
                "name": "max_positions",
                "label": "最大持仓数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.9,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "ma_days",
                "label": "市场均线",
                "default": 200,
                "min": 50,
                "max": 250,
                "step": 10,
            },
            {
                "name": "use_market_filter",
                "label": "市场过滤 true/false",
                "default": "true",
                "type": "text",
            },
            {
                "name": "selection_mode",
                "label": "选股模式 momentum/equal",
                "default": "momentum",
                "type": "text",
            },
            {
                "name": "extension_atr",
                "label": "延伸过滤（ATR 倍数，0 关闭）",
                "default": 0.0,
                "min": 0.0,
                "max": 5.0,
                "step": 0.1,
            },
            {
                "name": "extension_ma_days",
                "label": "延伸过滤均线",
                "default": 20,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "industry_filter",
                "label": "行业宽度择时 true/false（需先有行业指数缓存）",
                "default": "false",
                "type": "text",
            },
            {
                "name": "industry_days",
                "label": "行业动量天数",
                "default": 20,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "industry_breadth_min",
                "label": "行业正动量占比门槛",
                "default": 0.5,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "industry_dir",
                "label": "行业指数目录",
                "default": "data_cache/industry_index",
                "type": "text",
            },
        ],
    },
    {
        "name": "momentum_breakout",
        "label": "动量突破",
        "description": "120 日动量选观察池，40 日通道突破买入、跌破卖出；调出观察池不强制卖出，沪深300 低于 MA200 时只出不进。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "momentum_days",
                "label": "动量周期",
                "default": 120,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "top_n",
                "label": "观察池只数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "rebalance_days",
                "label": "调仓间隔（交易日）",
                "default": 20,
                "min": 1,
                "max": 120,
                "step": 1,
            },
            {
                "name": "entry_days",
                "label": "突破周期",
                "default": 40,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "exit_days",
                "label": "跌破周期",
                "default": 40,
                "min": 3,
                "max": 120,
                "step": 1,
            },
            {
                "name": "max_positions",
                "label": "最大持仓数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.95,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "ma_days",
                "label": "市场均线",
                "default": 200,
                "min": 50,
                "max": 250,
                "step": 10,
            },
            {
                "name": "use_market_filter",
                "label": "市场过滤 true/false",
                "default": "true",
                "type": "text",
            },
            {
                "name": "industry_filter",
                "label": "行业宽度择时 true/false（需先有行业指数缓存）",
                "default": "false",
                "type": "text",
            },
            {
                "name": "industry_days",
                "label": "行业动量天数",
                "default": 20,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "industry_breadth_min",
                "label": "行业正动量占比门槛",
                "default": 0.4,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "industry_dir",
                "label": "行业指数目录",
                "default": "data_cache/industry_index",
                "type": "text",
            },
        ],
    },
    {
        "name": "industry_rotation",
        "label": "行业动量轮动（ETF）",
        "description": "每月按近 60 日动量选出最强的 3 个行业/主题 ETF 等权持有；沪深300 跌破 MA200 时清仓。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "momentum_days",
                "label": "动量周期",
                "default": 60,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "rebalance_days",
                "label": "调仓间隔（交易日）",
                "default": 40,
                "min": 1,
                "max": 60,
                "step": 1,
            },
            {
                "name": "top_n",
                "label": "持仓行业数",
                "default": 6,
                "min": 1,
                "max": 8,
                "step": 1,
            },
            {
                "name": "ma_days",
                "label": "市场过滤均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "use_market_filter",
                "label": "启用大盘过滤（true/false）",
                "type": "text",
                "default": "true",
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.95,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "max_per_industry",
                "label": "单行业最多持仓数（0=不约束）",
                "default": 0,
                "min": 0,
                "max": 10,
                "step": 1,
            },
        ],
    },
    {
        "name": "multi_factor",
        "label": "多因子指数增强",
        "description": "在指数成分股内按月做价值、质量、成长、动量、低波打分选前 N 只等权持有，可选 MA200 大盘过滤（use_market_filter）。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "fundamental_dir",
                "label": "基本面目录",
                "default": "data_fundamentals_pit",
                "type": "text",
            },
            {
                "name": "num_stocks",
                "label": "持仓股票数",
                "default": 10,
                "min": 5,
                "max": 50,
                "step": 1,
            },
            {
                "name": "rebalance_days",
                "label": "调仓间隔（交易日）",
                "default": 20,
                "min": 5,
                "max": 60,
                "step": 1,
            },
            {
                "name": "momentum_days",
                "label": "动量回看天数",
                "default": 60,
                "min": 20,
                "max": 250,
                "step": 1,
            },
            {
                "name": "momentum_skip",
                "label": "动量跳过最近天数",
                "default": 0,
                "min": 0,
                "max": 60,
                "step": 1,
            },
            {
                "name": "vol_days",
                "label": "波动率窗口",
                "default": 60,
                "min": 20,
                "max": 250,
                "step": 1,
            },
            {
                "name": "w_value",
                "label": "价值因子权重",
                "default": 0.15,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "w_quality",
                "label": "质量因子权重",
                "default": 0.30,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "w_growth",
                "label": "成长因子权重",
                "default": 0.15,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "w_momentum",
                "label": "动量因子权重",
                "default": 0.35,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "w_lowvol",
                "label": "低波因子权重",
                "default": 0.10,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "w_earnings_accel",
                "label": "盈利加速度权重（本期-上期净利润同比）",
                "default": 0.0,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "w_amplitude",
                "label": "振幅权重（20 日高低振幅，越低越好）",
                "default": 0.0,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.95,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "ma_days",
                "label": "市场过滤均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "use_market_filter",
                "label": "启用大盘过滤（true/false）",
                "type": "text",
                "default": "true",
            },
            {
                "name": "industry_filter",
                "label": "启用行业宽度择时（false/true，与均线条件同时满足才开仓）",
                "type": "text",
                "default": "false",
            },
            {
                "name": "industry_days",
                "label": "行业宽度动量回看天数",
                "default": 20,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "industry_breadth_min",
                "label": "行业宽度阈值（正收益行业占比，0.5=半数）",
                "default": 0.5,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "industry_dir",
                "label": "行业指数目录",
                "default": "data_cache/industry_index",
                "type": "text",
            },
            {
                "name": "min_avg_amount",
                "label": "最低日均成交额（元，0=不限制）",
                "default": 0,
                "min": 0,
                "max": 2000000000,
                "step": 10000000,
            },
            {
                "name": "liquidity_days",
                "label": "成交额统计天数",
                "default": 20,
                "min": 5,
                "max": 60,
                "step": 1,
            },
            {
                "name": "vol_target",
                "label": "目标年化波动（0=关闭）",
                "default": 0,
                "min": 0,
                "max": 0.6,
                "step": 0.01,
            },
            {
                "name": "vol_lookback",
                "label": "组合波动估算窗口",
                "default": 20,
                "min": 5,
                "max": 120,
                "step": 1,
            },
            {
                "name": "vol_tolerance",
                "label": "仓位调整死区（0.1=偏离10%才调）",
                "default": 0.1,
                "min": 0.0,
                "max": 0.5,
                "step": 0.05,
            },
            {
                "name": "trim_tolerance",
                "label": "单只减仓死区（0.25=超配25%才卖）",
                "default": 0.25,
                "min": 0.0,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "max_per_industry",
                "label": "单行业最多入选只数（0=不限制）",
                "default": 2,
                "min": 0,
                "max": 10,
                "step": 1,
            },
            {
                "name": "industry_penalty",
                "label": "行业软惩罚强度（0=关闭，>0 时替代硬上限）",
                "default": 0.0,
                "min": 0.0,
                "max": 3.0,
                "step": 0.1,
            },
            {
                "name": "industry_file",
                "label": "行业映射文件",
                "default": "data_industry/sw_members.csv",
                "type": "text",
            },
        ],
    },
    {
        "name": "graham_growth",
        "label": "格雷厄姆成长股公式",
        "description": "按格雷厄姆 V=EPS×(8.5+2g) 折算内在价值/价格倍数，选最便宜的 N 只等权持有，可设安全边际与市盈率上限。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "fundamental_dir",
                "label": "基本面目录",
                "default": "data_fundamentals_pit",
                "type": "text",
            },
            {
                "name": "num_stocks",
                "label": "持仓股票数",
                "default": 10,
                "min": 3,
                "max": 50,
                "step": 1,
            },
            {
                "name": "rebalance_days",
                "label": "调仓间隔（交易日）",
                "default": 20,
                "min": 1,
                "max": 60,
                "step": 1,
            },
            {
                "name": "growth_cap",
                "label": "增长率上限（%）",
                "default": 30.0,
                "min": 5.0,
                "max": 100.0,
                "step": 5.0,
            },
            {
                "name": "growth_floor",
                "label": "增长率下限（%）",
                "default": 0.0,
                "min": -50.0,
                "max": 30.0,
                "step": 5.0,
            },
            {
                "name": "min_roe",
                "label": "最低 ROE（%）",
                "default": 8.0,
                "min": 0.0,
                "max": 30.0,
                "step": 1.0,
            },
            {
                "name": "min_ratio",
                "label": "最低价值价格比",
                "default": 1.0,
                "min": 0.0,
                "max": 5.0,
                "step": 0.1,
            },
            {
                "name": "max_pe",
                "label": "市盈率上限（0 不限）",
                "default": 0.0,
                "min": 0.0,
                "max": 100.0,
                "step": 5.0,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.95,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "ma_days",
                "label": "市场过滤均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "use_market_filter",
                "label": "启用大盘过滤（true/false）",
                "type": "text",
                "default": "true",
            },
            {
                "name": "max_per_industry",
                "label": "单行业最多持仓数（0=不约束）",
                "default": 0,
                "min": 0,
                "max": 10,
                "step": 1,
            },
        ],
    },
    {
        "name": "livermore",
        "label": "利弗莫尔趋势突破",
        "description": "关键点突破买入、浮盈后金字塔加仓、单笔亏损 10% 无条件止损，指数跌破 MA200 时不做多。",
        "params": [
            {
                "name": "index_symbol",
                "label": "指数代码",
                "default": "000300.SH",
                "type": "text",
            },
            {
                "name": "entry_days",
                "label": "突破周期（日）",
                "default": 20,
                "min": 5,
                "max": 120,
                "step": 5,
            },
            {
                "name": "exit_days",
                "label": "跌破离场周期（日）",
                "default": 20,
                "min": 3,
                "max": 60,
                "step": 1,
            },
            {
                "name": "trend_ma",
                "label": "个股趋势均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "stop_loss_pct",
                "label": "单笔止损比例",
                "default": 0.10,
                "min": 0.02,
                "max": 0.30,
                "step": 0.01,
            },
            {
                "name": "add_profit_pct",
                "label": "加仓触发浮盈",
                "default": 0.05,
                "min": 0.01,
                "max": 0.20,
                "step": 0.01,
            },
            {
                "name": "initial_weight",
                "label": "首次建仓比例",
                "default": 0.5,
                "min": 0.1,
                "max": 1.0,
                "step": 0.1,
            },
            {
                "name": "max_positions",
                "label": "最大持仓数",
                "default": 10,
                "min": 1,
                "max": 30,
                "step": 1,
            },
            {
                "name": "weight",
                "label": "总仓位上限",
                "default": 0.95,
                "min": 0.1,
                "max": 1.0,
                "step": 0.05,
            },
            {
                "name": "ma_days",
                "label": "市场过滤均线",
                "default": 200,
                "min": 20,
                "max": 250,
                "step": 10,
            },
            {
                "name": "use_market_filter",
                "label": "启用大盘过滤（true/false）",
                "type": "text",
                "default": "true",
            },
            {
                "name": "max_per_industry",
                "label": "单行业最多持仓数（0=不约束）",
                "default": 0,
                "min": 0,
                "max": 10,
                "step": 1,
            },
        ],
    },
]


def _fill_strategy_param_defaults(payload: dict[str, Any]) -> None:
    """补齐 strategy_params 中已在策略元数据声明、但请求未提供的参数默认值。

    前端表单只渲染/采集元数据声明的参数；若某参数未声明或未渲染，会被静默丢弃，
    导致策略走内部默认值。这里按元数据回填，保证写入会话的配置显式、可复现。
    """
    strategy = payload.get("strategy")
    if not strategy:
        return
    meta = next((item for item in STRATEGY_META if item["name"] == strategy), None)
    if not meta:
        return
    params = payload.setdefault("strategy_params", {})
    if not isinstance(params, dict):
        return
    for param in meta.get("params", []):
        name = param.get("name")
        if not name:
            continue
        if name not in params or params[name] is None:
            params[name] = param.get("default")


_STATUS_TEXT = {
    "pending": "排队中",
    "running": "执行中",
    "success": "已完成",
    "error": "失败",
    "cancelled": "已取消",
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _same_param(left: Any, right: Any) -> bool:
    """参数默认值比较：``20`` 与 ``"20"``、``0.5`` 与 ``0.50`` 视为相同。"""

    try:
        return abs(float(left) - float(right)) < 1e-12
    except (TypeError, ValueError):
        return str(left).strip().lower() == str(right).strip().lower()


def _run_config_items(
    cfg,
    *,
    strategy_label: str | None = None,
    phase_count: int | None = None,
    return_mode: str | None = None,
) -> list[tuple[str, str]]:
    """把本次回测的运行口径整理成「(标签, 值)」列表，写进报告头部。

    报告不记录配置时，事后无法判断某份结果是用什么参数跑出来的（尤其相位档位与
    调仓间隔对结果影响极大），这里只列关键项，策略参数仅列与默认值不同的项。
    """

    items: list[tuple[str, str]] = []
    label = strategy_label or cfg.strategy
    items.append(
        ("策略", f"{label}（{cfg.strategy}）" if label != cfg.strategy else cfg.strategy)
    )
    if cfg.membership_file:
        pool = Path(cfg.membership_file).name
        items.append(("标的池", f"动态成分 {pool}（当日 {len(cfg.universe)} 只）"))
    else:
        items.append(("标的池", f"自选 {len(cfg.universe)} 只"))
    items.append(("回测区间", f"{cfg.start_date} ~ {cfg.end_date}"))
    items.append(("初始资金", f"{cfg.initial_capital:,.0f} 元 · 预热 {cfg.warmup_days} 日"))
    items.append(("数据", f"{cfg.data.source} · {cfg.data.adjust} · 基准 {cfg.benchmark}"))
    cost = cfg.cost
    items.append(
        (
            "交易成本",
            f"佣金 {cost.commission_rate * 100:.3f}%（最低 {cost.min_commission:.0f} 元）"
            f" · 印花税 {cost.stamp_tax_rate * 100:.2f}%"
            f" · 过户费 {cost.transfer_fee_rate * 100:.4f}%"
            f" · 滑点 {cost.slippage_bps:.1f}bp",
        )
    )
    risk_bits = [
        f"单票 {cfg.risk.max_position_pct:.0%}",
        f"总仓位 {cfg.risk.max_total_position_pct:.0%}",
    ]
    if cfg.risk.stop_loss_pct:
        risk_bits.append(f"止损 {cfg.risk.stop_loss_pct:.0%}")
    if cfg.risk.take_profit_pct:
        risk_bits.append(f"止盈 {cfg.risk.take_profit_pct:.0%}")
    if cfg.risk.max_drawdown_stop and cfg.risk.max_drawdown_stop < 1:
        risk_bits.append(f"回撤熔断 {cfg.risk.max_drawdown_stop:.0%}")
    if cfg.portfolio_vol_target:
        if cfg.dynamic_vol_target:
            risk_bits.append(
                f"目标波动 绩效动态（252 日夏普/卡玛，60 日 EMA；初始 "
                f"{cfg.portfolio_vol_target:.0%}） · 组合 {cfg.vol_window} 日窗口"
            )
        elif cfg.pool_vol_auto:
            risk_bits.append(
                f"目标波动 自动（池 {cfg.pool_vol_window} 日定标 ×0.8，边界 10%~25%；"
                f"冷启动 {cfg.portfolio_vol_target:.0%}） · 组合 {cfg.vol_window} 日窗口"
            )
        else:
            risk_bits.append(
                f"目标波动 {cfg.portfolio_vol_target:.0%}（{cfg.vol_window} 日窗口）"
            )
    if cfg.cash_annual_rate:
        risk_bits.append(f"现金计息 {cfg.cash_annual_rate:.1%}")
    items.append(("风控", " · ".join(risk_bits)))
    if phase_count:
        mode_label = PHASE_MODE_LABELS.get(return_mode or "", return_mode or "")
        items.append(
            (
                "相位平均",
                f"{phase_count} 相位 · {mode_label} · 投票阈值 {cfg.risk.vote_threshold:.0%}",
            )
        )
    else:
        items.append(("相位平均", "关闭（单相位回测）"))

    meta = next((m for m in STRATEGY_META if m.get("name") == cfg.strategy), {})
    defaults = {p["name"]: p.get("default") for p in meta.get("params", [])}
    overrides = [
        f"{key}={value}"
        for key, value in cfg.strategy_params.items()
        if key not in defaults or not _same_param(value, defaults[key])
    ]
    items.append(
        (
            "策略参数",
            "、".join(overrides) if overrides else "全部使用默认值",
        )
    )
    return items


class _TaskLogHandler(logging.Handler):
    """把 WARNING 及以上日志转发进任务日志，避免关键提示只留在终端。"""

    def __init__(self, log: Callable[[str], None]) -> None:
        super().__init__(level=logging.WARNING)
        self._log = log

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._log(f"{record.levelname} {record.getMessage()}")
        except Exception:  # noqa: BLE001 - 日志转发失败不应影响回测
            pass


@dataclass
class Task:
    """后台任务状态。"""

    id: str
    kind: str
    status: str = "pending"
    progress: float = 0.0
    message: str = "等待执行"
    logs: list[str] = field(default_factory=list)
    #: 开头若干行（配置摘要）；日志裁剪后仍可用于回溯本次回测口径
    summary: list[str] = field(default_factory=list)
    error: str | None = None
    result: dict[str, Any] | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    #: 日志超过上限后被裁掉的行数，用于增量拉取时对齐全局序号
    _log_dropped: int = 0
    #: 用户是否已请求取消；引擎按 20 个交易日一次检查该标志
    cancel_requested: bool = False

    def request_cancel(self) -> bool:
        """标记取消请求；已结束的任务返回 False。"""

        with self._lock:
            if self.status not in {"pending", "running"}:
                return False
            self.cancel_requested = True
            self.message = "已请求取消，等待安全退出"
            self.updated_at = _now()
            return True

    def raise_if_cancelled(self) -> None:
        """在长循环（如相位回测）的检查点抛出取消异常。"""

        if self.cancel_requested:
            raise BacktestCancelled("任务已取消")

    def cancel(self) -> None:
        with self._lock:
            self.status = "cancelled"
            self.message = "已取消"
            self.error = "任务已取消"
            self.updated_at = _now()

    def mark_running(self) -> None:
        with self._lock:
            self.status = "running"
            self.message = "执行中"
            self.updated_at = _now()

    def log(self, message: str) -> None:
        with self._lock:
            self.logs.append(f"[{datetime.now():%H:%M:%S}] {message}")
            if len(self.summary) < 40:
                self.summary.append(self.logs[-1])
            if len(self.logs) > 1000:
                dropped = len(self.logs) - 1000
                del self.logs[:dropped]
                self._log_dropped += dropped
            self.updated_at = _now()

    def set_progress(self, progress: float, message: str | None = None) -> None:
        with self._lock:
            self.progress = max(0.0, min(1.0, float(progress)))
            if message:
                self.message = message
            self.updated_at = _now()

    def finish(self, result: dict[str, Any] | None = None) -> None:
        with self._lock:
            self.status = "success"
            self.progress = 1.0
            self.message = "完成"
            self.result = result
            self.updated_at = _now()

    def fail(self, error: str) -> None:
        with self._lock:
            self.status = "error"
            self.error = error
            self.message = "执行失败"
            self.updated_at = _now()

    def to_dict(self, logs_from: int = 0) -> dict[str, Any]:
        with self._lock:
            # logs_from 是全局日志序号（已裁剪的历史按 _log_dropped 补齐偏移）
            start = max(0, min(int(logs_from or 0) - self._log_dropped, len(self.logs)))
            return {
                "id": self.id,
                "kind": self.kind,
                "status": self.status,
                "status_text": _STATUS_TEXT.get(self.status, self.status),
                "progress": round(self.progress, 4),
                "message": self.message,
                # 只回传新增日志：长任务轮询时避免每次重复传输上千行
                "logs": self.logs[start:],
                "summary": list(self.summary),
                "log_start": self._log_dropped + start,
                "log_total": self._log_dropped + len(self.logs),
                "error": self.error,
                "result": self.result,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }


class TaskManager:
    """简单的内存任务队列（每个任务一个后台线程）。"""

    _MAX_TASKS = 50

    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()
        # 每个回测都会把整池行情载入内存，并行执行会让内存峰值叠加（曾直接把内存打满）。
        # 这里让回测任务排队，同一时间只保留一个回测的峰值内存。
        self._backtest_gate = threading.Semaphore(1)

    def submit(
        self,
        kind: str,
        payload: dict[str, Any],
        runner: Callable[[dict[str, Any], Task], dict[str, Any] | None],
    ) -> dict[str, Any]:
        task = Task(id=uuid.uuid4().hex, kind=kind)
        with self._lock:
            self._tasks[task.id] = task
            self._prune()
        thread = threading.Thread(
            target=self._execute,
            args=(task, payload, runner),
            name=f"qt-{kind}-{task.id[:8]}",
            daemon=True,
        )
        thread.start()
        return task.to_dict()

    def _execute(
        self,
        task: Task,
        payload: dict[str, Any],
        runner: Callable[[dict[str, Any], Task], dict[str, Any] | None],
    ) -> None:
        task.mark_running()
        task.log("任务开始")
        gate = self._backtest_gate if task.kind == "backtest" else None
        if gate is not None and not gate.acquire(blocking=False):
            task.log("已有回测在运行，排队等待前一个回测结束…")
            while not gate.acquire(timeout=0.5):
                if task.cancel_requested:
                    task.cancel()
                    task.log("任务在排队阶段被取消")
                    return
        try:
            result = runner(payload, task)
        except BacktestCancelled as exc:
            task.log(f"任务已取消：{exc}")
            task.cancel()
        except Exception as exc:  # noqa: BLE001 - 需要把异常回传前端
            traceback.print_exc()
            task.log(f"任务失败：{exc}")
            task.fail(f"{type(exc).__name__}: {exc}")
        else:
            task.finish(result)
        finally:
            if gate is not None:
                gate.release()

    def cancel(self, task_id: str) -> dict[str, Any] | None:
        """请求取消任务；任务不存在返回 None，已结束返回当前状态。"""

        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            return None
        task.request_cancel()
        return task.to_dict()

    def get(self, task_id: str, logs_from: int = 0) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
        return task.to_dict(logs_from=logs_from) if task else None

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            tasks = list(self._tasks.values())
        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return [t.to_dict() for t in tasks]

    def has_active(self, kind: str) -> bool:
        """是否存在指定类型的未完成任务。"""

        with self._lock:
            return any(
                t.kind == kind and t.status in {"pending", "running"}
                for t in self._tasks.values()
            )

    def _prune(self) -> None:
        if len(self._tasks) <= self._MAX_TASKS:
            return
        finished = [
            t for t in self._tasks.values() if t.status in {"success", "error", "cancelled"}
        ]
        finished.sort(key=lambda t: t.created_at)
        for task in finished[: max(0, len(self._tasks) - self._MAX_TASKS)]:
            self._tasks.pop(task.id, None)


class WebService:
    """Web 控制台业务服务。"""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or Path.cwd()).resolve()
        self.configs_dir = self.root / "configs"
        self.configs_dir.mkdir(parents=True, exist_ok=True)
        self.tasks = TaskManager()
        self._result_lock = threading.Lock()
        self._plot_lock = threading.Lock()
        self._report_lock = threading.Lock()
        self._report_files: dict[str, Path] = {}
        self._last_result: dict[str, Any] | None = None
        self._calendar_lock = threading.Lock()
        self._calendar_refresh_lock = threading.Lock()
        self._calendars: dict[str, TradeCalendar] = {}
        self._data_index_lock = threading.Lock()
        self._data_indexes: dict[str, dict[str, Any]] = {}
        self._label_lock = threading.Lock()
        self._label_cache: tuple[tuple[tuple[str, float], ...], dict[str, str]] | None = None
        self._pool_lock = threading.Lock()
        self._pool_cache: tuple[tuple[tuple[str, float, int], ...], dict[str, Any]] | None = None
        self.paper = PaperSessionManager(self.root / "paper_sessions")

    # ------------------------------------------------------------------ 通用
    def resolve_path(self, path: str | Path) -> Path:
        """把相对路径解析到工作目录下。"""

        p = Path(path)
        return p if p.is_absolute() else (self.root / p)

    def _web_path(self, path: str | Path | None) -> str | None:
        """把配置里的路径转成相对工作目录的 POSIX 形式，便于前端下拉框匹配。"""

        if not path:
            return path
        candidate = Path(str(path))
        if not candidate.is_absolute():
            candidate = self.configs_dir / candidate
        try:
            return str(candidate.resolve().relative_to(self.root)).replace("\\", "/")
        except (ValueError, OSError):
            return str(path).replace("\\", "/")

    def _trade_calendar(self, cache_dir: str) -> TradeCalendar:
        """按缓存目录复用交易日历实例，避免重复联网。"""

        key = str(self.resolve_path(cache_dir).resolve())
        with self._calendar_lock:
            calendar = self._calendars.get(key)
            if calendar is None:
                calendar = TradeCalendar(self.resolve_path(cache_dir))
                self._calendars[key] = calendar
            return calendar

    def trade_calendar_view(self, month: str | None = None) -> dict[str, Any]:
        """返回交易日历月视图与当前交易状态。"""

        calendar = self._trade_calendar("data_cache")
        # 打开日历时顺带检测更新（6 小时内只检查一次，失败不影响展示）
        try:
            with self._calendar_refresh_lock:
                calendar.auto_refresh(min_interval_hours=6)
        except Exception:  # noqa: BLE001 - 自动更新失败不阻塞日历视图
            pass
        today = date.today()
        raw = (month or "").strip()
        if raw:
            match = re.fullmatch(r"(\d{4})-(\d{1,2})", raw)
            if not match:
                raise ValueError("月份格式应为 YYYY-MM")
            year, month_no = int(match.group(1)), int(match.group(2))
            if not 1 <= month_no <= 12:
                raise ValueError("月份需在 01 ~ 12 之间")
        else:
            year, month_no = today.year, today.month

        first = date(year, month_no, 1)
        next_year = year + 1 if month_no == 12 else year
        next_month_no = 1 if month_no == 12 else month_no + 1
        next_first = date(next_year, next_month_no, 1)
        days = []
        for offset in range((next_first - first).days):
            day = first + timedelta(days=offset)
            days.append(
                {
                    "date": day.isoformat(),
                    "trading": calendar.is_trading_day(day),
                    "today": day == today,
                }
            )
        next_day = calendar.next_trading_day(today)
        info = calendar.info()
        return {
            "today": today.isoformat(),
            "month": f"{year:04d}-{month_no:02d}",
            "is_trading_day": calendar.is_trading_day(today),
            "is_trading_time": calendar.is_trading_time(datetime.now()),
            "status": calendar.status_text(),
            "count": info.get("count", 0),
            "start_date": info.get("start"),
            "end_date": info.get("end"),
            "updated_at": info.get("updated_at"),
            "next_trading_day": next_day.isoformat() if next_day else None,
            "days": days,
        }

    def refresh_trade_calendar(self, month: str | None = None) -> dict[str, Any]:
        """强制更新交易日历并返回更新后的月视图。"""

        calendar = self._trade_calendar("data_cache")
        started = time.perf_counter()
        # 串行化下载，避免连续点击触发多次联网请求
        with self._calendar_refresh_lock:
            if not calendar.refresh():
                raise RuntimeError("获取交易日历失败，请检查网络或 akshare")
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        view = self.trade_calendar_view(month)
        view["refresh"] = {
            "elapsed_ms": elapsed_ms,
            "count": view.get("count", 0),
            "updated_at": view.get("updated_at"),
        }
        return view

    def default_config(self) -> dict[str, Any]:
        """生成一份当前日期默认配置。"""

        end = date.today()
        start = end - timedelta(days=365)
        raw = {
            "start_date": start,
            "end_date": end,
            "warmup_days": 400,
            "initial_capital": 1_000_000.0,
            "benchmark": "000300.SH",
            "benchmarks": ["000300.SH", "000016.SH"],
            "frequency": "1d",
            "universe": ["000001.SZ", "600000.SH"],
            "strategy": "dual_ma",
            "strategy_params": {"short": 5, "long": 20, "weight": 0.4},



            "data": {
                "source": "xueqiu",
                "cache_dir": "data_cache",
                "adjust": "qfq",
                "token": None,
            },
            "cost": {
                "commission_rate": 0.00025,
                "min_commission": 5.0,
                "stamp_tax_rate": 0.0005,
                "transfer_fee_rate": 0.00001,
                "slippage_bps": 5.0,
            },
            "risk": {
                "max_position_pct": 0.5,
                "max_total_position_pct": 0.95,
                "max_drawdown_stop": 0.2,
                "stop_loss_pct": 0.08,
                "take_profit_pct": 0.3,
            },
            "report_dir": "reports",
        }
        pool = self.root / "data_cache" / "leader_dyn_100_3_membership.json"
        if pool.exists():
            # 有龙头池动态成分时默认用它，避免默认配置里成分时间轴为空
            raw["universe"] = []
            raw["membership_file"] = "data_cache/leader_dyn_100_3_membership.json"
        return BacktestConfig(**raw).model_dump(mode="json")

    def list_strategies(self) -> list[dict[str, Any]]:
        """返回已注册策略及其参数元数据。"""

        return [dict(meta) for meta in STRATEGY_META if meta["name"] in _REGISTRY]

    def list_strategy_docs(self) -> dict[str, Any]:
        """返回策略说明文档（合并策略元数据）。"""

        meta = [dict(item) for item in STRATEGY_META if item["name"] in _REGISTRY]
        return build_strategy_docs(meta)

    def build_config(self, payload: dict[str, Any]) -> BacktestConfig:
        """由前端 JSON 构建并校验配置。"""

        payload = dict(payload or {})
        universe = payload.get("universe") or []
        if isinstance(universe, str):
            universe = re.split(r"[\s,，;；]+", universe)
        payload["universe"] = [str(s).strip().upper() for s in universe if str(s).strip()]
        membership_file = str(payload.get("membership_file") or "").strip()
        if membership_file:
            from quant_trader.strategy.membership import IndexMembership

            membership_path = self.resolve_path(membership_file)
            payload["membership_file"] = str(membership_path)
            payload["universe"] = IndexMembership.from_file(membership_path).union()
        try:
            cfg = BacktestConfig(**payload)
        except ValidationError as exc:
            messages = []
            for err in exc.errors():
                loc = ".".join(str(part) for part in err["loc"])
                messages.append(f"{loc}: {err['msg']}")
            raise ValueError("配置校验失败：" + "；".join(messages)) from exc
        if not cfg.universe:
            raise ValueError("标的列表不能为空")
        return cfg

    # ------------------------------------------------------------------ 配置
    def list_configs(self) -> list[str]:
        """列出 configs/ 下的 YAML 配置名。"""

        return [
            path.stem
            for path in sorted(self.configs_dir.iterdir())
            if path.is_file() and path.suffix.lower() in {".yaml", ".yml"}
        ]

    def config_labels(self) -> dict[str, str]:
        """配置名 -> 中文展示名（按配置内的策略与指数变体推导）。

        每次打开页面都要用，但只有增删改配置时才需要重新解析 YAML，
        因此按配置文件集合与修改时间做缓存。
        """

        signature = self._configs_signature()
        with self._label_lock:
            cached = self._label_cache
            if cached is not None and cached[0] == signature:
                return dict(cached[1])

        labels = {item["name"]: item.get("label", item["name"]) for item in STRATEGY_META}
        result: dict[str, str] = {}
        used: set[str] = set()
        for name in self.list_configs():
            path = self.configs_dir / f"{name}.yaml"
            if not path.exists():
                alt = self.configs_dir / f"{name}.yml"
                path = alt if alt.exists() else path
            try:
                cfg = load_config(path)
                label = labels.get(cfg.strategy, name)
            except Exception:  # noqa: BLE001 - 配置损坏或缺失时退回文件名
                label = name
            if name.endswith("_csi500") and "中证500" not in label:
                label = f"{label}（中证500）"
            if label in used:
                label = f"{label}（{name}）"
            used.add(label)
            result[name] = label
        with self._label_lock:
            self._label_cache = (signature, result)
        return dict(result)

    def strategy_phase_defaults(self) -> dict[str, int]:
        """策略 → 默认相位数量（取自 configs/<策略名>.yaml，缺失时回退 10）。

        前端切换策略时用它把「起点数」带到该策略的默认档位，
        否则所有策略都停在同一个数字上（例如 momentum 应为 20 相位）。
        """

        defaults: dict[str, int] = {meta["name"]: DEFAULT_PHASE_COUNT for meta in STRATEGY_META}
        for name in defaults:
            path = self.configs_dir / f"{name}.yaml"
            if not path.exists():
                alt = self.configs_dir / f"{name}.yml"
                path = alt if alt.exists() else path
            if not path.exists():
                continue
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            count = raw.get("phase_count")
            if count is None:
                continue
            try:
                defaults[name] = int(count)
            except (TypeError, ValueError):
                continue
        return defaults

    def _configs_signature(self) -> tuple[tuple[str, float], ...]:
        """配置文件集合 + 修改时间，用于判断标签缓存是否失效。"""

        signature: list[tuple[str, float]] = []
        try:
            with os.scandir(self.configs_dir) as entries:
                for entry in entries:
                    if entry.name.lower().endswith((".yaml", ".yml")):
                        try:
                            signature.append((entry.name, entry.stat().st_mtime))
                        except OSError:
                            continue
        except OSError:
            return ()
        signature.sort()
        return tuple(signature)

    def save_config(self, name: str, payload: dict[str, Any]) -> str:
        """校验并保存配置为 YAML 文件，返回实际文件名（不含后缀）。"""

        safe_name = self._safe_config_name(name)
        cfg = self.build_config(payload)
        path = self.configs_dir / f"{safe_name}.yaml"
        with path.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(
                cfg.model_dump(mode="json"),
                fh,
                allow_unicode=True,
                sort_keys=False,
            )
        return safe_name

    def load_config_data(self, name: str) -> dict[str, Any]:
        """读取 YAML 配置并转换为 JSON 友好的字典。"""

        safe_name = self._safe_config_name(name)
        path = self.configs_dir / f"{safe_name}.yaml"
        if not path.exists():
            alt = self.configs_dir / f"{safe_name}.yml"
            if alt.exists():
                path = alt
        if not path.exists():
            raise FileNotFoundError(f"配置文件不存在: {safe_name}")
        data = load_config(path).model_dump(mode="json")
        if data.get("membership_file"):
            data["membership_file"] = self._web_path(data["membership_file"])
        return data

    def _safe_config_name(self, name: str) -> str:
        name = (name or "").strip()
        if name.lower().endswith((".yaml", ".yml")):
            name = name.rsplit(".", 1)[0]
        if not name or ".." in name or not re.fullmatch(r"[\w\-.]+", name, flags=re.UNICODE):
            raise ValueError("配置名称只能包含字母、数字、下划线、中划线")
        return name

    # ------------------------------------------------------------------ 缓存
    def list_data(self, cache_dir: str | None = None) -> list[dict[str, Any]]:
        """列出本地 Parquet 行情缓存。"""

        directory = self.resolve_path(cache_dir or "data_cache")
        if not directory.exists():
            return []
        with self._data_index_lock:
            return self._list_data_locked(directory)

    def _list_data_locked(self, directory: Path) -> list[dict[str, Any]]:
        """扫描 Parquet 缓存；用 ``.data_index.json`` 按 mtime/size 复用解析结果。

        目录遍历使用 ``os.scandir``：Windows 上每次 ``stat`` 都是一次系统调用，
        上千个缓存文件逐个 `stat` 要 0.3 秒以上；``os.scandir`` 返回的
        ``DirEntry`` 自带文件类型与大小/时间，可省掉绝大部分系统调用。
        """

        index_path = directory / ".data_index.json"
        index = self._data_indexes.get(str(directory))
        if index is None:
            try:
                index = json.loads(index_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                index = {}
            self._data_indexes[str(directory)] = index

        items: list[dict[str, Any]] = []
        changed = False
        seen: set[str] = set()
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".parquet"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                except OSError:  # 扫描过程中被删除的文件直接跳过
                    continue
                seen.add(entry.name)
                entry_index = index.get(entry.name)
                if (
                    entry_index is None
                    or entry_index.get("mtime") != stat.st_mtime
                    or entry_index.get("size") != stat.st_size
                ):
                    path = Path(entry.path)
                    rows = 0
                    start = end = None
                    try:
                        df = pd.read_parquet(path, columns=["datetime"])
                        rows = int(len(df))
                        if rows:
                            stamps = pd.to_datetime(df["datetime"])
                            start = stamps.min().strftime("%Y-%m-%d")
                            end = stamps.max().strftime("%Y-%m-%d")
                    except Exception:  # noqa: BLE001 - 单个坏文件不影响其他缓存展示
                        pass
                    entry_index = {
                        "mtime": stat.st_mtime,
                        "size": stat.st_size,
                        "rows": rows,
                        "start": start,
                        "end": end,
                    }
                    index[entry.name] = entry_index
                    changed = True
                symbol, adjust, source = self._parse_cache_name(Path(entry.name).stem)
                items.append(
                    {
                        "symbol": symbol,
                        "adjust": adjust,
                        "source": source,
                        "rows": entry_index["rows"],
                        "start": entry_index["start"],
                        "end": entry_index["end"],
                        "size_kb": round(stat.st_size / 1024, 1),
                        "updated_at": datetime.fromtimestamp(stat.st_mtime).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                        "mtime": stat.st_mtime,
                        "file": entry.name,
                    }
                )
        for name in list(index):
            if name not in seen:
                index.pop(name, None)
                changed = True
        if changed:
            try:
                index_path.write_text(
                    json.dumps(index, ensure_ascii=False), encoding="utf-8"
                )
            except OSError:
                pass
        items.sort(key=lambda item: item["mtime"], reverse=True)
        for item in items:
            item.pop("mtime", None)
        return items

    def list_universe_files(self, directory: str | None = None) -> dict[str, Any]:
        """列出可用的成分股列表文件（``*.txt``）。"""

        base = self.resolve_path(directory or "configs")
        items: list[dict[str, Any]] = []
        if base.is_dir():
            for path in sorted(base.glob("*.txt")):
                if not path.is_file():
                    continue
                try:
                    content = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                symbols = [line.strip() for line in content.splitlines() if line.strip()]
                stat = path.stat()
                try:
                    display = str(path.relative_to(Path.cwd())).replace("\\", "/")
                except ValueError:
                    display = str(path).replace("\\", "/")
                items.append(
                    {
                        "name": path.name,
                        "path": display,
                        "label": universe_file_label(path.stem) or display,
                        "symbols": len(symbols),
                        "content": content,
                        "size_kb": round(stat.st_size / 1024, 1),
                        "updated_at": datetime.fromtimestamp(stat.st_mtime).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                    }
                )
        items.sort(key=lambda item: item["name"])
        return {"items": items}

    def list_membership_files(self, directory: str | None = None) -> dict[str, Any]:
        """列出可用的指数成分时间轴文件（``*_membership.json``），并附带预热覆盖率。"""

        from quant_trader.data.cache import _coverage_store  # noqa: WPS433

        base = self.resolve_path(directory or "data_cache")
        leader_labels = self._leader_pool_labels()
        cache_dir = self.resolve_path("data_cache")
        store = _coverage_store(cache_dir)
        items: list[dict[str, Any]] = []
        if base.is_dir():
            for path in sorted(base.glob("*_membership.json")):
                if not path.is_file():
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                symbols = sorted({s for values in raw.values() for s in values})
                try:
                    display = str(path.relative_to(Path.cwd())).replace("\\", "/")
                except ValueError:
                    display = str(path).replace("\\", "/")
                index_code = index_code_from_membership_file(path.stem) or ""
                union_file = ""
                if index_code:
                    union_path = _resolve_membership_union(path, index_code, None)
                    try:
                        union_file = str(union_path.relative_to(Path.cwd())).replace(
                            "\\", "/"
                        )
                    except ValueError:
                        union_file = str(union_path).replace("\\", "/")
                stat = path.stat()
                stem = path.stem
                if index_code:
                    kind, kind_label = "index", "指数成分"
                elif stem.startswith("leader_"):
                    kind, kind_label = "leader", "龙头池"
                elif stem.startswith("static_"):
                    kind, kind_label = "static", "静态抽样"
                elif stem.startswith("board_"):
                    kind, kind_label = "board", "板块池"
                else:
                    kind, kind_label = "custom", "自建池"
                if kind == "custom":
                    # 自建池直接用文件名（去掉 _membership）作为显示名，即用户创建时填写的名称
                    stem_key = (
                        stem[: -len("_membership")] if stem.endswith("_membership") else stem
                    )
                    default_label = CUSTOM_POOL_LABELS.get(stem_key, stem_key)
                else:
                    default_label = membership_file_label(path.stem)

                # --- 预热覆盖率（通用：基于并集 symbols 最早日期前推 400 自然日）---
                coverage_info = self._compute_coverage_raw(
                    raw, symbols, store, warmup_days=400, cache_dir=cache_dir
                )

                items.append(
                    {
                        "name": path.name,
                        "path": display,
                        "label": leader_labels.get(path.name) or default_label or display,
                        "periods": len(raw),
                        "start": min(raw) if raw else "",
                        "end": max(raw) if raw else "",
                        "symbols": symbols,
                        "union_count": len(symbols),
                        "index_code": index_code,
                        "kind": kind,
                        "kind_label": kind_label,
                        "union_file": union_file,
                        "updated_at": datetime.fromtimestamp(stat.st_mtime).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                        "mtime": stat.st_mtime,
                        "coverage": coverage_info,
                    }
                )
        return {"items": items}

    @staticmethod
    def _compute_coverage_raw(
        raw: dict,
        symbols: list[str],
        store: dict,
        warmup_days: int = 400,
        adjust: str = "qfq",
        cache_dir: Path | None = None,
    ) -> dict[str, Any]:
        """通用：基于 membership JSON + union symbols 计算预热区间覆盖率。"""
        from datetime import timedelta

        if not raw or not symbols:
            return {
                "union_count": 0,
                "covered_count": 0,
                "coverage": 0.0,
                "warmup_start": None,
                "warmup_end": None,
                "missing": [],
                "missing_detail": [],
            }
        pool_start = min(raw.keys())
        pool_start_date = date.fromisoformat(str(pool_start))
        warmup_end = pool_start_date - timedelta(days=1)
        warmup_start = warmup_end - timedelta(days=warmup_days)
        covered: list[str] = []
        missing: list[str] = []
        missing_detail: list[dict[str, Any]] = []
        for symbol in symbols:
            # 交易所后缀要按标的自身取（北交所 .BJ 的缓存名也是 *_BJ_*，
            # 早期写成「非 SH 即 SZ」会让北交所池的覆盖率恒为 0）
            bare, _, suffix = symbol.partition(".")
            exchange = suffix.upper() or "SZ"
            code = bare
            ckey = f"{code}_{exchange}_{adjust}_xueqiu.parquet"
            entry = store.get(ckey)
            # 覆盖率记录可能与缓存文件不同步（批量写入没落记录、记录被重建、文件被外部改写）：
            # 一旦 mtime 对不上就直接读文件头尾重建区间，避免把「本地有数据」误报成缺失
            if cache_dir is not None:
                file_path = Path(cache_dir) / ckey
                if file_path.exists():
                    try:
                        file_mtime = file_path.stat().st_mtime
                    except OSError:
                        file_mtime = None
                    stale = (
                        entry is None
                        or abs(float(entry.get("mtime") or 0.0) - (file_mtime or 0.0)) > 1e-6
                    )
                    if stale and file_mtime is not None:
                        try:
                            stamps = pd.read_parquet(file_path, columns=["datetime"])["datetime"]
                        except Exception:  # noqa: BLE001 - 读不出来就沿用旧记录
                            stamps = None
                        if stamps is not None and len(stamps):
                            entry = {
                                "ranges": [[
                                    stamps.min().date().isoformat(),
                                    stamps.max().date().isoformat(),
                                ]],
                                "mtime": file_mtime,
                            }
                            store[ckey] = entry
            hit = False
            local_first: str = "—"
            local_last: str = "—"
            reason = "无缓存记录"
            if entry:
                ranges = entry.get("ranges", [])
                if ranges:
                    local_first = ranges[0][0]
                    local_last = ranges[-1][1]
                    if ranges[-1][1] < warmup_start.isoformat():
                        reason = "本地行情整体早于预热窗口（数据源截断）"
                    elif ranges[0][0] > warmup_end.isoformat():
                        reason = f"上市/行情起点晚于预热窗口（{local_first} > {warmup_end.isoformat()}）"
                    else:
                        reason = "预热窗口内有行情缺口"
                else:
                    reason = "有记录但无有效行情区间"
                for rs, re_ in ranges:
                    rs_d = date.fromisoformat(rs)
                    re_d = date.fromisoformat(re_)
                    if re_d >= warmup_start and rs_d <= warmup_end:
                        hit = True
                        break
            if hit:
                covered.append(symbol)
            else:
                missing.append(symbol)
                missing_detail.append({
                    "symbol": symbol,
                    "local_first": local_first,
                    "local_last": local_last,
                    "reason": reason,
                })
        return {
            "union_count": len(symbols),
            "covered_count": len(covered),
            "coverage": round(len(covered) / len(symbols), 4),
            "warmup_start": warmup_start.isoformat(),
            "warmup_end": warmup_end.isoformat(),
            "missing": missing,
            "missing_detail": missing_detail,
        }

    def membership_detail(self, membership_file: str) -> dict[str, Any]:
        """读取池文件的逐期成分与并集，供前端查看成分股。"""

        if not membership_file:
            raise ValueError("请选择要查看的池")
        path = self.resolve_path(membership_file)
        if not path.name.endswith("_membership.json"):
            raise ValueError("只能查看 *_membership.json 池文件")
        if not path.is_file():
            raise FileNotFoundError(f"池文件不存在：{path.name}")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"池文件内容无法解析：{path.name}") from exc
        periods = [
            {"date": day, "symbols": sorted(raw[day]), "count": len(raw[day])}
            for day in sorted(raw)
        ]
        union = sorted({symbol for values in raw.values() for symbol in values})
        return {
            "name": path.name,
            "periods": periods,
            "union": union,
            "union_count": len(union),
        }

    def list_fundamentals_files(self, directory: str | None = None) -> dict[str, Any]:
        """按报告期列出 PIT 基本面文件与公告日范围。"""

        base = self.resolve_path(directory or "data_fundamentals_pit")
        items: list[dict[str, Any]] = []
        if not base.is_dir():
            return {"items": items}
        for path in sorted(base.glob(f"{PIT_FILE_PREFIX}*.csv")):
            if not path.is_file():
                continue
            report_text = path.stem[len(PIT_FILE_PREFIX) :]
            try:
                date.fromisoformat(report_text)
            except ValueError:
                continue
            stat = path.stat()
            rows = 0
            codes = 0
            announce_range = "—"
            try:
                df = pd.read_csv(
                    path,
                    usecols=["code", "announce_date"],
                    dtype={"code": str},
                    encoding="utf-8-sig",
                )
                rows = int(len(df))
                codes = int(df["code"].nunique())
                announce_dates = pd.to_datetime(df["announce_date"], errors="coerce").dropna()
                if not announce_dates.empty:
                    announce_range = (
                        f"{announce_dates.min().date()} ~ {announce_dates.max().date()}"
                    )
            except Exception:  # noqa: BLE001 - 单个坏文件不影响列表展示
                pass
            try:
                display = str(path.relative_to(Path.cwd())).replace("\\", "/")
            except ValueError:
                display = str(path).replace("\\", "/")
            items.append(
                {
                    "name": path.name,
                    "path": display,
                    "report_range": report_text,
                    "announce_range": announce_range,
                    "rows": rows,
                    "codes": codes,
                    "size_kb": round(stat.st_size / 1024, 1),
                    "updated_at": datetime.fromtimestamp(stat.st_mtime).strftime(
                        "%Y-%m-%d %H:%M"
                    ),
                }
            )
        return {"items": items}

    @staticmethod
    def _parse_cache_name(stem: str) -> tuple[str, str, str]:
        """解析 ``{symbol}_{adjust}_{source}`` 形式的缓存文件名。"""

        parts = stem.rsplit("_", 2)
        if len(parts) == 3:
            symbol_part, adjust, source = parts
        else:
            symbol_part, adjust, source = stem, "", ""
        if "_" in symbol_part:
            code, market = symbol_part.rsplit("_", 1)
            if market in {"SH", "SZ", "BJ"}:
                symbol = f"{code}.{market}"
            else:
                symbol = symbol_part.replace("_", ".")
        else:
            symbol = symbol_part
        return symbol, adjust, source

    # ------------------------------------------------------------------ 报告
    def list_reports(self, report_dir: str | None = None) -> list[dict[str, Any]]:
        """列出已生成的 HTML 报告。"""

        directory = self.resolve_path(report_dir or "reports")
        if not directory.exists():
            return []
        items: list[dict[str, Any]] = []
        # os.scandir 一次遍历即可拿到名称/大小/时间，避免逐文件 is_file + stat
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".html"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                self._remember_report(entry.name, Path(entry.path))
                items.append(
                    {
                        "name": entry.name,
                        "url": f"/reports/{quote(entry.name)}",
                        "size_kb": round(stat.st_size / 1024, 1),
                        "created_at": datetime.fromtimestamp(stat.st_mtime).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                        "mtime": stat.st_mtime,
                    }
                )
        order = self._load_order()
        order_index = {nm: i for i, nm in enumerate(order)}
        fallback = len(order_index)
        # 单一排序出口：用户自定义顺序优先，未排序的按修改时间倒序
        items.sort(key=lambda item: (order_index.get(item["name"], fallback), -item["mtime"]))
        for item in items:
            item.pop("mtime", None)
        return items

    def register_report(self, path: str | Path) -> None:
        """登记报告文件，便于自定义 report_dir 时也能通过 /reports/ 访问。"""

        file_path = Path(path)
        if not file_path.is_absolute():
            file_path = self.root / file_path
        self._remember_report(file_path.name, file_path)

    def _remember_report(self, name: str, path: Path) -> None:
        """登记报告路径；``resolve()`` 会逐文件查询真实路径（Windows 上很慢），
        这里直接用绝对路径登记，只在读取时校验是否落在报告目录内。"""

        with self._report_lock:
            known = self._report_files.get(name)
            if known is not None and str(known) == str(path):
                return
            self._report_files[name] = path

    def resolve_report(self, name: str) -> Path:
        """解析报告文件名，返回可安全读取的路径。"""

        safe_name = Path(name).name
        if not safe_name or safe_name != name or not safe_name.lower().endswith(".html"):
            raise FileNotFoundError(f"报告不存在: {name}")
        with self._report_lock:
            registered = self._report_files.get(safe_name)
        if registered is not None and registered.is_file():
            return registered
        directory = self.resolve_path("reports").resolve()
        candidate = (directory / safe_name).resolve()
        if not candidate.is_relative_to(directory) or not candidate.is_file():
            raise FileNotFoundError(f"报告不存在: {safe_name}")
        return candidate

    def delete_report(self, name: str) -> dict[str, Any]:
        """删除单个 HTML 报告。"""

        path = self.resolve_report(name)
        path.unlink(missing_ok=True)
        with self._report_lock:
            self._report_files.pop(path.name, None)
            self._remove_from_order(path.name)
        return {"name": path.name, "deleted": True}

    def batch_delete_reports(self, names: list[str]) -> dict[str, Any]:
        """批量删除报告，逐条返回成功与失败结果。"""

        cleaned = [str(name) for name in names if str(name).strip()]
        if not cleaned:
            raise ValueError("请至少选择一个报告")
        result: dict[str, Any] = {"action": "delete", "succeeded": [], "errors": []}
        for name in dict.fromkeys(cleaned):
            try:
                self.delete_report(name)
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其他报告
                result["errors"].append(
                    {"name": Path(name).name or name, "error": str(exc)}
                )
            else:
                result["succeeded"].append(Path(name).name)
        return result

    def rename_report(self, name: str, new_name: str) -> dict[str, Any]:
        """重命名 HTML 报告，便于给历史报告起有意义的名字、避免被覆盖。

        仅允许同目录内纯文件名重命名，禁止路径穿越；目标文件已存在时拒绝覆盖。
        """

        path = self.resolve_report(name)
        target = (new_name or "").strip()
        if not target:
            raise ValueError("新文件名不能为空")
        if not target.lower().endswith(".html"):
            target = target + ".html"
        # 只允许纯文件名，杜绝 ../ 或子目录穿越
        if Path(target).name != target or target in {".", ".."}:
            raise ValueError("新文件名不合法，不能包含路径分隔符")
        if target.lower() == path.name.lower():
            raise ValueError("新文件名与原文件名相同")
        dest = path.with_name(target)
        if dest.exists():
            raise FileExistsError(f"目标文件已存在: {target}")
        path.rename(dest)
        with self._report_lock:
            self._report_files.pop(path.name, None)
            self._report_files[dest.name] = dest
            self._replace_in_order(path.name, dest.name)
        return {"old_name": path.name, "new_name": dest.name, "renamed": True}

    # ------------------------------------------------------------------ 报告排序
    def _order_file(self) -> Path:
        return self.resolve_path("reports") / ".report_order.json"

    def _load_order(self) -> list[str]:
        f = self._order_file()
        if not f.is_file():
            return []
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        return [str(x) for x in data if isinstance(x, str)]

    def _save_order(self, names: list[str]) -> None:
        f = self._order_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(names, ensure_ascii=False, indent=2), encoding="utf-8")

    def _remove_from_order(self, name: str) -> None:
        order = self._load_order()
        if name in order:
            self._save_order([n for n in order if n != name])

    def _replace_in_order(self, old: str, new: str) -> None:
        order = self._load_order()
        if old in order:
            self._save_order([new if n == old else n for n in order])

    def move_report(self, name: str, action: str) -> dict[str, Any]:
        """调整报告顺序：up / down / top / bottom，持久化到 .report_order.json。"""

        path = self.resolve_report(name)
        action = (action or "").strip().lower()
        if action not in {"up", "down", "top", "bottom"}:
            raise ValueError(f"不支持的移动操作: {action}")
        reports_dir = self.resolve_path("reports")
        existing = {p.name for p in reports_dir.glob("*.html") if p.is_file()}
        with self._report_lock:
            # 合并：用户已排的（仍存在）保持顺序，新增报告按时间倒序追加
            saved_valid = [n for n in self._load_order() if n in existing]
            new_files = sorted(
                (n for n in existing if n not in saved_valid),
                key=lambda n: (reports_dir / n).stat().st_mtime,
                reverse=True,
            )
            merged = saved_valid + new_files
            if path.name not in merged:
                merged.append(path.name)
            idx = merged.index(path.name)
            if action == "up" and idx > 0:
                merged[idx], merged[idx - 1] = merged[idx - 1], merged[idx]
            elif action == "down" and idx < len(merged) - 1:
                merged[idx], merged[idx + 1] = merged[idx + 1], merged[idx]
            elif action == "top":
                merged.pop(idx)
                merged.insert(0, path.name)
            elif action == "bottom":
                merged.pop(idx)
                merged.append(path.name)
            self._save_order(merged)
        return {"name": path.name, "action": action, "order": merged}

    def _last_result_value(self) -> dict[str, Any] | None:
        with self._result_lock:
            return self._last_result

    def _set_last_result(self, result: dict[str, Any]) -> None:
        with self._result_lock:
            self._last_result = result

    # ------------------------------------------------------------------ 任务
    def submit_download(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.tasks.has_active("download"):
            raise ValueError("已有下载任务正在执行，请等待完成后再提交")
        cfg = self.build_config(payload)
        return self.tasks.submit("download", cfg.model_dump(mode="json"), self._run_download)

    def submit_backtest(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.tasks.has_active("backtest"):
            raise ValueError("已有回测任务正在执行，请等待完成后再提交")
        # phase_average / rebalance_days 是回测控制参数，不属于 BacktestConfig
        # 先 pop 出来，再把 BacktestConfig 字段 + 控制字段一起 submit
        control: dict[str, Any] = {}
        for key in ("phase_average", "phase_count", "phase_return_mode"):
            if key in payload:
                control[key] = payload.pop(key)
        cfg = self.build_config(payload)
        merged = cfg.model_dump(mode="json")
        merged.update(control)
        return self.tasks.submit("backtest", merged, self._run_backtest)

    # ------------------------------------------------------------------ 快速选股
    def select_tickers(self, payload: dict[str, Any]) -> dict[str, Any]:
        """独立选股：加载行情 + 调用策略 select_targets_via_history，
        不跑完整回测。同步返回，适合盘前/盘中快速决策。"""

        from datetime import date as _date, datetime as _dt, timedelta

        from quant_trader.data.feed import DataFeed  # noqa: WPS433
        from quant_trader.data.sources import get_data_source  # noqa: WPS433
        from quant_trader.data.trade_calendar import TradeCalendar  # noqa: WPS433
        from quant_trader.strategy.base import _REGISTRY as strategy_registry  # noqa: WPS433

        strategy_name = str(payload.get("strategy") or "").strip()
        if not strategy_name:
            raise ValueError("请选择一个策略")
        strategy_cls = strategy_registry.get(strategy_name)
        if strategy_cls is None:
            raise ValueError(f"未知策略: {strategy_name}")

        strategy_params = dict(payload.get("strategy_params") or {})
        index_sym = str(strategy_params.get("index_symbol", "000300.SH"))

        # 选股基准日：今天或指定日期
        end_date_str = str(payload.get("end_date") or "").strip()
        if end_date_str:
            end_date = _date.fromisoformat(end_date_str)
        else:
            # 默认选最近一个交易日
            cal = TradeCalendar(self.root / "data_cache")
            end_date = cal.prev_trading_day(_date.today()) or _date.today()

        # 股票池
        universe = payload.get("universe")
        if not universe:
            cfg = self.build_config({**payload, "start_date": end_date, "end_date": end_date})
            universe = list(cfg.universe) if cfg.universe else []
        universe = list(universe or [])

        if not universe:
            raise ValueError("股票池为空，请选择指数成分或自定义池")

        # 数据源
        data_cfg = payload.get("data") or {}
        cache_dir = self.resolve_path(str(data_cfg.get("cache_dir", "data_cache")))
        source = get_data_source(
            str(data_cfg.get("source", "akshare")),
            token=data_cfg.get("token"),
            cache_dir=str(cache_dir),
        )

        # 预热：需要足够长的历史来算 MA200 / 动量等
        warmup_days = int(payload.get("warmup_days", 400))
        warm_start = end_date - timedelta(days=warmup_days)

        feed = DataFeed(
            source,
            symbols=universe + [index_sym],
            start=warm_start,
            end=end_date + timedelta(days=10),  # 多加载几天缓冲
            adjust=str(data_cfg.get("adjust", "qfq")),
            cache_dir=str(cache_dir),
            st_periods=data_cfg.get("st_periods") or [],
            read_only_cache=True,
        )

        strategy_instance = strategy_cls(strategy_params)
        holdings = list(payload.get("holdings") or [])
        selection = strategy_instance.select_targets_via_history(
            feed, end_date, holdings=holdings
        )
        if selection is None:
            raise ValueError(
                f"策略 {strategy_name} 暂不支持独立选股"
            )

        # 下一交易日
        cal = TradeCalendar(self.root / "data_cache")
        next_day = cal.next_trading_day(end_date)

        trades: list[dict[str, Any]] = []
        for sym in selection.get("buy", []):
            trades.append({"symbol": sym, "side": "buy"})
        for sym in selection.get("sell", []):
            trades.append({"symbol": sym, "side": "sell"})

        return {
            "strategy": strategy_name,
            "signal_date": end_date.isoformat(),
            "trade_date": next_day.isoformat() if next_day else None,
            "market_ok": selection.get("market_ok", True),
            "targets": selection.get("targets", []),
            "buy": selection.get("buy", []),
            "sell": selection.get("sell", []),
            "scores": selection.get("scores", {}),
            "rationale": selection.get("rationale"),
            "holdings_input": holdings,
            "trades": trades,
            "mode": "independent_select",
        }

    def submit_fundamentals(self, payload: dict[str, Any]) -> dict[str, Any]:
        """创建基本面快照下载任务（akshare）。"""

        index_code = str(payload.get("index_code") or "000300").strip().zfill(6)
        universe_file = str(payload.get("universe_file") or "").strip()
        if not universe_file:
            universe_file = f"configs/universe_{index_code}.txt"
        elif index_code != "000300" and Path(universe_file).name == "hs300_universe.txt":
            # 避免下载其他指数时覆盖沪深300成分股列表
            universe_file = str(Path(universe_file).with_name(f"universe_{index_code}.txt"))
        options = {
            "quarters": int(payload.get("quarters") or 8),
            "end": payload.get("end") or None,
            "out_dir": str(payload.get("out_dir") or "data_fundamentals_pit"),
            "universe_file": universe_file,
            "index_code": index_code,
        }
        return self.tasks.submit("fundamentals", options, self._run_fundamentals)

    def submit_update_constituents(self, payload: dict[str, Any]) -> dict[str, Any]:
        """创建"更新指数成分股"任务：拉取最新成分股，有变化才写文件。"""

        universe_file = str(payload.get("universe_file") or "").strip()
        raw_code = str(payload.get("index_code") or "").strip()
        index_code = raw_code.zfill(6) if raw_code else ""
        if not index_code:
            index_code = index_code_from_universe_file(universe_file) or ""
        if not index_code or len(index_code) != 6 or not index_code.isdigit():
            raise ValueError(
                "无法识别指数代码：请选择对应指数的成分股文件"
                "（如 configs/universe_000905.txt），或传入 index_code"
            )
        if not universe_file:
            universe_file = (
                "configs/hs300_universe.txt"
                if index_code == "000300"
                else f"configs/universe_{index_code}.txt"
            )
        return self.tasks.submit(
            "update_constituents",
            {"index_code": index_code, "universe_file": universe_file},
            self._run_update_constituents,
        )

    def _run_update_constituents(
        self, payload: dict[str, Any], task: Task
    ) -> dict[str, Any]:
        task.log("开始更新指数成分股（仅刷新成分股列表，不下载行情）")
        result = refresh_universe_file(
            universe_file=payload["universe_file"],
            index_code=payload["index_code"],
            log=task.log,
            progress=task.set_progress,
        )
        if result.get("changed"):
            added = len(result.get("added") or [])
            removed = len(result.get("removed") or [])
            task.log(f"完成：成分股已更新（新增 {added}，调出 {removed}）")
        else:
            task.log("完成：成分股无调整，文件保持不变")
        return result

    def submit_update_membership(self, payload: dict[str, Any]) -> dict[str, Any]:
        """创建"更新成分时间轴"任务：拉取最新成分，有变化才追加期别。"""

        membership_file = str(payload.get("membership_file") or "").strip()
        raw_code = str(payload.get("index_code") or "").strip()
        index_code = raw_code.zfill(6) if raw_code else ""
        if not index_code:
            index_code = index_code_from_membership_file(membership_file) or ""
        if not membership_file:
            raise ValueError("请选择成分时间轴文件")
        if not index_code or len(index_code) != 6 or not index_code.isdigit():
            raise ValueError(
                "无法识别指数代码：请选择已登记的成分时间轴文件"
                "（如 data_cache/cyb50_membership.json），或传入 index_code"
            )
        return self.tasks.submit(
            "update_membership",
            {"index_code": index_code, "membership_file": membership_file},
            self._run_update_membership,
        )

    def _run_update_membership(
        self, payload: dict[str, Any], task: Task
    ) -> dict[str, Any]:
        task.log("开始更新成分时间轴（仅追加调样期别，不下载行情）")
        result = refresh_membership(
            membership_file=payload["membership_file"],
            index_code=payload["index_code"],
            log=task.log,
            progress=task.set_progress,
        )
        if result.get("changed"):
            task.log(
                f"完成：已追加期别 {result.get('new_date')}"
                f"（新增 {len(result.get('added') or [])}，"
                f"调出 {len(result.get('removed') or [])}）"
            )
        else:
            task.log("完成：成分无调整，时间轴保持不变")
        return result

    # ------------------------------------------------------------------ 自建池
    def create_custom_pool(self, payload: dict[str, Any]) -> dict[str, Any]:
        """把手填的标的保存为单期自建池（``data_cache/{名称}_membership.json``）。"""

        from quant_trader.data.board_pool import DEFAULT_START, parse_pool_stem

        name = str(payload.get("name") or "").strip()
        if name.endswith("_membership"):
            name = name[: -len("_membership")].strip()
        if not name:
            raise ValueError("请填写自建池名称")
        if len(name) > 30:
            raise ValueError("自建池名称过长（最多 30 个字符）")
        if any(char in name for char in '\\/:*?"<>|') or name.startswith("."):
            raise ValueError('自建池名称不能包含 \\ / : * ? " < > | 或点开头')
        if (
            name.startswith(("board_", "static_", "leader_"))
            or re.fullmatch(r"\d{6}", name)
            or parse_pool_stem(f"{name}_membership") is not None
        ):
            raise ValueError("该名称会被识别为板块池 / 静态抽样 / 龙头池 / 指数成分，请换一个名称")

        symbols = self._parse_pool_symbols(payload.get("symbols"))
        if not symbols:
            raise ValueError("请先在标的列表填写至少一个代码")

        target = self.resolve_path("data_cache") / f"{name}_membership.json"
        if target.exists():
            raise ValueError(f"已存在同名自建池：{target.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({DEFAULT_START.isoformat(): symbols}, ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )
        return {
            "name": target.name,
            "label": name,
            "path": f"data_cache/{target.name}",
            "periods": 1,
            "start": DEFAULT_START.isoformat(),
            "count": len(symbols),
            "symbols": symbols,
        }

    @staticmethod
    def _parse_pool_symbols(raw: Any) -> list[str]:
        """把文本框内容（换行 / 逗号 / 空格分隔）规范化为 ``600000.SH`` 形式的代码列表。"""

        if isinstance(raw, (list, tuple)):
            tokens = [str(item) for item in raw]
        else:
            tokens = re.split(r"[\s,，;；、]+", str(raw or ""))
        symbols: list[str] = []
        invalid: list[str] = []
        for token in tokens:
            text = token.strip().upper().replace(" ", "")
            if not text:
                continue
            compact = text.replace(".", "")
            if compact[:2] in {"SH", "SZ", "BJ"}:
                market, code = compact[:2], compact[2:]
            elif compact[-2:] in {"SH", "SZ", "BJ"}:
                market, code = compact[-2:], compact[:-2]
            else:
                market, code = "", compact
            if not re.fullmatch(r"\d{6}", code):
                invalid.append(token.strip())
                continue
            if not market:
                if code.startswith(("60", "68", "69")):
                    market = "SH"
                elif code.startswith(("00", "30")):
                    market = "SZ"
                elif code.startswith(("92", "4", "8")):
                    market = "BJ"
                else:
                    invalid.append(token.strip())
                    continue
            symbol = f"{code}.{market}"
            if symbol not in symbols:
                symbols.append(symbol)
        if invalid:
            raise ValueError(f"以下代码无法识别：{'、'.join(invalid[:10])}")
        return sorted(symbols)

    def delete_custom_pool(self, payload: dict[str, Any]) -> dict[str, Any]:
        """删除股票池文件（``data_cache`` 下任意 ``*_membership.json`` 都可删除）。

        为保证不会误删行情 / 基本面 / 配置等文件，只允许删除 data_cache 目录内、
        文件名以 ``_membership.json`` 结尾的成分池文件。
        """

        membership_file = str(payload.get("membership_file") or "").strip()
        if not membership_file:
            raise ValueError("请选择要删除的股票池")
        path = self.resolve_path(membership_file)
        if not path.is_file():
            raise FileNotFoundError(f"池文件不存在：{path.name}")
        cache_dir = self.resolve_path("data_cache")
        try:
            path.resolve().relative_to(cache_dir.resolve())
        except ValueError:
            raise ValueError(
                f"只能删除 data_cache 目录下的成分池文件：{path.name}"
            ) from None
        if not path.name.endswith("_membership.json"):
            raise ValueError(f"不是成分池文件：{path.name}")
        path.unlink()
        label = path.stem[: -len("_membership")]
        return {"deleted": path.name, "label": label}

    # ------------------------------------------------------------------ 板块池 / 静态池
    def submit_rebuild_pool(self, payload: dict[str, Any]) -> dict[str, Any]:
        """创建"重建板块池 / 静态抽样池"任务。"""

        from quant_trader.data.board_pool import parse_pool_stem

        membership_file = str(payload.get("membership_file") or "").strip()
        if not membership_file:
            raise ValueError("请选择要重建的池文件")
        path = self.resolve_path(membership_file)
        registered = path.name in self._leader_pool_labels()
        if registered or path.stem.startswith("leader_"):
            if not registered:
                raise ValueError(
                    f"{path.name} 未登记为行业龙头池，无法按龙头参数更新成分"
                )
            if self.tasks.has_active("rebuild_leader_pool"):
                raise ValueError("已有龙头池更新任务正在执行，请等待完成")
            return self.tasks.submit(
                "rebuild_leader_pool",
                {"membership_file": membership_file},
                self._run_update_leader_pool,
            )
        spec = parse_pool_stem(path.stem) if path.suffix == ".json" else None
        if spec is None:
            raise ValueError(
                "该文件不是板块池或静态抽样池（文件名需符合 board_{板块}_{只数} / "
                "static_{只数}_s{种子} 约定）"
            )
        if spec["kind"] == "static" and path.exists() and not payload.get("confirm"):
            raise ValueError(
                "静态抽样池的成分是固定样本：可用市值全集变化后，同一种子也无法复原原抽样，"
                "重建会换掉大部分成分，请确认后再重建"
            )
        if self.tasks.has_active("rebuild_pool"):
            raise ValueError("已有池重建任务正在执行，请等待完成")
        return self.tasks.submit(
            "rebuild_pool", {"membership_file": membership_file}, self._run_rebuild_pool
        )

    #: 池自动更新：每天该时刻（本地时间）检查一次
    POOL_AUTO_UPDATE_TIME = (8, 30)
    #: 自动更新状态（记录上次执行时间，避免重启后重复跑）
    POOL_AUTO_UPDATE_STATE = "data_cache/.pool_auto_update.json"
    POOL_AUTO_UPDATE_GROUPS = ("leader", "index", "board", "static")

    def start_pool_scheduler(self, *, startup_delay: float = 90.0) -> None:
        """启动后台线程：每天定时（并在服务启动后）自动执行三类池的一键更新。"""

        if getattr(self, "_pool_scheduler_started", False):
            return
        self._pool_scheduler_started = True
        logger = logging.getLogger(__name__)

        def loop() -> None:
            time.sleep(max(5.0, startup_delay))
            while True:
                try:
                    self.auto_update_pools()
                except Exception:  # noqa: BLE001 - 后台任务异常不影响主服务
                    logger.exception("池自动更新失败")
                time.sleep(1800)

        threading.Thread(target=loop, name="pool-auto-update", daemon=True).start()

    def auto_update_pools(self, *, force: bool = False) -> list[dict[str, Any]]:
        """每天自动跑一次三类池的一键更新；返回各分组的任务摘要。"""

        now = datetime.now()
        hour, minute = self.POOL_AUTO_UPDATE_TIME
        state_path = self.root / self.POOL_AUTO_UPDATE_STATE
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if not force:
            if now.hour * 60 + now.minute < hour * 60 + minute:
                return []
            if str(state.get("last") or "")[:10] == now.strftime("%Y-%m-%d"):
                return []

        results: list[dict[str, Any]] = []
        for group in self.POOL_AUTO_UPDATE_GROUPS:
            try:
                task = self.submit_rebuild_pools({"group": group, "skip_current": True})
            except ValueError:
                results.append({"group": group, "status": "skipped"})
                continue
            task_id = task["id"]
            deadline = time.time() + 3600
            while time.time() < deadline:
                current = self.tasks.get(task_id) or {}
                if current.get("status") != "running":
                    results.append(
                        {
                            "group": group,
                            "status": current.get("status"),
                            "result": current.get("result"),
                        }
                    )
                    break
                time.sleep(2)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {"last": now.strftime("%Y-%m-%d %H:%M"), "groups": results},
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        return results

    def submit_rebuild_pools(self, payload: dict[str, Any]) -> dict[str, Any]:
        """创建「一键更新」任务：按标签页批量重建 / 更新池成分。"""

        group = str(payload.get("group") or "").strip().lower()
        if group not in {"leader", "index", "board", "static"}:
            raise ValueError("group 只能是 leader / index / board / static")
        if self.tasks.has_active("rebuild_pool") or self.tasks.has_active(
            "rebuild_leader_pool"
        ):
            raise ValueError("已有池更新任务正在执行，请等待完成后再提交")
        return self.tasks.submit(
            "rebuild_pools",
            {"group": group, "skip_current": bool(payload.get("skip_current"))},
            self._run_rebuild_pools,
        )

    def _run_rebuild_pools(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        """按标签页批量更新：龙头池重算、真实指数更新成分、板块池重建。"""

        from quant_trader.data.board_pool import rebuild
        from quant_trader.data.fundamentals_fetch import refresh_membership
        from quant_trader.leader.pool import update_pool

        group = str(payload["group"])
        skip_current = bool(payload.get("skip_current"))
        group_label = {
            "leader": "龙头池",
            "index": "动态指数池",
            "board": "板块池",
            "static": "静态池",
        }[group]
        items = self.list_membership_files("data_cache").get("items") or []
        if group == "leader":
            targets = [item for item in items if item.get("kind") == "leader"]
        elif group == "index":
            targets = [item for item in items if item.get("kind") == "index"]
        elif group == "board":
            targets = [item for item in items if item.get("kind") == "board"]
        else:
            targets = [
                item for item in items if item.get("kind") in {"static", "custom"}
            ]
        if not targets:
            raise ValueError(f"{group_label}标签页下没有可更新的池")

        task.log(f"{group_label}一键更新：共 {len(targets)} 个池")
        leader_names = set(self._leader_pool_labels())
        changed: list[str] = []
        unchanged: list[str] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        for index, item in enumerate(targets, 1):
            name = str(item.get("name") or "")
            label = str(item.get("label") or name)
            task.set_progress(index / len(targets), f"{index}/{len(targets)} {label}")
            kind = str(item.get("kind") or "")
            if group == "static" and kind in {"static", "custom"}:
                reason = "静态抽样需逐个确认" if kind == "static" else "自建池无重建规则"
                skipped.append({"name": name, "reason": reason})
                task.log(f"[{index}/{len(targets)}] 跳过 {label}：{reason}")
                continue
            try:
                path = self.resolve_path(str(item.get("path") or name))
                if group == "leader":
                    if skip_current:
                        from quant_trader.leader.pool import ensure_pool_current

                        result = ensure_pool_current(path, root=self.root, log=task.log)
                        result["changed"] = bool(result.get("added"))
                    else:
                        result = update_pool(path, root=self.root, log=task.log)
                elif group == "index":
                    code = str(item.get("index_code") or "").strip()
                    if not code:
                        skipped.append({"name": name, "reason": "未识别指数代码"})
                        task.log(f"[{index}/{len(targets)}] 跳过 {label}：未识别指数代码")
                        continue
                    result = refresh_membership(
                        membership_file=path, index_code=code, log=task.log
                    )
                else:
                    if name in leader_names:
                        # S3 均衡板块池：按登记方案（含板块限定）重算，而不是市值前 N
                        result = update_pool(path, root=self.root, log=task.log)
                    else:
                        result = rebuild(
                            path,
                            self.resolve_path("data_cache"),
                            date.today(),
                            log=task.log,
                        )
            except Exception as exc:  # noqa: BLE001 - 单个池失败不影响其余
                failed.append({"name": name, "error": str(exc)})
                task.log(f"[{index}/{len(targets)}] 失败 {label}：{exc}")
                continue
            if result.get("changed"):
                changed.append(name)
            else:
                unchanged.append(name)
            task.log(f"[{index}/{len(targets)}] 完成 {label}")

        task.log(
            f"{group_label}一键更新结束：变更 {len(changed)}、未变 {len(unchanged)}、"
            f"跳过 {len(skipped)}、失败 {len(failed)}"
        )
        return {
            "group": group,
            "total": len(targets),
            "changed": len(changed),
            "unchanged": len(unchanged),
            "skipped": len(skipped),
            "failed": failed,
            "changed_pools": changed,
            "skipped_pools": skipped,
        }

    def _run_rebuild_pool(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        from quant_trader.data.board_pool import rebuild

        path = self.resolve_path(payload["membership_file"])
        task.log("开始重建池文件（板块池按市值前 N / 静态池按固定种子）")
        result = rebuild(
            path, self.resolve_path("data_cache"), date.today(), log=task.log
        )
        if result.get("changed"):
            task.log(
                f"完成：{result.get('label')}，共 {result.get('periods')} 期，"
                f"最新期别 {result.get('new_date') or ''}（{result.get('count')} 只）"
            )
        else:
            task.log("完成：池成分无变化，文件未改动")
        return result

    # ------------------------------------------------------------------ 行业龙头池
    def _run_update_leader_pool(
        self, payload: dict[str, Any], task: Task
    ) -> dict[str, Any]:
        """按登记参数重算龙头池的全部期别（行情 / 财报更新后刷新成分）。"""

        from quant_trader.leader.pool import update_pool

        path = self.resolve_path(payload["membership_file"])
        task.log("按原参数重算龙头池：规模、方案、重检频率与上市门槛均沿用登记表")
        result = update_pool(
            path, root=self.root, log=task.log, progress=task.set_progress
        )
        result.pop("members", None)
        result.pop("churn", None)
        if result.get("changed"):
            task.log(
                f"完成：共 {result.get('periods')} 期，最后期别 "
                f"{result.get('end_period') or ''}（{result.get('size')} 只）"
            )
        else:
            task.log("完成：龙头名单与现有时间轴一致，文件未改动")
        return result

    def submit_build_leader_pool(self, payload: dict[str, Any]) -> dict[str, Any]:
        """创建"生成行业龙头池"任务：按配置重新识别龙头，产出成分时间轴。"""

        if self.tasks.has_active("build_leader_pool"):
            raise ValueError("已有龙头池生成任务正在执行，请等待完成后再提交")
        options = self._leader_pool_options(payload)
        return self.tasks.submit(
            "build_leader_pool", options, self._run_build_leader_pool
        )

    # ------------------------------------------------------------------ 预热覆盖率

    def pool_warmup_coverage(
        self, membership_file: str, warmup_days: int = 400, adjust: str = "qfq"
    ) -> dict[str, Any]:
        """计算池的预热区间行情覆盖率（调用通用 ``_compute_coverage_raw``）。"""
        from quant_trader.data.cache import _coverage_store  # noqa: WPS433

        path = self.resolve_path(membership_file)
        if not path.exists():
            raise FileNotFoundError(f"池文件不存在: {membership_file}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        # membership JSON: {date_str: [symbols]}
        symbols = sorted({s for values in payload.values() if isinstance(values, list) for s in values})
        cache_dir = self.resolve_path("data_cache")
        store = _coverage_store(cache_dir)
        result = self._compute_coverage_raw(
            payload, symbols, store, warmup_days, adjust, cache_dir=cache_dir
        )
        result["adjust"] = adjust
        result["source"] = "xueqiu"
        return result

    def submit_warmup_pool(
        self, membership_file: str, warmup_days: int = 400, adjust: str = "qfq"
    ) -> dict[str, Any]:
        """后台下载池成分的预热区间行情。"""
        return self.tasks.submit(
            "warmup_pool",
            {
                "membership_file": membership_file,
                "warmup_days": warmup_days,
                "adjust": adjust,
            },
            self._run_warmup_pool,
        )

    def _run_warmup_pool(self, payload: dict[str, Any], task: Any) -> dict[str, Any]:
        from quant_trader.data.sources import get_data_source  # noqa: WPS433

        membership_file = str(payload.get("membership_file") or "")
        warmup_days = int(payload.get("warmup_days") or 400)
        adjust = str(payload.get("adjust") or "qfq")
        membership_path = self.resolve_path(membership_file)
        if not membership_path.exists():
            raise FileNotFoundError(f"池文件不存在: {membership_file}")
        task.log(f"预热下载: {membership_file} | {warmup_days} 自然日 | {adjust}")

        import json as _json
        from datetime import date, timedelta

        from quant_trader.data.cache import DataCache  # noqa: WPS433

        payload_json = _json.loads(membership_path.read_text(encoding="utf-8"))
        union: set[str] = set()
        for key, symbols in payload_json.items():
            if not key.startswith(("20", "19")):
                continue
            union.update(str(s) for s in symbols)

        pool_start = min(payload_json.keys())
        warmup_end = date.fromisoformat(str(pool_start)) - timedelta(days=1)
        warmup_start = warmup_end - timedelta(days=warmup_days)
        task.log(f"预热区间: {warmup_start} ~ {warmup_end} | 共 {len(union)} 个成分")

        cfg = self.default_config()
        source = get_data_source(
            cfg.get("data", {}).get("source", "xueqiu"),
            token=cfg.get("data", {}).get("token"),
            cache_dir=cfg.get("data", {}).get("cache_dir", "data_cache"),
        )
        cache = DataCache(cfg.get("data", {}).get("cache_dir", "data_cache"))

        ok, fail = 0, 0
        for i, symbol in enumerate(sorted(union), 1):
            try:
                cache.update(source, symbol, warmup_start, warmup_end, adjust)
                ok += 1
            except Exception as exc:  # noqa: BLE001
                fail += 1
                task.log(f"  [{i}/{len(union)}] {symbol} 下载失败: {exc}")
            if i % 20 == 0 or i == len(union):
                task.log(f"  [{i}/{len(union)}] 行情下载 成功={ok} 失败={fail}")

        cache.flush_coverage()
        cov = self.pool_warmup_coverage(membership_file, warmup_days, adjust)
        cov_pct = cov["coverage"] * 100
        miss_count = cov["union_count"] - cov["covered_count"]
        task.log(
            f"预热完成: 行情下载 {ok}/{len(union)} 成功 | "
            f"预热窗口覆盖率 {cov_pct:.1f}% ({cov['covered_count']}/{cov['union_count']})"
        )
        if miss_count > 0:
            task.log(
                f"  ⓘ 缺失 {miss_count} 只不影响回测"
                f"（回测时这些票会自动跳过）"
            )
            # 按原因分组打印详情
            from collections import defaultdict
            by_reason: dict[str, list[dict]] = defaultdict(list)
            for item in cov.get("missing_detail", []):
                by_reason[item["reason"]].append(item)
            for reason, items in by_reason.items():
                task.log(f"    【{reason}】{len(items)} 只:")
                for it in items:
                    rng = f"{it['local_first']}~{it['local_last']}"
                    task.log(f"      {it['symbol']:<12} 本地行情: {rng}")
        return cov

    def list_leader_pools(self) -> dict[str, Any]:
        """已生成的龙头池（含行业覆盖、并集只数、年均换出比例 + 预热覆盖率）。

        每次打开页面都要展示，但池文件只在重建时变化，因此按文件签名缓存解析结果。
        coverage 文件修改会让签名失效、触发重算。
        """

        from quant_trader.leader.pool import list_pools

        cache_dir = self.resolve_path("data_cache")
        signature = self._dir_signature(cache_dir, "_membership.json")
        # coverage.json 变化也触发重算
        cov_path = cache_dir / ".coverage.json"
        try:
            cov_stat = cov_path.stat()
            signature = (*signature, ("__coverage__", cov_stat.st_mtime, cov_stat.st_size))
        except OSError:
            signature = (*signature, ("__coverage__", 0, 0))

        with self._pool_lock:
            cached = self._pool_cache
            if cached is not None and cached[0] == signature:
                return cached[1]
        result = list_pools(self.root)
        # 为每个池补上预热覆盖率（默认 400 自然日）
        for item in result.get("items", []):
            try:
                file_name = item.get("name") or ""
                cov = self.pool_warmup_coverage(f"data_cache/{file_name}", warmup_days=400)
                item["coverage"] = cov
            except Exception:  # noqa: BLE001 - 覆盖率计算失败不阻塞列表展示
                item["coverage"] = None
        with self._pool_lock:
            self._pool_cache = (signature, result)
        return result

    @staticmethod
    def _dir_signature(directory: Path, suffix: str) -> tuple[tuple[str, float, int], ...]:
        """目录内匹配后缀的文件签名（名称 + 修改时间 + 大小）。

        只做目录遍历与 ``stat``，比逐个读文件解析 JSON 快两个数量级。
        """

        signature: list[tuple[str, float, int]] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.name.endswith(suffix):
                        continue
                    try:
                        stat = entry.stat()
                    except OSError:
                        continue
                    signature.append((entry.name, stat.st_mtime, stat.st_size))
        except OSError:
            return ()
        signature.sort()
        return tuple(signature)

    def _leader_pool_labels(self) -> dict[str, str]:
        """龙头池文件名 → 中文标签（只读登记表，避免重复解析成分文件）。"""

        path = self.resolve_path("data_cache/leader_pools.json")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        labels: dict[str, str] = {}
        for item in payload.get("pools") or []:
            name, label = item.get("name"), item.get("label")
            if name and label:
                labels[str(name)] = str(label)
        return labels

    @staticmethod
    def _parse_day(value: Any, field: str, default: date) -> date:
        text = str(value or "").strip()
        if not text:
            return default
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise ValueError(f"{field}格式应为 YYYY-MM-DD") from exc

    def _leader_pool_options(self, payload: dict[str, Any]) -> dict[str, Any]:
        """校验并规整前端提交的龙头池参数。"""

        from quant_trader.leader.pool import DETECT_CHOICES, LeaderPoolSpec

        today = date.today()
        start = self._parse_day(payload.get("start"), "开始日期", date(today.year - 9, 1, 1))
        end = self._parse_day(payload.get("end"), "结束日期", today)
        if end < start:
            raise ValueError("结束日期不能早于开始日期")
        if start < LEADER_POOL_DATA_FLOOR:
            raise ValueError(
                f"开始日期不能早于 {LEADER_POOL_DATA_FLOOR}："
                "该时间点之前的财报与市值数据不完整，生成的成分时间轴无法用于回测"
            )
        if end > today:
            raise ValueError(f"结束日期不能晚于今天（{today}）")

        try:
            size = int(payload.get("size") or 20)
        except (TypeError, ValueError) as exc:
            raise ValueError("股票数量必须是整数") from exc
        if not 5 <= size <= 500:
            raise ValueError("股票数量需在 5 ~ 500 之间")

        detect = str(payload.get("detect") or "annual").strip().lower()
        if detect not in DETECT_CHOICES:
            raise ValueError(
                "重检频率只能选 annual（年度）、semi（半年度）、biennial（两年）或 m18（1.5 年）"
            )

        raw_weights = payload.get("weights")
        weights: list[float] | None = None
        scheme = int(payload.get("scheme") or 3)
        if raw_weights:
            try:
                values = [float(item) for item in raw_weights]
            except (TypeError, ValueError) as exc:
                raise ValueError("自定义权重必须是 4 个数字") from exc
            if len(values) != 4 or min(values) < 0 or sum(values) <= 0:
                raise ValueError("自定义权重需为 4 个非负数，且总和大于 0")
            weights = values
            scheme = 0

        out_spec = LeaderPoolSpec(
            size=size,
            scheme=scheme,
            weights=tuple(weights) if weights else None,
            detect=detect,
            start=start,
            end=end,
            seed=int(payload.get("seed") or 20261216),
            output=str(payload.get("output") or "").strip(),
        )
        out_path = self.root / "data_cache" / out_spec.resolved_output()
        if out_path.exists():
            raise ValueError(
                f"成分时间轴 {out_path.name} 已存在；重新生成会覆盖已有期别，"
                "请改用新的输出文件名，避免历史成分被改写"
            )

        return {
            "size": size,
            "scheme": scheme,
            "weights": weights,
            "detect": detect,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "seed": int(payload.get("seed") or 20261216),
            "output": str(payload.get("output") or "").strip(),
        }

    def _run_build_leader_pool(
        self, payload: dict[str, Any], task: Task
    ) -> dict[str, Any]:
        from quant_trader.leader.pool import LeaderPoolSpec, build_pool

        spec = LeaderPoolSpec(
            size=int(payload["size"]),
            scheme=int(payload.get("scheme") or 3),
            weights=tuple(payload["weights"]) if payload.get("weights") else None,
            detect=str(payload.get("detect") or "annual"),
            start=date.fromisoformat(payload["start"]),
            end=date.fromisoformat(payload["end"]),
            seed=int(payload.get("seed") or 20261216),
            output=str(payload.get("output") or ""),
        )
        task.log("开始识别行业龙头（申万一级 + 市值/净利润/ROE/增速综合打分）")
        result = build_pool(
            spec, root=self.root, log=task.log, progress=task.set_progress
        )
        if result.get("changed"):
            task.log("已写入成分时间轴：可在「标的池模式 → 按指数成分股（动态）」中直接选用")
        else:
            task.log("文件未改动；行情或财报更新后再次点击即可重新检测龙头")
        # 完整成员明细已落盘，任务结果只回传摘要，避免轮询返回体过大
        result.pop("members", None)
        result.pop("churn", None)
        return result

    # ------------------------------------------------------------------ 模拟交易
    def start_paper(self, payload: dict[str, Any]) -> dict[str, Any]:
        """校验配置并启动模拟交易会话。"""

        payload = dict(payload or {})
        _fill_strategy_param_defaults(payload)
        options = payload.pop("paper", {}) or {}
        mode = str(options.get("mode") or "replay").lower()
        if mode == "live":
            today = date.today().isoformat()
            payload.setdefault("start_date", today)
            payload.setdefault("end_date", today)
        cfg = self.build_config(payload)
        return self.paper.start(cfg, options)

    def list_paper_sessions(self) -> list[dict[str, Any]]:
        return self.paper.list_sessions()

    def get_paper_session(self, session_id: str) -> dict[str, Any]:
        return self.paper.get_session(session_id)

    def control_paper(self, session_id: str, action: str) -> dict[str, Any]:
        return self.paper.control(session_id, action)

    def delete_paper_session(self, session_id: str) -> dict[str, Any]:
        self.paper.delete_session(session_id)
        return {"deleted": session_id}

    def batch_paper_sessions(self, action: str, session_ids: list[str]) -> dict[str, Any]:
        return self.paper.batch(action, session_ids)

    def _run_fundamentals(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        end = payload.get("end")
        end_date = date.fromisoformat(str(end)) if end else None
        index_code = str(payload.get("index_code") or "000300").strip().zfill(6)
        task.log("开始增量更新逐股公告日 PIT 基本面（已覆盖记录与 PB 历史不会重复下载）")
        result = fetch_all(
            out_dir=payload.get("out_dir", "data_fundamentals_pit"),
            universe_file=payload.get("universe_file")
            or f"configs/universe_{index_code}.txt",
            quarters=int(payload.get("quarters", 8)),
            end=end_date,
            index_code=index_code,
            log=task.log,
            progress=task.set_progress,
        )
        saved = len(result.get("snapshots") or [])
        skipped = int(result.get("skipped") or 0)
        if not saved:
            task.log(f"完成：各报告期文件已覆盖全部成分股，无需更新 -> {result['out_dir']}")
        else:
            parts = [f"{result.get('codes', 0)} 只成分股", f"更新 {saved} 个报告期"]
            if skipped:
                parts.append(f"跳过已覆盖 {skipped} 期")
            task.log(f"完成：{'，'.join(parts)} -> {result['out_dir']}")
        return result

    def run_download(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        """同步执行下载（供测试直接调用）。"""

        return self._run_download(payload, task)

    def run_backtest(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        """同步执行回测（供测试直接调用）。"""

        return self._run_backtest(payload, task)

    def _run_download(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        cfg = BacktestConfig(**payload)
        source = get_data_source(
            cfg.data.source,
            token=cfg.data.token,
            cache_dir=cfg.data.cache_dir,
        )
        cache = DataCache(cfg.data.cache_dir)
        task.log(f"数据源: {cfg.data.source} | 复权: {cfg.data.adjust}")
        task.log(f"标的数量: {len(cfg.universe)} | 区间: {cfg.start_date} ~ {cfg.end_date}")

        downloaded: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        total = len(cfg.universe)
        done = 0
        lock = threading.Lock()
        # 下载是纯网络等待：并发拉取可把数百个标的的耗时压到原来的几分之一
        workers = max(1, min(DOWNLOAD_WORKERS, total))

        def _fetch_one(symbol: str) -> dict[str, Any]:
            """更新单个标的，返回 {item?, error?}；日志在锁内输出以免串行错乱。"""

            nonlocal done
            if task.cancel_requested:
                # 取消后不再发起新的网络请求，让 pool.map 尽快收敛
                return {"cancelled": True}
            try:
                result = cache.update(
                    source, symbol, cfg.start_date, cfg.end_date, cfg.data.adjust
                )
            except Exception as exc:  # noqa: BLE001 - 单标的失败不阻断其他标的
                with lock:
                    done += 1
                    task.log(f"[{symbol}] 更新失败: {exc}")
                    task.set_progress(done / total, f"更新 {symbol}（{done}/{total}）")
                return {"error": {"symbol": symbol, "error": str(exc)}}
            df = result["df"]
            if df.empty:
                with lock:
                    done += 1
                    task.log(f"[{symbol}] 未获取到行情数据")
                    task.set_progress(done / total, f"更新 {symbol}（{done}/{total}）")
                return {"error": {"symbol": symbol, "error": "未获取到行情数据"}}
            item = {
                "symbol": symbol,
                "rows": int(len(df)),
                "fetched": int(result["fetched"]),
                "start": result["start"].strftime("%Y-%m-%d"),
                "end": result["end"].strftime("%Y-%m-%d"),
            }
            with lock:
                done += 1
                if item["fetched"]:
                    task.log(
                        f"[{symbol}] 新增 {item['fetched']} 条，共 {item['rows']} 条 "
                        f"({item['start']} ~ {item['end']})"
                    )
                else:
                    task.log(f"[{symbol}] 已是最新，跳过（共 {item['rows']} 条）")
                task.set_progress(done / total, f"更新 {symbol}（{done}/{total}）")
            return {"item": item}

        task.log(f"并发下载：{workers} 个线程 | 标的 {total} 个")
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="qt-dl") as pool:
            for outcome in pool.map(_fetch_one, cfg.universe):
                if outcome.get("cancelled"):
                    continue
                if "item" in outcome:
                    downloaded.append(outcome["item"])
                if "error" in outcome:
                    errors.append(outcome["error"])
        if task.cancel_requested:
            raise BacktestCancelled(f"下载已取消（成功 {len(downloaded)} 个标的）")
        downloaded.sort(key=lambda item: item["symbol"])
        cache.flush_coverage()
        task.log(f"更新完成：成功 {len(downloaded)} 个，失败 {len(errors)} 个")
        if errors and not downloaded:
            raise RuntimeError("所有标的更新失败，请检查代码、数据源或网络连接")
        task.set_progress(1.0, "更新完成")
        return {
            "downloaded": downloaded,
            "errors": errors,
            "data": self.list_data(cfg.data.cache_dir),
        }

    def _preflight_backtest(
        self, cfg: BacktestConfig, task: Task
    ) -> dict[str, Any]:
        """回测前置检查：行情区间覆盖 + 基本面可用性。

        只提示、不阻断：缺行情的标的仍由引擎跳过，缺基本面时策略会空仓，
        这里提前把"缺了什么、影响多大"写进任务日志与回测结果。
        """

        universe = list(cfg.universe)
        if not universe and cfg.membership_file:
            # 动态成分池配置里 universe 为空，体检要按成分时间轴的并集展开，否则是空转
            name = Path(cfg.membership_file).name
            try:
                raw = json.loads(
                    self.resolve_path(cfg.membership_file).read_text(encoding="utf-8")
                )
                universe = sorted(
                    {symbol for symbols in raw.values() for symbol in symbols}
                )
                task.log(f"体检标的：动态成分池 {name} 并集 {len(universe)} 只")
            except (OSError, ValueError, AttributeError):
                task.log(f"体检标的：成分时间轴 {name} 无法解析，跳过行情体检")
        cache = DataCache(self.resolve_path(cfg.data.cache_dir))
        full: list[str] = []
        partial: list[str] = []
        empty: list[str] = []

        def _inspect(symbol: str) -> tuple[str, str, str]:
            """读取单只缓存的首尾日期，返回 (分类, symbol, 原因)。"""

            path = cache._path(symbol, cfg.data.adjust, cfg.data.source)  # noqa: SLF001
            if not path.exists():
                return "empty", symbol, "无本地缓存文件"
            try:
                stat = path.stat()
            except OSError:
                return "empty", symbol, "缓存文件无法访问"
            # 同一文件在不同回测区间下的结论不同，缓存键必须带上区间
            key = (
                str(path),
                stat.st_mtime_ns,
                stat.st_size,
                cfg.start_date.isoformat(),
                cfg.end_date.isoformat(),
            )
            with _PREFLIGHT_CACHE_LOCK:
                cached = _PREFLIGHT_PRICE_CACHE.get(key)
            if cached is not None:
                return cached[0], symbol, cached[1]
            try:
                stamps = pd.to_datetime(
                    pd.read_parquet(path, columns=["datetime"])["datetime"]
                )
            except Exception:  # noqa: BLE001 - 损坏文件按缺失处理
                return "empty", symbol, "缓存文件损坏，无法读取"
            if stamps.empty:
                return "empty", symbol, "缓存文件没有行情记录"
            first, last = stamps.min().date(), stamps.max().date()
            span = f"缓存区间 {first} ~ {last}"
            if last < cfg.start_date:
                kind, reason = "empty", f"{span}，早于回测起点"
            elif first > cfg.end_date:
                kind, reason = "empty", f"{span}，晚于回测终点"
            elif first > cfg.start_date or last < cfg.end_date:
                gaps = []
                if first > cfg.start_date:
                    gaps.append(f"起点晚 {(first - cfg.start_date).days} 天")
                if last < cfg.end_date:
                    gaps.append(f"终点早 {(cfg.end_date - last).days} 天")
                kind, reason = "partial", f"{span}，{'、'.join(gaps)}"
            else:
                kind, reason = "full", span
            with _PREFLIGHT_CACHE_LOCK:
                if len(_PREFLIGHT_PRICE_CACHE) >= _PREFLIGHT_CACHE_MAX:
                    _PREFLIGHT_PRICE_CACHE.clear()
                _PREFLIGHT_PRICE_CACHE[key] = (kind, reason)
            return kind, symbol, reason

        # 逐只读 Parquet 是纯磁盘 I/O，并发读取可显著缩短体检耗时
        workers = max(1, min(PREFLIGHT_WORKERS, len(universe)))
        details: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="qt-pre") as pool:
            for kind, symbol, reason in pool.map(_inspect, universe):
                {"full": full, "partial": partial, "empty": empty}[kind].append(symbol)
                if kind != "full":
                    details[symbol] = reason

        def _preview(items: list[str], limit: int = 12) -> str:
            head = "、".join(items[:limit])
            return f"{head} 等 {len(items)} 只" if len(items) > limit else head

        def _detail_lines(items: list[str], limit: int = 15) -> None:
            for symbol in items[:limit]:
                task.log(f"    {symbol}：{details.get(symbol, '—')}")
            if len(items) > limit:
                task.log(f"    ... 其余 {len(items) - limit} 只略")

        total = len(universe)
        task.log(
            f"行情体检: 完整覆盖 {len(full)}/{total} 只 | "
            f"部分覆盖 {len(partial)} 只 | 区间内无数据 {len(empty)} 只"
        )
        if empty:
            task.log(f"  缺少行情（会被跳过）: {_preview(empty)}")
            _detail_lines(empty)
        if partial:
            task.log(f"  覆盖不全（上市/退市或停牌，区间收益不完整）: {_preview(partial)}")
            _detail_lines(partial)
        if empty or partial:
            task.log("  可在「数据下载」页补齐行情后重试；回测只会使用可用标的")

        warnings: list[str] = []
        if empty:
            warnings.append(f"{len(empty)} 只标的区间内无行情，已跳过（明细见任务日志）")
        if partial:
            warnings.append(f"{len(partial)} 只标的行情覆盖不完整（明细见任务日志）")

        meta = next((item for item in STRATEGY_META if item["name"] == cfg.strategy), None)
        params = cfg.strategy_params or {}

        # 基准与择时指数：缺行情会导致报告没有对比曲线，依赖指数的过滤器也会静默失效
        def _candidates(code: str) -> list[str]:
            code = code.strip().upper()
            if "." in code:
                return [code]
            if code.startswith("000"):
                return [f"{code}.SH", code]
            if code.startswith("399"):
                return [f"{code}.SZ", code]
            if code.startswith("899"):
                return [f"{code}.BJ", code]
            return [code]

        bench_codes: list[str] = []
        for code in [cfg.benchmark, *(cfg.benchmarks or []), str(params.get("index_symbol") or "")]:
            code = str(code or "").strip()
            if code.lower() == "auto":
                # 与引擎 resolve_timing_index 一致：auto 实际使用沪深300
                code = DEFAULT_TIMING_INDEX
                task.log(f"择时指数 auto 解析为 {code}，一并参加体检")
            if code and code not in bench_codes:
                bench_codes.append(code)
        bench_detail: dict[str, str] = {}
        bench_state: dict[str, str] = {}
        for code in bench_codes:
            kind, reason = "empty", "无本地缓存文件"
            for candidate in _candidates(code):
                kind, _, reason = _inspect(candidate)
                if kind != "empty":
                    break
            bench_state[code] = kind
            bench_detail[code] = reason
            if kind == "empty":
                task.log(f"  基准/指数 {code} 缺少区间行情：{reason}")
                warnings.append(f"基准/指数 {code} 缺少区间行情（报告无对比基准，指数过滤可能失效）")
            elif kind == "partial":
                task.log(f"  基准/指数 {code} 行情覆盖不全：{reason}")
                warnings.append(f"基准/指数 {code} 行情覆盖不完整（{reason}）")
        if bench_codes and all(state == "full" for state in bench_state.values()):
            task.log(f"基准/指数体检: {len(bench_codes)} 个代码区间行情齐全")

        needs_fund = any(
            param.get("name") == "fundamental_dir" for param in (meta or {}).get("params", [])
        )
        fundamental: dict[str, Any] = {"required": needs_fund}
        if not needs_fund:
            task.log("基本面体检: 当前策略不依赖基本面，跳过")
        else:
            fund_dir = str(params.get("fundamental_dir") or "data_fundamentals_pit")
            fund_path = self.resolve_path(fund_dir)
            files = sorted(fund_path.glob("fundamentals_*.csv")) if fund_path.is_dir() else []
            dates: list[str] = []
            for file in files:
                match = re.search(r"fundamentals_(\d{4}-\d{2}-\d{2})\.csv$", file.name)
                if match:
                    dates.append(match.group(1))
            latest = dates[-1] if dates else ""
            fundamental.update({"dir": fund_dir, "files": len(files), "latest": latest})
            if not fund_path.is_dir():
                task.log(
                    f"基本面体检: 目录 {fund_dir} 不存在，策略 {cfg.strategy} 将无法选股"
                )
                warnings.append(f"基本面目录缺失: {fund_dir}")
            elif not files:
                task.log(f"基本面体检: 目录 {fund_dir} 没有报告期文件，策略将无法选股")
                warnings.append("基本面目录没有可用的报告期文件")
            else:
                pool_codes = {symbol.split(".")[0].zfill(6) for symbol in universe}
                usable = [day for day in dates if day <= cfg.end_date.isoformat()]
                coverage_text = ""
                latest_map = _fund_file_map(files[-1])
                latest_codes: set[str] = set(latest_map)
                if latest_codes:
                    hit = len(latest_codes & pool_codes) if pool_codes else len(latest_codes)
                    fundamental["coverage"] = hit
                    coverage_text = f" | 最新期覆盖标的 {hit}/{len(pool_codes) or total}"
                task.log(
                    f"基本面体检: {len(files)} 个报告期（最新 {latest}，"
                    f"区间内 {len(usable)} 个）{coverage_text}"
                )
                if not usable:
                    task.log(
                        f"  回测区间 {cfg.start_date} ~ {cfg.end_date} 与报告期范围 "
                        f"{dates[0]} ~ {dates[-1]} 没有交集，策略可能全程空仓"
                    )
                    warnings.append("基本面报告期不覆盖回测区间")
                elif latest_codes and pool_codes:
                    missing_latest = sorted(pool_codes - latest_codes)
                    fundamental["missing_in_latest"] = missing_latest
                    if missing_latest:
                        preview = "、".join(missing_latest[:15])
                        more = (
                            f" 等 {len(missing_latest)} 只"
                            if len(missing_latest) > 15
                            else ""
                        )
                        task.log(
                            f"  最新报告期 {latest} 未收录 {len(missing_latest)}/{len(pool_codes)} 只标的: "
                            f"{preview}{more}"
                        )
                    if not (latest_codes & pool_codes):
                        task.log("  最新报告期不含任何回测标的，选股可能失败")
                        warnings.append("最新基本面报告期未覆盖回测标的（明细见任务日志）")

                # 财报新鲜度：最新公告日距回测结束日过远，说明数据没跟上
                announce_days = [day for day in latest_map.values() if day is not None]
                latest_announce: date | None = max(announce_days) if announce_days else None
                if latest_announce is not None:
                    stale_days = (cfg.end_date - latest_announce).days
                    fundamental["latest_announce"] = latest_announce.isoformat()
                    fundamental["stale_days"] = stale_days
                    if stale_days > STALE_FUNDAMENTAL_DAYS:
                        last_period = usable[-1] if usable else dates[-1]
                        task.log(
                            f"  基本面数据陈旧：区间内最后可用报告期 {last_period}，"
                            f"最新公告日 {latest_announce}，距回测结束日 {cfg.end_date} "
                            f"已 {stale_days} 天（阈值 {STALE_FUNDAMENTAL_DAYS} 天），"
                            f"此后基本面因子不再更新"
                        )
                        warnings.append(
                            f"基本面数据陈旧：最新公告日 {latest_announce}"
                            f"（距结束 {stale_days} 天）"
                        )

                # 回测起点覆盖率：公告次日才可用（PIT），统计起点当日已能看到财报的标的数
                if not pool_codes:
                    task.log("  动态标的池未在配置里列出代码，跳过起点财报覆盖率检查")
                else:
                    start_codes: set[str] = set()
                    first_announce: dict[str, date] = {}
                    start_limit = pd.Timestamp(cfg.start_date - timedelta(days=1))
                    for file in files:
                        mapping = _fund_file_map(file)
                        for code, day in mapping.items():
                            if day is None or code not in pool_codes:
                                continue
                            if day < first_announce.get(code, date.max):
                                first_announce[code] = day
                            if pd.Timestamp(day) <= start_limit:
                                start_codes.add(code)

                    hit_start = len(start_codes & pool_codes)
                    fundamental["start_coverage"] = hit_start
                    task.log(
                        f"  回测起点 {cfg.start_date} 可用财报标的 "
                        f"{hit_start}/{len(pool_codes)}"
                    )
                    missing_start = sorted(pool_codes - start_codes)
                    if missing_start:
                        detail = []
                        for code in missing_start:
                            first = first_announce.get(code)
                            reason = (
                                f"首份财报公告日 {first}，晚于回测起点"
                                if first is not None
                                else "PIT 快照中没有任何财报记录"
                            )
                            detail.append({"symbol": code, "reason": reason})
                        fundamental["missing_at_start"] = detail
                        for item in detail[:15]:
                            task.log(f"    缺失 {item['symbol']}：{item['reason']}")
                        if len(detail) > 15:
                            task.log(f"    ... 其余 {len(detail) - 15} 只略")
                        if hit_start == 0:
                            warnings.append(
                                "回测起点没有任何标的可用财报，前期可能空仓（明细见任务日志）"
                            )
                        elif hit_start / len(pool_codes) < 0.5:
                            warnings.append(
                                f"回测起点财报覆盖不足（{hit_start}/{len(pool_codes)}，"
                                "明细见任务日志）"
                            )

        # 单票上限会压低总仓位：weight/max_positions 超过 max_position_pct × N 时，
        # 目标仓位根本落不下去（例如 3 只等权 + 单票 20% 上限只能投 60%），
        # 这里提前算出来提示，避免把「半仓运行」误读成策略变差
        params = cfg.strategy_params or {}
        hold_count = next(
            (int(params[key]) for key in ("top_n", "max_positions", "holdings", "position_count")
             if params.get(key)),
            0,
        )
        target_weight = float(params.get("weight") or cfg.risk.max_total_position_pct or 0.0)
        if hold_count > 0 and target_weight > 0:
            per_position = target_weight / hold_count
            if per_position > cfg.risk.max_position_pct + 1e-9:
                effective = min(
                    hold_count * cfg.risk.max_position_pct, cfg.risk.max_total_position_pct
                )
                warnings.append(
                    f"目标仓位 {target_weight:.0%} 等权分给 {hold_count} 只时每只需 {per_position:.1%}，"
                    f"超过单票上限 {cfg.risk.max_position_pct:.0%}，实际仓位将被压到约 {effective:.0%}"
                    "（需提高 max_position_pct 或减少持仓数才能落到目标仓位）"
                )
                task.log(
                    f"⚠️ 仓位校验：{hold_count} 只等权 × 单票上限 {cfg.risk.max_position_pct:.0%} "
                    f"= 最多 {effective:.0%} 仓位，低于目标 {target_weight:.0%}"
                )

        if warnings:
            task.log(f"前置检查提示 {len(warnings)} 条: " + "；".join(warnings))
        else:
            task.log("前置检查通过: 行情与基本面均可用")
        return {
            "market": {
                "total": total,
                "full": len(full),
                "partial": len(partial),
                "empty": len(empty),
                "empty_symbols": empty[:50],
                "partial_symbols": partial[:50],
                "details": {
                    symbol: details[symbol] for symbol in (empty + partial)[:50]
                },
            },
            "fundamental": fundamental,
            "warnings": warnings,
        }

    def _run_backtest(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        # 先 pop 控制参数（不属于 BacktestConfig 的相位口径由这里处理）
        # 默认开启 10 相位 + 多数投票；前端传 0 表示按 rebalance_days 自动生成
        phase_average = bool(payload.pop("phase_average", True))
        phase_count = int(payload.pop("phase_count", DEFAULT_PHASE_COUNT) or 0)
        return_mode = str(
            payload.pop("phase_return_mode", DEFAULT_PHASE_MODE) or DEFAULT_PHASE_MODE
        ).strip().lower()
        if return_mode not in PHASE_MODE_LABELS:
            raise ValueError(
                f"phase_return_mode 只支持 median、mean、vote、weighted_vote 或 smooth_weighted_vote，收到 {return_mode!r}"
            )

        if phase_average:
            return self._run_backtest_phase_average(payload, task, phase_count, return_mode)
        return self._run_backtest_single(payload, task)

    def _run_backtest_single(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        cfg = BacktestConfig(**payload)
        return self._run_backtest_core(cfg, task)

    def _run_backtest_phase_average(
        self, payload: dict[str, Any], task: Task, phase_count: int = 0,
        return_mode: str = "median",
    ) -> dict[str, Any]:
        """相位平均回测：对 rebalance_days 个连续相位起点各跑一次。

        收益口径由 ``return_mode`` 决定：
        - ``median``：取各相位合成中位净值；
        - ``mean``：取各相位等权平均净值（等价于 N 个子账户合并成一个账户）；
        - ``vote``：按交易日投票，只执行超过半数相位支持的信号；
        - ``weighted_vote``：按历史夏普、卡玛、胜率排名加权投票；
        - ``smooth_weighted_vote``：按 252 日夏普、卡玛和 60 日 EMA 缓慢调权。
        """

        from quant_trader.data.trade_calendar import TradeCalendar  # noqa: WPS433

        cfg = BacktestConfig(**payload)
        if cfg.dynamic_vol_target and return_mode != "vote":
            raise ValueError("绩效动态目标仅支持静态多数投票（phase_return_mode=vote）")
        calendar = TradeCalendar(cfg.data.cache_dir)
        rebalance_days = int(cfg.strategy_params.get("rebalance_days", 20)) if cfg.strategy_params else 20
        # 用户没指定时，默认完整覆盖 rebalance_days 个相位
        N = phase_count if phase_count > 0 else rebalance_days
        if N > MAX_PHASE_COUNT:
            task.log(f"相位数量 {N} 超过上限 {MAX_PHASE_COUNT}，按 {MAX_PHASE_COUNT} 个相位执行")
            N = MAX_PHASE_COUNT

        # 生成连续交易日起点：从 cfg.start_date 起 N 个交易日
        # 起点若早于池内首个可交易日，引擎会跳过空窗期、把各相位压缩到同一天开始，
        # 相位平均会静默退化成单次回测，因此先把基准起点抬到首个有效交易日。
        first_tradable = _first_tradable_day(
            list(cfg.universe), cfg.data.cache_dir, cfg.data.adjust, cfg.data.source
        )
        base = align_phase_base(cfg.start_date, first_tradable)
        if base != cfg.start_date:
            task.log(
                f"相位起点对齐：起始日 {cfg.start_date} 早于池内首个可交易日 {base}，"
                f"相位区间改为从 {base} 开始（否则各相位会集中在同一天，相位平均失效）"
            )
            cfg = cfg.model_copy(update={"start_date": base})
        start_date_set = phase_start_dates(base, N, calendar, cfg.end_date)

        if len(start_date_set) < 2:
            task.log("相位平均：可用起点不足 2 个，降级为单次回测")
            return self._run_backtest_core(cfg, task)

        task.set_progress(0.03, "前置检查数据完整性…")
        preflight = self._preflight_backtest(cfg, task)

        task.log(f"=" * 60)
        task.log(f"🔄 稳健评估（相位平均模式）")
        task.log(f"   策略 {cfg.strategy} | rebalance_days={rebalance_days}")
        task.log(f"   连续交易日起点 {len(start_date_set)} 个：{start_date_set[0]} ~ {start_date_set[-1]}")
        task.log(f"   收益口径 {PHASE_MODE_LABELS[return_mode]}，成交明细取代表相位")
        task.log(f"=" * 60)

        all_metrics: list[Any] = []
        equity_curves: list[pd.Series] = []
        all_results: list[Any] = []  # 保存每个相位的 result，用于 next_trade
        used_starts: list[date] = []  # 实际成功的相位起点（可能有相位无行情/失败）
        # 首个相位加载的行情会被后续相位复用，避免每个相位重建整池行情
        shared_feed = None

        for idx, start_day in enumerate(start_date_set):
            task.raise_if_cancelled()
            task.set_progress(0.05 + 0.85 * idx / len(start_date_set),
                             f"相位 {idx+1}/{len(start_date_set)} 起点 {start_day}")
            # 动态目标只在最终静态共识账户执行，避免每个相位重复跑整套候选账户。
            sub_cfg = cfg.model_copy(
                update={"start_date": start_day, "dynamic_vol_target": False}
            )
            try:
                engine = BacktestEngine(
                    sub_cfg,
                    calendar=calendar,
                    cancel_check=lambda: task.cancel_requested,
                    shared_feed=shared_feed,
                )
                result = engine.run()
                if shared_feed is None:
                    # 首个相位的加载区间最早，天然覆盖后续更晚起点，后面直接复用
                    shared_feed = engine._feed
                if not result.snapshots:
                    task.log(f"  [{idx+1}/{len(start_date_set)}] {start_day} 无行情，跳过")
                    continue
                m = compute_metrics(result.equity_curve, result.trades, cfg.initial_capital)
                task.log(
                    f"  [{idx+1}/{len(start_date_set)}] {start_day} "
                    f"年化 {m.annual_return:.2%} | 夏普 {m.sharpe:.2f} | "
                    f"回撤 {m.max_drawdown:.2%} | 收益 {m.total_return:.2%}"
                )
                all_metrics.append(m)
                equity_curves.append(result.equity_curve)
                all_results.append(result)
                used_starts.append(start_day)
            except BacktestCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - 单相位失败不阻断其他
                task.log(f"  [{idx+1}/{len(start_date_set)}] {start_day} 失败: {exc}")
                continue

        if not all_metrics:
            raise RuntimeError("所有相位回测都失败")
        if len(used_starts) < len(start_date_set):
            task.log(
                f"⚠️ {len(start_date_set) - len(used_starts)} 个相位无行情或失败，"
                f"有效相位 {len(used_starts)} 个（统计口径按有效相位计算）"
            )

        # ---- 统一口径：净值曲线、收益类指标、报告全部基于同一条合成中位净值 ----
        n = len(all_metrics)
        rets = sorted(m.total_return for m in all_metrics)
        annuals = sorted(m.annual_return for m in all_metrics)
        sharpes = sorted(m.sharpe for m in all_metrics)
        maxdds = sorted(m.max_drawdown for m in all_metrics)
        winrs = sorted(m.win_rate for m in all_metrics)
        trade_counts = sorted(m.trade_count for m in all_metrics)

        # 各相位净值归一化到各自起点 1.0 后按日期对齐
        aligned = pd.concat([eq / eq.iloc[0] for eq in equity_curves], axis=1)
        if return_mode == "mean":
            # 资金均分口径：起点较晚的相位在等待期仍持有现金（净值视为 1.0），
            # 因此起点之前补 1.0、末尾缺失沿用最后净值。只取共同区间会让先启动
            # 相位的早期收益仅停留在净值水平上、不计入总收益，导致收益被截断。
            aligned = aligned.apply(lambda column: column.ffill().fillna(1.0))
        else:
            # 中位/投票口径只保留所有相位都有数据的区间，避免开头由部分相位拼出假曲线
            aligned = aligned.dropna()
            if aligned.empty:
                aligned = pd.concat([eq / eq.iloc[0] for eq in equity_curves], axis=1)
        # 合成净值：中位口径取逐日中位数，等权平均口径取逐日均值
        median_equity = aligned.mean(axis=1) if return_mode == "mean" else aligned.median(axis=1)

        # 代表相位：收益最接近合成口径的那次回测，其成交明细用于报告与成交类指标，
        # 保证「指标 ↔ 成交列表」自洽；收益/风险指标则由合成净值计算
        median_ret = sum(rets) / n if return_mode == "mean" else rets[n // 2]
        best_idx = min(range(n), key=lambda i: abs(all_metrics[i].total_return - median_ret))
        representative_trades = list(all_results[best_idx].trades) if all_results else []
        median_metrics = compute_metrics(
            median_equity, representative_trades, cfg.initial_capital
        )

        # ---- 多数投票口径：共识组合账户（曲线、指标、次日建议都基于它）----
        # 中位净值口径不需要共识账户（合成曲线不对应单一账户，次日建议已禁用）
        consensus_result = None
        signals: dict[date, list[tuple[str, str, int]]] = {}
        weight_start: str | None = None
        latest_weights: list[float] | None = None
        # 投票支持率阈值来自风控配置（默认 0.5 = 过半），中位/等权口径下也会用于报告标注
        vote_threshold = float(getattr(cfg.risk, "vote_threshold", 0.5) or 0.5)
        if return_mode in {"vote", "weighted_vote", "smooth_weighted_vote"}:
            # 相位起点最多相差 n-1 个交易日，窗口取 n-1 天才能把同一笔调仓聚到一起
            vote_window = max(1, n - 1)
            phase_weights = None
            if return_mode in {"weighted_vote", "smooth_weighted_vote"}:
                phase_weights = (
                    self._performance_vote_weights(all_results)
                    if return_mode == "weighted_vote"
                    else self._smooth_performance_vote_weights(all_results)
                )
                unequal = phase_weights.sub(1.0 / n).abs().max(axis=1) > 1e-12
                if unequal.any():
                    weight_start = phase_weights.index[unequal][0].date().isoformat()
                latest_weights = [float(value) for value in phase_weights.iloc[-1]]
            signals = self._consensus_signals(
                all_results,
                threshold=vote_threshold,
                window_days=vote_window,
                phase_weights=phase_weights,
            )
            total_signals = sum(len(items) for items in signals.values())
            task.log(
                f"收益口径：{PHASE_MODE_LABELS[return_mode]}（支持率 > {vote_threshold:.0%}，"
                f"按 {vote_window} 个交易日窗口聚类）| "
                f"通过信号 {total_signals} 条 | 覆盖 {len(signals)} 个交易日"
            )
            if return_mode == "weighted_vote":
                task.log(
                    "绩效权重：截至上一交易日的夏普、卡玛、胜率排名等权合成；"
                    f"至少 {PHASE_WEIGHT_MIN_HISTORY} 日净值且 {PHASE_WEIGHT_MIN_CLOSED} 笔平仓，"
                    f"此前等权 | 首次非等权日期 {weight_start or '样本不足，始终等权'}"
                )
            elif return_mode == "smooth_weighted_vote":
                task.log(
                    f"平滑绩效权重：截至上一交易日的 {PHASE_SMOOTH_LOOKBACK} 日夏普、卡玛排名，"
                    f"{PHASE_SMOOTH_DAYS} 日 EMA 向目标权重靠拢，历史不足时等权 | "
                    f"首次非等权日期 {weight_start or '样本不足，始终等权'}"
                )
            from quant_trader.strategy.consensus import (  # noqa: WPS433
                ConsensusVoteStrategy,
            )

            # 共识策略本身无需指标预热；自动定标时则必须保留池历史，避免起点前数据丢失。
            vote_warmup = cfg.warmup_days if cfg.pool_vol_auto else 0
            vote_cfg = cfg.model_copy(update={"warmup_days": vote_warmup})
            consensus_result = BacktestEngine(
                vote_cfg,
                strategy=ConsensusVoteStrategy(signals),
                calendar=calendar,
                cancel_check=lambda: task.cancel_requested,
                # 共识账户起点与首个相位相同，直接复用已加载行情
                shared_feed=shared_feed,
            ).run()
            if not consensus_result.snapshots:
                raise RuntimeError(
                    f"{PHASE_MODE_LABELS[return_mode]}口径：共识组合账户在回测区间内没有可用行情，"
                    "请检查数据覆盖与回测区间（不会自动降级为中位净值）"
                )
            median_equity = consensus_result.equity_curve
            representative_trades = list(consensus_result.trades)
            median_metrics = compute_metrics(
                median_equity, representative_trades, cfg.initial_capital
            )

        task.set_progress(0.92, "生成综合报告…")
        task.log(f"=" * 60)
        task.log(f"📊 相位平均结果（共 {n} 个有效起点）")
        task.log(f"   总收益中位数 {rets[n//2]:.2%} | 年化中位数 {annuals[n//2]:.2%}")
        task.log(f"   夏普中位数 {sharpes[n//2]:.2f} | 回撤中位数 {maxdds[n//2]:.2%}")
        task.log(f"   收益极差 {max(rets)-min(rets):.2%} | 标准差 {pd.Series(rets).std():.2%}")
        task.log(f"   所有起点年化: {', '.join(f'{a:.1%}' for a in annuals)}")
        task.log(f"=" * 60)

        # 报告在算出次日建议后才生成（见下方），保证报告里能带上建议表
        drawdown = median_equity / median_equity.cummax() - 1.0
        strategy_label = next(
            (meta["label"] for meta in STRATEGY_META if meta["name"] == cfg.strategy),
            cfg.strategy,
        )

        trades = [
            {
                "datetime": trade.datetime.strftime("%Y-%m-%d"),
                "symbol": trade.symbol,
                "side": trade.side.value,
                "quantity": trade.quantity,
                "price": round(trade.price, 3),
                "amount": round(trade.amount, 2),
                "commission": round(trade.commission, 2),
                "tax": round(trade.tax, 2),
                "cost": round(trade.total_cost, 2),
            }
            for trade in representative_trades
        ]

        metrics_data = {
            key: (0.0 if isinstance(value, float) and not math.isfinite(value) else value)
            for key, value in median_metrics.to_dict().items()
        }
        # 附带相位分布统计
        metrics_data["phase_avg"] = {
            "count": n,
            "requested_count": len(start_date_set),
            "start_date": used_starts[0].isoformat(),
            "end_date": used_starts[-1].isoformat(),
            "rebalance_days": rebalance_days,
            "total_return_median": rets[n // 2],
            "total_return_min": min(rets),
            "total_return_max": max(rets),
            "total_return_range": max(rets) - min(rets),
            "annual_return_median": annuals[n // 2],
            "annual_return_std": float(pd.Series(annuals).std()),
            "sharpe_median": sharpes[n // 2],
            "max_drawdown_median": maxdds[n // 2],
            "all_annual_returns": [float(a) for a in annuals],
            "all_sharpes": [float(s) for s in sharpes],
            "trade_count_median": trade_counts[n // 2],
            "win_rate_median": winrs[n // 2],
            "return_mode": return_mode,
            "weight_start": weight_start,
            "latest_weights": latest_weights,
            "note": (
                "曲线、指标与成交均来自平滑绩效加权投票共识组合（252 日夏普、卡玛与 60 日 EMA）"
                if return_mode == "smooth_weighted_vote"
                else (
                    "曲线、指标与成交均来自绩效加权投票共识组合（历史夏普、卡玛、胜率排名决定权重）"
                    if return_mode == "weighted_vote"
                    else (
                        "曲线、指标与成交均来自多数投票共识组合（超过半数相位支持才执行）"
                        if return_mode == "vote"
                        else (
                            "曲线与收益/风险指标按各相位等权平均净值计算；成交明细取最接近平均收益的代表相位"
                            if return_mode == "mean"
                            else "曲线与收益/风险指标按合成中位净值计算；成交明细取最接近中位收益的代表相位"
                        )
                    )
                )
            ),
        }

        # ---------- next_trade：共识组合账户最后一日仍未撮合的委托 ----------
        # 相位起点不同，各相位的最后一天落在调仓周期内的不同位置：按「同一天」统计
        # 支持率时只有 1/N 个相位会发单，永远无法过半。因此建议直接取共识组合账户的
        # 待执行委托（与投票口径净值曲线同源，数量/参考价齐全），相位统计仅作参考。
        from collections import Counter

        total_phases = len(all_results)
        buy_votes: Counter[str] = Counter()
        sell_votes: Counter[str] = Counter()
        rebalance_phases = 0       # 最后一天有 pending_orders 的相位数（=调仓日相位数）
        non_rebalance_phases = 0   # 最后一天无 pending_orders 的相位数（=非调仓日相位数）

        for result in all_results:
            orders = list(result.pending_orders)
            if not orders:
                non_rebalance_phases += 1
                continue
            rebalance_phases += 1
            for order in orders:
                if order.side.value == "buy":
                    buy_votes[order.symbol] += 1
                else:
                    sell_votes[order.symbol] += 1

        market_rebalance_rate = rebalance_phases / total_phases if total_phases > 0 else 0
        vote_summary = {
            "total_phases": total_phases,
            "rebalance_phases": rebalance_phases,
            "non_rebalance_phases": non_rebalance_phases,
            "market_rebalance_rate": round(market_rebalance_rate, 3),
            "vote_threshold": round(vote_threshold, 3),
            "buy_votes": {s: c for s, c in buy_votes.most_common()},
            "sell_votes": {s: c for s, c in sell_votes.most_common()},
        }

        if return_mode not in {"vote", "weighted_vote", "smooth_weighted_vote"}:
            # 中位/等权平均都是各相位合成曲线，不对应单一账户；给出账户级建议会与成交明细混淆
            next_trade: dict[str, Any] = {
                "mode": "disabled",
                "disabled": True,
                "signal_date": None,
                "trade_date": None,
                "execution": None,
                "trades": [],
                "last_rebalance_date": None,
                "rationale": None,
                "note": (
                    f"相位平均的「{PHASE_MODE_LABELS[return_mode]}」口径是各相位合成曲线，不对应单一账户，"
                    "因此不提供次日交易建议（成交明细为代表性相位）。"
                    "需要次日建议请把收益口径改为「多数投票」。"
                ),
                "vote_summary": vote_summary,
            }
            task.log(
                f"📌 次日建议：{PHASE_MODE_LABELS[return_mode]}口径为合成曲线，不提供次日建议"
                "（如需建议请把收益口径改为「多数投票」）"
            )
        else:
            plan = (
                build_next_trade_plan(consensus_result, calendar=calendar)
                if consensus_result is not None
                else {}
            )
            last_signal_day = max(signals) if signals else None
            pending = list(plan.get("trades") or [])
            for item in pending:
                item.setdefault(
                    "signal_date", plan.get("signal_date") or cfg.end_date.isoformat()
                )
            execution = plan.get("execution")
            if not pending and last_signal_day is not None:
                # 非共识调仓日：把最近一次共识调仓列出来供参考（已在回测内执行）
                pending = [
                    {
                        "symbol": symbol,
                        "side": side,
                        "quantity": quantity,
                        "order_type": "market",
                        "reference_price": None,
                        "limit_price": None,
                        "amount": None,
                        "reason": "共识信号（已在回测内执行）",
                        "signal_date": last_signal_day.isoformat(),
                    }
                    for symbol, side, quantity in signals[last_signal_day]
                ]
                execution = (
                    f"次日无待执行委托；下表为最近一次共识调仓（{last_signal_day}），"
                    "已于回测内按下一交易日开盘执行，仅供参考"
                )

            next_trade = {
                "mode": "consensus_account",
                "disabled": False,
                "signal_date": plan.get("signal_date") or cfg.end_date.isoformat(),
                "trade_date": plan.get("trade_date") if plan.get("trades") else None,
                "execution": execution,
                "trades": pending,
                "last_rebalance_date": (
                    last_signal_day.isoformat() if last_signal_day is not None else None
                ),
                "rationale": None,
                "note": (
                    f"来自{PHASE_MODE_LABELS[return_mode]}共识组合账户"
                    f"（支持率 > {vote_threshold:.0%}，按调仓错峰窗口聚类），"
                    "与当前投票收益口径同源；非调仓日给出观望即正确结论。"
                ),
                "vote_summary": vote_summary,
            }

            pending_count = len(pending)
            task.log(
                f"📌 次日建议（共识组合）: 待执行 {len(plan.get('trades') or [])} 笔 | "
                f"最后一日调仓的相位 {rebalance_phases}/{total_phases}"
            )
            task.log(f"   大盘调仓率 {market_rebalance_rate:.0%}（越高越应操作）")
            for item in plan.get("trades") or []:
                task.log(
                    f"   {item['side']} {item['symbol']} {item['quantity']} 股 "
                    f"参考价 {item.get('reference_price')}"
                )
            if pending_count == 0:
                task.log("   共识组合最后一日无待执行委托：建议观望")
                if last_signal_day is not None:
                    task.log(
                        f"   最近一次共识调仓：{last_signal_day} 共 {len(signals[last_signal_day])} 条"
                        f"（已按下一交易日开盘在回测内执行）"
                    )

        task.set_progress(0.95, "生成 HTML 报告…")
        # 基准曲线：取代表相位（多数投票口径下取共识账户）的基准，裁剪到合成曲线起点
        # 后重新归一化，保证与净值曲线同起点（此前相位平均报告没有基准对比）
        phase_benchmarks = None
        bench_source = (
            consensus_result
            if consensus_result is not None
            else (all_results[best_idx] if all_results else None)
        )
        if bench_source is not None and bench_source.benchmarks:
            base_start = median_equity.index[0]
            clipped: dict[str, pd.Series] = {}
            for symbol, series in bench_source.benchmarks.items():
                sub = series[series.index >= base_start]
                if sub.empty:
                    continue
                first = float(sub.iloc[0])
                if not math.isfinite(first) or first == 0:
                    continue
                clipped[symbol] = sub / first
            phase_benchmarks = clipped or None
        report_dir = self.resolve_path(cfg.report_dir)
        report_dir.mkdir(parents=True, exist_ok=True)
        filename = f"report_{cfg.strategy}_phaseavg_{datetime.now():%Y%m%d_%H%M%S}.html"
        report_path = report_dir / filename
        with self._plot_lock:
            generate_report(
                median_metrics,
                median_equity,
                representative_trades,
                report_path,
                title=(
                    f"回测报告 - {strategy_label}"
                    f"（相位平均 × {n} · {PHASE_MODE_LABELS[return_mode]}）"
                ),
                benchmarks=phase_benchmarks,
                next_plan=next_trade,
                run_config=_run_config_items(
                    cfg,
                    strategy_label=strategy_label,
                    phase_count=n,
                    return_mode=return_mode,
                ),
            )
        self.register_report(report_path)
        task.log(f"报告已生成: {report_path}")

        out = {
            "meta": {
                "strategy": cfg.strategy,
                "strategy_label": strategy_label,
                "start_date": cfg.start_date.isoformat(),
                "end_date": cfg.end_date.isoformat(),
                "warmup_days": cfg.warmup_days,
                "initial_capital": cfg.initial_capital,
                "phase_average": True,
                "phase_count": n,
                "phase_return_mode": return_mode,
                "phase_return_mode_label": PHASE_MODE_LABELS[return_mode],
                "rebalance_days": rebalance_days,
                "universe": list(cfg.universe),
                "generated_at": _now(),
            },
            "metrics": metrics_data,
            "equity": self._to_points(median_equity),
            "drawdown": self._to_points(drawdown),
            "benchmarks": self._benchmark_points(phase_benchmarks, median_equity),
            "trades": trades,
            "next_trade": next_trade,
            "preflight": preflight,
            "report": {"name": filename, "path": str(report_path)},
        }
        task.set_progress(1.0, "相位平均回测完成")
        return out

    @staticmethod
    def _performance_vote_weights(
        phase_results: list[Any],
        min_history: int = PHASE_WEIGHT_MIN_HISTORY,
        min_closed: int = PHASE_WEIGHT_MIN_CLOSED,
    ) -> pd.DataFrame:
        """生成逐日相位权重，所有指标只使用上一交易日及更早的历史。

        夏普、卡玛、胜率分别做当日横截面排名，三项排名等权合成后归一化。
        任一相位尚未积累足够净值或平仓样本时，全体保持等权，避免冷启动偏差。
        """

        total = len(phase_results)
        days = pd.DatetimeIndex(
            sorted(
                {
                    pd.Timestamp(stamp).normalize()
                    for result in phase_results
                    for stamp in result.equity_curve.index
                }
            )
        )
        metric_rows: dict[str, list[pd.Series]] = {
            "sharpe": [],
            "calmar": [],
            "win_rate": [],
        }
        eligible_rows: list[pd.Series] = []
        for result in phase_results:
            equity = result.equity_curve.copy()
            equity.index = pd.to_datetime(equity.index).normalize()
            equity = equity / equity.iloc[0]
            previous = equity.shift(1)
            history = pd.Series(
                range(len(equity)), index=equity.index, dtype="float64"
            )
            returns = equity.pct_change().shift(1)
            expanding = returns.expanding(min_history)
            volatility = expanding.std(ddof=1)
            sharpe = (
                expanding.mean() / volatility * TRADING_DAYS**0.5
            ).where(volatility > 0, 0.0)

            annual = pd.Series(0.0, index=equity.index)
            annual_valid = (history > 0) & previous.notna() & (previous > 0)
            annual.loc[annual_valid] = (
                previous.loc[annual_valid]
                ** (TRADING_DAYS / history.loc[annual_valid])
                - 1.0
            )
            drawdown = previous / previous.cummax() - 1.0
            max_drawdown = -drawdown.cummin()
            calmar = (annual / max_drawdown).where(max_drawdown > 1e-12, 0.0)

            rates: dict[pd.Timestamp, float] = {}
            counts: dict[pd.Timestamp, int] = {}
            closed = 0
            wins = 0
            for stamp, is_win in closed_trade_outcomes(result.trades):
                closed += 1
                wins += int(is_win)
                day = pd.Timestamp(stamp).normalize()
                rates[day] = wins / closed
                counts[day] = closed
            win_rate = pd.Series(rates, dtype="float64").reindex(days).ffill().shift(1)
            closed_history = (
                pd.Series(counts, dtype="float64")
                .reindex(days)
                .ffill()
                .shift(1)
                .fillna(0.0)
            )

            aligned_sharpe = sharpe.reindex(days).ffill()
            aligned_calmar = calmar.reindex(days).ffill()
            sharpe_ready = expanding.mean().notna().reindex(days).ffill().fillna(False)
            aligned_history = history.reindex(days).ffill().fillna(0.0)
            metric_rows["sharpe"].append(aligned_sharpe)
            metric_rows["calmar"].append(aligned_calmar)
            metric_rows["win_rate"].append(win_rate)
            eligible_rows.append(
                aligned_history.ge(min_history)
                & sharpe_ready
                & closed_history.ge(min_closed)
                & aligned_sharpe.notna()
                & aligned_calmar.notna()
                & win_rate.notna()
            )

        metrics = {}
        for name, series in metric_rows.items():
            frame = pd.concat(series, axis=1)
            # 真实净值序列名为 equity，而胜率序列无名；统一按相位编号对齐，
            # 防止指标相加时按列名做并集、把 10 个相位扩张成 20 列。
            frame.columns = range(total)
            metrics[name] = frame
        eligible_frame = pd.concat(eligible_rows, axis=1)
        eligible_frame.columns = range(total)
        eligible = eligible_frame.all(axis=1)
        score = (
            metrics["sharpe"].rank(axis=1, pct=True)
            + metrics["calmar"].rank(axis=1, pct=True)
            + metrics["win_rate"].rank(axis=1, pct=True)
        ) / 3.0
        weights = score.div(score.sum(axis=1), axis=0)
        weights.loc[~eligible, :] = 1.0 / total
        return weights.fillna(1.0 / total)

    @staticmethod
    def _smooth_performance_vote_weights(
        phase_results: list[Any],
        lookback: int = PHASE_SMOOTH_LOOKBACK,
        smoothing: int = PHASE_SMOOTH_DAYS,
    ) -> pd.DataFrame:
        """按上一交易日的滚动夏普/卡玛计算目标权重，再用 EMA 缓慢靠拢。

        所有相位都具有完整的 ``lookback`` 日历史之前保持等权；排名只决定目标
        权重，实际权重每天最多沿目标方向变化 ``1 / smoothing`` 的剩余距离。
        """

        total = len(phase_results)
        days = pd.DatetimeIndex(
            sorted(
                {
                    pd.Timestamp(stamp).normalize()
                    for result in phase_results
                    for stamp in result.equity_curve.index
                }
            )
        )
        sharpe_rows: list[pd.Series] = []
        calmar_rows: list[pd.Series] = []
        for result in phase_results:
            equity = result.equity_curve.copy()
            equity.index = pd.to_datetime(equity.index).normalize()
            equity = equity / equity.iloc[0]
            returns = equity.pct_change()
            rolling = returns.rolling(lookback)
            volatility = rolling.std(ddof=1)
            sharpe = (
                rolling.mean() / volatility * TRADING_DAYS**0.5
            ).where(volatility > 0, 0.0)

            annual_return = equity / equity.shift(lookback) - 1.0
            rolling_peak = equity.rolling(lookback + 1).max()
            drawdown = equity / rolling_peak - 1.0
            max_drawdown = -drawdown.rolling(lookback + 1).min()
            calmar = (annual_return / max_drawdown).where(max_drawdown > 1e-12, 0.0)

            # T 日投票只能看到 T-1 日已经完成的净值，不能纳入 T 日盘后结果。
            sharpe_rows.append(sharpe.shift(1).reindex(days).ffill())
            calmar_rows.append(calmar.shift(1).reindex(days).ffill())

        sharpe_frame = pd.concat(sharpe_rows, axis=1)
        calmar_frame = pd.concat(calmar_rows, axis=1)
        sharpe_frame.columns = range(total)
        calmar_frame.columns = range(total)
        eligible = sharpe_frame.notna() & calmar_frame.notna()
        eligible = eligible.all(axis=1)

        target = (
            sharpe_frame.rank(axis=1, pct=True)
            + calmar_frame.rank(axis=1, pct=True)
        ) / 2.0
        target = target.div(target.sum(axis=1), axis=0)
        target.loc[~eligible, :] = 1.0 / total
        weights = target.ewm(alpha=1.0 / smoothing, adjust=False).mean()
        return weights.div(weights.sum(axis=1), axis=0)

    @staticmethod
    def _consensus_signals(
        phase_results: list[Any],
        threshold: float = 0.5,
        window_days: int = 1,
        phase_weights: pd.DataFrame | None = None,
    ) -> dict[date, list[tuple[str, str, int]]]:
        """汇总各相位委托：窗口内支持率首次过半时采纳，数量取已投票中位数。

        相位起点相差若干交易日，同一笔调仓在不同相位里落在不同日期（例如 20 日
        调仓、起点相差 1 天的两个相位，调仓日各不相同）。若严格要求同一天，支持率
        永远只有 1/N，永远无法过半。因此按 ``window_days`` 个交易日的窗口累积投票：
        同一 ``(标的, 方向)`` 在窗口内由多少相位提出视为支持票数，每个相位只投一票。

        为避免前视，信号日取窗口内**支持率首次过半的那一天**（只用当日及之前已发生
        的委托）；窗口内始终攒不够票则视为无效信号。
        """

        total = len(phase_results)
        if total <= 0:
            return {}
        # 交易日索引：各相位净值曲线日期的并集（起点不同，并集即完整回测区间）
        days = sorted({stamp.date() for result in phase_results for stamp in result.equity_curve.index})
        position = {day: idx for idx, day in enumerate(days)}
        skip = {OrderStatus.REJECTED, OrderStatus.CANCELLED}
        # (标的, 方向) -> [(交易日序号, 数量, 相位序号)]
        events: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
        for phase_no, result in enumerate(phase_results):
            seen: set[tuple[date, str, str]] = set()
            for order in result.orders:
                if order.status in skip or order.created_at is None:
                    continue
                day = order.created_at.date()
                if day not in position:
                    continue
                key = (order.symbol, order.side.value)
                if (day, key) in seen:
                    continue
                seen.add((day, key))
                events.setdefault(key, []).append((position[day], int(order.quantity), phase_no))

        span = max(1, int(window_days))
        signals: dict[date, list[tuple[str, str, int]]] = {}
        for (symbol, side), rows in events.items():
            rows.sort()
            cursor = 0
            while cursor < len(rows):
                anchor = rows[cursor][0]
                end = anchor + span
                votes: dict[int, int] = {}
                filled_at: int | None = None
                scan = cursor
                while scan < len(rows) and rows[scan][0] <= end:
                    _, quantity, phase_no = rows[scan]
                    if phase_no not in votes:  # 每个相位只投一票
                        votes[phase_no] = quantity
                        if filled_at is None:
                            support = (
                                len(votes) / total
                                if phase_weights is None
                                else sum(
                                    float(phase_weights.iat[rows[scan][0], no])
                                    for no in votes
                                )
                            )
                            if support > threshold:
                                filled_at = rows[scan][0]
                    scan += 1
                if filled_at is None:
                    cursor = scan  # 窗口内票数不足，这一簇作废
                    continue
                ordered = sorted(votes.values())
                quantity = int(ordered[len(ordered) // 2] // 100 * 100)
                if quantity > 0:
                    signals.setdefault(days[filled_at], []).append((symbol, side, quantity))
                cursor = scan
        return signals

    def _run_backtest_core(self, cfg: BacktestConfig, task: Task) -> dict[str, Any]:
        task.set_progress(0.05, "加载行情数据…")
        task.log(f"开始回测: {cfg.strategy} | {cfg.start_date} ~ {cfg.end_date}")
        universe_preview = ", ".join(cfg.universe[:10])
        if len(cfg.universe) > 10:
            universe_preview += f" … 共 {len(cfg.universe)} 个"
        else:
            universe_preview += f"（共 {len(cfg.universe)} 个）"
        task.log(f"标的: {universe_preview}")
        task.log(
            f"数据: 源 {cfg.data.source} | 复权 {cfg.data.adjust} | "
            f"缓存 {cfg.data.cache_dir}"
        )
        task.log(
            f"成本: 佣金 {cfg.cost.commission_rate:.4%}"
            f"（最低 {cfg.cost.min_commission:.2f} 元）| "
            f"印花税 {cfg.cost.stamp_tax_rate:.3%} | "
            f"过户费 {cfg.cost.transfer_fee_rate:.4%} | "
            f"滑点 {cfg.cost.slippage_bps:g}bp"
        )
        stop_loss = "未启用" if cfg.risk.stop_loss_pct is None else f"{cfg.risk.stop_loss_pct:.0%}"
        take_profit = (
            "未启用" if cfg.risk.take_profit_pct is None else f"{cfg.risk.take_profit_pct:.0%}"
        )
        if not cfg.portfolio_vol_target:
            vol_target = "未启用"
        elif cfg.dynamic_vol_target:
            vol_target = (
                f"绩效动态/252日/60日EMA/初始{cfg.portfolio_vol_target:.0%}"
                f"/组合{cfg.vol_window}日"
            )
        elif cfg.pool_vol_auto:
            vol_target = (
                f"自动/池{cfg.pool_vol_window}日定标/冷启动{cfg.portfolio_vol_target:.0%}"
                f"/组合{cfg.vol_window}日"
            )
        else:
            vol_target = f"{cfg.portfolio_vol_target:.0%}/{cfg.vol_window}日"
        task.log(
            f"风控: 单票 {cfg.risk.max_position_pct:.0%} | "
            f"总仓位 {cfg.risk.max_total_position_pct:.0%} | "
            f"回撤熔断 {cfg.risk.max_drawdown_stop:.0%} | "
            f"止损 {stop_loss} | 止盈 {take_profit} | 波动目标 {vol_target}"
        )
        if cfg.strategy_params:
            params = ", ".join(f"{key}={value}" for key, value in cfg.strategy_params.items())
            task.log(f"策略参数: {params}")

        task.set_progress(0.08, "前置检查数据完整性…")
        preflight = self._preflight_backtest(cfg, task)

        calendar = self._trade_calendar(cfg.data.cache_dir)
        engine = BacktestEngine(
            cfg,
            progress=task.set_progress,
            log=task.log,
            calendar=calendar,
            cancel_check=lambda: task.cancel_requested,
        )
        # 策略内部（如指数均线过滤缺数据）的警告一并展示到任务日志
        log_handler = _TaskLogHandler(task.log)
        qt_logger = logging.getLogger("quant_trader")
        qt_logger.addHandler(log_handler)
        try:
            result = engine.run()
        finally:
            qt_logger.removeHandler(log_handler)
        if not result.snapshots:
            raise RuntimeError("回测区间内没有可用行情，请先在「数据下载」页更新数据或调整回测日期")

        task.set_progress(0.65, "计算绩效指标…")
        equity = result.equity_curve
        metrics = compute_metrics(equity, result.trades, cfg.initial_capital)
        task.log(
            f"总收益率 {metrics.total_return:.2%} | 年化 {metrics.annual_return:.2%} | "
            f"年化波动 {metrics.annual_volatility:.2%} | 夏普 {metrics.sharpe:.2f} | "
            f"卡玛 {metrics.calmar:.2f} | 最大回撤 {metrics.max_drawdown:.2%} | "
            f"胜率 {metrics.win_rate:.2%} | 成交 {metrics.trade_count} 笔"
        )

        task.set_progress(0.8, "生成 HTML 报告…")
        next_plan = build_next_trade_plan(result, calendar=calendar)
        if next_plan.get("trades"):
            trade_date = next_plan.get("trade_date") or "待定（交易日历未覆盖）"
            task.log(
                f"次日交易建议：{len(next_plan['trades'])} 笔 | "
                f"信号日 {next_plan['signal_date']} | 预计 {trade_date}"
            )
        else:
            task.log("次日交易建议：最后一日无待执行委托")
        report_dir = self.resolve_path(cfg.report_dir)
        report_dir.mkdir(parents=True, exist_ok=True)
        filename = f"report_{cfg.strategy}_{datetime.now():%Y%m%d_%H%M%S_%f}.html"
        report_path = report_dir / filename
        with self._plot_lock:  # matplotlib 全局状态，串行生成更稳妥
            generate_report(
                metrics,
                equity,
                result.trades,
                report_path,
                title=f"回测报告 - {cfg.strategy}",
                benchmarks=result.benchmarks,
                next_plan=next_plan,
                run_config=_run_config_items(cfg),
            )
        self.register_report(report_path)
        task.log(f"报告已生成: {report_path}")

        drawdown = equity / equity.cummax() - 1.0
        strategy_label = next(
            (meta["label"] for meta in STRATEGY_META if meta["name"] == cfg.strategy),
            cfg.strategy,
        )
        trades = [
            {
                "datetime": trade.datetime.strftime("%Y-%m-%d"),
                "symbol": trade.symbol,
                "side": trade.side.value,
                "quantity": trade.quantity,
                "price": round(trade.price, 3),
                "amount": round(trade.amount, 2),
                "commission": round(trade.commission, 2),
                "tax": round(trade.tax, 2),
                "cost": round(trade.total_cost, 2),
            }
            for trade in result.trades
        ]

        metrics_data = {
            key: (0.0 if isinstance(value, float) and not math.isfinite(value) else value)
            for key, value in metrics.to_dict().items()
        }
        out = {
            "meta": {
                "strategy": cfg.strategy,
                "strategy_label": strategy_label,
                "start_date": cfg.start_date.isoformat(),
                "end_date": cfg.end_date.isoformat(),
                "warmup_days": cfg.warmup_days,
                "initial_capital": cfg.initial_capital,
                "universe": list(cfg.universe),
                "generated_at": _now(),
            },
            "metrics": metrics_data,
            "equity": self._to_points(equity),
            "drawdown": self._to_points(drawdown),
            "benchmarks": self._benchmark_points(result.benchmarks, equity),
            "trades": trades,
            "next_trade": next_plan,
            "preflight": preflight,
            "report": {
                "name": filename,
                "url": f"/reports/{quote(filename)}",
            },
        }
        self._set_last_result(out)
        task.set_progress(1.0, "回测完成")
        task.log("回测完成")
        return out

    @staticmethod
    def _to_points(series: pd.Series, max_points: int = 1500) -> list[dict[str, Any]]:
        """把时间序列转换为前端图表数据，超长时等间隔抽样。"""

        series = series.dropna()
        if series.empty:
            return []
        if len(series) > max_points:
            step = math.ceil(len(series) / max_points)
            sampled = series.iloc[::step]
            if sampled.index[-1] != series.index[-1]:
                sampled = pd.concat([sampled, series.iloc[[-1]]])
            series = sampled
        points: list[dict[str, Any]] = []
        for index, value in series.items():
            number = float(value)
            if not math.isfinite(number):
                continue
            points.append({"date": index.strftime("%Y-%m-%d"), "value": round(number, 6)})
        return points

    def _benchmark_points(
        self, benchmarks: dict[str, pd.Series], equity: pd.Series
    ) -> dict[str, Any]:
        """把对比基准对齐到策略净值日期，返回净值与回撤序列。"""

        result: dict[str, Any] = {}
        for symbol, series in (benchmarks or {}).items():
            aligned = series.reindex(equity.index, method="ffill").ffill().bfill()
            if aligned.isna().all():
                continue
            drawdown = aligned / aligned.cummax() - 1.0
            result[symbol] = {
                "equity": self._to_points(aligned),
                "drawdown": self._to_points(drawdown),
            }
        return result

    # ------------------------------------------------------------------ 聚合
    def bootstrap(self) -> dict[str, Any]:
        """前端初始化所需的数据。"""

        return {
            "strategies": self.list_strategies(),
            "default_config": self.default_config(),
            "configs": self.list_configs(),
            "config_labels": self.config_labels(),
            "strategy_phase_defaults": self.strategy_phase_defaults(),
            "data": self.list_data(),
            "reports": self.list_reports(),
            "paper_sessions": self.list_paper_sessions(),
            "leader_pools": self.list_leader_pools(),
            "last_result": self._last_result_value(),
            "root": str(self.root),
            "version": "0.1.0",
        }
