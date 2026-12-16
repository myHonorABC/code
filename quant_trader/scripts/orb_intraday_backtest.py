# -*- coding: utf-8 -*-
"""
ORB（Opening Range Breakout，开盘区间突破）日内回测验证脚本。

目的（承接 2026-12-13 高频/日内可行性分析）：
  用真实分钟线 + 真实交易成本，检验 ORB 日内突破在 T+0 品种上扣完成本后是否仍为正期望。
  可行性分析结论提示「可转债是日内策略更合适的标的，个股日内几乎无法覆盖成本」，
  本脚本对该结论做实证检验。

标的范围（仅 T+0，可日内完成开平仓）：
  - 可转债（全部 T+0）
  - T+0 ETF：跨境 / 债券 / 黄金 / 货币 ETF
  注：A 股股票与股票 ETF（如 510300）为 T+1，不能日内回转，不在此验证范围。

策略（long-only，符合散户无法融券做空的现实）：
  1. 开盘区间 = 开盘后前 ORB_MINUTES 分钟（默认 15 分钟，09:30-09:45）。
  2. ORB 高点 = 开盘区间内最高价，ORB 低点 = 开盘区间内最低价。
  3. 入场：开盘区间结束后，若某根 5 分钟 K 线最高价 > ORB 高点，按该 K 线收盘价做多。
     仅在 <= 14:30 前允许开新仓，避免尾盘假突破。
  4. 止损：收盘价跌破 ORB 低点（开盘区间下沿）则按收盘价止损离场。
  5. 出场：当日尾盘（14:55 之后的收盘或最后一根 K 线）强制平仓，不留隔夜仓。
  6. 每日最多一次开仓（含止损后不重入）。

成本（A 股 T+0  realistic，双边）：
  - 佣金：ETF 默认 万 1 / 边，可转债默认 万 1 / 边，单笔最低 5 元。
  - 滑点：ETF 默认 万 1 / 边，可转债默认 万 2 / 边（转债流动性差异大，取保守值）。
  - ETF 与可转债均免印花税。
  → 全成本单边约 ETF 2bp、可转债 3bp，一回合约 ETF 4bp / 可转债 6bp（不含最低佣金）。
  上述参数全部可通过命令行覆盖，结果会打印实际假设的回合成本。

数据：akshare 东财 push2 分钟线，本地缓存到 data_cache/minute/{symbol}_{period}.parquet，
     增量更新，避免重复请求。东财 push2 限流时会退避等待。

用法：
  python scripts/orb_intraday_backtest.py                 # 默认标的 + 默认参数
  python scripts/orb_intraday_backtest.py --symbols 518880,513100 --orb-minutes 30
  python scripts/orb_intraday_backtest.py --refresh       # 强制重拉最近 N 天
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

CACHE_DIR = ROOT / "data_cache" / "minute"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# A 股交易时段
AM_START = dtime(9, 30)
AM_END = dtime(11, 30)
PM_START = dtime(13, 0)
PM_END = dtime(15, 0)


# --------------------------------------------------------------------------- #
# 数据拉取 + 缓存
# --------------------------------------------------------------------------- #
def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    """把分钟线（东财中文列 / 新浪英文列）统一映射为 [time, open, high, low, close, volume, amount]。"""
    rename_map = {
        "时间": "time", "day": "time",
        "开盘": "open", "最高": "high", "最低": "low",
        "收盘": "close", "成交量": "volume", "成交额": "amount",
    }
    cols = {c: rename_map.get(c, c) for c in df.columns}
    df = df.rename(columns=cols)
    need = ["time", "open", "high", "low", "close", "volume"]
    missing = [c for c in need if c not in df.columns]
    if missing:
        raise ValueError(f"返回数据缺少列 {missing}，实际列：{list(df.columns)}")
    df = df[need + ([ "amount"] if "amount" in df.columns else [])].copy()
    df["time"] = pd.to_datetime(df["time"])
    for c in ["open", "high", "low", "close", "volume"] + (["amount"] if "amount" in df.columns else []):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).sort_values("time").reset_index(drop=True)
    return df


def _cache_path(symbol: str, period: str) -> Path:
    return CACHE_DIR / f"{symbol}_{period}.parquet"


def _sina_symbol(symbol: str, kind: str) -> str:
    """新浪需要带交易所前缀：sh/sz + 6 位代码。"""
    s = symbol.lower()
    if s.startswith(("sh", "sz")):
        return s
    if kind == "etf":
        return ("sh" if symbol[0] in "56" else "sz") + symbol
    # bond：11xxxx 沪，12xxxx 深
    return ("sh" if symbol.startswith("11") else "sz") + symbol


def _fetch_sina(symbol: str, kind: str, period: str = "5") -> pd.DataFrame:
    """新浪分钟线（最近 1970 根，约 40 个交易日），不受东财 push2 限流影响。"""
    import json
    import requests
    s = _sina_symbol(symbol, kind)
    urls = [
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData",
        f"https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_{s}_{period}_x=/CN_MarketDataService.getKLineData",
    ]
    for url in urls:
        try:
            r = requests.get(url, params={"symbol": s, "scale": period, "ma": "no",
                                          "datalen": "1970"}, timeout=15)
            data = json.loads(r.text.split("=(")[1].split(");")[0])
            df = pd.DataFrame(data)
            if df is None or df.empty:
                continue
            return _normalize(df)
        except Exception:
            continue
    return pd.DataFrame()


def fetch_minute(symbol: str, kind: str, period: str = "5",
                 start: str | None = None, end: str | None = None) -> pd.DataFrame:
    """单次拉取（不写缓存）。优先新浪（快且不限流），东财仅作回退。kind: 'etf' | 'bond'。"""
    df = _fetch_sina(symbol, kind, period)
    if not df.empty:
        return df
    # 新浪无数据（已退市 / 代码错误）时回退东财（注意 push2 可能限流）
    import akshare as ak
    try:
        if kind == "etf":
            df = ak.fund_etf_hist_min_em(symbol=symbol, period=period,
                                         start_date=start or "1979-09-01 09:32:00",
                                         end_date=end or "2222-01-01 09:32:00", adjust="")
        elif kind == "bond":
            df = ak.bond_cb_hist_min_em(symbol=symbol, period=period,
                                        start_date=start or "1979-09-01 09:32:00",
                                        end_date=end or "2222-01-01 09:32:00", adjust="")
        else:
            raise ValueError(f"unknown kind {kind}")
        if df is None or len(df) == 0:
            return pd.DataFrame()
        return _normalize(df)
    except Exception as e:
        print(f"    东财回退失败: {repr(e)[:120]}")
        return pd.DataFrame()


def load_minute(symbol: str, kind: str, period: str = "5",
                refresh_days: int = 0, sleep_s: float = 1.5) -> pd.DataFrame:
    """缓存优先加载；缺失或 refresh 时拉取，写回缓存。返回该标的全部可用分钟线。"""
    path = _cache_path(symbol, period)
    cached = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    if not cached.empty:
        cached["time"] = pd.to_datetime(cached["time"])

    today = pd.Timestamp.now().normalize()
    need_fetch = cached.empty or refresh_days > 0
    if not need_fetch:
        return cached.sort_values("time").reset_index(drop=True)

    # 增量：从缓存末尾前推 refresh_days 天重拉，覆盖到今天
    if cached.empty:
        start = None
    else:
        last = cached["time"].max()
        start = (last - pd.Timedelta(days=max(refresh_days, 3))).strftime("%Y-%m-%d 09:30:00")
    end = today.strftime("%Y-%m-%d 15:00:00")

    new = pd.DataFrame()
    for attempt in range(3):
        try:
            new = fetch_minute(symbol, kind, period, start=start, end=end)
            break
        except Exception as e:
            msg = repr(e)
            if "RateLimit" in msg or "限流" in msg or "RemoteDisconnected" in msg:
                wait = 60 * (attempt + 1)
                print(f"  [{symbol}] 限流/断连，等待 {wait}s 后重试 ({attempt+1}/3) ...")
                time.sleep(wait)
                continue
            print(f"  [{symbol}] 拉取失败: {msg[:200]}")
            break
    time.sleep(sleep_s)  # 礼貌间隔，避免触发 push2 限流

    if new.empty:
        return cached.sort_values("time").reset_index(drop=True) if not cached.empty else new

    merged = pd.concat([cached, new], ignore_index=True)
    merged["time"] = pd.to_datetime(merged["time"])
    merged = merged.drop_duplicates(subset=["time"], keep="last").sort_values("time").reset_index(drop=True)
    merged.to_parquet(path, index=False)
    return merged


# --------------------------------------------------------------------------- #
# ORB 日内回测
# --------------------------------------------------------------------------- #
@dataclass
class CostModel:
    commission_bps: float = 1.0   # 单边佣金（万分之 = bp/1?  1bp = 0.01% = 万1）
    slippage_bps: float = 1.0     # 单边滑点
    min_commission: float = 5.0   # 单笔最低佣金（元）
    capital: float = 1_000_000.0

    def round_trip_bps(self) -> float:
        return 2 * (self.commission_bps + self.slippage_bps)

    def trade_cost(self, notional: float) -> float:
        comm = max(notional * self.commission_bps / 10000.0, self.min_commission)
        slip = notional * self.slippage_bps / 10000.0
        return comm + slip  # 单边；开平时各收一次


@dataclass
class ORBParams:
    orb_minutes: int = 15
    period_min: int = 5
    entry_deadline = dtime(14, 30)
    exit_time = dtime(14, 55)
    use_stop: bool = True          # 止损：收盘跌破 ORB 低点
    one_trade_per_day: bool = True


@dataclass
class Trade:
    date: str
    entry_time: pd.Timestamp
    entry_price: float
    exit_time: pd.Timestamp
    exit_price: float
    shares: float
    pnl: float
    ret: float          # 单笔收益率（含成本，相对本金）
    cost: float
    reason: str         # 'close' / 'stop'


def _bars_on_day(bars: pd.DataFrame, day: pd.Timestamp) -> pd.DataFrame:
    return bars[bars["time"].dt.normalize() == day].sort_values("time").reset_index(drop=True)


def run_orb_one(bars: pd.DataFrame, params: ORBParams, cost: CostModel) -> tuple[list[Trade], pd.Series]:
    """对单标的跑 ORB，返回交易明细与每日收益率序列（按本金计）。"""
    trades: list[Trade] = []
    daily_rows = []  # (date, ret)
    if bars.empty:
        return trades, pd.Series(dtype=float)

    bars = bars.copy()
    bars["date"] = bars["time"].dt.normalize()
    bars["hm"] = bars["time"].dt.time

    days = sorted(bars["date"].unique())
    _total = AM_START.hour * 60 + AM_START.minute + params.orb_minutes
    orb_cut = dtime(_total // 60, _total % 60)  # 跨小时安全进位

    for day in days:
        dbars = bars[bars["date"] == day].sort_values("time").reset_index(drop=True)
        if dbars.empty:
            continue
        # 仅保留交易时段内的 bar
        dbars = dbars[((dbars["hm"] >= AM_START) & (dbars["hm"] <= AM_END)) |
                      ((dbars["hm"] >= PM_START) & (dbars["hm"] <= PM_END))].reset_index(drop=True)
        if len(dbars) < 6:  # 数据不足
            continue

        or_bars = dbars[dbars["hm"] <= orb_cut]
        if or_bars.empty:
            continue
        orb_high = or_bars["high"].max()
        orb_low = or_bars["low"].min()
        if orb_high <= orb_low:
            continue

        entry_idx = None
        for i, row in dbars.iterrows():
            if row["hm"] <= orb_cut:
                continue
            if row["hm"] > params.entry_deadline:
                break
            if row["high"] > orb_high:
                entry_idx = i
                break

        day_ret = 0.0
        if entry_idx is not None:
            entry_row = dbars.loc[entry_idx]
            entry_price = float(entry_row["close"])
            shares = cost.capital / entry_price
            open_cost = cost.trade_cost(cost.capital)
            exit_price = entry_price
            exit_time = entry_row["time"]
            reason = "close"
            # 逐根往后找止损或尾盘出场
            for j in range(entry_idx + 1, len(dbars)):
                r = dbars.loc[j]
                if params.use_stop and r["close"] < orb_low:
                    exit_price = float(r["close"])
                    exit_time = r["time"]
                    reason = "stop"
                    break
                if r["hm"] >= params.exit_time or j == len(dbars) - 1:
                    exit_price = float(r["close"])
                    exit_time = r["time"]
                    reason = "close"
                    break
            notional = shares * exit_price
            close_cost = cost.trade_cost(notional)
            gross = (exit_price - entry_price) * shares
            pnl = gross - open_cost - close_cost
            ret = pnl / cost.capital
            day_ret = ret
            trades.append(Trade(
                date=pd.Timestamp(day).strftime("%Y-%m-%d"),
                entry_time=entry_row["time"], entry_price=entry_price,
                exit_time=exit_time, exit_price=exit_price,
                shares=shares, pnl=pnl, ret=ret, cost=open_cost + close_cost, reason=reason,
            ))
        daily_rows.append((pd.Timestamp(day), day_ret))

    if not daily_rows:
        return trades, pd.Series(dtype=float)
    idx, vals = zip(*daily_rows)
    daily = pd.Series(vals, index=pd.DatetimeIndex(idx)).sort_index()
    return trades, daily


# --------------------------------------------------------------------------- #
# 指标
# --------------------------------------------------------------------------- #
def calc_metrics(daily: pd.Series, trades: list[Trade], cost: CostModel) -> dict:
    if daily.empty:
        return {}
    equity = (1 + daily).cumprod()
    total_ret = equity.iloc[-1] - 1
    n_days = len(daily)
    ann_ret = (1 + total_ret) ** (252 / max(n_days, 1)) - 1 if n_days else 0.0
    vol = daily.std() * np.sqrt(252) if n_days > 1 else 0.0
    sharpe = ann_ret / vol if vol > 0 else 0.0
    roll_max = equity.cummax()
    dd = (equity - roll_max) / roll_max
    max_dd = dd.min()
    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl <= 0]
    win_rate = len(wins) / len(trades) if trades else 0.0
    gross_win = sum(t.pnl for t in wins)
    gross_loss = abs(sum(t.pnl for t in losses))
    pf = gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    avg_win = np.mean([t.pnl for t in wins]) if wins else 0.0
    avg_loss = np.mean([t.pnl for t in losses]) if losses else 0.0
    total_cost = sum(t.cost for t in trades)
    cost_drag = total_cost / cost.capital
    trade_days = len(set(t.date for t in trades))
    participation = trade_days / n_days if n_days else 0.0
    stop_cnt = sum(1 for t in trades if t.reason == "stop")
    return dict(
        days=n_days, trades=len(trades), participation=f"{participation*100:.1f}%",
        win_rate=f"{win_rate*100:.1f}%", profit_factor=f"{pf:.2f}",
        avg_win=f"{avg_win:,.0f}", avg_loss=f"{avg_loss:,.0f}",
        stop_pct=f"{(stop_cnt/len(trades)*100):.1f}%" if trades else "-",
        total_ret=f"{total_ret*100:.2f}%", ann_ret=f"{ann_ret*100:.2f}%",
        max_dd=f"{max_dd*100:.2f}%", sharpe=f"{sharpe:.2f}",
        cost_drag=f"{cost_drag*100:.2f}%", round_trip_bps=f"{cost.round_trip_bps():.1f}",
    )


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
DEFAULT_ETF = ["518880", "513050", "513500", "511010"]   # 黄金/中概互联/标普500/国债 ETF（均 T+0，新浪有完整开盘段）
# 经新浪行情验证的当前活跃券（数据截至 2026-12-16，按 5min 均量排序），已剔除退市/强赎死券
DEFAULT_BOND = ["sz127089", "sz127045", "sz123107", "sz127049",
                "sh113052", "sh113042", "sh110081"]


def _make_cost(kind: str, args) -> CostModel:
    slip = args.slippage_bps if args.slippage_bps is not None else (2.0 if kind == "bond" else 1.0)
    return CostModel(commission_bps=args.commission_bps, slippage_bps=slip,
                     min_commission=args.min_commission, capital=args.capital)


def run_all(items, params: ORBParams, args, verbose: bool = True):
    """跑全部标的，返回 (逐标的 DataFrame, 组合日收益 Series, 全部交易 list)。"""
    rows, trade_dump = [], []
    daily_map = {}
    for symbol, kind in items:
        cost = _make_cost(kind, args)
        if verbose:
            print(f"\n>>> {symbol} ({kind})  滑点={cost.slippage_bps}bp/边  回合成本≈{cost.round_trip_bps():.1f}bp")
        bars = load_minute(symbol, kind, period=args.period,
                           refresh_days=args.refresh_days if args.refresh else 0)
        if bars.empty:
            if verbose: print("  无数据，跳过")
            rows.append(dict(symbol=symbol, kind=kind, error="no_data"))
            continue
        if verbose:
            print(f"  数据范围: {bars['time'].min()} -> {bars['time'].max()}  共 {len(bars)} 根")
        trades, daily = run_orb_one(bars, params, cost)
        m = calc_metrics(daily, trades, cost)
        if not m:
            rows.append(dict(symbol=symbol, kind=kind, error="no_trade"))
            continue
        m.update(symbol=symbol, kind=kind)
        rows.append(m)
        daily_map[symbol] = daily
        for t in trades:
            trade_dump.append(dict(symbol=symbol, **t.__dict__))
        if verbose:
            print(f"  交易 {len(trades)} 笔 | 胜率 {m['win_rate']} | 总收益 {m['total_ret']} | "
                  f"年化 {m['ann_ret']} | 夏普 {m['sharpe']} | 最大回撤 {m['max_dd']} | 成本拖累 {m['cost_drag']}")

    # 等权组合：对齐各标的日收益，按当日有数据标的等权平均
    port_daily = pd.Series(dtype=float)
    if daily_map:
        ddf = pd.DataFrame(daily_map).sort_index()
        port_daily = ddf.mean(axis=1, skipna=True)
    all_trades = []
    for d in trade_dump:
        t = Trade(**{k: d[k] for k in Trade.__dataclass_fields__})
        all_trades.append(t)
    return pd.DataFrame(rows), port_daily, all_trades, trade_dump


def _print_summary(df: pd.DataFrame, port_daily: pd.Series, all_trades, args, label: str = ""):
    print("\n" + "=" * 96)
    print(f"汇总（扣完成本）{label}")
    print("=" * 96)
    cols = [c for c in ["symbol", "kind", "days", "trades", "participation", "win_rate",
                        "profit_factor", "stop_pct", "total_ret", "ann_ret", "max_dd",
                        "sharpe", "cost_drag", "round_trip_bps", "error"]
            if c in df.columns]
    print(df[cols].to_string(index=False))
    if not port_daily.empty:
        pm = calc_metrics(port_daily, all_trades, _make_cost("etf", args))
        if pm:
            print("\n[等权组合] " + " | ".join(f"{k}={pm[k]}" for k in
                  ["days", "trades", "win_rate", "profit_factor", "total_ret", "ann_ret", "max_dd", "sharpe", "cost_drag"]))
            # 正期望标的数
            valid = df[df.get("error").isna()] if "error" in df.columns else df
            pos = (valid["total_ret"].str.rstrip("%").astype(float) > 0).sum() if "total_ret" in valid.columns else 0
            print(f"[正收益标的] {pos}/{len(valid)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="", help="逗号分隔，覆盖默认标的（自动按代码判 kind）")
    ap.add_argument("--orb-minutes", type=int, default=15)
    ap.add_argument("--period", default="5")
    ap.add_argument("--capital", type=float, default=1_000_000)
    ap.add_argument("--commission-bps", type=float, default=1.0)
    ap.add_argument("--slippage-bps", type=float, default=None,
                    help="单边滑点 bp，默认 ETF 1 / 可转债 2")
    ap.add_argument("--min-commission", type=float, default=5.0)
    ap.add_argument("--refresh", action="store_true", help="增量重拉最近数据")
    ap.add_argument("--refresh-days", type=int, default=10)
    ap.add_argument("--no-stop", action="store_true", help="不设止损，仅尾盘平仓")
    ap.add_argument("--sweep", action="store_true", help="扫描 开盘区间(15/30) × 止损(开/关) 四组参数")
    args = ap.parse_args()

    if args.symbols.strip():
        syms = [s.strip() for s in args.symbols.split(",") if s.strip()]
        items = []
        for s in syms:
            kind = "bond" if s.lower().startswith(("sh", "sz")) and len(s) == 8 else "etf"
            items.append((s, kind))
    else:
        items = [(s, "etf") for s in DEFAULT_ETF] + [(s, "bond") for s in DEFAULT_BOND]

    print("=" * 96)
    print("ORB 日内突破回测验证（T+0 品种，扣真实成本）")
    print(f"  本金: {args.capital:,.0f} | 佣金: {args.commission_bps}bp/边(最低{args.min_commission}元) | 周期: {args.period}min")
    print(f"  标的({len(items)}): {', '.join(f'{s}({k})' for s,k in items)}")
    print("=" * 96)

    if not args.sweep:
        params = ORBParams(orb_minutes=args.orb_minutes, use_stop=not args.no_stop)
        df, port_daily, all_trades, trade_dump = run_all(items, params, args, verbose=True)
        _print_summary(df, port_daily, all_trades, args,
                       label=f"| 开盘区间 {args.orb_minutes}min 止损{'开' if params.use_stop else '关'}")
        if trade_dump:
            out = ROOT / "reports" / "orb_trades_detail.csv"
            out.parent.mkdir(exist_ok=True)
            pd.DataFrame(trade_dump).to_csv(out, index=False, encoding="utf-8-sig")
            print(f"\n交易明细: {out}")
        df.to_csv(ROOT / "reports" / "orb_summary.csv", index=False, encoding="utf-8-sig")
        print(f"汇总表: {ROOT / 'reports' / 'orb_summary.csv'}")
        return

    # sweep 模式：四组参数，数据已缓存则秒级完成
    combos = [(15, True), (30, True), (15, False), (30, False)]
    sweep_rows = []
    all_dumps = []
    for om, stop in combos:
        params = ORBParams(orb_minutes=om, use_stop=stop)
        df, port_daily, all_trades, trade_dump = run_all(items, params, args, verbose=False)
        pm = calc_metrics(port_daily, all_trades, _make_cost("etf", args)) or {}
        valid = df[df.get("error").isna()] if "error" in df.columns else df
        pos = (valid["total_ret"].str.rstrip("%").astype(float) > 0).sum() if "total_ret" in valid.columns else 0
        sweep_rows.append(dict(
            orb_min=f"{om}m", stop="开" if stop else "关",
            port_total=pm.get("total_ret", "-"), port_ann=pm.get("ann_ret", "-"),
            port_dd=pm.get("max_dd", "-"), port_sharpe=pm.get("sharpe", "-"),
            port_win=pm.get("win_rate", "-"), pos_symbols=f"{pos}/{len(valid)}",
            port_trades=pm.get("trades", "-"), cost_drag=pm.get("cost_drag", "-"),
        ))
        _print_summary(df, port_daily, all_trades, args,
                       label=f"| 扫描: 开盘区间 {om}min 止损{'开' if stop else '关'}")
        all_dumps.extend(trade_dump)
    print("\n" + "#" * 96)
    print("参数扫描汇总（等权组合）")
    print("#" * 96)
    print(pd.DataFrame(sweep_rows).to_string(index=False))
    if all_dumps:
        pd.DataFrame(all_dumps).to_csv(ROOT / "reports" / "orb_trades_detail.csv",
                                       index=False, encoding="utf-8-sig")


if __name__ == "__main__":
    main()
