"""QMT（miniQMT）实时行情推送自测脚本。

前置条件：

1. 安装并启动迅投 QMT/miniQMT 客户端；
2. 使用客户端登录交易账号，并开通行情/量化数据权限；
3. 使用与 xtquant 匹配的 Python 解释器（通常是 QMT 自带的 Python 环境，
   或 3.6~3.11 的 64 位 Python）。项目默认的 Python 3.13 可能无法加载
   xtquant 的扩展模块。

用法::

    python scripts/test_qmt_quotes.py --symbols 000001.SZ 600000.SH --seconds 30
    python scripts/test_qmt_quotes.py --symbols 000001.SZ --seconds 10

脚本会打印每一条推送报价，并在结束时输出收到的标的数量。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from quant_trader.data.qmt import QmtQuote, QmtQuoteFeed, QmtUnavailableError  # noqa: E402


def _print_quote(quote: QmtQuote) -> None:
    pct = f"{quote.change_pct * 100:+.2f}%" if quote.change_pct is not None else "—"
    print(
        f"{quote.time} {quote.symbol} 最新 {quote.price:.3f} {pct} "
        f"开 {quote.open if quote.open is not None else '—'} "
        f"高 {quote.high if quote.high is not None else '—'} "
        f"低 {quote.low if quote.low is not None else '—'} "
        f"量 {quote.volume:.0f} 额 {quote.amount:.0f}",
        flush=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="QMT 实时行情推送自测")
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=["000001.SZ", "600000.SH"],
        help="订阅代码，例如 000001.SZ 600000.SH",
    )
    parser.add_argument(
        "--seconds",
        type=float,
        default=30.0,
        help="运行时长（秒），默认 30",
    )
    args = parser.parse_args()

    feed = QmtQuoteFeed(args.symbols, on_quote=_print_quote, log=print)
    try:
        feed.start()
    except QmtUnavailableError as exc:
        print(f"QMT 不可用：{exc}")
        return 2

    print(f"已订阅 {len(args.symbols)} 个代码，等待推送 {args.seconds:.0f} 秒…")
    try:
        time.sleep(max(args.seconds, 1.0))
        latest = feed.latest()
        print(f"结束：收到 {len(latest)}/{len(args.symbols)} 个标的最新报价")
        missing = [symbol for symbol in args.symbols if symbol not in latest]
        if missing:
            print(f"未收到报价：{'、'.join(missing)}")
    finally:
        feed.stop()
    return 0 if feed.latest() else 1


if __name__ == "__main__":
    raise SystemExit(main())
