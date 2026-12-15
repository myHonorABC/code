"""利弗莫尔策略注册与参数解析测试。"""

from quant_trader.strategy import get_strategy  # noqa: F401  触发内置策略注册


def test_livermore_registered() -> None:
    strategy = get_strategy("livermore", {})
    assert strategy.name == "livermore"


def test_livermore_defaults() -> None:
    strategy = get_strategy("livermore", {})
    assert strategy.entry_days == 55
    assert strategy.exit_days == 20
    assert strategy.trend_ma == 200
    assert strategy.stop_loss_pct == 0.10
    assert strategy.add_profit_pct == 0.05
    assert strategy.initial_weight == 0.5
    assert strategy.max_positions == 10
    assert strategy.use_market_filter is True


def test_livermore_params() -> None:
    strategy = get_strategy(
        "livermore",
        {
            "index_symbol": "399673.SZ",
            "entry_days": 20,
            "exit_days": 10,
            "trend_ma": 120,
            "stop_loss_pct": 0.08,
            "add_profit_pct": 0.03,
            "initial_weight": 0.6,
            "max_positions": 6,
            "weight": 0.8,
            "use_market_filter": "false",
        },
    )
    assert strategy.index_symbol == "399673.SZ"
    assert strategy.entry_days == 20
    assert strategy.exit_days == 10
    assert strategy.trend_ma == 120
    assert strategy.stop_loss_pct == 0.08
    assert strategy.add_profit_pct == 0.03
    assert strategy.initial_weight == 0.6
    assert strategy.max_positions == 6
    assert strategy.weight == 0.8
    assert strategy.use_market_filter is False


def test_livermore_initial_weight_clamped() -> None:
    strategy = get_strategy("livermore", {"initial_weight": 1.5})
    assert strategy.initial_weight == 1.0
    strategy = get_strategy("livermore", {"initial_weight": 0.01})
    assert strategy.initial_weight == 0.1
