"""实时行情模拟交易运行器。

用历史日线提供策略指标所需窗口，用批量实时报价合成当日 Bar；行情接口
不可用时自动回退到缓存中最新日线收盘价，保证会话不中断。
"""

from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable

import pandas as pd

from quant_trader.config import BacktestConfig
from quant_trader.data.feed import DataFeed
from quant_trader.data.models import Bar
from quant_trader.data.sources import get_data_source
from quant_trader.paper.core import PaperTradingCore
from quant_trader.paper.quotes import fetch_quotes
from quant_trader.paper.session import PaperSession


class LiveFeed:
    """历史日线 + 当前实时报价组成的行情视图。"""

    def __init__(self, feed: DataFeed) -> None:
        self._feed = feed
        self._bars: dict[str, Bar] = {}

    def set_bars(self, bars: dict[str, Bar]) -> None:
        self._bars = bars

    def get_bar(self, symbol: str, dt: datetime) -> Bar | None:
        return self._bars.get(symbol)

    def get_history(self, symbol: str, dt: datetime, window: int) -> pd.DataFrame:
        base = self._feed.get_history(symbol, dt, window + 5)
        if not base.empty:
            base = base[base.index.date < dt.date()]
        bar = self._bars.get(symbol)
        if bar is not None:
            row = pd.DataFrame(
                [
                    {
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": bar.volume,
                        "amount": bar.amount,
                        "limit_up": bar.limit_up,
                        "limit_down": bar.limit_down,
                    }
                ],
                index=pd.DatetimeIndex([dt]),
            )
            base = row if base.empty else pd.concat([base, row])
        return base.tail(window)


def _index_symbols(config: BacktestConfig) -> list[str]:
    symbols = ["000300.SH"]
    index_symbol = config.strategy_params.get("index_symbol")
    if index_symbol:
        symbols.append(str(index_symbol))
    for symbol in [config.benchmark, *config.benchmarks]:
        if symbol:
            symbols.append(str(symbol))
    return list(dict.fromkeys(symbols))


def _quote_symbols(config: BacktestConfig) -> list[str]:
    return list(dict.fromkeys([*config.universe, *_index_symbols(config)]))


def _fallback_bar(feed: DataFeed, symbol: str, now: datetime) -> Bar | None:
    """报价缺失时使用缓存中最新日线收盘价。"""

    history = feed.get_history(symbol, now, 1)
    if history.empty:
        return None
    row = history.iloc[-1]
    close = float(row["close"])
    if not math.isfinite(close) or close <= 0:
        return None

    def optional(key: str) -> float | None:
        value = row.get(key)
        if value is None or pd.isna(value):
            return None
        return float(value)

    return Bar(
        symbol=symbol,
        datetime=now,
        open=optional("open") or close,
        high=optional("high") or close,
        low=optional("low") or close,
        close=close,
        volume=optional("volume") or 0.0,
        amount=optional("amount") or 0.0,
        limit_up=optional("limit_up"),
        limit_down=optional("limit_down"),
    )


def run_live(
    session: PaperSession,
    quote_provider: Callable[[list[str], str | None], dict[str, Any]] | None = None,
    resume: bool = False,
) -> None:
    """在后台线程中运行实时模拟交易，直到用户停止。"""

    config = BacktestConfig(**session.config)
    today = date.today()
    warmup_days = int(session.paper.get("warmup_days", 400))
    interval = max(1.0, float(session.paper.get("poll_seconds", 30)))

    session.mark_running()
    session.log("实时行情会话启动" if not resume else "实时会话已恢复，继续轮询")
    session.log(
        f"标的 {len(config.universe)} 个 | 策略 {config.strategy} | "
        f"数据源 {config.data.source} | 复权 {config.data.adjust} | "
        f"预热 {warmup_days} 天"
    )
    session.log("正在加载历史行情用于策略指标…")

    source = get_data_source(
        config.data.source,
        token=config.data.token,
        cache_dir=config.data.cache_dir,
    )
    st_periods: dict[str, list[tuple[date, date]]] = {}
    for period in config.data.st_periods:
        st_periods.setdefault(period.symbol, []).append((period.start, period.end))
    feed = DataFeed(
        source=source,
        symbols=config.universe,
        start=today - timedelta(days=warmup_days),
        end=today,
        adjust=config.data.adjust,
        cache_dir=config.data.cache_dir,
        st_periods=st_periods,
        log=session.log,
    )
    live_feed = LiveFeed(feed)
    core = PaperTradingCore(config, log=session.log)
    ctx = core.bind(live_feed)
    if resume:
        session.load_account(core.account)

    provider = quote_provider or fetch_quotes
    symbols = _quote_symbols(config)
    session.log(f"开始轮询实时报价：{len(symbols)} 个代码，间隔 {interval:.0f} 秒")

    last_date: date | None = None
    last_signal_date: date | None = None
    next_run = 0.0
    last_failure_log = 0.0
    last_quote_log = 0.0
    while not session.stop_event.is_set():
        now_ts = time.time()
        if now_ts < next_run:
            session.stop_event.wait(min(0.5, next_run - now_ts))
            continue
        if session.pause_event.is_set():
            session.stop_event.wait(0.2)
            continue

        now = datetime.now()
        if last_date is not None and now.date() != last_date:
            core.account.settle()
            position_count = sum(
                1 for item in core.account.positions.values() if item.quantity > 0
            )
            session.log(
                f"日终结算（T+1）：{last_date} → {now.date()} | "
                f"总资产 {core.account.total_value:,.2f} | 现金 {core.account.cash:,.2f} | "
                f"持仓 {position_count} 只"
            )
        last_date = now.date()

        quotes: dict[str, Bar] = {}
        try:
            quotes = provider(symbols, config.data.token) or {}
        except Exception as exc:  # noqa: BLE001 - 报价失败降级到日线
            if now_ts - last_failure_log > 60:
                session.log(f"实时报价失败，已回退日线收盘价：{exc}")
                last_failure_log = now_ts

        bars: dict[str, Bar] = dict(quotes)
        for symbol in _quote_symbols(config):
            if symbol in bars:
                continue
            bar = _fallback_bar(feed, symbol, now)
            if bar is not None:
                bars[symbol] = bar

        missing = [symbol for symbol in symbols if symbol not in quotes]
        if quotes and missing and now_ts - last_quote_log > 60:
            preview = "、".join(missing[:10])
            suffix = f" 等 {len(missing)} 个" if len(missing) > 10 else ""
            session.log(
                f"报价缺失 {len(missing)}/{len(symbols)}：{preview}{suffix}，"
                f"缺失标的回退日线收盘价"
            )
            last_quote_log = now_ts
        elif not missing and now_ts - last_quote_log > 300:
            session.log(f"实时报价正常：{len(quotes)} 个标的")
            last_quote_log = now_ts

        if bars:
            live_feed.set_bars(bars)
            for symbol, bar in bars.items():
                core.account.update_price(symbol, bar.close)
            ctx.current_dt = now
            ctx.current_bars = bars
            core.match_pending(now, bars)
            # 策略信号按日触发：盘中轮询只刷新价格与撮合，避免动量等
            # 按 bar 计数的策略在一天内重复调仓
            if last_signal_date != now.date():
                session.log(
                    f"运行当日信号：{now:%Y-%m-%d %H:%M} | "
                    f"行情 {len(bars)} 个 | 待撮合 {len(core.pending)} 笔"
                )
                core.strategy.on_bar(now, bars)
                core.check_stops(now, bars)
                session.log(f"当日信号完成：待成交 {len(core.pending)} 笔")
                last_signal_date = now.date()

        core.risk.update_equity(core.account.total_value)
        session.update_from_account(now, core.account)
        session.persist()
        next_run = time.time() + interval
