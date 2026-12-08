"""端到端回测测试（使用临时 CSV 数据源）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd

from quant_trader.analysis.metrics import compute_metrics
from quant_trader.config import BacktestConfig
from quant_trader.engine.engine import BacktestEngine


def _write_csv(cache_dir: Path, symbol: str, df: pd.DataFrame) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(cache_dir / f"{symbol}.csv", index=False)


def test_backtest_runs_end_to_end(tmp_path: Path, sample_bars: pd.DataFrame) -> None:
    symbol = "000001.SZ"
    _write_csv(tmp_path, symbol, sample_bars)

    cfg = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        initial_capital=1_000_000,
        universe=[symbol],
        strategy="dual_ma",
        strategy_params={"short": 3, "long": 8, "weight": 0.5},
        data={"source": "csv", "cache_dir": str(tmp_path)},
        risk={"max_position_pct": 0.6, "max_drawdown_stop": 0.9},
    )
    engine = BacktestEngine(cfg)
    result = engine.run()

    assert len(result.snapshots) > 0
    equity = result.equity_curve
    assert len(equity) == len(result.snapshots)
    metrics = compute_metrics(equity, result.trades, cfg.initial_capital)
    assert metrics.final_value > 0
    assert -1.0 < metrics.total_return < 10.0


def test_metrics_on_flat_equity() -> None:
    import pandas as pd

    equity = pd.Series([1.0, 1.0, 1.0], index=pd.date_range("2023-01-01", periods=3))
    metrics = compute_metrics(equity, [], 100_000)
    assert metrics.total_return == 0.0
    assert metrics.max_drawdown == 0.0
