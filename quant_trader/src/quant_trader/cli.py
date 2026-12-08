"""命令行入口。

提供三个子命令：
- ``download``：下载并缓存行情数据
- ``backtest``：运行回测并生成 HTML 报告
- ``list-strategies``：列出已注册策略
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import typer

from quant_trader.analysis.metrics import compute_metrics
from quant_trader.analysis.report import generate_report
from quant_trader.config import load_config
from quant_trader.data.cache import DataCache
from quant_trader.data.sources import get_data_source
from quant_trader.engine.engine import BacktestEngine
from quant_trader.strategy.base import _REGISTRY

app = typer.Typer(help="A股/期货量化回测框架 CLI", add_completion=False)


@app.command()
def download(
    config: Path = typer.Option(..., "--config", "-c", help="YAML 配置文件路径"),
) -> None:
    """按配置下载并缓存行情数据。"""

    cfg = load_config(config)
    source = get_data_source(cfg.data.source, token=cfg.data.token, cache_dir=cfg.data.cache_dir)
    cache = DataCache(cfg.data.cache_dir)
    for symbol in cfg.universe:
        df = cache.load(
            source, symbol, cfg.start_date, cfg.end_date, cfg.data.adjust, use_cache=False
        )
        typer.echo(f"[{symbol}] 下载 {len(df)} 条记录 -> {cfg.data.cache_dir}")


@app.command()
def backtest(
    config: Path = typer.Option(..., "--config", "-c", help="YAML 配置文件路径"),
    output: Path | None = typer.Option(None, "--output", "-o", help="报告输出路径"),
) -> None:
    """运行回测并生成 HTML 报告。"""

    cfg = load_config(config)
    typer.echo(f"开始回测: {cfg.strategy} | {cfg.start_date} ~ {cfg.end_date}")
    engine = BacktestEngine(cfg)
    result = engine.run()

    equity = result.equity_curve
    metrics = compute_metrics(equity, result.trades, cfg.initial_capital)

    typer.echo("=" * 50)
    typer.echo(f"总收益率:   {metrics.total_return:.2%}")
    typer.echo(f"年化收益率: {metrics.annual_return:.2%}")
    typer.echo(f"夏普比率:   {metrics.sharpe:.2f}")
    typer.echo(f"最大回撤:   {metrics.max_drawdown:.2%}")
    typer.echo(f"胜率:       {metrics.win_rate:.2%}")
    typer.echo(f"成交笔数:   {metrics.trade_count}")
    typer.echo(f"期末资产:   {metrics.final_value:.2f}")
    typer.echo("=" * 50)

    out = output or Path(cfg.report_dir) / f"report_{cfg.strategy}.html"
    path = generate_report(
        metrics, equity, result.trades, out, title=f"回测报告 - {cfg.strategy}"
    )
    typer.echo(f"报告已生成: {path}")


@app.command("list-strategies")
def list_strategies() -> None:
    """列出已注册策略。"""

    typer.echo("已注册策略:")
    for name in sorted(_REGISTRY):
        typer.echo(f"  - {name}")


@app.command()
def quickstart(
    symbol: str = typer.Option("000001.SZ", help="标的代码"),
    start: str = typer.Option("2023-01-01", help="开始日期 YYYY-MM-DD"),
    end: str = typer.Option("2023-12-31", help="结束日期 YYYY-MM-DD"),
    strategy: str = typer.Option("dual_ma", help="策略名称"),
) -> None:
    """快速回测（使用 CSV 数据源，需预先准备 data_cache/{symbol}.csv）。"""

    from quant_trader.config import BacktestConfig

    cfg = BacktestConfig(
        start_date=date.fromisoformat(start),
        end_date=date.fromisoformat(end),
        universe=[symbol],
        strategy=strategy,
        data={"source": "csv"},
    )
    engine = BacktestEngine(cfg)
    result = engine.run()
    metrics = compute_metrics(result.equity_curve, result.trades, cfg.initial_capital)
    typer.echo(f"总收益率: {metrics.total_return:.2%} | 夏普: {metrics.sharpe:.2f}")


if __name__ == "__main__":
    app()
