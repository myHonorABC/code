"""多数投票共识信号的时点语义：信号日必须是支持率首次过半的那一天。"""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd

from quant_trader.data.models import OrderSide, OrderStatus, Trade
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


def _metric_phase(values: list[float], sell_prices: list[float]) -> SimpleNamespace:
    trades: list[Trade] = []
    for idx, price in enumerate([10.0] * len(sell_prices)):
        trades.append(
            Trade(
                trade_id=f"b{idx}", order_id=f"b{idx}", symbol="000001.SZ",
                side=OrderSide.BUY, quantity=100, price=price,
                commission=0.0, tax=0.0,
                datetime=datetime.combine(DAYS[0], datetime.min.time()),
            )
        )
    for idx, price in enumerate(sell_prices):
        trades.append(
            Trade(
                trade_id=f"s{idx}", order_id=f"s{idx}", symbol="000001.SZ",
                side=OrderSide.SELL, quantity=100, price=price,
                commission=0.0, tax=0.0,
                datetime=datetime.combine(DAYS[0], datetime.min.time()),
            )
        )
    return SimpleNamespace(
        equity_curve=pd.Series(
            values, index=pd.to_datetime(DAYS[: len(values)]), name="equity"
        ),
        trades=trades,
    )


def test_performance_weights_follow_metrics_and_ignore_future() -> None:
    service = _service()
    phases = [
        _metric_phase([1.0, 1.04, 1.03, 1.07], [11.0]),
        _metric_phase([1.0, 1.02, 1.01, 1.03], [11.0, 9.0]),
        _metric_phase([1.0, 0.99, 1.0, 0.98], [9.0]),
    ]
    weights = service._performance_vote_weights(
        phases, min_history=2, min_closed=1
    )
    assert list(weights.iloc[0]) == [1 / 3, 1 / 3, 1 / 3]
    ranked = weights.loc[pd.Timestamp(DAYS[3])]
    assert ranked[0] > ranked[1] > ranked[2]
    assert abs(sum(ranked) - 1.0) < 1e-12

    before = weights.loc[pd.Timestamp(DAYS[2])].copy()
    # 修改最后一天的未来净值，不得影响此前日期的权重。
    phases[0].equity_curve.iloc[-1] = 100.0
    phases[2].equity_curve.iloc[-1] = 0.01
    changed = service._performance_vote_weights(
        phases, min_history=2, min_closed=1
    )
    pd.testing.assert_series_equal(
        before, changed.loc[pd.Timestamp(DAYS[2])]
    )


def test_consensus_signals_use_dynamic_phase_weights() -> None:
    service = _service()
    phases = [
        _phase([(DAYS[0], "000001.SZ", OrderSide.BUY, 100)]),
        _phase([(DAYS[1], "000001.SZ", OrderSide.BUY, 200)]),
    ]
    static = service._consensus_signals(phases, threshold=0.5, window_days=5)
    assert list(static) == [DAYS[1]]

    weights = pd.DataFrame(
        {0: 0.8, 1: 0.2}, index=pd.to_datetime(DAYS), dtype="float64"
    )
    weighted = service._consensus_signals(
        phases, threshold=0.5, window_days=5, phase_weights=weights
    )
    # 高权重相位单独一票即可超过 50%，信号日期早于等权投票。
    assert list(weighted) == [DAYS[0]]
    assert weighted[DAYS[0]] == [("000001.SZ", "buy", 200)]


def test_smooth_weights_and_signals_ignore_future_changes() -> None:
    """核心无前视测试：截止日之后的净值怎么改，历史权重和信号都不能变。"""

    service = _service()
    days = pd.bdate_range("2020-01-01", periods=280)
    return_rows = [
        [-0.0005 if i % 4 == 0 else 0.002 for i in range(279)],
        [-0.0004 if i % 4 == 0 else 0.0008 for i in range(279)],
        [0.0002 if i % 3 == 0 else -0.001 for i in range(279)],
    ]
    signal_day = days[260]
    phases = []
    for returns in return_rows:
        values = [1.0]
        for value in returns:
            values.append(values[-1] * (1.0 + value))
        phases.append(
            SimpleNamespace(
                equity_curve=pd.Series(values, index=days, name="equity"),
                orders=[
                    SimpleNamespace(
                        status=OrderStatus.PENDING,
                        created_at=datetime.combine(
                            signal_day.date(), datetime.min.time()
                        ),
                        symbol="000001.SZ",
                        side=OrderSide.BUY,
                        quantity=100,
                    )
                ],
                trades=[],
            )
        )

    weights = service._smooth_performance_vote_weights(phases)
    # 前 252 日等权；首次调权后仍保持高夏普/卡玛相位权重更高。
    assert (weights.iloc[:253] - 1 / 3).abs().max().max() < 1e-12
    current = weights.loc[signal_day]
    assert current[0] > current[1] > current[2]
    changes = weights.diff().abs().max(axis=1)
    nonzero = changes[changes > 1e-12]
    assert nonzero.iloc[0] < 0.01  # EMA 平滑，不允许一天跳到目标权重

    before_weights = weights.loc[:signal_day].copy()
    before_signals = service._consensus_signals(
        phases, threshold=0.5, window_days=5, phase_weights=weights
    )
    assert before_signals

    # 极端修改截止日之后的净值；历史权重和投票信号必须逐值不变。
    for idx, phase in enumerate(phases):
        future = phase.equity_curve.index > signal_day
        multiplier = 50.0 if idx == 0 else 0.01
        phase.equity_curve.loc[future] *= multiplier
    changed_weights = service._smooth_performance_vote_weights(phases)
    pd.testing.assert_frame_equal(
        before_weights, changed_weights.loc[:signal_day]
    )
    changed_signals = service._consensus_signals(
        phases, threshold=0.5, window_days=5, phase_weights=changed_weights
    )
    assert changed_signals == before_signals
