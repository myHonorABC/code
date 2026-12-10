"""行业动量轮动策略注册与参数解析测试。"""

from quant_trader.strategy import get_strategy  # noqa: F401  触发内置策略注册


def test_industry_rotation_registered() -> None:
    strategy = get_strategy("industry_rotation", {})
    assert strategy.name == "industry_rotation"


def test_industry_rotation_params() -> None:
    strategy = get_strategy(
        "industry_rotation",
        {
            "momentum_days": 60,
            "rebalance_days": 5,
            "top_n": 2,
            "ma_days": 120,
            "symbols": "512010.SH, 512660.SH",
        },
    )
    assert strategy.momentum_days == 60
    assert strategy.rebalance_days == 5
    assert strategy.top_n == 2
    assert strategy.ma_days == 120
    assert strategy.symbols == ["512010.SH", "512660.SH"]
