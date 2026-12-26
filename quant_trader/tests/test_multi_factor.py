"""多因子指数增强策略注册、参数解析与横截面打分测试。"""

from __future__ import annotations

from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from quant_trader.data.fundamentals import FundamentalStore
from quant_trader.strategy import get_strategy  # noqa: F401  触发内置策略注册
from quant_trader.strategy.multi_factor import (
    AMPLITUDE_DAYS,
    industry_breadth,
    industry_breadth_series,
)

CODES = ["000001", "000002", "000003", "000004"]


@pytest.fixture(autouse=True)
def _clear_industry_cache():
    """行业宽度按「目录 + 天数」在进程内缓存，用例前后清空以免跨用例串味。"""

    industry_breadth_series.cache_clear()
    yield
    industry_breadth_series.cache_clear()


def _strategy(**params):
    base = {"fundamental_dir": "not_exists_dir"}
    base.update(params)
    return get_strategy("multi_factor", base)


def _fund_frame() -> pd.DataFrame:
    """四只股票的基本面横截面（数值本身不影响本文件要验证的排序性质）。"""

    return pd.DataFrame(
        {
            "pb_ratio": [1.0, 2.0, 3.0, 4.0],
            "roa": [8.0, 6.0, 4.0, 2.0],
            "inc_return": [20.0, 15.0, 10.0, 5.0],
            "profit_yoy": [30.0, 20.0, 10.0, 0.0],
            "cash_flow_ratio": [1.4, 1.2, 1.0, 0.8],
        },
        index=pd.Index(CODES, name="code"),
    )


def _flat_frame(columns: list[str]) -> pd.DataFrame:
    """所有股票取值相同，用于把新增因子之外的打分项压成常数。"""

    return pd.DataFrame(
        {col: [1.0] * len(CODES) for col in columns}, index=pd.Index(CODES, name="code")
    )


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
        },
    )
    assert strategy.num_stocks == 30
    assert strategy.rebalance_days == 10
    assert strategy.momentum_days == 120
    assert strategy.momentum_skip == 20
    assert strategy.vol_days == 40
    assert strategy.w_quality == 0.4
    # 新增因子默认关闭
    assert strategy.w_earnings_accel == 0.0
    assert strategy.w_amplitude == 0.0


def test_multi_factor_new_factor_weights_parsed() -> None:
    strategy = _strategy(w_earnings_accel=0.2, w_amplitude=0.1)
    assert strategy.w_earnings_accel == 0.2
    assert strategy.w_amplitude == 0.1


# ---------------------------------------------------------------- 打分
def test_score_unchanged_when_new_weights_are_zero() -> None:
    """两个新权重为 0 时，即便传入新增列，打分也必须与改动前的公式逐位一致。"""

    strategy = _strategy()
    fund = _fund_frame()
    fund["earnings_accel"] = [12.0, -3.0, 5.0, 0.5]
    price = pd.DataFrame(
        {
            "momentum": [0.20, 0.15, 0.10, 0.05],
            "volatility": [0.010, 0.012, 0.014, 0.016],
            "amplitude": [0.01, 0.03, 0.05, 0.09],
        },
        index=pd.Index(CODES, name="code"),
    )

    def pct(series: pd.Series) -> pd.Series:
        return series.rank(pct=True)

    total = 0.15 + 0.30 + 0.15 + 0.35 + 0.10
    expected = (
        0.15 * (1.0 - pct(fund["pb_ratio"]))
        + 0.30 * 0.5 * (pct(fund["roa"]) + pct(fund["cash_flow_ratio"]))
        + 0.15 * 0.5 * (pct(fund["profit_yoy"]) + pct(fund["inc_return"]))
        + 0.35 * pct(price["momentum"])
        + 0.10 * (1.0 - pct(price["volatility"]))
    ) / total

    pd.testing.assert_series_equal(strategy._score(fund, price), expected, check_exact=True)


def test_amplitude_weight_prefers_low_amplitude() -> None:
    strategy = _strategy(w_amplitude=0.5)
    fund = _flat_frame(["pb_ratio", "roa", "inc_return", "profit_yoy", "cash_flow_ratio"])
    price = pd.DataFrame(
        {
            "momentum": [0.1] * len(CODES),
            "volatility": [0.01] * len(CODES),
            "amplitude": [0.02, 0.04, 0.06, 0.08],
        },
        index=pd.Index(CODES, name="code"),
    )

    scores = strategy._score(fund, price)
    ordered = list(scores.sort_values(ascending=False).index)
    # 振幅越低越好：得分顺序应与振幅升序一致
    assert ordered == CODES


def test_earnings_accel_weight_prefers_higher_accel() -> None:
    strategy = _strategy(w_earnings_accel=0.5)
    fund = _flat_frame(["pb_ratio", "roa", "inc_return", "profit_yoy", "cash_flow_ratio"])
    fund["earnings_accel"] = [-5.0, 0.0, 4.0, 12.0]
    price = pd.DataFrame(
        {"momentum": [0.1] * len(CODES), "volatility": [0.01] * len(CODES)},
        index=pd.Index(CODES, name="code"),
    )

    scores = strategy._score(fund, price)
    ordered = list(scores.sort_values(ascending=False).index)
    # 加速度越高越好：得分顺序应与加速度降序一致
    assert ordered == list(reversed(CODES))


def test_earnings_accel_missing_previous_keeps_stock() -> None:
    """缺上一期的股票该因子按中性处理，不因此报错或整只丢弃。"""

    strategy = _strategy(w_earnings_accel=0.5)
    fund = _flat_frame(["pb_ratio", "roa", "inc_return", "profit_yoy", "cash_flow_ratio"])
    fund["earnings_accel"] = [np.nan, 6.0, 3.0, 1.0]
    price = pd.DataFrame(
        {"momentum": [0.1] * len(CODES), "volatility": [0.01] * len(CODES)},
        index=pd.Index(CODES, name="code"),
    )

    scores = strategy._score(fund, price)
    assert list(scores.index) == CODES
    assert scores.notna().all()
    # 缺失项按中性 0.5 补，不占优势：仍低于加速度最高的股票
    assert scores["000001"] < scores["000002"]


# ---------------------------------------------------------------- 振幅窗口
class _FakeFeed:
    """只实现 ``get_history`` 的最小行情源，供振幅计算读取 high/low/close。"""

    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame

    def get_history(self, symbol: str, dt: datetime, window: int) -> pd.DataFrame:
        return self.frame.iloc[max(len(self.frame) - window, 0) :]


class _FakeCtx:
    """只提供 ``_price_factors`` 用到的接口；``closes`` 返回 None 以走 history 兜底。"""

    def __init__(self, frame: pd.DataFrame) -> None:
        self.feed = _FakeFeed(frame)
        self.current_dt = frame.index[-1]

    def closes(self, symbol: str, window: int):
        return None

    def history(self, symbol: str, window: int) -> pd.DataFrame:
        return self.feed.get_history(symbol, self.current_dt, window)


def _ohlc_frame(bars: int) -> pd.DataFrame:
    index = pd.date_range("2024-01-02", periods=bars, freq="B")
    close = np.linspace(10.0, 12.0, bars)
    return pd.DataFrame(
        {"high": close * 1.02, "low": close * 0.98, "close": close}, index=index
    )


def test_amplitude_skips_stock_when_history_too_short() -> None:
    # 动量/波动只要 6 根，振幅要 20 根；历史不足时返回 None，该股票本期跳过
    strategy = _strategy(w_amplitude=0.5, momentum_days=5, vol_days=5)
    strategy.bind(_FakeCtx(_ohlc_frame(15)))
    assert strategy._price_factors("000001.SZ") is None


def test_amplitude_disabled_keeps_previous_behaviour() -> None:
    # 权重为 0 时不取振幅：历史只有 6 根也能算出动量/波动，行为与改动前一致
    strategy = _strategy(momentum_days=5, vol_days=5)
    strategy.bind(_FakeCtx(_ohlc_frame(6)))
    factors = strategy._price_factors("000001.SZ")
    assert factors is not None
    momentum, volatility, amplitude = factors
    assert amplitude is None
    assert momentum > 0 and volatility >= 0


def test_price_factors_reports_mean_amplitude() -> None:
    strategy = _strategy(w_amplitude=0.5, momentum_days=5, vol_days=5)
    frame = _ohlc_frame(25)
    strategy.bind(_FakeCtx(frame))
    factors = strategy._price_factors("000001.SZ")
    assert factors is not None
    _, _, amplitude = factors
    expected = float(
        ((frame["high"] - frame["low"]) / frame["close"]).iloc[-AMPLITUDE_DAYS:].mean()
    )
    assert amplitude == pytest.approx(expected)


# ---------------------------------------------------------------- 上一期基本面
def _record(code: str, report_end: str, announce_date: str, profit_yoy: float) -> dict:
    return {
        "code": code,
        "report_end": report_end,
        "announce_date": announce_date,
        "pb_ratio": 1.5,
        "roa": 8.0,
        "inc_return": 12.0,
        "profit_yoy": profit_yoy,
        "cash_flow_ratio": 1.2,
        "net_profit": 1e8,
    }


def _write_pit(directory, rows: list[dict]) -> None:
    frame = pd.DataFrame(rows)
    for report_end, group in frame.groupby("report_end"):
        group.to_csv(
            directory / f"fundamentals_{report_end}.csv", index=False, encoding="utf-8-sig"
        )


def _pit_rows() -> list[dict]:
    return [
        _record("000001", "2022-12-31", "2023-04-20", 10.0),
        _record("000001", "2023-03-31", "2023-04-28", 25.0),
    ]


def test_fundamental_store_previous_snapshot(tmp_path) -> None:
    _write_pit(tmp_path, _pit_rows())
    store = FundamentalStore(tmp_path)

    # 只有一期时没有「上一期」
    assert store.previous(date(2023, 4, 21)).empty
    previous = store.previous(date(2023, 4, 29))
    assert previous.loc["000001", "profit_yoy"] == 10.0
    # 与 latest 的当前期配对，可直接做差分
    assert store.latest(date(2023, 4, 29)).loc["000001", "profit_yoy"] == 25.0
    # 日期回退后重建游标，结果不依赖调用顺序
    assert store.previous(date(2023, 4, 21)).empty


def test_earnings_accel_column_uses_previous_report(tmp_path) -> None:
    _write_pit(tmp_path, _pit_rows())
    strategy = _strategy(fundamental_dir=str(tmp_path), w_earnings_accel=0.3)
    fund = pd.DataFrame({"profit_yoy": [25.0]}, index=pd.Index(["000001"], name="code"))

    # 第一期公告后还没有上一期 → NaN
    early = strategy._with_earnings_accel(fund.copy(), date(2023, 4, 21))
    assert np.isnan(early.loc["000001", "earnings_accel"])

    latest = strategy._with_earnings_accel(fund.copy(), date(2023, 5, 4))
    assert latest.loc["000001", "earnings_accel"] == 15.0


# ---------------------------------------------------------------- 行业宽度择时
IND_DATES = pd.date_range("2024-01-02", periods=60, freq="B")


class _MarketCtx:
    """只提供 ``_market_ok`` 用到的接口：``closes`` 直接返回给定的指数收盘序列。"""

    def __init__(self, closes: list[float], dt) -> None:
        self._closes = np.asarray(closes, dtype=float)
        self.current_dt = dt

    def closes(self, symbol: str, window: int):
        return self._closes

    def history(self, symbol: str, window: int) -> pd.DataFrame:
        return pd.DataFrame()


def _industry_series(rising: bool, start: int = 0, periods: int = 60) -> pd.Series:
    """单调上涨 / 下跌的行业指数收盘价；``start`` 后移可模拟中途才有数据的行业。"""

    values = np.linspace(100.0, 160.0 if rising else 60.0, periods)
    return pd.Series(values, index=IND_DATES[start : start + periods])


def _write_industries(directory, frames: dict[str, pd.Series]) -> None:
    """按 {行业代码: 收盘价} 写行业指数 parquet（列结构与真实 data_cache 一致）。"""

    directory.mkdir(parents=True, exist_ok=True)
    for code, close in frames.items():
        values = close.to_numpy(dtype=float)
        pd.DataFrame(
            {
                "datetime": close.index,
                "open": values,
                "high": values,
                "low": values,
                "close": values,
                "volume": 1.0,
                "amount": 1.0,
            }
        ).to_parquet(directory / f"{code}.parquet", index=False)


def _industry_dir(directory, rising: int, falling: int, late: int = 0):
    """构造行业目录：``rising`` 涨 + ``falling`` 跌；``late`` 个行业只在最后 10 天有数据。"""

    frames: dict[str, pd.Series] = {}
    for index in range(rising):
        frames[f"80{index:04d}"] = _industry_series(True)
    for index in range(falling):
        frames[f"81{index:04d}"] = _industry_series(False)
    for index in range(late):
        frames[f"82{index:04d}"] = _industry_series(True, start=50, periods=10)
    _write_industries(directory, frames)
    return directory


def test_industry_filter_off_keeps_ma_behaviour(tmp_path) -> None:
    """默认关闭：_market_ok 只取决于指数均线，与改动前一致。"""

    strategy = _strategy(ma_days=5, industry_dir=str(tmp_path / "unused"))
    assert strategy.industry_filter is False
    assert strategy.industry_days == 20
    assert strategy.industry_breadth_min == 0.5

    dt = IND_DATES[-1]
    strategy.bind(_MarketCtx([10.0, 10.0, 10.0, 10.0, 10.0, 11.0], dt))
    assert strategy._market_ok() is True
    strategy.bind(_MarketCtx([10.0, 10.0, 10.0, 10.0, 10.0, 9.0], dt))
    assert strategy._market_ok() is False


def test_industry_filter_requires_breadth(tmp_path) -> None:
    """开启后须「指数在均线之上 AND breadth 达标」：8/12 通过，2/12 不通过。"""

    dt = IND_DATES[-1]
    above_ma = [10.0, 10.0, 10.0, 10.0, 10.0, 11.0]
    good = _industry_dir(tmp_path / "good", 8, 4)
    assert industry_breadth(str(good), 5, dt.date()) == pytest.approx(8 / 12)
    strategy = _strategy(
        ma_days=5,
        industry_filter="true",
        industry_days=5,
        industry_breadth_min=0.6,
        industry_dir=str(good),
    )
    strategy.bind(_MarketCtx(above_ma, dt))
    assert strategy._market_ok() is True

    bad = _industry_dir(tmp_path / "bad", 2, 10)
    assert industry_breadth(str(bad), 5, dt.date()) == pytest.approx(2 / 12)
    strategy = _strategy(
        ma_days=5,
        industry_filter="true",
        industry_days=5,
        industry_breadth_min=0.6,
        industry_dir=str(bad),
    )
    strategy.bind(_MarketCtx(above_ma, dt))
    assert strategy._market_ok() is False

    # 指数跌破均线时先被均线条件拦下，宽度再好也不放行
    strategy.bind(_MarketCtx([10.0, 10.0, 10.0, 10.0, 10.0, 9.0], dt))
    assert strategy._market_ok() is False


def test_industry_breadth_missing_data_is_conservative(tmp_path) -> None:
    """目录不存在 / 有效行业不足 10 个：返回 False 且不抛异常。"""

    dt = IND_DATES[-1]
    above_ma = [10.0, 10.0, 10.0, 10.0, 10.0, 11.0]

    missing = _strategy(
        ma_days=5, industry_filter="true", industry_dir=str(tmp_path / "no_such_dir")
    )
    missing.bind(_MarketCtx(above_ma, dt))
    assert missing._market_ok() is False
    assert industry_breadth(str(tmp_path / "no_such_dir"), 5, dt.date()) is None

    # 目录里的行业数不足 MIN_INDUSTRY_COUNT（10）时按无数据处理
    few = _industry_dir(tmp_path / "few", 5, 3)
    assert industry_breadth(str(few), 5, dt.date()) is None
    short = _strategy(
        ma_days=5, industry_filter="true", industry_days=5, industry_dir=str(few)
    )
    short.bind(_MarketCtx(above_ma, dt))
    assert short._market_ok() is False

    # 信号日早于全部行情：没有「不晚于该日」的交易日，同样返回 None
    full = _industry_dir(tmp_path / "full", 8, 4)
    assert industry_breadth(str(full), 5, date(2000, 1, 4)) is None


def test_industry_breadth_is_point_in_time(tmp_path) -> None:
    """中途才上市（有数据）的行业不得影响历史日期的 breadth。"""

    base = _industry_dir(tmp_path / "base", 6, 4)
    late = _industry_dir(tmp_path / "late", 6, 4, late=5)
    historical = IND_DATES[20].date()

    assert industry_breadth(str(base), 5, historical) == pytest.approx(0.6)
    # 历史日：后上市行业还没有 ``days`` 日历史，仍按原有 10 个行业统计
    assert industry_breadth(str(late), 5, historical) == pytest.approx(0.6)
    # 最新日：后上市行业已满窗口，宽度被抬高，说明这些数据确实被读进来了
    assert industry_breadth(str(late), 5, IND_DATES[-1].date()) == pytest.approx(11 / 15)
