"""回测报告生成。

生成 HTML 报告，包含绩效指标表、净值曲线图（matplotlib 内嵌 base64）与
成交明细表。使用 jinja2 渲染模板。
"""

from __future__ import annotations

import base64
import io
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # 无界面后端
import matplotlib.pyplot as plt  # noqa: E402
from jinja2 import Environment, FileSystemLoader, select_autoescape  # noqa: E402

from quant_trader.analysis.metrics import PerformanceMetrics  # noqa: E402
from quant_trader.data.models import Trade  # noqa: E402

_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"


def _plot_equity(equity_curve) -> str:
    """绘制净值曲线，返回 base64 PNG。"""

    fig, ax = plt.subplots(figsize=(10, 4))
    ax.plot(equity_curve.index, equity_curve.values, color="#1f77b4", linewidth=1.5)
    ax.set_title("Equity Curve")
    ax.set_ylabel("Net Value")
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=100)
    plt.close(fig)
    buf.seek(0)
    return base64.b64encode(buf.read()).decode("ascii")


def _plot_drawdown(equity_curve) -> str:
    """绘制回撤曲线，返回 base64 PNG。"""

    running_max = equity_curve.cummax()
    dd = equity_curve / running_max - 1.0
    fig, ax = plt.subplots(figsize=(10, 3))
    ax.fill_between(dd.index, dd.values, 0, color="#d62728", alpha=0.4)
    ax.set_title("Drawdown")
    ax.set_ylabel("Drawdown")
    ax.grid(True, alpha=0.3)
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
        equity_img=_plot_equity(equity_curve) if not equity_curve.empty else "",
        drawdown_img=_plot_drawdown(equity_curve) if not equity_curve.empty else "",
        trades=trade_rows,
    )
    output_path.write_text(html, encoding="utf-8")
    return output_path
