"""端到端回测测试（使用临时 CSV 数据源）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import quant_trader.engine.engine as engine_module
from quant_trader.analysis.metrics import compute_metrics
from quant_trader.analysis.report import build_next_trade_plan
from quant_trader.config import BacktestConfig
from quant_trader.data.models import AccountSnapshot, Bar, OrderSide
from quant_trader.data.trade_calendar import TradeCalendar
from quant_trader.engine.engine import (
    DYNAMIC_VOL_LEVELS,
    BacktestEngine,
    build_dynamic_vol_schedule,
)
from quant_trader.strategy.base import Strategy
from quant_trader.strategy.consensus import ConsensusVoteStrategy
from quant_trader.strategy.membership import MembershipFilterStrategy


def _write_csv(cache_dir: Path, symbol: str, df: pd.DataFrame) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(cache_dir / f"{symbol}.csv", index=False)


def _config(tmp_path: Path, symbol: str) -> BacktestConfig:
    return BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        initial_capital=1_000_000,
        universe=[symbol],
        strategy="dual_ma",
        strategy_params={"short": 3, "long": 8, "weight": 0.5},
        data={"source": "csv", "cache_dir": str(tmp_path)},
        risk={"max_position_pct": 0.6, "max_drawdown_stop": 0.9},
    )


def test_dynamic_vol_target_config_conflicts(tmp_path: Path) -> None:
    payload = _config(tmp_path, "000001.SZ").model_dump()
    payload.update({"dynamic_vol_target": True, "pool_vol_auto": True})
    with pytest.raises(ValueError, match="不能同时启用"):
        BacktestConfig(**payload)

    payload["pool_vol_auto"] = False
    payload["portfolio_vol_target"] = 0.0
    with pytest.raises(ValueError, match="必须大于 0"):
        BacktestConfig(**payload)

    payload["portfolio_vol_target"] = 0.18
    config = BacktestConfig(**payload)
    assert config.dynamic_vol_target and config.portfolio_vol_target == 0.18


def test_dynamic_vol_target_reuses_unwrapped_consensus_signals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    membership_file = tmp_path / "membership.json"
    membership_file.write_text(
        '{"2022-12-01": ["000001.SZ"]}', encoding="utf-8"
    )
    config = _config(tmp_path, "000001.SZ").model_copy(
        update={
            "dynamic_vol_target": True,
            "portfolio_vol_target": 0.15,
            "membership_file": str(membership_file),
        }
    )
    signals = {date(2023, 1, 3): [("000001.SZ", "buy", 100)]}
    original = ConsensusVoteStrategy(signals)
    engine = BacktestEngine(config, strategy=original)
    assert isinstance(engine.strategy, MembershipFilterStrategy)
    assert engine._source_strategy is original

    created_strategies = []

    class FakeEngine:
        def __init__(self, config, strategy, **kwargs):
            self.config = config
            created_strategies.append(strategy)

        def run(self, **kwargs):
            equity = pd.Series(
                1.0, index=pd.bdate_range("2023-01-02", periods=3), name="equity"
            )
            return SimpleNamespace(config=self.config, equity_curve=equity)

    monkeypatch.setattr(engine_module, "BacktestEngine", FakeEngine)
    result = engine._run_dynamic_vol_target()

    assert len(created_strategies) == len(DYNAMIC_VOL_LEVELS) + 1
    assert all(isinstance(item, ConsensusVoteStrategy) for item in created_strategies)
    assert all(item.signals == signals for item in created_strategies)
    assert result.vol_target_schedule is not None


class _BuyOnLastDay(Strategy):
    """测试策略：只在指定日期买入 100 股，用于验证次日待执行委托。"""

    name = "test_buy_on_last"

    def on_bar(self, dt: datetime, bars: dict) -> None:
        if dt.date() != self.params["last_day"]:
            return
        self.ctx.buy(next(iter(bars)), 100)


class _HistoryProbe(Strategy):
    """测试策略：记录首根 K 线时可用的历史根数。"""

    name = "test_history_probe"

    def on_init(self) -> None:
        self.first_bar_history: dict[str, int] = {}

    def on_bar(self, dt: datetime, bars: dict) -> None:
        if self.first_bar_history:
            return
        for symbol in bars:
            self.first_bar_history[symbol] = len(self.ctx.history(symbol, 50))


class _Idle(Strategy):
    """测试策略：从不下单，用于验证现金计息。"""

    name = "test_idle"

    def on_bar(self, dt: datetime, bars: dict) -> None:
        return None


def test_cash_annual_rate_accrues_on_idle_cash(
    tmp_path: Path, sample_bars: pd.DataFrame, monkeypatch
) -> None:
    """空仓现金按年化收益率计息：10% 年化、全年 242 个交易日应接近 10% 复利。"""

    monkeypatch.setattr(BacktestEngine, "_load_benchmark_series", lambda *args: None)
    symbol = "000001.SZ"
    _write_csv(tmp_path, symbol, sample_bars)
    finals = []
    days = 0
    for rate in (0.0, 0.10):
        cfg = _config(tmp_path, symbol)
        cfg.benchmark = ""
        cfg.benchmarks = []
        cfg.cash_annual_rate = rate
        result = BacktestEngine(cfg, strategy=_Idle()).run()
        days = len(result.snapshots)
        finals.append(float(result.snapshots[-1].total_value))

    assert finals[0] == pytest.approx(1_000_000)
    # 逐日复利：10% 年化在有效交易日上应精确等于 (1+10%)^(天数/242)
    assert finals[1] == pytest.approx(1_000_000 * 1.10 ** (days / 242), rel=1e-9)


def test_backtest_runs_end_to_end(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    symbol = "000001.SZ"
    _write_csv(tmp_path, symbol, sample_bars)

    cfg = _config(tmp_path, symbol)
    engine = BacktestEngine(cfg)
    result = engine.run()

    assert len(result.snapshots) > 0
    equity = result.equity_curve
    assert len(equity) == len(result.snapshots)
    metrics = compute_metrics(equity, result.trades, cfg.initial_capital)
    assert metrics.final_value > 0
    assert -1.0 < metrics.total_return < 10.0


class _ObserveWarmup(Strategy):
    name = "test_observe_warmup"

    def __init__(self):
        super().__init__({})
        self.observations = []

    def on_bar(self, dt: datetime, bars: dict) -> None:
        symbol = self.params["symbol"]
        history = self.ctx.history(symbol, 1000)
        self.observations.append((dt, len(history), self.ctx.ma(symbol, 8)))
        if len(self.observations) == 1:
            self.ctx.buy(symbol, 100)


@pytest.mark.parametrize(
    "warmup_days, explicit_days, expected_days",
    [(0, None, 0), (40, None, 40), (40, 10, 10), (0, 40, 40), (40, 0, 0)],
)
def test_warmup_only_loads_history(
    tmp_path: Path, sample_bars: pd.DataFrame, monkeypatch,
    warmup_days: int, explicit_days: int | None, expected_days: int,
) -> None:
    monkeypatch.setattr(BacktestEngine, "_load_benchmark_series", lambda *args: None)
    symbol = "000001.SZ"
    _write_csv(tmp_path, symbol, sample_bars)
    cfg = _config(tmp_path, symbol)
    cfg.start_date = sample_bars["datetime"].iloc[30].date()
    cfg.end_date = sample_bars["datetime"].iloc[40].date()
    cfg.warmup_days = warmup_days
    cfg.benchmark = ""
    cfg.benchmarks = []
    strategy = _ObserveWarmup()
    strategy.params["symbol"] = symbol
    warm_start = (
        cfg.start_date - timedelta(days=explicit_days)
        if explicit_days is not None else None
    )
    engine = BacktestEngine(cfg, strategy=strategy, warm_start=warm_start)
    steps = []
    result = engine.run(on_step=lambda dt, account, done, total: steps.append((dt, done, total)))

    first_dt, history_size, first_ma = strategy.observations[0]
    data_start = cfg.start_date - timedelta(days=expected_days)
    expected_history = sample_bars.loc[
        (sample_bars["datetime"].dt.date >= data_start)
        & (sample_bars["datetime"].dt.date <= cfg.start_date)
    ]
    assert first_dt.date() == cfg.start_date
    assert history_size == len(expected_history)
    if len(expected_history) >= 8:
        assert first_ma == pytest.approx(expected_history["close"].iloc[-8:].mean())
    else:
        assert first_ma is None
    assert len(strategy.observations) == len(result.snapshots) == len(steps) == 11
    assert steps[0][1:] == (1, 11)
    assert steps[-1][1:] == (11, 11)
    assert result.snapshots[0].datetime.date() == cfg.start_date
    assert result.equity_curve.iloc[0] == 1.0
    assert all(order.created_at.date() >= cfg.start_date for order in result.orders)
    assert len(result.orders) == 1
    assert len(result.trades) == 1
    assert result.trades[0].datetime.date() == sample_bars["datetime"].iloc[31].date()


def test_warmup_config_validation() -> None:
    values = {"start_date": date(2023, 1, 1), "end_date": date(2023, 2, 1)}
    assert BacktestConfig(**values).warmup_days == 400
    assert BacktestConfig(**values, warmup_days=400).model_dump()["warmup_days"] == 400
    with pytest.raises(ValueError):
        BacktestConfig(**values, warmup_days=-1)
    with pytest.raises(ValueError):
        BacktestConfig(**values, warmup_days=1.5)


def test_warmup_adds_history_without_changing_snapshots(
    tmp_path: Path, sample_bars: pd.DataFrame, monkeypatch,
) -> None:
    """预热只补充历史数据，不改变实际交易区间。"""

    monkeypatch.setattr(BacktestEngine, "_load_benchmark_series", lambda *args: None)
    symbol = "000001.SZ"
    _write_csv(tmp_path, symbol, sample_bars)
    start_day = sample_bars["datetime"].iloc[30].date()
    cfg = _config(tmp_path, symbol).model_copy(
        update={
            "start_date": start_day,
            "end_date": sample_bars["datetime"].iloc[-1].date(),
            "benchmark": "",
            "benchmarks": [],
        }
    )

    baseline_probe = _HistoryProbe({})
    baseline = BacktestEngine(
        cfg.model_copy(update={"warmup_days": 0}), strategy=baseline_probe
    ).run()
    warmed_probe = _HistoryProbe({})
    warmed = BacktestEngine(
        cfg.model_copy(update={"warmup_days": 40}), strategy=warmed_probe
    ).run()

    assert baseline_probe.first_bar_history[symbol] == 1
    assert warmed_probe.first_bar_history[symbol] > 8
    assert len(baseline.snapshots) == len(warmed.snapshots)


def test_next_trade_plan_from_pending_orders(
    tmp_path: Path, sample_bars: pd.DataFrame
) -> None:
    symbol = "000001.SZ"
    _write_csv(tmp_path, symbol, sample_bars)
    last_day = sample_bars["datetime"].iloc[-1].date()
    last_close = float(sample_bars["close"].iloc[-1])

    cfg = _config(tmp_path, symbol)
    engine = BacktestEngine(
        cfg, strategy=_BuyOnLastDay({"last_day": last_day})
    )
    result = engine.run()

    # 最后一日下的市价单没有下一根 K 线撮合，应保留为次日待执行委托
    assert len(result.pending_orders) == 1
    order = result.pending_orders[0]
    assert order.symbol == symbol
    assert order.quantity == 100
    assert order.side.value == "buy"
    assert result.last_bars[symbol].close == pytest.approx(last_close)

    calendar = TradeCalendar(
        tmp_path / "calendar",
        fetcher=lambda: {last_day, date(2023, 3, 28)},
    )
    plan = build_next_trade_plan(result, calendar=calendar)
    assert plan["signal_date"] == last_day.isoformat()
    # 2023-03-27 模拟为节假日，应顺延到 2023-03-28
    assert plan["trade_date"] == date(2023, 3, 28).isoformat()
    assert datetime.fromisoformat(plan["trade_date"]).weekday() < 5
    assert len(plan["trades"]) == 1
    trade = plan["trades"][0]
    assert trade["symbol"] == symbol
    assert trade["side"] == "buy"
    assert trade["quantity"] == 100
    assert trade["order_type"] == "market"
    assert trade["reference_price"] == round(last_close, 3)
    assert trade["amount"] == round(last_close * 100, 2)
    assert trade["reason"] == "策略信号"


def test_engine_stop_orders_deduplicated() -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        universe=["000001.SZ"],
        strategy="dual_ma",
        risk={"max_drawdown_stop": 0.9, "stop_loss_pct": 0.05},
    )
    engine = BacktestEngine(config)
    position = engine.account.get_position("000001.SZ")
    position.quantity = 100
    position.available = 100
    position.avg_price = 10.0
    position.last_price = 9.0
    now = datetime(2023, 1, 3, 15, 0)
    bars = {
        "000001.SZ": Bar(
            symbol="000001.SZ",
            datetime=now,
            open=9.0,
            high=9.2,
            low=8.8,
            close=9.0,
            volume=1_000_000,
            amount=9_000_000,
        )
    }
    engine._check_stops(now, bars)
    engine._check_stops(now, bars)
    assert len(engine._pending) == 1
    assert engine._pending[0].side == OrderSide.SELL
    assert engine._pending[0].retry_until_filled is True


def test_metrics_on_flat_equity() -> None:
    equity = pd.Series([1.0, 1.0, 1.0], index=pd.date_range("2023-01-01", periods=3))
    metrics = compute_metrics(equity, [], 100_000)
    assert metrics.total_return == 0.0
    assert metrics.max_drawdown == 0.0


class _BuyLotOnLastDay(Strategy):
    """测试策略：只在指定日期买入固定股数，用于验证波动率目标的买入缩放。"""

    name = "test_buy_lot_on_last"

    def on_bar(self, dt: datetime, bars: dict) -> None:
        if dt.date() != self.params["last_day"]:
            return
        self.ctx.buy(next(iter(bars)), self.params["quantity"])


def test_vol_target_scales_buy_quantity(
    tmp_path: Path, sample_bars: pd.DataFrame
) -> None:
    symbol = "000001.SZ"
    _write_csv(tmp_path, symbol, sample_bars)
    last_day = sample_bars["datetime"].iloc[-1].date()
    cfg = _config(tmp_path, symbol)
    engine = BacktestEngine(
        cfg,
        strategy=_BuyLotOnLastDay({"last_day": last_day, "quantity": 1000}),
    )
    engine._vol_scaler = 0.33
    result = engine.run()

    assert len(result.pending_orders) == 1
    # 1000 × 0.33 = 330，按 100 股整手向下取整
    assert result.pending_orders[0].quantity == 300


def test_vol_target_scaler_from_equity_volatility() -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        universe=["000001.SZ"],
        strategy="dual_ma",
        portfolio_vol_target=0.2,
        vol_window=20,
    )
    engine = BacktestEngine(config)
    # 日收益 ±3%（年化约 48%），暴露系数应压到 20%/48% ≈ 0.42
    value = 1_000_000.0
    base = datetime(2023, 1, 3, 15, 0)
    for i in range(25):
        value *= 1.03 if i % 2 == 0 else 0.97
        engine.account.snapshots.append(
            AccountSnapshot(
                datetime=base + timedelta(days=i),
                cash=value,
                market_value=0.0,
                total_value=value,
            )
        )
    engine._update_vol_scaler()
    assert 0.3 < engine._vol_scaler < 0.5


def test_vol_target_scaler_tolerance_holds_previous_value() -> None:
    """死区生效时，新系数变化不足容忍比例就沿用当前系数，避免日频来回调仓。"""

    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        universe=["000001.SZ"],
        strategy="dual_ma",
        portfolio_vol_target=0.2,
        vol_window=20,
        vol_scaler_tolerance=0.5,
    )
    engine = BacktestEngine(config)
    value = 1_000_000.0
    base = datetime(2023, 1, 3, 15, 0)
    for i in range(25):
        value *= 1.03 if i % 2 == 0 else 0.97
        engine.account.snapshots.append(
            AccountSnapshot(
                datetime=base + timedelta(days=i),
                cash=value,
                market_value=0.0,
                total_value=value,
            )
        )
    # 目标系数约 0.42，相对初始 1.0 的降幅超过 50% 死区，应当更新
    engine._update_vol_scaler()
    scaled = engine._vol_scaler
    assert scaled < 0.5
    # 系数没有明显变化时保持不动（这里净值序列不变，候选值与当前值相同）
    engine._update_vol_scaler()
    assert engine._vol_scaler == scaled


def test_pool_vol_auto_target_uses_history_and_bounds() -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        universe=["000001.SZ", "000002.SZ", "600000.SH"],
        strategy="dual_ma",
        portfolio_vol_target=0.15,
        pool_vol_auto=True,
        pool_vol_window=126,
    )
    engine = BacktestEngine(config)
    # 不足 60 个有效池收益时沿用固定目标，避免冷启动估计漂移。
    engine._pool_return_history.extend([0.01, -0.01] * 20)
    assert engine._current_vol_target() == 0.15

    values = [0.01, -0.01] * 30
    engine._pool_return_history.clear()
    engine._pool_return_history.extend(values)
    expected = float(pd.Series(values).std(ddof=1) * 242**0.5 * 0.8)
    assert engine._current_vol_target() == pytest.approx(expected)

    engine._pool_return_history.clear()
    engine._pool_return_history.extend([0.1, -0.1] * 30)
    assert engine._current_vol_target() == 0.25
    engine._pool_return_history.clear()
    engine._pool_return_history.extend([0.001, -0.001] * 30)
    assert engine._current_vol_target() == 0.10


def test_dynamic_vol_schedule_has_no_lookahead() -> None:
    """修改未来候选净值，不得改变冷启动、历史排名或历史EMA目标。"""

    days = pd.bdate_range("2020-01-01", periods=330)
    results: dict[float, SimpleNamespace] = {}
    for idx, level in enumerate(DYNAMIC_VOL_LEVELS):
        returns = pd.Series(
            [
                0.0001 * (idx + 1) + (0.001 if row % 17 < 8 else -0.0015)
                for row in range(len(days))
            ],
            index=days,
        )
        equity = 1_000_000 * (1 + returns).cumprod()
        equity.name = "equity"
        results[level] = SimpleNamespace(equity_curve=equity)

    schedule = build_dynamic_vol_schedule(results, base_target=0.15)
    # 第 0～252 个净值点均不足完整历史，第 253 个点起才允许使用昨日指标。
    assert not schedule["eligible"].iloc[:253].any()
    assert (schedule["dynamic_target"].iloc[:253] == 0.15).all()
    assert schedule["eligible"].iloc[253]
    assert (schedule["dynamic_target"].iloc[253:] != 0.15).any()

    cutoff = 270
    modified: dict[float, SimpleNamespace] = {}
    for idx, level in enumerate(DYNAMIC_VOL_LEVELS):
        equity = results[level].equity_curve.copy()
        equity.iloc[cutoff + 1 :] *= 5.0 + idx
        modified[level] = SimpleNamespace(equity_curve=equity)
    modified_schedule = build_dynamic_vol_schedule(modified, base_target=0.15)
    pd.testing.assert_frame_equal(
        schedule.iloc[: cutoff + 1], modified_schedule.iloc[: cutoff + 1]
    )


def test_pool_return_history_requires_three_members_and_uses_previous_close(tmp_path) -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        universe=["000001.SZ", "000002.SZ", "600000.SH"],
        strategy="dual_ma",
        pool_vol_auto=True,
        data={"cache_dir": str(tmp_path)},
    )
    engine = BacktestEngine(config)

    def bars(closes: dict[str, float]) -> dict[str, Bar]:
        now = datetime(2023, 1, 3, 15, 0)
        return {
            symbol: Bar(
                symbol=symbol,
                datetime=now,
                open=close,
                high=close,
                low=close,
                close=close,
                volume=1_000,
            )
            for symbol, close in closes.items()
        }

    engine._update_pool_return_history(
        date(2023, 1, 3), bars({"000001.SZ": 10, "000002.SZ": 10, "600000.SH": 10})
    )
    assert len(engine._pool_return_history) == 0
    # 只有两只股票有当日收益，不记为有效池收益。
    engine._update_pool_return_history(
        date(2023, 1, 4), bars({"000001.SZ": 11, "000002.SZ": 12})
    )
    assert len(engine._pool_return_history) == 0
    # 第三只股票沿用其最近有效收盘价，三只收益才参与当日等权平均。
    engine._update_pool_return_history(
        date(2023, 1, 5),
        bars({"000001.SZ": 12, "000002.SZ": 11, "600000.SH": 11}),
    )
    expected = ((12 / 11 - 1) + (11 / 12 - 1) + (11 / 10 - 1)) / 3
    assert list(engine._pool_return_history) == pytest.approx([expected])


def test_pool_previous_close_reads_history_before_warmup(tmp_path) -> None:
    """长期停牌股的上一收盘价可能早于预热起点，应从本地缓存补齐。"""

    pd.DataFrame(
        {
            "datetime": pd.to_datetime(["2022-12-01", "2023-01-03"]),
            "close": [10.0, 11.0],
        }
    ).to_parquet(tmp_path / "000001_SZ_qfq_xueqiu.parquet", index=False)
    config = BacktestConfig(
        start_date=date(2023, 1, 3),
        end_date=date(2023, 12, 31),
        universe=["000001.SZ"],
        strategy="dual_ma",
        pool_vol_auto=True,
        data={"cache_dir": str(tmp_path), "source": "xueqiu", "adjust": "qfq"},
    )
    engine = BacktestEngine(config)
    assert engine._cached_previous_close("000001.SZ", datetime(2023, 1, 3)) == 10.0


def test_vol_target_trims_overweight_position() -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        universe=["000001.SZ"],
        strategy="dual_ma",
        portfolio_vol_target=0.2,
    )
    engine = BacktestEngine(config)
    engine.account.cash = 200_000.0
    position = engine.account.get_position("000001.SZ")
    position.quantity = 10_000
    position.available = 10_000
    position.avg_price = 10.0
    position.last_price = 10.0
    now = datetime(2023, 3, 1, 15, 0)
    bars = {
        "000001.SZ": Bar(
            symbol="000001.SZ",
            datetime=now,
            open=10.0,
            high=10.1,
            low=9.9,
            close=10.0,
            volume=1_000_000,
            amount=10_000_000,
        )
    }
    # 仓位 33%，未超出目标 30% + 10% 死区时不调仓
    engine._vol_scaler = 0.3
    engine._apply_vol_target(now, bars)
    assert not engine._pending

    # 目标暴露降到 10% 时按比例减仓到约 10%
    engine._vol_scaler = 0.1
    engine._apply_vol_target(now, bars)
    assert len(engine._pending) == 1
    order = engine._pending[0]
    assert order.side == OrderSide.SELL
    assert order.quantity == 7_000

    # 同一持仓已有待卖委托时不重复挂单
    engine._apply_vol_target(now, bars)
    assert len(engine._pending) == 1
