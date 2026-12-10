"""策略说明文档覆盖测试。"""

from quant_trader.strategy import get_strategy  # noqa: F401  触发内置策略注册
from quant_trader.strategy.base import _REGISTRY
from quant_trader.web.strategy_docs import STRATEGY_DOCS, build_strategy_docs


def test_all_registered_strategies_documented() -> None:
    documented = {item["name"] for item in STRATEGY_DOCS}
    assert set(_REGISTRY) <= documented


def test_docs_have_required_fields() -> None:
    for item in STRATEGY_DOCS:
        assert item["summary"].strip()
        assert item["logic"]
        assert item["caveats"]
        assert item["configs"]


def test_build_strategy_docs_merges_meta() -> None:
    meta = [{"name": item["name"], "label": "L", "description": "D", "params": []} for item in STRATEGY_DOCS]
    result = build_strategy_docs(meta)
    assert result["general"]["items"]
    assert len(result["strategies"]) == len(STRATEGY_DOCS)
    assert result["strategies"][0]["label"] == "L"
