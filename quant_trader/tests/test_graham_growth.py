"""格雷厄姆成长股公式策略的注册、公式与参数解析测试。"""

import math

import pytest

from quant_trader.strategy import get_strategy  # noqa: F401  触发内置策略注册
from quant_trader.strategy.graham_growth import graham_ratio


def test_graham_growth_registered() -> None:
    strategy = get_strategy("graham_growth", {"fundamental_dir": "not_exists_dir"})
    assert strategy.name == "graham_growth"


def test_graham_ratio_formula() -> None:
    # V/P = ROE × (8.5 + 2g) / PB
    assert math.isclose(graham_ratio(15, 10, 3), 0.15 * 28.5 / 3, rel_tol=1e-12)
    assert math.isclose(graham_ratio(10, 0, 1), 0.85, rel_tol=1e-12)  # 0.10 × 8.5 / 1


def test_graham_ratio_rejects_invalid() -> None:
    assert graham_ratio(0, 10, 3) is None
    assert graham_ratio(-5, 10, 3) is None
    assert graham_ratio(15, 10, 0) is None
    assert graham_ratio(float("nan"), 10, 3) is None
    # g 低到让 (8.5 + 2g) 为负时同样视为无效
    assert graham_ratio(15, -10, 3) is None


def test_graham_growth_params() -> None:
    strategy = get_strategy(
        "graham_growth",
        {
            "fundamental_dir": "not_exists_dir",
            "num_stocks": 15,
            "rebalance_days": 10,
            "growth_cap": 50.0,
            "growth_floor": 5.0,
            "min_roe": 12.0,
            "min_ratio": 1.5,
            "max_pe": 20.0,
            "weight": 0.8,
            "use_market_filter": "true",
        },
    )
    assert strategy.num_stocks == 15
    assert strategy.rebalance_days == 10
    assert strategy.growth_cap == pytest.approx(50.0)
    assert strategy.growth_floor == pytest.approx(5.0)
    assert strategy.min_roe == pytest.approx(12.0)
    assert strategy.min_ratio == pytest.approx(1.5)
    assert strategy.max_pe == pytest.approx(20.0)
    assert strategy.weight == pytest.approx(0.8)
    assert strategy.use_market_filter is True


def test_graham_growth_market_filter_default_on() -> None:
    strategy = get_strategy("graham_growth", {"fundamental_dir": "not_exists_dir"})
    assert strategy.use_market_filter is True
