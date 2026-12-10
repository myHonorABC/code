"""QMT（miniQMT）实时行情推送适配器。

依赖迅投 QMT 客户端自带的 ``xtquant`` 包。该包通常随客户端安装，不在
PyPI 上，且需要与客户端位数/Python 版本匹配。未安装或未启动客户端时，
本模块会抛出 ``QmtUnavailableError``，不会影响项目其他功能。

典型用法::

    from quant_trader.data.qmt import QmtQuoteFeed

    feed = QmtQuoteFeed(["000001.SZ", "600000.SH"], on_quote=print)
    feed.start()
    ...
    feed.stop()

命令行自测见 ``scripts/test_qmt_quotes.py``。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable

LogFunc = Callable[[str], None]
QuoteFunc = Callable[["QmtQuote"], None]


class QmtUnavailableError(RuntimeError):
    """QMT/xtquant 不可用。"""


@dataclass(slots=True)
class QmtQuote:
    """QMT 推送的一条标准化报价。"""

    symbol: str
    price: float
    prev_close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    volume: float = 0.0
    amount: float = 0.0
    time: str = ""
    source: str = "qmt"


def _number(value: Any) -> float | None:
    if value is None or value == "" or value == "-":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # NaN 检查


def _last(value: Any) -> Any:
    """QMT 回调既可能给标量，也可能给列表；统一取最后一个值。"""

    if isinstance(value, (list, tuple)):
        return value[-1] if value else None
    return value


def _tick_time(value: Any) -> str:
    value = _last(value)
    if value is None:
        return datetime.now().strftime("%H:%M:%S")
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            value = int(text)
        else:
            try:
                return datetime.fromisoformat(text).strftime("%H:%M:%S")
            except ValueError:
                return text
    if isinstance(value, (int, float)):
        stamp = float(value)
        text = str(int(stamp))
        if len(text) == 14 and 2000 <= int(text[:4]) <= 2100:
            return f"{text[8:10]}:{text[10:12]}:{text[12:14]}"
        if stamp > 1e12:  # 毫秒时间戳
            stamp /= 1000.0
        if stamp > 1e9:
            return datetime.fromtimestamp(stamp).strftime("%H:%M:%S")
    return str(value)


class QmtQuoteFeed:
    """订阅 QMT 实时行情，并在内存中保存每个标的最新报价。"""

    def __init__(
        self,
        symbols: Iterable[str],
        on_quote: QuoteFunc | None = None,
        log: LogFunc | None = None,
    ) -> None:
        self.symbols = list(
            dict.fromkeys(str(symbol).strip() for symbol in symbols if str(symbol).strip())
        )
        if not self.symbols:
            raise ValueError("QMT 行情订阅至少需要一个标的")
        self._on_quote = on_quote
        self._log = log or (lambda _message: None)
        self._lock = threading.RLock()
        self._quotes: dict[str, QmtQuote] = {}
        self._xtdata: Any = None
        self._whole_sub_id: Any = None
        self._symbol_sub_ids: list[Any] = []
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    def _load_xtdata(self) -> Any:
        try:
            from xtquant import xtdata  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001 - 需要给出可操作的提示
            raise QmtUnavailableError(
                "未找到 xtquant。请先安装并启动 QMT/miniQMT 客户端，"
                "使用客户端自带的 Python 环境，或把客户端目录下的 xtquant "
                "加入 PYTHONPATH；当前 Python 版本也需与 xtquant 匹配。"
            ) from exc
        return xtdata

    def start(self) -> "QmtQuoteFeed":
        if self._running:
            return self
        xtdata = self._load_xtdata()
        self._xtdata = xtdata

        connect = getattr(xtdata, "connect", None)
        if callable(connect):
            try:
                connect()
            except Exception as exc:  # noqa: BLE001 - 连接由客户端负责
                self._log(f"QMT connect 警告：{exc}")

        try:
            self._whole_sub_id = xtdata.subscribe_whole_quote(
                self.symbols, callback=self._handle
            )
        except Exception as exc:  # noqa: BLE001 - 不同版本接口差异
            self._log(f"QMT 整市订阅失败，改用逐只订阅：{exc}")
            for symbol in self.symbols:
                try:
                    sub_id = xtdata.subscribe_quote(
                        symbol,
                        period="tick",
                        callback=lambda data, symbol=symbol: self._handle(
                            data, default_symbol=symbol
                        ),
                    )
                except Exception as symbol_exc:  # noqa: BLE001
                    self._log(f"QMT 订阅失败 {symbol}: {symbol_exc}")
                    continue
                self._symbol_sub_ids.append(sub_id)
            if not self._symbol_sub_ids:
                raise QmtUnavailableError(
                    "QMT 行情订阅失败，请确认客户端已启动、已登录并开通行情权限"
                ) from exc

        self._running = True
        self._log(
            f"QMT 行情订阅成功：{len(self.symbols)} 个代码"
            f"{'（整市）' if self._whole_sub_id is not None else '（逐只）'}"
        )
        return self

    def stop(self) -> None:
        xtdata = self._xtdata
        if xtdata is not None:
            unsubscribe = getattr(xtdata, "unsubscribe_quote", None)
            if callable(unsubscribe):
                if self._whole_sub_id is not None:
                    try:
                        unsubscribe(self._whole_sub_id)
                    except Exception:  # noqa: BLE001 - 停止时不阻塞
                        pass
                for sub_id in self._symbol_sub_ids:
                    try:
                        unsubscribe(sub_id)
                    except Exception:  # noqa: BLE001
                        pass
        self._whole_sub_id = None
        self._symbol_sub_ids = []
        self._running = False

    def latest(self) -> dict[str, QmtQuote]:
        with self._lock:
            return dict(self._quotes)

    # ------------------------------------------------------------------ 回调
    def _handle(self, datas: Any, default_symbol: str | None = None) -> None:
        if isinstance(datas, dict):
            if default_symbol is not None:
                if default_symbol in datas:
                    self._consume(default_symbol, datas[default_symbol])
                    return
                if any(
                    key in datas
                    for key in ("lastPrice", "last_price", "price", "close")
                ):
                    self._consume(default_symbol, datas)
                    return
            for key, value in datas.items():
                if isinstance(value, dict):
                    symbol = (
                        _last(value.get("stockCode"))
                        or _last(value.get("stock_code"))
                        or str(key)
                    )
                    self._consume(str(symbol), value)
                elif isinstance(value, list) and value and isinstance(value[-1], dict):
                    symbol = _last(value[-1].get("stockCode")) or str(key)
                    self._consume(str(symbol), value[-1])
        elif isinstance(datas, list):
            for item in datas:
                if isinstance(item, dict):
                    symbol = (
                        _last(item.get("stockCode"))
                        or _last(item.get("stock_code"))
                        or default_symbol
                    )
                    if symbol:
                        self._consume(str(symbol), item)

    def _consume(self, symbol: str, tick: Any) -> None:
        if isinstance(tick, list):
            tick = tick[-1] if tick else None
        if not isinstance(tick, dict):
            return
        price = _number(
            _last(
                tick.get("lastPrice")
                or tick.get("last_price")
                or tick.get("price")
                or tick.get("close")
            )
        )
        if price is None or price <= 0:
            return
        prev_close = _number(
            _last(
                tick.get("lastClose")
                or tick.get("preClose")
                or tick.get("pre_close")
                or tick.get("prev_close")
            )
        )
        change = price - prev_close if prev_close and prev_close > 0 else None
        change_pct = change / prev_close if change is not None else None
        quote = QmtQuote(
            symbol=symbol,
            price=price,
            prev_close=prev_close,
            change=change,
            change_pct=change_pct,
            open=_number(_last(tick.get("open"))),
            high=_number(_last(tick.get("high"))),
            low=_number(_last(tick.get("low"))),
            volume=_number(_last(tick.get("volume") or tick.get("vol"))) or 0.0,
            amount=_number(_last(tick.get("amount") or tick.get("turnover"))) or 0.0,
            time=_tick_time(tick.get("time") or tick.get("timetag")),
        )
        with self._lock:
            self._quotes[symbol] = quote
        if self._on_quote is not None:
            self._on_quote(quote)
