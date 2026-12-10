"""多因子指数增强策略注册与参数解析测试。"""

from quant_trader.strategy import get_strategy  # noqa: F401  触发内置策略注册


def test_multi_factor_registered() -> None:
    strategy = get_strategy("multi_factor", {"fundamental_dir": "not_exists_dir"})
    assert strategy.name == "multi_factor"


def test_multi_factor_params() -> None:
    strategy = get_strategy(
        "multi_factor",
        {
            "fundamental_dir": "not_exists_dir",
            "num_stocks": 30,
            "rebalance_days": 10,
            "momentum_days": 120,
            "momentum_skip": 20,
            "vol_days": 40,
            "w_value": 0.2,
            "w_quality": 0.4,
            "w_growth": 0.1,
            "w_momentum": 0.2,
            "w_lowvol": 0.1,
            "use_market_filter": "true",
        },
    )
    assert strategy.num_stocks == 30
    assert strategy.rebalance_days == 10
    assert strategy.momentum_days == 120
    assert strategy.momentum_skip == 20
    assert strategy.vol_days == 40
    assert strategy.w_quality == 0.4
    assert strategy.use_market_filter is True
