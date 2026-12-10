"""实时行情报价获取。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from quant_trader.data.models import Bar
from quant_trader.data.qmt import QmtQuote, QmtQuoteFeed
from quant_trader.data.sources import XueQiuSource

# 轮询期间复用同一个雪球会话，避免每轮重复预热 Cookie
_SOURCES: dict[str | None, XueQiuSource] = {}


def fetch_quotes(symbols: list[str], token: str | None = None) -> dict[str, Any]:
    """获取雪球实时报价，返回 ``symbol -> Bar``。"""

    if not symbols:
        return {}
    source = _SOURCES.get(token)
    if source is None:
        source = XueQiuSource(token=token)
        _SOURCES[token] = source
    return source.get_quotes(list(symbols))


def _quote_to_bar(quote: QmtQuote, now: datetime) -> Bar:
    price = quote.price
    return Bar(
        symbol=quote.symbol,
        datetime=now,
        open=quote.open or price,
        high=quote.high or price,
        low=quote.low or price,
        close=price,
        volume=quote.volume,
        amount=quote.amount,
        prev_close=quote.prev_close,
    )


class QmtQuoteProvider:
    """把 QMT 推送行情适配为模拟交易使用的批量报价接口。

    ``QmtQuoteFeed`` 在后台持续接收推送，本类每次调用只读取最新快照；
    因此轮询间隔只影响撮合频率，不影响行情推送本身的实时性。
    """

    def __init__(self, log: Callable[[str], None] | None = None) -> None:
        self._log = log
        self._feed: QmtQuoteFeed | None = None

    def __call__(
        self, symbols: list[str], token: str | None = None
    ) -> dict[str, Bar]:
        return self.get_quotes(symbols)

    def get_quotes(self, symbols: list[str]) -> dict[str, Bar]:
        codes = list(
            dict.fromkeys(str(symbol).strip() for symbol in symbols if str(symbol).strip())
        )
        if not codes:
            return {}
        if self._feed is None:
            try:
                self._feed = QmtQuoteFeed(codes, log=self._log)
                self._feed.start()
            except Exception:
                self._feed = None
                raise
        latest = self._feed.latest()
        now = datetime.now()
        return {
            symbol: _quote_to_bar(latest[symbol], now)
            for symbol in codes
            if symbol in latest
        }

    def close(self) -> None:
        if self._feed is not None:
            self._feed.stop()
            self._feed = None
