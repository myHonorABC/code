"""白马攻防策略的单元测试（不依赖网络）。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
from quant_trader.strategy.white_horse import weighted_momentum


def test_weighted_momentum_exponential_trend() -> None:
    closes = np.exp(np.linspace(0.0, 0.6, 25))
    result = weighted_momentum(closes)
    assert result is not None
    ann_ret, r_sq, score = result
    assert r_sq > 0.999
    assert ann_ret > 0
    assert abs(score - ann_ret * r_sq) < 1e-9


def test_weighted_momentum_flat_series() -> None:
    result = weighted_momentum(np.full(25, 10.0))
    assert result is not None
    ann_ret, r_sq, _ = result
    assert abs(ann_ret) < 1e-9
    assert r_sq == 0.0


def test_weighted_momentum_rejects_invalid_input() -> None:
    assert weighted_momentum(np.array([1.0, 2.0, 3.0])) is None
    bad = np.full(25, 10.0)
    bad[-1] = 0.0
    assert weighted_momentum(bad) is None


def _snapshot(path, code: str, pb: float, roa: float) -> None:
    pd.DataFrame(
        [
            {
                "code": code,
                "pb_ratio": pb,
                "roa": roa,
                "inc_return": 12.0,
                "profit_yoy": 15.0,
                "cash_flow_ratio": 1.2,
                "net_profit": 1e8,
            }
        ]
    ).to_csv(path, index=False, encoding="utf-8-sig")


def test_fundamental_store_uses_latest_snapshot(tmp_path) -> None:
    _snapshot(tmp_path / "fundamentals_2023-05-15.csv", "000001.SZ", 1.2, 8.0)
    _snapshot(tmp_path / "fundamentals_2023-11-14.csv", "000001.SZ", 0.9, 9.0)

    store = FundamentalStore(tmp_path)
    assert store.dates == [date(2023, 5, 15), date(2023, 11, 14)]

    early = store.latest(date(2023, 4, 1))
    assert early.empty

    mid = store.latest(date(2023, 8, 1))
    assert list(mid.index) == ["000001"]
    assert mid.loc["000001", "pb_ratio"] == 1.2

    later = store.latest(date(2023, 12, 1))
    assert later.loc["000001", "pb_ratio"] == 0.9


def test_bare_code_normalization() -> None:
    assert bare_code("000001.SZ") == "000001"
    assert bare_code("600000") == "600000"
    assert bare_code(" 300750.SZ ") == "300750"
