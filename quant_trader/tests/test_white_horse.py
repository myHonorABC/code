"""白马攻防策略的单元测试（不依赖网络）。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from quant_trader.data.fundamentals import FundamentalStore, bare_code
import quant_trader.data.fundamentals_fetch as ff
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


def test_fundamental_store_filters_by_index(tmp_path) -> None:
    _snapshot(tmp_path / "fundamentals_000300_2023-05-15.csv", "000001.SZ", 1.2, 8.0)
    _snapshot(tmp_path / "fundamentals_000905_2023-05-15.csv", "000002.SZ", 2.0, 9.0)
    # 旧文件没有指数代码，兼容为 000300
    _snapshot(tmp_path / "fundamentals_2023-08-14.csv", "000003.SZ", 3.0, 7.0)

    hs300 = FundamentalStore(tmp_path, index_code="000300")
    assert hs300.dates == [date(2023, 5, 15), date(2023, 8, 14)]
    assert list(hs300.latest(date(2023, 6, 1)).index) == ["000001"]
    assert list(hs300.latest(date(2023, 9, 1)).index) == ["000003"]

    csi500 = FundamentalStore(tmp_path, index_code="000905")
    assert csi500.dates == [date(2023, 5, 15)]
    assert list(csi500.latest(date(2023, 9, 1)).index) == ["000002"]


def _fake_akshare(calls: list[str]):
    class FakeAkshare:
        def index_stock_cons_csindex(self, symbol):
            return pd.DataFrame({"成分券代码": ["000001"]})

        def stock_zh_valuation_baidu(self, symbol, indicator, period):
            return pd.DataFrame(
                {"date": ["2024-05-10", "2024-05-16"], "value": [1.0, 1.1]}
            )

        def stock_yjbb_em(self, date):
            calls.append(str(date))
            return pd.DataFrame(
                [
                    {
                        "股票代码": "000001",
                        "净利润-净利润": 1e8,
                        "净利润-同比增长": 15.0,
                        "营业总收入-同比增长": 12.0,
                        "净资产收益率": 8.0,
                        "每股收益": 1.0,
                        "每股经营现金流量": 1.2,
                    }
                ]
            )

    return FakeAkshare()


def test_fetch_all_separates_index_and_skips_existing(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(ff, "_import_akshare", lambda: _fake_akshare(calls))
    out_dir = tmp_path / "fund"
    universe_file = tmp_path / "hs300_universe.txt"
    kwargs = {
        "out_dir": out_dir,
        "universe_file": universe_file,
        "quarters": 1,
        "end": date(2024, 3, 31),
        "index_code": "000905",
    }

    first = ff.fetch_all(**kwargs)
    path = out_dir / "fundamentals_000905_2024-05-15.csv"
    assert path.exists()
    assert first["codes"] == 1
    assert first["snapshots"][0]["file"] == path.name
    assert calls == ["20240331"]
    # 非 000300 指数不覆盖 hs300 列表
    assert not universe_file.exists()
    assert (tmp_path / "universe_000905.txt").exists()

    content = path.read_text(encoding="utf-8-sig")

    def fail_import():
        raise AssertionError("已存在的快照不应再次导入 akshare")

    monkeypatch.setattr(ff, "_import_akshare", fail_import)
    second = ff.fetch_all(**kwargs)
    assert second["skipped"] == 1
    assert second["snapshots"] == []
    assert path.read_text(encoding="utf-8-sig") == content


def test_fetch_all_treats_legacy_as_existing_for_000300(tmp_path, monkeypatch) -> None:
    out_dir = tmp_path / "fund"
    out_dir.mkdir()
    legacy = out_dir / "fundamentals_2024-05-15.csv"
    legacy.write_text("code\n", encoding="utf-8-sig")

    def fail_import():
        raise AssertionError("旧版 000300 快照已存在，不应再次导入 akshare")

    monkeypatch.setattr(ff, "_import_akshare", fail_import)
    result = ff.fetch_all(
        out_dir=out_dir,
        universe_file=tmp_path / "universe.txt",
        quarters=1,
        end=date(2024, 3, 31),
        index_code="000300",
    )
    assert result["skipped"] == 1
    assert result["snapshots"] == []
    assert legacy.exists()
