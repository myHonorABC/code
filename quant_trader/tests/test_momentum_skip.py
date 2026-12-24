"""动量策略：``momentum_skip`` 口径（跳过最近若干交易日的 12-1 动量）。"""

from __future__ import annotations

import pandas as pd
import pytest

from quant_trader.strategy.builtin import MomentumStrategy


class _FakeCtx:
    """只提供 ``history`` 的最小上下文；``change`` 被调用即说明走错了快路径。"""

    def __init__(self, closes: list[float]) -> None:
        self.closes = closes

    def history(self, symbol: str, count: int) -> pd.DataFrame:
        frame = pd.DataFrame({"close": self.closes})
        return frame.tail(count).reset_index(drop=True)

    def change(self, symbol: str, days: int) -> float:
        raise AssertionError("momentum_skip > 0 时不应使用 change 快路径")


class _LatestCtx(_FakeCtx):
    """``skip=0`` 时策略走 change 快路径，这里按最新收盘价给出 20 日收益。"""

    def change(self, symbol: str, days: int) -> float:
        return self.closes[-1] / self.closes[-1 - days] - 1.0


def _closes() -> list[float]:
    # 41 根：第 0 根 100 → 第 20 根 120（前段上涨 20%）→ 第 40 根 90（最近一个月大跌）
    values = [100.0] * 21
    values[20] = 120.0
    values.extend([90.0] * 20)
    return values


def test_momentum_skip_ignores_recent_month() -> None:
    strategy = MomentumStrategy({"lookback": 20, "momentum_skip": 20})
    strategy.bind(_FakeCtx(_closes()))  # type: ignore[arg-type]
    # 跳过最近 20 日：120/100-1=+20%，不受最后一个月跌到 90 的影响
    assert strategy._momentum("000001.SZ") == pytest.approx(0.20)


def test_momentum_without_skip_uses_latest_close() -> None:
    strategy = MomentumStrategy({"lookback": 20, "momentum_skip": 0})
    strategy.bind(_LatestCtx(_closes()))  # type: ignore[arg-type]
    assert strategy._momentum("000001.SZ") == pytest.approx(-0.25)
