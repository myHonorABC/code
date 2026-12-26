"""实验策略：动量选股 + 个股日线突破/跌破（收盘价成交）——不修改 src，独立沙盒验证。

规则（按需求原样实现）：
1. 每 ``--rebalance-days`` 个交易日，在成分池里按 ``momentum-days`` 日收益排序取前 N 只
   （默认 5 只）作为观察池；
2. 资金均分为 N 份（N = 当期选出的只数），每份对应一只；
3. 逐只观察：当日收盘价 > 昨日最高价 → 以**当日收盘价**买入；当日收盘价 < 昨日最低价
   → 以**当日收盘价**卖出；
4. 调仓日若某只已不在新的观察池内，以当日收盘价卖出；
5. 成本沿用项目默认：佣金 2.5bp（最低 5 元）、印花税 5bp（卖出）、过户费 0.1bp、滑点 5bp。

与主引擎的差异：主引擎按「次日开盘」撮合，本脚本按需求用「当日收盘」撮合，
因此结果不可与主引擎逐位对比，只用于规则本身的可行性验证。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quant_trader.analysis.metrics import compute_metrics  # noqa: E402

CACHE = ROOT / "data_cache"

COMMISSION_RATE = 0.00025
MIN_COMMISSION = 5.0
STAMP_TAX_RATE = 0.0005
TRANSFER_FEE_RATE = 1e-5
SLIPPAGE = 5e-4


def load_prices(symbols: list[str]) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for symbol in symbols:
        code, _, market = symbol.partition(".")
        path = CACHE / f"{code}_{market}_qfq_xueqiu.parquet"
        if not path.exists():
            continue
        frame = pd.read_parquet(path, columns=["datetime", "open", "high", "low", "close"])
        frame["datetime"] = pd.to_datetime(frame["datetime"])
        out[symbol] = frame.set_index("datetime").sort_index()
    return out


def buy_cost(amount: float) -> float:
    return max(MIN_COMMISSION, amount * COMMISSION_RATE) + amount * TRANSFER_FEE_RATE + amount * SLIPPAGE


def sell_cost(amount: float) -> float:
    return (
        max(MIN_COMMISSION, amount * COMMISSION_RATE)
        + amount * (STAMP_TAX_RATE + TRANSFER_FEE_RATE + SLIPPAGE)
    )


def load_index_ok(ma_days: int) -> pd.Series:
    """沪深300 收盘价 > 其 MA(ma_days) 的布尔序列（择时开关）。"""

    path = CACHE / "000300_SH_qfq_xueqiu.parquet"
    frame = pd.read_parquet(path, columns=["datetime", "close"])
    frame["datetime"] = pd.to_datetime(frame["datetime"])
    frame = frame.set_index("datetime").sort_index()
    ma = frame["close"].rolling(ma_days).mean()
    return (frame["close"] > ma).fillna(False)


def simulate(
    pool_file: Path,
    top_n: int,
    momentum_days: int,
    rebalance_days: int,
    start: date,
    end: date,
    capital: float = 1_000_000.0,
    fill_mode: str = "close",
    index_ok: pd.Series | None = None,
    fill_slip: float = 0.0,
    sell_ref: str = "low",
    entry_days: int = 1,
    exit_days: int = 1,
    breadth: pd.Series | None = None,
    breadth_min: float = 0.0,
    drop_sell: bool = True,
    vol_target: float = 0.0,
    vol_window: int = 20,
) -> tuple[pd.Series, list[dict]]:
    membership = json.loads(pool_file.read_text(encoding="utf-8"))
    periods = sorted(membership)
    symbols = sorted({symbol for values in membership.values() for symbol in values})
    prices = load_prices(symbols)

    calendar = pd.DatetimeIndex(sorted(set().union(*[set(f.index) for f in prices.values()])))
    calendar = calendar[(calendar >= pd.Timestamp(start)) & (calendar <= pd.Timestamp(end))]

    def members_on(day: pd.Timestamp) -> list[str]:
        chosen = periods[0]
        for text in periods:
            if pd.Timestamp(text) <= day:
                chosen = text
            else:
                break
        return membership[chosen]

    cash = capital
    holdings: dict[str, float] = {}
    watch: list[str] = []
    trades: list[dict] = []
    curve: list[tuple[pd.Timestamp, float]] = []
    last_reselect: int | None = None

    for step, day in enumerate(calendar):
        # ---- 1. 调仓日重选观察池
        if last_reselect is None or step - last_reselect >= rebalance_days:
            universe = [s for s in members_on(day) if s in prices and day in prices[s].index]
            ranked = []
            for symbol in universe:
                series = prices[symbol]["close"]
                position = series.index.get_loc(day)
                if position < momentum_days:
                    continue
                past = series.iloc[position - momentum_days]
                if past > 0:
                    ranked.append((symbol, series.iloc[position] / past - 1.0))
            ranked.sort(key=lambda item: item[1], reverse=True)
            watch = [symbol for symbol, _ in ranked[:top_n]]
            last_reselect = step
            # 调出观察池的持仓按当日收盘卖出（drop_sell=False 时保留，仅停止再买入）
            for symbol in list(holdings):
                if not drop_sell or symbol in watch or day not in prices[symbol].index:
                    continue
                price = float(prices[symbol].at[day, "close"])
                amount = holdings[symbol] * price
                cash += amount - sell_cost(amount)
                trades.append({"date": day.date(), "symbol": symbol, "side": "sell", "reason": "调出", "price": price})
                holdings.pop(symbol)

        # ---- 2. 逐只观察昨日高低与今日收盘
        equity = cash + sum(
            qty * float(prices[symbol].at[day, "close"])
            for symbol, qty in holdings.items()
            if day in prices[symbol].index
        )
        slot = equity / max(len(watch), 1)
        allow_buy = True if index_ok is None else bool(index_ok.get(day, False))
        if breadth is not None and breadth_min > 0.0:
            value = breadth.get(day, None)
            allow_buy = allow_buy and value is not None and value >= breadth_min
        # 静态波动率目标：按已实现波动缩放总敞口（数据不足 20 天时不缩放）
        exposure = 1.0
        if vol_target > 0 and len(curve) >= vol_window:
            recent = pd.Series([value for _, value in curve[-vol_window:]])
            vol = float(recent.pct_change().dropna().std() * (242**0.5))
            if vol > 0:
                exposure = min(1.0, vol_target / vol)
        for symbol in list(dict.fromkeys(watch + list(holdings))):
            frame = prices[symbol]
            if day not in frame.index:
                continue
            position = frame.index.get_loc(day)
            if position < 1:
                continue
            bar = frame.iloc[position]
            start = max(0, position - entry_days)
            prev_high = float(frame["high"].iloc[start:position].max())
            start_exit = max(0, position - exit_days)
            prev_low = float(frame["low"].iloc[start_exit:position].min())
            prev_bar = frame.iloc[position - 1]
            prev_close = float(prev_bar["close"])
            close = float(bar["close"])
            held = holdings.get(symbol, 0.0)

            # 一字涨跌停不可成交（开=高=低=收 且涨跌幅超过 9.8%）
            flat = bool(bar["open"] == bar["high"] == bar["low"] == bar["close"])
            change = close / prev_close - 1.0 if prev_close > 0 else 0.0
            limit_up = flat and change >= 0.098
            limit_down = flat and change <= -0.098

            buy_price: float | None = None
            sell_price: float | None = None
            if fill_mode == "stop":
                # 真实止损单：盘中触及即成交，不看收盘（否则用收盘信息换更优成交价＝前视偏差）
                if float(bar["high"]) >= prev_high and not limit_up:
                    buy_price = float(bar["open"]) if float(bar["open"]) >= prev_high else prev_high
                    buy_price *= 1.0 + fill_slip
                # 卖出阈值：默认昨低；sell_ref="close" 时用昨收（更早离场）
                sell_level = prev_close if sell_ref == "close" else prev_low
                if float(bar["low"]) <= sell_level and not limit_down:
                    sell_price = float(bar["open"]) if float(bar["open"]) <= sell_level else sell_level
                    sell_price *= 1.0 - fill_slip
            else:
                if close > prev_high and not limit_up:
                    buy_price = close
                if close < prev_low and not limit_down:
                    sell_price = close

            if held <= 0 and buy_price is not None and allow_buy:
                budget = min(cash, slot) * exposure
                if budget < slot * 0.2:
                    continue
                quantity = int((budget - buy_cost(budget)) / buy_price // 100 * 100)
                if quantity <= 0:
                    continue
                amount = quantity * buy_price
                cash -= amount + buy_cost(amount)
                holdings[symbol] = quantity
                trades.append(
                    {"date": day.date(), "symbol": symbol, "side": "buy", "reason": "突破", "price": buy_price}
                )
            elif held > 0 and sell_price is not None:
                amount = held * sell_price
                cash += amount - sell_cost(amount)
                trades.append(
                    {"date": day.date(), "symbol": symbol, "side": "sell", "reason": "跌破", "price": sell_price}
                )
                holdings.pop(symbol)

        equity = cash + sum(
            qty * float(prices[symbol].at[day, "close"])
            for symbol, qty in holdings.items()
            if day in prices[symbol].index
        )
        # 波动率目标：敞口超过目标时按比例减仓（收盘价成交）
        if exposure < 1.0 and holdings:
            invested = equity - cash
            cap = equity * exposure
            if invested > cap * 1.05 and invested > 0:
                ratio = max(0.0, 1.0 - cap / invested)
                for symbol, qty in list(holdings.items()):
                    if day not in prices[symbol].index:
                        continue
                    price = float(prices[symbol].at[day, "close"])
                    sell_qty = int(qty * ratio // 100 * 100)
                    if sell_qty <= 0:
                        continue
                    amount = sell_qty * price
                    cash += amount - sell_cost(amount)
                    holdings[symbol] = qty - sell_qty
                    if holdings[symbol] <= 0:
                        holdings.pop(symbol)
                    trades.append(
                        {"date": day.date(), "symbol": symbol, "side": "sell", "reason": "降波", "price": price}
                    )
        equity = cash + sum(
            qty * float(prices[symbol].at[day, "close"])
            for symbol, qty in holdings.items()
            if day in prices[symbol].index
        )
        curve.append((day, equity))

    series = pd.Series(dict(curve)).sort_index()
    return series, trades


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="动量选股 + 个股突破/跌破（收盘成交）实验")
    parser.add_argument("--pool", default="leader_dyn_100_3")
    parser.add_argument("--top", type=int, default=5)
    parser.add_argument("--momentum-days", type=int, default=20)
    parser.add_argument("--rebalance-days", type=int, default=20)
    parser.add_argument("--start", default="2017-09-18")
    parser.add_argument("--end", default="2026-12-10")
    parser.add_argument("--no-cost", action="store_true", help="零成本口径（只看信号，不计费用与滑点）")
    parser.add_argument("--fill", choices=["close", "stop"], default="close", help="成交价口径")
    parser.add_argument("--index-filter", action="store_true", help="沪深300 收盘 > MA(默认200) 才允许开新仓")
    parser.add_argument("--index-ma", type=int, default=200)
    parser.add_argument("--fill-slip", type=float, default=0.0, help="触发价成交的额外滑点（如 0.002 = 0.2%%）")
    parser.add_argument("--sell-at", choices=["low", "close"], default="low", help="卖出触发价：昨低 / 昨收")
    parser.add_argument("--entry-days", type=int, default=1, help="买入阈值：前 N 日最高价（1=昨高）")
    parser.add_argument("--exit-days", type=int, default=1, help="卖出阈值：前 N 日最低价（1=昨低）")
    parser.add_argument("--breadth-min", type=float, default=0.0, help="行业正动量占比门槛（0=关闭）")
    parser.add_argument("--breadth-days", type=int, default=20, help="行业动量天数")
    parser.add_argument("--no-drop-sell", action="store_true", help="调出观察池的持仓不强制卖出")
    parser.add_argument("--vol-target", type=float, default=0.0, help="静态波动率目标（如 0.15，0=关闭）")
    parser.add_argument("--vol-window", type=int, default=20, help="波动率估算窗口")
    args = parser.parse_args(argv)

    if args.no_cost:
        global COMMISSION_RATE, MIN_COMMISSION, STAMP_TAX_RATE, TRANSFER_FEE_RATE, SLIPPAGE
        COMMISSION_RATE = MIN_COMMISSION = STAMP_TAX_RATE = TRANSFER_FEE_RATE = SLIPPAGE = 0.0

    pool_file = CACHE / f"{args.pool}_membership.json"
    index_ok = load_index_ok(args.index_ma) if args.index_filter else None
    breadth = None
    if args.breadth_min > 0:
        from quant_trader.strategy.multi_factor import industry_breadth_series

        breadth = industry_breadth_series(str(CACHE / "industry_index"), args.breadth_days)
    curve, trades = simulate(
        pool_file,
        args.top,
        args.momentum_days,
        args.rebalance_days,
        date.fromisoformat(args.start),
        date.fromisoformat(args.end),
        fill_mode=args.fill,
        index_ok=index_ok,
        fill_slip=args.fill_slip,
        sell_ref=args.sell_at,
        entry_days=args.entry_days,
        exit_days=args.exit_days,
        breadth=breadth,
        breadth_min=args.breadth_min,
        drop_sell=not args.no_drop_sell,
        vol_target=args.vol_target,
        vol_window=args.vol_window,
    )
    metrics = compute_metrics(curve / curve.iloc[0], [], 1_000_000.0)
    buys = sum(1 for t in trades if t["side"] == "buy")
    sells = len(trades) - buys
    print(
        f"池={args.pool} top={args.top} 动量={args.momentum_days}日 调仓={args.rebalance_days}日 "
        f"成交={args.fill} 择时={'MA%d' % args.index_ma if args.index_filter else '无'}\n"
        f"总收益 {metrics.total_return:.2%}  年化 {metrics.annual_return:.2%}  "
        f"波动 {metrics.annual_volatility:.2%}  夏普 {metrics.sharpe:.3f}  "
        f"最大回撤 {metrics.max_drawdown:.2%}  卡玛 {metrics.calmar:.3f}\n"
        f"成交 {len(trades)} 笔（买 {buys} / 卖 {sells}），期末权益 {curve.iloc[-1]:,.0f}"
    )
    detail = ROOT / "reports" / "pools" / "exp_breakout" / f"{args.pool}.csv"
    detail.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(trades).to_csv(detail, index=False, encoding="utf-8-sig")
    curve.to_csv(detail.with_name(f"{args.pool}_equity.csv"), header=["equity"], encoding="utf-8-sig")
    print(f"明细={detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
