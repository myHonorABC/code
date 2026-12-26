"""回测报告生成。

生成 HTML 报告，包含绩效指标表、净值曲线图（matplotlib 内嵌 base64）与
成交明细表。使用 jinja2 渲染模板。
"""

from __future__ import annotations

import base64
import io
from datetime import datetime
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")  # 无界面后端
import matplotlib.pyplot as plt  # noqa: E402
from jinja2 import Environment, FileSystemLoader, select_autoescape  # noqa: E402

from quant_trader.analysis.metrics import PerformanceMetrics  # noqa: E402
from quant_trader.data.models import Trade  # noqa: E402
from quant_trader.data.trade_calendar import TradeCalendar  # noqa: E402
from quant_trader.engine.engine import BacktestResult  # noqa: E402

_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"

# 图表用英文标签，避免 matplotlib 缺少中文字体导致方块
_BENCH_LABELS = {
    "000300.SH": "HS300",
    "000016.SH": "SSE50",
    "000905.SH": "CSI500",
    "000852.SH": "CSI1000",
}
_BENCH_COLORS = ["#f59e0b", "#10b981", "#8b5cf6", "#ef4444"]


def _bench_label(symbol: str) -> str:
    return _BENCH_LABELS.get(symbol.upper(), symbol)


def build_next_trade_plan(
    result: BacktestResult, calendar: TradeCalendar | None = None
) -> dict[str, Any]:
    """汇总回测最后一日收盘后仍未撮合的委托，作为下一交易日交易计划。

    引擎在每根 K 线收盘时下单、下一根 K 线开盘撮合；回测结束时仍留在
    待撮合队列里的委托，正是策略给出的“次日交易”。交易日由交易日历
    决定，会自动跳过周末与节假日。
    """

    if not result.snapshots:
        return {}
    signal_day = result.snapshots[-1].datetime.date()
    if calendar is None:
        calendar = TradeCalendar(result.config.data.cache_dir)
    trade_date = calendar.next_trading_day(signal_day)
    trades: list[dict[str, Any]] = []
    for order in result.pending_orders:
        bar = result.last_bars.get(order.symbol)
        reference = float(bar.close) if bar is not None else None
        quantity = int(order.quantity)
        trades.append(
            {
                "symbol": order.symbol,
                "side": order.side.value,
                "quantity": quantity,
                "order_type": order.order_type.value,
                "reference_price": round(reference, 3) if reference is not None else None,
                "limit_price": (
                    round(order.price, 3) if order.price is not None else None
                ),
                "amount": (
                    round(reference * quantity, 2) if reference is not None else None
                ),
                "reason": order.reason or "策略信号",
            }
        )
    return {
        "signal_date": signal_day.isoformat(),
        "trade_date": trade_date.isoformat() if trade_date else None,
        "execution": "按最后一日收盘信号生成，预计下一交易日开盘价撮合",
        "trades": trades,
    }


def _plot_equity(equity_curve, benchmarks: dict | None = None) -> str:
    """绘制净值曲线（含对比基准），返回 base64 PNG。"""

    fig, ax = plt.subplots(figsize=(10, 4))
    ax.plot(
        equity_curve.index, equity_curve.values, color="#1f77b4", linewidth=1.6, label="Strategy"
    )
    for index, (symbol, series) in enumerate((benchmarks or {}).items()):
        aligned = series.reindex(equity_curve.index, method="ffill")
        ax.plot(
            aligned.index,
            aligned.values,
            color=_BENCH_COLORS[index % len(_BENCH_COLORS)],
            linewidth=1.1,
            linestyle="--",
            alpha=0.9,
            label=_bench_label(symbol),
        )
    ax.set_title("Equity Curve")
    ax.set_ylabel("Net Value")
    ax.grid(True, alpha=0.3)
    if benchmarks:
        ax.legend(loc="upper left", fontsize=9, frameon=False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100)
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("ascii")


def _plot_return(equity_curve, benchmarks: dict | None = None) -> str:
    """绘制累计收益率曲线（净值 - 1，含对比基准），返回 base64 PNG。"""

    returns = (equity_curve - 1.0) * 100
    fig, ax = plt.subplots(figsize=(10, 4))
    ax.plot(
        returns.index, returns.values, color="#0f766e", linewidth=1.6, label="Strategy"
    )
    for index, (symbol, series) in enumerate((benchmarks or {}).items()):
        aligned = series.reindex(equity_curve.index, method="ffill")
        bench_returns = (aligned - 1.0) * 100
        ax.plot(
            bench_returns.index,
            bench_returns.values,
            color=_BENCH_COLORS[index % len(_BENCH_COLORS)],
            linewidth=1.1,
            linestyle="--",
            alpha=0.9,
            label=_bench_label(symbol),
        )
    ax.axhline(0, color="#94a3b8", linewidth=0.8, linestyle=":")
    ax.set_title("Cumulative Return")
    ax.set_ylabel("Return (%)")
    ax.grid(True, alpha=0.3)
    if benchmarks:
        ax.legend(loc="upper left", fontsize=9, frameon=False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100)
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("ascii")


def _plot_drawdown(equity_curve, benchmarks: dict | None = None) -> str:
    """绘制回撤曲线（含对比基准），返回 base64 PNG。"""

    running_max = equity_curve.cummax()
    dd = equity_curve / running_max - 1.0
    fig, ax = plt.subplots(figsize=(10, 3))
    ax.fill_between(dd.index, dd.values, 0, color="#d62728", alpha=0.4, label="Strategy")
    for index, (symbol, series) in enumerate((benchmarks or {}).items()):
        aligned = series.reindex(equity_curve.index, method="ffill")
        bench_dd = aligned / aligned.cummax() - 1.0
        ax.plot(
            bench_dd.index,
            bench_dd.values,
            color=_BENCH_COLORS[index % len(_BENCH_COLORS)],
            linewidth=1.0,
            linestyle="--",
            alpha=0.9,
            label=_bench_label(symbol),
        )
    ax.set_title("Drawdown")
    ax.set_ylabel("Drawdown")
    ax.grid(True, alpha=0.3)
    if benchmarks:
        ax.legend(loc="lower left", fontsize=9, frameon=False)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100)
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("ascii")


def generate_report(
    metrics: PerformanceMetrics,
    equity_curve,
    trades: list[Trade],
    output_path: str | Path,
    title: str = "Backtest Report",
    benchmarks: dict | None = None,
    next_plan: dict[str, Any] | None = None,
    run_config: list[tuple[str, str]] | None = None,
) -> Path:
    """生成 HTML 回测报告并返回文件路径。"""

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("report.html")

    trade_rows = [
        {
            "datetime": t.datetime.strftime("%Y-%m-%d %H:%M"),
            "symbol": t.symbol,
            "side": "买入" if t.side.value == "buy" else "卖出",
            "quantity": t.quantity,
            "price": f"{t.price:.3f}",
            "amount": f"{t.amount:.2f}",
            "cost": f"{t.total_cost:.2f}",
        }
        for t in trades
    ]

    html = template.render(
        title=title,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        metrics=metrics.to_dict(),
        equity_img=_plot_equity(equity_curve, benchmarks) if not equity_curve.empty else "",
        return_img=_plot_return(equity_curve, benchmarks) if not equity_curve.empty else "",
        drawdown_img=_plot_drawdown(equity_curve, benchmarks) if not equity_curve.empty else "",
        trades=trade_rows,
        next_plan=next_plan or {},
        run_config=run_config or [],
    )
    output_path.write_text(html, encoding="utf-8")
    return output_path
