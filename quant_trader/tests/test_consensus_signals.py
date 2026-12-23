"""多数投票共识信号的时点语义：信号日必须是支持率首次过半的那一天。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd

from quant_trader.data.models import OrderSide, OrderStatus
from quant_trader.web.service import WebService

DAYS = [date(2020, 1, day) for day in range(1, 25)]


def _phase(orders: list[tuple[date, str, OrderSide, int]]) -> SimpleNamespace:
    curve = pd.DataFrame({"equity": 1.0}, index=pd.to_datetime(DAYS))
    return SimpleNamespace(
        orders=[
            SimpleNamespace(
                status=OrderStatus.PENDING,
                created_at=datetime.combine(day, datetime.min.time()),
                symbol=symbol,
                side=side,
                quantity=quantity,
            )
            for day, symbol, side, quantity in orders
        ],
        equity_curve=curve,
    )


def _service() -> WebService:
    # 该方法不依赖实例状态，绕过 __init__ 的目录扫描
    return WebService.__new__(WebService)


def test_signal_day_is_first_majority_day() -> None:
    service = _service()
    phases = [
        _phase([(DAYS[0], "000001.SZ", OrderSide.BUY, 100)]),
        _phase([(DAYS[1], "000001.SZ", OrderSide.BUY, 200)]),
        _phase([(DAYS[2], "000001.SZ", OrderSide.BUY, 300)]),
        _phase([]),
    ]
    signals = service._consensus_signals(phases, threshold=0.5, window_days=5)
    # 第 3 票才第一次过半，信号日必须是 DAYS[2]，不能提前到 DAYS[0]
    assert list(signals) == [DAYS[2]]
    symbol, side, quantity = signals[DAYS[2]][0]
    assert (symbol, side, quantity) == ("000001.SZ", "buy", 200)


def test_no_signal_when_support_not_majority() -> None:
    service = _service()
    phases = [
        _phase([(DAYS[0], "000001.SZ", OrderSide.BUY, 100)]),
        _phase([(DAYS[1], "000001.SZ", OrderSide.BUY, 100)]),
        _phase([]),
        _phase([]),
    ]
    assert service._consensus_signals(phases, threshold=0.5, window_days=5) == {}


def test_votes_outside_window_do_not_count() -> None:
    service = _service()
    phases = [
        _phase([(DAYS[0], "000001.SZ", OrderSide.BUY, 100)]),
        _phase([(DAYS[1], "000001.SZ", OrderSide.BUY, 100)]),
        _phase([(DAYS[20], "000001.SZ", OrderSide.BUY, 100)]),
        _phase([]),
    ]
    # 第 3 票落在 5 日窗口之外，窗口内只有 2/4 支持，不应产生信号
    assert service._consensus_signals(phases, threshold=0.5, window_days=5) == {}
