"""QMT 行情适配器的离线测试（不依赖真实 QMT 客户端）。"""

from __future__ import annotations

import sys
import types

import pytest

from quant_trader.data.qmt import QmtQuoteFeed, QmtUnavailableError
from quant_trader.paper.quotes import QmtQuoteProvider


class FakeXtData:
    def __init__(self, whole_error: bool = False) -> None:
        self.whole_error = whole_error
        self.codes: list[str] | None = None
        self.callback = None
        self.symbol_callbacks: dict[str, object] = {}
        self.unsubscribed: list[object] = []

    def subscribe_whole_quote(self, codes, callback):
        if self.whole_error:
            raise RuntimeError("whole quote not supported")
        self.codes = list(codes)
        self.callback = callback
        return 7

    def subscribe_quote(self, symbol, period="tick", callback=None):
        self.symbol_callbacks[symbol] = callback
        return f"sub-{symbol}"

    def unsubscribe_quote(self, sub_id):
        self.unsubscribed.append(sub_id)


def _install_fake_xtdata(monkeypatch, fake: FakeXtData) -> None:
    package = types.ModuleType("xtquant")
    package.xtdata = fake
    monkeypatch.setitem(sys.modules, "xtquant", package)
    monkeypatch.setitem(sys.modules, "xtquant.xtdata", fake)


def test_qmt_whole_quote_push(monkeypatch) -> None:
    fake = FakeXtData()
    _install_fake_xtdata(monkeypatch, fake)
    received = []
    feed = QmtQuoteFeed(["000001.SZ"], on_quote=received.append)

    feed.start()
    assert fake.codes == ["000001.SZ"]
    assert fake.callback is not None

    fake.callback(
        {
            "000001.SZ": {
                "lastPrice": [10.5],
                "lastClose": 10.0,
                "open": 10.1,
                "high": 10.6,
                "low": 10.0,
                "volume": [12345],
                "amount": [130000.0],
                "time": "20261210133904",
            }
        }
    )

    quote = feed.latest()["000001.SZ"]
    assert quote.price == 10.5
    assert quote.prev_close == 10.0
    assert quote.change == pytest.approx(0.5)
    assert quote.change_pct == pytest.approx(0.05)
    assert quote.open == 10.1
    assert quote.high == 10.6
    assert quote.low == 10.0
    assert quote.volume == 12345
    assert quote.amount == 130000.0
    assert quote.time == "13:39:04"
    assert quote.source == "qmt"
    assert received and received[-1].symbol == "000001.SZ"

    feed.stop()
    assert fake.unsubscribed == [7]


def test_qmt_per_symbol_fallback(monkeypatch) -> None:
    fake = FakeXtData(whole_error=True)
    _install_fake_xtdata(monkeypatch, fake)
    feed = QmtQuoteFeed(["000001.SZ", "600000.SH"])
    feed.start()
    assert set(fake.symbol_callbacks) == {"000001.SZ", "600000.SH"}

    fake.symbol_callbacks["600000.SH"](
        {"lastPrice": 8.2, "lastClose": 8.0, "time": 1765345200000}
    )
    quote = feed.latest()["600000.SH"]
    assert quote.price == 8.2
    assert quote.change_pct == pytest.approx(0.025)

    feed.stop()
    assert set(fake.unsubscribed) == {"sub-000001.SZ", "sub-600000.SH"}


def test_qmt_unavailable_message(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "xtquant", None)
    with pytest.raises(QmtUnavailableError):
        QmtQuoteFeed(["000001.SZ"]).start()


def test_qmt_provider_converts_to_bars(monkeypatch) -> None:
    fake = FakeXtData()
    _install_fake_xtdata(monkeypatch, fake)
    provider = QmtQuoteProvider()

    # 首次调用建立订阅；尚未收到推送时返回空
    assert provider(["000001.SZ"]) == {}
    assert fake.codes == ["000001.SZ"]

    fake.callback(
        {
            "000001.SZ": {
                "lastPrice": 10.5,
                "lastClose": 10.0,
                "open": 10.1,
                "high": 10.6,
                "low": 10.0,
                "volume": 12345,
                "amount": 130000.0,
                "time": "20261210133904",
            }
        }
    )

    bars = provider(["000001.SZ", "600000.SH"])
    assert set(bars) == {"000001.SZ"}
    bar = bars["000001.SZ"]
    assert bar.close == 10.5
    assert bar.prev_close == 10.0
    assert bar.open == 10.1
    assert bar.high == 10.6
    assert bar.low == 10.0
    assert bar.volume == 12345
    assert bar.amount == 130000.0

    provider.close()
    assert fake.unsubscribed == [7]
