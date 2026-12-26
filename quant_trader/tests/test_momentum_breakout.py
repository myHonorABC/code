"""动量突破策略：注册、参数、观察池、通道信号与择时测试。"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd

from quant_trader.data.models import Bar
from quant_trader.strategy import get_strategy

DT = datetime(2024, 12, 31)


# ---------------------------------------------------------------- 测试替身
def _frame(closes, highs=None, lows=None) -> pd.DataFrame:
    """按收盘价构造 OHLC；未指定 high/low 时与收盘价相同（通道测试更直观）。"""

    close = np.asarray(closes, dtype=float)
    index = pd.date_range("2024-01-02", periods=close.size, freq="B")
    return pd.DataFrame(
        {
            "high": close if highs is None else np.asarray(highs, dtype=float),
            "low": close if lows is None else np.asarray(lows, dtype=float),
            "close": close,
        },
        index=index,
    )


def _position(quantity: int) -> SimpleNamespace:
    return SimpleNamespace(quantity=quantity, available=quantity, market_value=0.0)


def _bar(symbol: str, close: float) -> Bar:
    return Bar(
        symbol=symbol,
        datetime=DT,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1_000_000.0,
    )


class _Feed:
    """只提供 ``symbols`` 的行情源替身。"""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.symbols = list(frames)
        self.frames = frames


class _Account:
    def __init__(self, total_value: float, positions: dict) -> None:
        self.total_value = total_value
        self.cash = total_value
        self.positions = positions


class _Ctx:
    """只提供策略用到的接口；``closes`` 返回 ``None`` 以走 ``history`` 兜底路径。"""

    def __init__(self, frames: dict[str, pd.DataFrame], positions: dict | None = None) -> None:
        self.feed = _Feed(frames)
        self.account = _Account(1_000_000.0, dict(positions or {}))
        self.current_dt = DT
        self.bought: list[tuple[str, int]] = []
        self.sold: list[tuple[str, int]] = []

    @property
    def total_value(self) -> float:
        return self.account.total_value

    def is_tradable(self, symbol: str) -> bool:
        return True

    def history(self, symbol: str, window: int) -> pd.DataFrame:
        frame = self.feed.frames.get(symbol)
        if frame is None:
            return pd.DataFrame()
        return frame.iloc[max(len(frame) - window, 0) :]

    def closes(self, symbol: str, window: int):
        return None

    def position(self, symbol: str):
        return self.account.positions.get(symbol, _position(0))

    def buy(self, symbol: str, quantity: int):
        self.bought.append((symbol, quantity))

    def sell(self, symbol: str, quantity: int):
        self.sold.append((symbol, quantity))


def _strategy(**params):
    # 用例只跑一根 K 线：调仓间隔与动量窗口都收到最小，需要长窗口的用例显式覆盖
    base = {"use_market_filter": "false", "momentum_days": 5, "rebalance_days": 1}
    base.update(params)
    return get_strategy("momentum_breakout", base)


def _bars(frames: dict[str, pd.DataFrame]) -> dict[str, Bar]:
    return {symbol: _bar(symbol, float(frame["close"].iloc[-1])) for symbol, frame in frames.items()}


def _run(frames: dict[str, pd.DataFrame], positions: dict | None = None, **params):
    strategy = _strategy(**params)
    ctx = _Ctx(frames, positions)
    strategy.bind(ctx)
    strategy.on_bar(DT, _bars(frames))
    return strategy, ctx


# ---------------------------------------------------------------- 注册与参数
def test_momentum_breakout_registered() -> None:
    strategy = get_strategy("momentum_breakout", {})
    assert strategy.name == "momentum_breakout"


def test_momentum_breakout_default_params() -> None:
    strategy = get_strategy("momentum_breakout", {})
    assert strategy.index_symbol == "000300.SH"
    assert strategy.momentum_days == 120
    assert strategy.top_n == 10
    assert strategy.rebalance_days == 20
    assert strategy.entry_days == 40
    assert strategy.exit_days == 40
    assert strategy.max_positions == 10
    assert strategy.weight == 0.95
    assert strategy.ma_days == 200
    assert strategy.use_market_filter is True
    assert strategy.industry_filter is False
    assert strategy.industry_days == 20
    assert strategy.industry_breadth_min == 0.4
    assert strategy.industry_dir == "data_cache/industry_index"
    # 历史窗口覆盖动量与通道里最长的一个（动量 120）+ 缓冲
    assert strategy.required_history_bars() == 210


# ---------------------------------------------------------------- 观察池
def test_pool_takes_top_n_by_momentum() -> None:
    """观察池按 ``momentum_days`` 日收益排序取前 N，历史不足的标的不入池。"""

    frames = {
        "000001.SZ": _frame(np.linspace(10.0, 30.0, 121)),  # +200%
        "000002.SZ": _frame(np.linspace(10.0, 20.0, 121)),  # +100%
        "000003.SZ": _frame(np.linspace(10.0, 10.5, 121)),  # +5%
        "000004.SZ": _frame(np.linspace(20.0, 10.0, 121)),  # -50%
        "000005.SZ": _frame(np.linspace(10.0, 50.0, 60)),  # 历史不足 121 根
    }
    strategy = _strategy(momentum_days=120, top_n=2)
    strategy.bind(_Ctx(frames))
    strategy._refresh_pool(DT, _bars(frames))

    assert strategy._pool == ["000001.SZ", "000002.SZ"]


# ---------------------------------------------------------------- 通道信号
def _channel_frame(last_close: float, last_high: float, last_low: float) -> pd.DataFrame:
    """前 41 根 high/low/close 全为 10，最后一根单独指定。"""

    return _frame(
        [10.0] * 41 + [last_close],
        [10.0] * 41 + [last_high],
        [10.0] * 41 + [last_low],
    )


def test_entry_requires_breakout_of_prior_high() -> None:
    """收盘价必须突破前 40 日最高价（不含当日）才买入。"""

    # 当日最高价 30 远高于前 40 日最高价 10：只要买入即说明当日 high 未参与比较
    _, ctx = _run({"000001.SZ": _channel_frame(11.0, 30.0, 10.0)}, entry_days=40, top_n=5)
    assert [symbol for symbol, _ in ctx.bought] == ["000001.SZ"]
    assert ctx.bought[0][1] > 0

    # 收盘价等于前 40 日最高价（未突破）不买
    _, flat = _run({"000001.SZ": _channel_frame(10.0, 30.0, 10.0)}, entry_days=40, top_n=5)
    assert flat.bought == []


def test_exit_requires_breakdown_of_prior_low() -> None:
    """收盘价跌破前 40 日最低价（不含当日）才卖出，且优先于买入。"""

    frames = {"000001.SZ": _channel_frame(9.0, 10.0, 1.0)}
    positions = {"000001.SZ": _position(100)}
    _, ctx = _run(frames, positions, exit_days=40, entry_days=40, top_n=5)
    # 当日最低价 1 远低于前 40 日最低价 10：触发卖出即说明当日 low 未参与比较
    assert ctx.sold == [("000001.SZ", 100)]

    # 收盘价等于前 40 日最低价（未跌破）不卖
    _, held = _run(
        {"000001.SZ": _channel_frame(10.0, 10.0, 1.0)},
        positions,
        exit_days=40,
        entry_days=40,
        top_n=5,
    )
    assert held.sold == []


def test_position_outside_pool_is_not_forced_out() -> None:
    """调出观察池的持仓不强制卖出；只有跌破通道才离场。"""

    frames = {
        "000001.SZ": _frame([10.0] * 7),  # 动量 0，被挤出观察池
        "000002.SZ": _frame([10.0] * 6 + [12.0]),  # 动量 +20%，独占观察池
    }
    positions = {"000001.SZ": _position(100)}
    strategy, ctx = _run(
        frames,
        positions,
        momentum_days=5,
        entry_days=3,
        exit_days=3,
        top_n=1,
        rebalance_days=1,
    )

    assert strategy._pool == ["000002.SZ"]
    assert ctx.sold == []  # 老持仓未跌破前 3 日最低价，不卖
    assert [symbol for symbol, _ in ctx.bought] == ["000002.SZ"]

    # 同一只老持仓跌破通道后才卖出
    frames["000001.SZ"] = _frame([10.0] * 6 + [9.0])
    _, dropped = _run(
        frames,
        positions,
        momentum_days=5,
        entry_days=3,
        exit_days=3,
        top_n=1,
        rebalance_days=1,
    )
    assert dropped.sold == [("000001.SZ", 100)]


def test_market_filter_blocks_entry() -> None:
    """指数跌破均线时只出不进：已有持仓照常按通道离场，新仓不开。"""

    frames = {
        "000001.SZ": _channel_frame(11.0, 30.0, 10.0),
        "000300.SH": _frame([10.0] * 4 + [8.0]),
    }
    _, ctx = _run(frames, use_market_filter="true", ma_days=5, entry_days=40, top_n=5)
    assert ctx.bought == []


# ---------------------------------------------------------------- 行业宽度择时
def test_industry_filter_off_skips_breadth(monkeypatch) -> None:
    """默认关闭：不调用行业宽度函数，也不影响买入。"""

    calls: list[tuple] = []
    monkeypatch.setattr(
        "quant_trader.strategy.momentum_breakout.industry_breadth",
        lambda *args: calls.append(args),
    )

    frames = {"000001.SZ": _channel_frame(11.0, 30.0, 10.0)}
    _, ctx = _run(frames, entry_days=40, top_n=5, industry_dir="no_such_dir")

    assert calls == []
    assert [symbol for symbol, _ in ctx.bought] == ["000001.SZ"]


def test_industry_filter_below_threshold_blocks_entry(monkeypatch) -> None:
    """开启且宽度不达标时不买入；达标或数据缺失的边界同样按预期处理。"""

    breadth = {"value": 0.2}
    monkeypatch.setattr(
        "quant_trader.strategy.momentum_breakout.industry_breadth",
        lambda directory, days, dt: breadth["value"],
    )
    frames = {"000001.SZ": _channel_frame(11.0, 30.0, 10.0)}
    params = {
        "entry_days": 40,
        "top_n": 5,
        "industry_filter": "true",
        "industry_breadth_min": 0.4,
    }

    _, ctx = _run(frames, **params)
    assert ctx.bought == []

    # 恰好等于阈值即放行
    breadth["value"] = 0.4
    _, passed = _run(frames, **params)
    assert [symbol for symbol, _ in passed.bought] == ["000001.SZ"]

    # 宽度数据缺失时保守不开仓
    breadth["value"] = None
    _, missing = _run(frames, **params)
    assert missing.bought == []


# ---------------------------------------------------------------- 下单去重
def test_no_duplicate_order_for_held_or_pending_symbol() -> None:
    """同一只已持有或已在途时不重复下单；额度受 max_positions 限制。"""

    frames = {
        "000001.SZ": _channel_frame(11.0, 30.0, 10.0),
        "000002.SZ": _channel_frame(11.0, 30.0, 10.0),
    }
    positions = {"000001.SZ": _position(100)}
    _, ctx = _run(
        frames,
        positions,
        entry_days=40,
        top_n=5,
        max_positions=2,
    )
    # 000001 已持有 → 不再买；000002 占满第二个仓位
    assert [symbol for symbol, _ in ctx.bought] == ["000002.SZ"]

    # 仓位已满时不再开新仓
    full = {"000001.SZ": _position(100), "000002.SZ": _position(100)}
    _, capped = _run(frames, full, entry_days=40, top_n=5, max_positions=2)
    assert capped.bought == []


def test_rebalance_only_refreshes_pool_on_interval() -> None:
    """观察池按 rebalance_days 重建，非调仓日沿用上一次的池子。"""

    frames = {"000001.SZ": _channel_frame(10.0, 30.0, 10.0)}
    strategy = _strategy(rebalance_days=3, top_n=5, entry_days=40)
    ctx = _Ctx(frames)
    strategy.bind(ctx)

    for _ in range(2):
        strategy.on_bar(DT, _bars(frames))
    assert strategy._pool == []  # 未到调仓日

    strategy.on_bar(DT, _bars(frames))
    assert strategy._pool == ["000001.SZ"]
