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
from quant_trader.data.trade_calendar import TradeCalendar
from quant_trader.paper.core import PaperTradingCore
from quant_trader.paper.quotes import QmtQuoteProvider, fetch_quotes
from quant_trader.paper.session import PaperSession


class LiveFeed:
    """历史日线 + 当前实时报价组成的行情视图。"""

    def __init__(self, feed: DataFeed) -> None:
        self._feed = feed
        self._bars: dict[str, Bar] = {}

    def set_bars(self, bars: dict[str, Bar]) -> None:
        self._bars = bars

    @property
    def symbols(self) -> list[str]:
        return self._feed.symbols

    @symbols.setter
    def symbols(self, value: list[str]) -> None:
        self._feed.symbols = value

    def get_bar(self, symbol: str, dt: datetime) -> Bar | None:
        return self._bars.get(symbol)

    def get_history(self, symbol: str, dt: datetime, window: int) -> pd.DataFrame:
        base = self._feed.get_history(symbol, dt, window + 5)
        if not base.empty:
            base = base[base.index.date < dt.date()].copy()
        bar = self._bars.get(symbol)
        if bar is not None:
            # 历史是前复权序列、实时报价是未复权价：按“昨收”比例把历史折算到
            # 当日价格口径，避免除权除息日指标跳变（比例≈1 时不改动）
            self._rescale_to_quote_scale(base, bar)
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

    @staticmethod
    def _rescale_to_quote_scale(base: pd.DataFrame, bar) -> None:
        ref = getattr(bar, "prev_close", None)
        if not ref or ref <= 0 or base.empty or "close" not in base.columns:
            return
        last_close = float(base["close"].iloc[-1])
        if last_close <= 0:
            return
        ratio = float(ref) / last_close
        if not 0.2 < ratio < 5 or abs(ratio - 1.0) <= 1e-4:
            return
        for column in ("open", "high", "low", "close"):
            if column in base.columns:
                base[column] = base[column] * ratio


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

    history = feed.get_history(symbol, now, 2)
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

    prev_close = None
    if len(history) > 1:
        previous = history.iloc[-2].get("close")
        if previous is not None and not pd.isna(previous):
            prev_close = float(previous)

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
        prev_close=prev_close,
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
    calendar = TradeCalendar(config.data.cache_dir)

    session.mark_running()
    session.log("实时行情会话启动" if not resume else "实时会话已恢复，继续轮询")
    try:
        first = calendar.auto_refresh(min_interval_hours=6)
        if first.get("changed"):
            session.log(
                f"交易日历已更新：新增 {first['added']} 天、移除 {first['removed']} 天，"
                f"覆盖至 {first['end']}"
            )
        elif first.get("refreshed"):
            session.log(f"交易日历已刷新，覆盖至 {first['end']}")
    except Exception as exc:  # noqa: BLE001 - 日历更新失败不影响交易
        session.log(f"交易日历自动更新失败：{type(exc).__name__}: {exc}")
    session.log(
        f"标的 {len(config.universe)} 个 | 策略 {config.strategy} | "
        f"数据源 {config.data.source} | 复权 {config.data.adjust} | "
        f"{'预热 ' + str(warmup_days) + ' 天' if warmup_days else '不预热'}"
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
    if config.membership_file:
        # 与回测一致：调出成分不强制清仓，仅禁止新开仓
        from quant_trader.leader.pool import ensure_pool_current
        try:
            info = ensure_pool_current(config.membership_file, log=session.log)
            if info.get("added"):
                session.log(
                    f"龙头池已补检新年份：新增 {len(info['added'])} 期"
                    f"（最后期别 {info['last']}）"
                )
        except Exception as exc:  # noqa: BLE001 - 补检失败不应阻断交易
            session.log(f"龙头池补检跳过：{type(exc).__name__}: {exc}")

        session.log(f"标的池：按指数历史成分动态切换（{config.membership_file}）")
    ctx = core.bind(live_feed)
    if resume:
        session.load_account(core.account)

    quote_source = str(session.paper.get("quote_source") or "snowball").lower()
    if quote_provider is not None:
        provider = quote_provider
        source_label = "自定义"
    elif quote_source == "qmt":
        provider = QmtQuoteProvider(log=session.log)
        source_label = "QMT 推送"
    else:
        provider = fetch_quotes
        source_label = "雪球"
    symbols = _quote_symbols(config)
    session.log(
        f"开始轮询实时报价：{len(symbols)} 个代码，间隔 {interval:.0f} 秒，"
        f"来源 {source_label}"
    )

    last_date: date | None = None
    last_signal_date: date | None = None
    in_trading: bool | None = None
    calendar_logged = False
    next_run = 0.0
    next_calendar_check = time.time() + 6 * 3600
    last_failure_log = 0.0
    last_quote_log = 0.0
    try:
        while not session.stop_event.is_set():
            now_ts = time.time()
            if now_ts >= next_calendar_check:
                next_calendar_check = now_ts + 6 * 3600
                try:
                    change = calendar.auto_refresh(min_interval_hours=6)
                    if change.get("changed"):
                        session.log(
                            f"交易日历已更新：新增 {change['added']} 天、移除 {change['removed']} 天，"
                            f"覆盖至 {change['end']}"
                        )
                except Exception as exc:  # noqa: BLE001 - 日历更新失败不影响交易
                    session.log(f"交易日历自动更新失败：{type(exc).__name__}: {exc}")
            if now_ts < next_run:
                session.stop_event.wait(min(0.5, next_run - now_ts))
                continue
            if session.pause_event.is_set():
                session.stop_event.wait(0.2)
                continue

            now = datetime.now()
            trading = calendar.is_trading_time(now)
            if not calendar_logged:
                session.log(f"交易日历：{calendar.status_text()}")
                calendar_logged = True
            if in_trading is None or trading != in_trading:
                if trading:
                    session.log(
                        f"进入交易时段：{now:%Y-%m-%d %H:%M}，开始撮合与策略信号"
                    )
                else:
                    session.log(
                        f"当前非交易时段（{now:%Y-%m-%d %H:%M}）："
                        f"仅更新行情，不撮合、不产生信号"
                    )
                in_trading = trading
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

            reloaded = core.refresh_membership()
            if reloaded:
                session.log(
                    f"成分时间轴已热加载：{reloaded['periods']} 期，"
                    f"最新期别 {reloaded['latest']}"
                )
                fresh_symbols = [s for s in reloaded["union"] if s not in symbols]
                if fresh_symbols:
                    symbols.extend(fresh_symbols)
                    config.universe = list(
                        dict.fromkeys([*config.universe, *fresh_symbols])
                    )
                    feed.symbols = config.universe
                    session.log(
                        f"新调入成分 {len(fresh_symbols)} 只已加入行情订阅："
                        f"{'、'.join(fresh_symbols[:8])}"
                        f"{' 等' if len(fresh_symbols) > 8 else ''}"
                    )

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
                session.update_quotes(now, bars, live_symbols=set(quotes))
                # 仅在交易时段撮合与运行策略；非交易时段只刷新行情展示
                if trading:
                    ctx.current_dt = now
                    ctx.current_bars = bars
                    core.match_pending(now, bars)
                    # 策略信号按日触发：盘中轮询只刷新价格与撮合，避免动量等
                    # 按 bar 计数的策略在一天内重复调仓
                    new_signal_day = last_signal_date != now.date()
                    if new_signal_day:
                        session.log(
                            f"运行当日信号：{now:%Y-%m-%d %H:%M} | "
                            f"行情 {len(bars)} 个 | 待撮合 {len(core.pending)} 笔"
                        )
                        core.strategy.on_bar(now, bars)
                        last_signal_date = now.date()
                    # 止损止盈每轮询检查一次，盘中价格变化也能及时触发
                    core.check_stops(now, bars)
                    if new_signal_day:
                        session.log(
                            f"当日信号完成：待成交 {len(core.pending)} 笔"
                            f"（次一交易日首次报价撮合）"
                        )

            core.risk.update_equity(
                core.account.total_value,
                now.date() if trading else None,
            )
            session.update_from_account(now, core.account)
            session.persist()
            next_run = time.time() + interval
    finally:
        close = getattr(provider, "close", None)
        if callable(close):
            close()
