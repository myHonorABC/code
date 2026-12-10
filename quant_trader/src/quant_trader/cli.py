"""命令行入口。

提供五个子命令：
- ``download``：从数据源（默认雪球）下载并缓存行情数据
- ``backtest``：运行回测并生成 HTML 报告
- ``list-strategies``：列出已注册策略
- ``quickstart``：一行式快速回测（默认从雪球取数）
- ``web``：启动本地 Web 控制台（数据下载 / 配置 / 报告）
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import typer

from quant_trader.analysis.metrics import compute_metrics
from quant_trader.analysis.report import build_next_trade_plan, generate_report
from quant_trader.config import load_config
from quant_trader.data.cache import DataCache
from quant_trader.data.sources import get_data_source
from quant_trader.data.trade_calendar import TradeCalendar
from quant_trader.engine.engine import BacktestEngine
from quant_trader.strategy.base import _REGISTRY

app = typer.Typer(help="A股/期货量化回测框架 CLI", add_completion=False)


@app.command()
def download(
    config: Path = typer.Option(..., "--config", "-c", help="YAML 配置文件路径"),
) -> None:
    """增量更新本地行情缓存（只下载缺失区间）。"""

    cfg = load_config(config)
    source = get_data_source(cfg.data.source, token=cfg.data.token, cache_dir=cfg.data.cache_dir)
    cache = DataCache(cfg.data.cache_dir)
    typer.echo(f"数据源: {cfg.data.source} | 复权: {cfg.data.adjust}")
    for symbol in cfg.universe:
        result = cache.update(source, symbol, cfg.start_date, cfg.end_date, cfg.data.adjust)
        if result["df"].empty:
            typer.echo(f"[{symbol}] 未获取到行情数据")
        elif result["fetched"]:
            typer.echo(
                f"[{symbol}] 新增 {result['fetched']} 条，共 {result['total']} 条 "
                f"-> {cfg.data.cache_dir}"
            )
        else:
            typer.echo(f"[{symbol}] 已是最新，跳过（共 {result['total']} 条）")


@app.command()
def backtest(
    config: Path = typer.Option(..., "--config", "-c", help="YAML 配置文件路径"),
    output: Path | None = typer.Option(None, "--output", "-o", help="报告输出路径"),
) -> None:
    """运行回测并生成 HTML 报告。"""

    cfg = load_config(config)
    typer.echo(f"开始回测: {cfg.strategy} | {cfg.start_date} ~ {cfg.end_date}")
    calendar = TradeCalendar(cfg.data.cache_dir)
    engine = BacktestEngine(cfg, calendar=calendar)
    result = engine.run()

    equity = result.equity_curve
    metrics = compute_metrics(equity, result.trades, cfg.initial_capital)

    typer.echo("=" * 50)
    typer.echo(f"总收益率:   {metrics.total_return:.2%}")
    typer.echo(f"年化收益率: {metrics.annual_return:.2%}")
    typer.echo(f"夏普比率:   {metrics.sharpe:.2f}")
    typer.echo(f"最大回撤:   {metrics.max_drawdown:.2%}")
    typer.echo(f"胜率:       {metrics.win_rate:.2%}")
    typer.echo(f"成交笔数:   {metrics.trade_count}（买卖双边）")
    typer.echo(f"期末资产:   {metrics.final_value:.2f}")
    if result.benchmark is not None and not result.benchmark.empty:
        bench_return = float(result.benchmark.iloc[-1] - 1.0)
        typer.echo(f"基准收益:   {bench_return:.2%}（{cfg.benchmark}）")
        typer.echo(f"超额收益:   {metrics.total_return - bench_return:.2%}")
    typer.echo("=" * 50)

    out = output or Path(cfg.report_dir) / f"report_{cfg.strategy}.html"
    path = generate_report(
        metrics,
        equity,
        result.trades,
        out,
        title=f"回测报告 - {cfg.strategy}",
        benchmarks=result.benchmarks,
        next_plan=build_next_trade_plan(result, calendar=calendar),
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
    source: str = typer.Option("xueqiu", help="数据源：xueqiu / csv / tushare / akshare"),
) -> None:
    """快速回测（默认从雪球下载数据，自动缓存到 data_cache/）。"""

    from quant_trader.config import BacktestConfig

    cfg = BacktestConfig(
        start_date=date.fromisoformat(start),
        end_date=date.fromisoformat(end),
        universe=[symbol],
        strategy=strategy,
        data={"source": source},
    )
    engine = BacktestEngine(cfg)
    result = engine.run()
    metrics = compute_metrics(result.equity_curve, result.trades, cfg.initial_capital)
    typer.echo(f"总收益率: {metrics.total_return:.2%} | 夏普: {metrics.sharpe:.2f}")


@app.command()
def web(
    host: str = typer.Option("127.0.0.1", help="监听地址"),
    port: int = typer.Option(8000, help="监听端口"),
    open_browser: bool = typer.Option(
        True,
        "--browser/--no-browser",
        help="启动后是否自动打开浏览器",
    ),
) -> None:
    """启动 Web 控制台：数据下载、回测配置与报告查看。"""

    from quant_trader.web.server import run_server

    run_server(host=host, port=port, open_browser=open_browser)


if __name__ == "__main__":
    app()
