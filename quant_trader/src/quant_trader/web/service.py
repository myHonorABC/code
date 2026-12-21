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

from quant_trader.analysis.metrics import compute_metrics
from quant_trader.analysis.report import build_next_trade_plan, generate_report
from quant_trader.config import BacktestConfig, load_config
from quant_trader.data.cache import DataCache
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
from quant_trader.engine.engine import BacktestEngine, validate_backtest_window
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

#: 龙头池生成的最早可用日期：财报与市值数据在此之前的覆盖不完整，过早生成会产生空成分
LEADER_POOL_DATA_FLOOR = date(2015, 1, 1)

#: 行情下载并发数：单标的下载几乎全是网络等待，并发可成倍缩短批量下载耗时
#: （取 6 是兼顾速度与行情源的限流阈值）
DOWNLOAD_WORKERS = 6

#: 回测前置体检的并发数（逐只读取 Parquet 首尾日期）
PREFLIGHT_WORKERS = 8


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
        board_name = {
            "sh_main": "上证主板", "sz_main": "深证主板", "cyb": "创业板",
            "star": "科创板", "bj": "北证", "csi": "全市场",
        }.get(board_pool.group(1), board_pool.group(1))
        return f"{board_name}市值池{board_pool.group(2)}只（半年度重建）"
    leader = re.fullmatch(r"leader_(?:dyn|custom)_(\d+)(?:_(\d+))?(_semi)?", prefix)
    if leader:
        scheme = f"S{leader.group(2)}" if leader.group(2) else "自定义权重"
        detect = "半年度" if leader.group(3) else "年度"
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
                "default": 20,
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


_STATUS_TEXT = {"pending": "排队中", "running": "执行中", "success": "已完成", "error": "失败"}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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
    error: str | None = None
    result: dict[str, Any] | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    #: 日志超过上限后被裁掉的行数，用于增量拉取时对齐全局序号
    _log_dropped: int = 0

    def mark_running(self) -> None:
        with self._lock:
            self.status = "running"
            self.message = "执行中"
            self.updated_at = _now()

    def log(self, message: str) -> None:
        with self._lock:
            self.logs.append(f"[{datetime.now():%H:%M:%S}] {message}")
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
        try:
            result = runner(payload, task)
        except Exception as exc:  # noqa: BLE001 - 需要把异常回传前端
            traceback.print_exc()
            task.log(f"任务失败：{exc}")
            task.fail(f"{type(exc).__name__}: {exc}")
        else:
            task.finish(result)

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
        finished = [t for t in self._tasks.values() if t.status in {"success", "error"}]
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
        """列出可用的指数成分时间轴文件（``*_membership.json``）。"""

        base = self.resolve_path(directory or "data_cache")
        leader_labels = self._leader_pool_labels()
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
                    default_label = (
                        stem[: -len("_membership")] if stem.endswith("_membership") else stem
                    )
                else:
                    default_label = membership_file_label(path.stem)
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
                    }
                )
        return {"items": items}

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
        cfg = self.build_config(payload)
        return self.tasks.submit("download", cfg.model_dump(mode="json"), self._run_download)

    def submit_backtest(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.tasks.has_active("backtest"):
            raise ValueError("已有回测任务正在执行，请等待完成后再提交")
        cfg = self.build_config(payload)
        return self.tasks.submit("backtest", cfg.model_dump(mode="json"), self._run_backtest)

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
        """删除自建池（指数成分 / 龙头池 / 板块池 / 静态抽样不允许删除）。"""

        membership_file = str(payload.get("membership_file") or "").strip()
        if not membership_file:
            raise ValueError("请选择要删除的自建池")
        path = self.resolve_path(membership_file)
        if not path.is_file():
            raise FileNotFoundError(f"池文件不存在：{path.name}")
        stem = path.stem
        if index_code_from_membership_file(stem) or stem.startswith(
            ("leader_", "static_", "board_")
        ):
            raise ValueError(
                "只能删除自建池：指数成分 / 龙头池 / 板块池 / 静态抽样不支持删除"
            )
        path.unlink()
        label = stem[: -len("_membership")] if stem.endswith("_membership") else stem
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

    def list_leader_pools(self) -> dict[str, Any]:
        """已生成的龙头池（含行业覆盖、并集只数、年均换出比例）。

        每次打开页面都要展示，但池文件只在重建时变化，因此按文件签名缓存解析结果。
        """

        from quant_trader.leader.pool import list_pools

        cache_dir = self.resolve_path("data_cache")
        signature = self._dir_signature(cache_dir, "_membership.json")
        with self._pool_lock:
            cached = self._pool_cache
            if cached is not None and cached[0] == signature:
                return cached[1]
        result = list_pools(self.root)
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
            raise ValueError("重检频率只能选 annual（年度）或 semi（半年度）")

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
                if "item" in outcome:
                    downloaded.append(outcome["item"])
                if "error" in outcome:
                    errors.append(outcome["error"])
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
        cache = DataCache(self.resolve_path(cfg.data.cache_dir))
        full: list[str] = []
        partial: list[str] = []
        empty: list[str] = []

        def _inspect(symbol: str) -> tuple[str, str]:
            """读取单只缓存的首尾日期，返回 (分类, symbol)。"""

            path = cache._path(symbol, cfg.data.adjust, cfg.data.source)  # noqa: SLF001
            if not path.exists():
                return "empty", symbol
            try:
                stamps = pd.to_datetime(
                    pd.read_parquet(path, columns=["datetime"])["datetime"]
                )
            except Exception:  # noqa: BLE001 - 损坏文件按缺失处理
                return "empty", symbol
            if stamps.empty:
                return "empty", symbol
            first, last = stamps.min().date(), stamps.max().date()
            if last < cfg.start_date or first > cfg.end_date:
                return "empty", symbol
            if first > cfg.start_date or last < cfg.end_date:
                return "partial", symbol
            return "full", symbol

        # 逐只读 Parquet 是纯磁盘 I/O，并发读取可显著缩短体检耗时
        workers = max(1, min(PREFLIGHT_WORKERS, len(universe)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="qt-pre") as pool:
            for kind, symbol in pool.map(_inspect, universe):
                {"full": full, "partial": partial, "empty": empty}[kind].append(symbol)

        def _preview(items: list[str], limit: int = 12) -> str:
            head = "、".join(items[:limit])
            return f"{head} 等 {len(items)} 只" if len(items) > limit else head

        total = len(universe)
        task.log(
            f"行情体检: 完整覆盖 {len(full)}/{total} 只 | "
            f"部分覆盖 {len(partial)} 只 | 区间内无数据 {len(empty)} 只"
        )
        if empty:
            task.log(f"  缺少行情（会被跳过）: {_preview(empty)}")
        if partial:
            task.log(f"  覆盖不全（上市/退市或停牌，区间收益不完整）: {_preview(partial)}")
        if empty or partial:
            task.log("  可在「数据下载」页补齐行情后重试；回测只会使用可用标的")

        warnings: list[str] = []
        if empty:
            warnings.append(f"{len(empty)} 只标的区间内无行情，已跳过")
        if partial:
            warnings.append(f"{len(partial)} 只标的行情覆盖不完整")

        meta = next((item for item in STRATEGY_META if item["name"] == cfg.strategy), None)
        params = cfg.strategy_params or {}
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
                usable = [day for day in dates if day <= cfg.end_date.isoformat()]
                coverage_text = ""
                try:
                    codes = pd.read_csv(
                        files[-1],
                        usecols=["code"],
                        dtype={"code": str},
                        encoding="utf-8-sig",
                    )["code"].astype(str).str.zfill(6)
                    hit = len(set(codes) & {symbol.split(".")[0] for symbol in universe})
                    fundamental["coverage"] = hit
                    coverage_text = f" | 最新期覆盖标的 {hit}/{total}"
                except Exception:  # noqa: BLE001 - 覆盖率只是提示信息
                    pass
                task.log(
                    f"基本面体检: {len(files)} 个报告期（最新 {latest}，"
                    f"区间内 {len(usable)} 个）{coverage_text}"
                )
                if not usable:
                    task.log("  回测区间内没有可用报告期，策略可能全程空仓")
                    warnings.append("基本面报告期不覆盖回测区间")
                elif fundamental.get("coverage") == 0:
                    task.log("  最新报告期不含任何回测标的，选股可能失败")
                    warnings.append("最新基本面报告期未覆盖回测标的")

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
            },
            "fundamental": fundamental,
            "warnings": warnings,
        }

    def _run_backtest(self, payload: dict[str, Any], task: Task) -> dict[str, Any]:
        cfg = BacktestConfig(**payload)
        validate_backtest_window(cfg)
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
        vol_target = (
            "未启用"
            if not cfg.portfolio_vol_target
            else f"{cfg.portfolio_vol_target:.0%}/{cfg.vol_window}日"
        )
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
            cfg, progress=task.set_progress, log=task.log, calendar=calendar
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
            "data": self.list_data(),
            "reports": self.list_reports(),
            "paper_sessions": self.list_paper_sessions(),
            "leader_pools": self.list_leader_pools(),
            "last_result": self._last_result_value(),
            "root": str(self.root),
            "version": "0.1.0",
        }
