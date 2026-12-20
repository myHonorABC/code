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


def _record(
    code: str, report_end: str, announce_date: str, pb: float, roa: float
) -> dict:
    return {
        "code": code,
        "report_end": report_end,
        "announce_date": announce_date,
        "pb_ratio": pb,
        "roa": roa,
        "inc_return": 12.0,
        "profit_yoy": 15.0,
        "cash_flow_ratio": 1.2,
        "net_profit": 1e8,
    }


def _write_pit(directory, rows: list[dict]) -> None:
    """按报告期拆分写入，模拟实际的按期文件存储。"""

    frame = pd.DataFrame(rows)
    for report_end, group in frame.groupby("report_end"):
        group.to_csv(
            directory / f"fundamentals_{report_end}.csv", index=False, encoding="utf-8-sig"
        )


def test_fundamental_store_uses_per_stock_announcement_date(tmp_path) -> None:
    _write_pit(
        tmp_path,
        [
            _record("000001.SZ", "2022-12-31", "2023-04-20", 1.2, 8.0),
            _record("000001", "2023-03-31", "2023-04-28", 0.9, 9.0),
            _record("000002", "2023-03-31", "2023-05-10", 2.0, 7.0),
        ],
    )

    store = FundamentalStore(tmp_path)
    assert store.dates == [date(2023, 4, 20), date(2023, 4, 28), date(2023, 5, 10)]
    assert store.latest(date(2023, 4, 19)).empty
    # 公告当日不可用，次日才生效
    assert store.latest(date(2023, 4, 20)).empty

    first = store.latest(date(2023, 4, 21))
    assert list(first.index) == ["000001"]
    assert first.loc["000001", "pb_ratio"] == 1.2
    assert store.latest(date(2023, 4, 28)).loc["000001", "pb_ratio"] == 1.2

    second = store.latest(date(2023, 4, 29))
    assert second.loc["000001", "pb_ratio"] == 0.9
    assert "000002" not in second.index
    both = store.latest(date(2023, 5, 11))
    assert set(both.index) == {"000001", "000002"}


def test_fundamental_store_does_not_regress_to_older_report(tmp_path) -> None:
    # 年报晚于一季报披露时，也不能覆盖已可见的更新报告期
    _write_pit(
        tmp_path,
        [
            _record("000001", "2023-03-31", "2023-04-20", 0.9, 9.0),
            _record("000001", "2022-12-31", "2023-04-25", 1.2, 8.0),
        ],
    )
    store = FundamentalStore(tmp_path)
    latest = store.latest(date(2023, 4, 26))
    assert latest.loc["000001", "pb_ratio"] == 0.9


def test_fundamental_store_rewinds_and_reuses_cache(tmp_path) -> None:
    _write_pit(
        tmp_path,
        [
            _record("000001", "2022-12-31", "2023-04-20", 1.2, 8.0),
            _record("000001", "2023-03-31", "2023-05-10", 0.9, 9.0),
        ],
    )
    store = FundamentalStore(tmp_path)
    first = store.latest(date(2023, 4, 21))
    assert store.latest(date(2023, 4, 22)) is first
    second = store.latest(date(2023, 5, 11))
    assert second is not first
    assert second.loc["000001", "pb_ratio"] == 0.9
    # 日期回退时重建游标，结果不依赖此前的调用顺序
    rewound = store.latest(date(2023, 4, 21))
    assert rewound.loc["000001", "pb_ratio"] == 1.2


def test_bare_code_normalization() -> None:
    assert bare_code("000001.SZ") == "000001"
    assert bare_code("600000") == "600000"
    assert bare_code(" 300750.SZ ") == "300750"


def test_fundamental_store_reads_shared_period_files(tmp_path) -> None:
    _write_pit(
        tmp_path,
        [_record("000001.SZ", "2023-03-31", "2023-04-20", 1.2, 8.0)],
    )
    store = FundamentalStore(tmp_path, index_code="000905")
    assert list(store.latest(date(2023, 4, 21)).index) == ["000001"]


def _raw_report(codes=("000001", "000002")) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "股票代码": code,
                "净利润-净利润": 1e8,
                "净利润-同比增长": 15.0,
                "营业总收入-同比增长": 12.0,
                "净资产收益率": 8.0,
                "每股收益": 1.0,
                "每股经营现金流量": 1.2,
            }
            for code in codes
        ]
    )


def test_call_with_retries_succeeds_after_failure(monkeypatch) -> None:
    monkeypatch.setattr(ff.time, "sleep", lambda _: None)
    calls: list[int] = []

    def func():
        calls.append(1)
        if len(calls) < 2:
            raise RuntimeError("transient")
        return "ok"

    assert ff._call_with_retries(func, retries=3) == "ok"
    assert len(calls) == 2


def test_disclosure_period_and_legal_deadlines() -> None:
    assert ff.disclosure_period(date(2024, 3, 31)) == "2024一季"
    assert ff.disclosure_period(date(2024, 6, 30)) == "2024半年报"
    assert ff.disclosure_period(date(2024, 9, 30)) == "2024三季"
    assert ff.disclosure_period(date(2024, 12, 31)) == "2024年报"
    assert ff.legal_disclosure_deadline(date(2024, 3, 31)) == date(2024, 4, 30)
    assert ff.legal_disclosure_deadline(date(2024, 6, 30)) == date(2024, 8, 31)
    assert ff.legal_disclosure_deadline(date(2024, 9, 30)) == date(2024, 10, 31)
    assert ff.legal_disclosure_deadline(date(2024, 12, 31)) == date(2025, 4, 30)


def test_normalize_report_uses_actual_disclosure_and_fallback() -> None:
    disclosures = pd.DataFrame({"股票代码": ["000001"], "实际披露": ["2024-04-20"]})
    pb = pd.Series(
        [1.0, 1.1, 1.2],
        index=pd.to_datetime(["2024-04-19", "2024-04-20", "2024-04-30"]),
    )
    result = ff.normalize_report(
        _raw_report(), disclosures, {"000001": pb, "000002": pb}, date(2024, 3, 31)
    ).set_index("code")
    assert result.loc["000001", "announce_date"] == "2024-04-20"
    assert result.loc["000001", "pb_ratio"] == 1.1
    # 000002 未披露，保守回退到一季报法定截止日
    assert result.loc["000002", "announce_date"] == "2024-04-30"
    assert result.loc["000002", "pb_ratio"] == 1.2


def test_normalize_report_falls_back_to_report_announce_date() -> None:
    raw = _raw_report()
    raw["最新公告日期"] = ["2024-04-18", "2024-01-01"]
    pb = pd.Series(
        [1.0, 1.1, 1.2],
        index=pd.to_datetime(["2024-01-01", "2024-04-18", "2024-04-30"]),
    )
    result = ff.normalize_report(
        raw, None, {"000001": pb, "000002": pb}, date(2024, 3, 31)
    ).set_index("code")
    # 披露日表缺失时用业绩报表"最新公告日期"补采
    assert result.loc["000001", "announce_date"] == "2024-04-18"
    # 早于报告期结束日的公告日属异常值，丢弃后仍回退法定截止日
    assert result.loc["000002", "announce_date"] == "2024-04-30"


def _fake_akshare(
    calls: list[str],
    pb_calls: list[str] | None = None,
    disclosure_calls: list[str] | None = None,
    report_codes: tuple[str, ...] = ("000001", "000002"),
):
    constituents = {"000300": ["000001"], "000905": ["000002"]}

    class FakeAkshare:
        def index_stock_cons_csindex(self, symbol):
            return pd.DataFrame({"成分券代码": constituents[symbol]})

        def stock_zh_valuation_baidu(self, symbol, indicator, period):
            if pb_calls is not None:
                pb_calls.append(symbol)
            return pd.DataFrame(
                {
                    "date": ["2024-04-19", "2024-04-20", "2024-04-30"],
                    "value": [1.0, 1.1, 1.2],
                }
            )

        def stock_yjbb_em(self, date):
            calls.append(str(date))
            return _raw_report(report_codes)

        def stock_report_disclosure(self, market, period):
            if disclosure_calls is not None:
                disclosure_calls.append(period)
            return pd.DataFrame(
                {
                    "股票代码": ["000001", "000002"],
                    "实际披露": ["2024-04-20", "2024-04-22"],
                }
            )

    return FakeAkshare()


def test_fetch_all_skips_covered_records(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    pb_calls: list[str] = []
    disclosure_calls: list[str] = []
    monkeypatch.setattr(
        ff, "_import_akshare", lambda: _fake_akshare(calls, pb_calls, disclosure_calls)
    )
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
    path = ff.pit_file_path(out_dir, date(2024, 3, 31))
    assert path.exists()
    assert first["codes"] == 1
    assert first["snapshots"][0]["file"] == path.name
    assert calls == ["20240331"]
    assert disclosure_calls == ["2024一季"]
    assert pb_calls == ["000002"]
    df = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
    assert df.loc[0, "code"] == "000002"
    assert df.loc[0, "report_end"] == "2024-03-31"
    assert df.loc[0, "announce_date"] == "2024-04-22"
    assert not universe_file.exists()
    assert (tmp_path / "universe_000905.txt").exists()
    assert (out_dir / "pb_history" / "000002.csv").exists()

    content = path.read_text(encoding="utf-8-sig")

    def fail_import():
        raise AssertionError("记录已覆盖时不应再访问 akshare")

    monkeypatch.setattr(ff, "_import_akshare", fail_import)
    second = ff.fetch_all(**kwargs)
    assert second["skipped"] == 1
    assert second["snapshots"] == []
    assert path.read_text(encoding="utf-8-sig") == content


def test_fetch_all_merges_new_index_into_shared_period_files(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    pb_calls: list[str] = []
    monkeypatch.setattr(ff, "_import_akshare", lambda: _fake_akshare(calls, pb_calls))
    out_dir = tmp_path / "fund"

    ff.fetch_all(
        out_dir=out_dir,
        universe_file=tmp_path / "hs300_universe.txt",
        quarters=1,
        end=date(2024, 3, 31),
        index_code="000300",
    )
    ff.fetch_all(
        out_dir=out_dir,
        universe_file=tmp_path / "universe_000905.txt",
        quarters=1,
        end=date(2024, 3, 31),
        index_code="000905",
    )

    path = ff.pit_file_path(out_dir, date(2024, 3, 31))
    df = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
    assert sorted(df["code"]) == ["000001", "000002"]
    assert not df.duplicated(subset=["code", "report_end"]).any()
    assert pb_calls == ["000001", "000002"]
    assert len(list(out_dir.glob("fundamentals_*.csv"))) == 1


def test_fetch_all_records_attempted_period_without_data(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    # 指数成分股 000002 在该期业绩报表中不存在，属于“确实没有数据”
    monkeypatch.setattr(
        ff,
        "_import_akshare",
        lambda: _fake_akshare(calls, report_codes=("000001",)),
    )
    out_dir = tmp_path / "fund"
    kwargs = {
        "out_dir": out_dir,
        "universe_file": tmp_path / "hs300_universe.txt",
        "quarters": 1,
        "end": date(2024, 3, 31),
        "index_code": "000905",
    }

    first = ff.fetch_all(**kwargs)
    assert first["snapshots"] == []
    assert calls == ["20240331"]
    state = out_dir / ff.ATTEMPT_FILENAME
    assert state.exists()
    assert "2024-03-31" in state.read_text(encoding="utf-8")

    def fail_import():
        raise AssertionError("已尝试过的期次不应重复请求 akshare")

    monkeypatch.setattr(ff, "_import_akshare", fail_import)
    second = ff.fetch_all(**kwargs)
    assert second["snapshots"] == []
    assert second["skipped"] == 1


def test_fetch_all_refresh_universe_without_redownload(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    pb_calls: list[str] = []
    monkeypatch.setattr(ff, "_import_akshare", lambda: _fake_akshare(calls, pb_calls))
    out_dir = tmp_path / "fund"
    kwargs = {
        "out_dir": out_dir,
        "universe_file": tmp_path / "hs300_universe.txt",
        "quarters": 1,
        "end": date(2024, 3, 31),
        "index_code": "000300",
    }

    ff.fetch_all(**kwargs)
    assert calls == ["20240331"]

    result = ff.fetch_all(refresh_universe=True, **kwargs)
    assert result["skipped"] == 1
    assert result["snapshots"] == []
    assert calls == ["20240331"]
    assert pb_calls == ["000001"]
