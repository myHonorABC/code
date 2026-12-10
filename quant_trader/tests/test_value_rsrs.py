"""价值选股 + RSRS 策略测试。"""

from __future__ import annotations

import numpy as np
import pytest

from quant_trader.strategy import get_strategy
from quant_trader.strategy.value_rsrs import adaptive_thresholds, rsrs_beta_r2


def test_rsrs_beta_r2_linear() -> None:
    lows = np.linspace(10.0, 20.0, 18)
    highs = 2.0 * lows + 3.0
    result = rsrs_beta_r2(highs, lows)
    assert result is not None
    beta, r2 = result
    assert beta == pytest.approx(2.0)
    assert r2 == pytest.approx(1.0)


def test_rsrs_beta_r2_rejects_invalid() -> None:
    assert rsrs_beta_r2(np.array([1.0, 2.0]), np.array([1.0, 2.0])) is None
    lows = np.full(18, 10.0)
    assert rsrs_beta_r2(np.ones(18), lows) is None


def test_value_rsrs_registered() -> None:
    strategy = get_strategy("value_rsrs", {})
    assert strategy.name == "value_rsrs"


def test_adaptive_thresholds_quantiles_and_clamp() -> None:
    history = list(range(-10, 11))
    buy, sell = adaptive_thresholds(history, 0.75, 0.25, 0.2, 5.0)
    assert buy == pytest.approx(5.0)
    assert sell == pytest.approx(-5.0)


def test_adaptive_thresholds_min_abs() -> None:
    buy, sell = adaptive_thresholds([0.01, -0.01, 0.0], 0.75, 0.25, 0.2, 5.0)
    assert buy == pytest.approx(0.2)
    assert sell == pytest.approx(-0.2)
