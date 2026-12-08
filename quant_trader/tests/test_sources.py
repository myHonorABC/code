"""数据源适配器测试（雪球为主）。"""

from __future__ import annotations

import os
from datetime import date
from typing import Any

import pandas as pd
import pytest

from quant_trader.data.sources import (
    STANDARD_COLUMNS,
    XueQiuSource,
    get_data_source,
    to_xueqiu_symbol,
)


def _xq_payload(extra_column: bool = True) -> dict[str, Any]:
    """构造雪球 kline 接口返回结构（时间戳为北京时间零点的毫秒值）。"""

    columns = ["timestamp", "volume", "open", "high", "low", "close", "chg", "percent", "amount"]
    if extra_column:
        columns += ["turnoverrate", "volume_post", "amount_post"]
    rows = [
        # 2024-01-02 / 03 / 04（北京时间）
        [1704124800000, 22066700, 5.9264, 5.9443, 5.8996, 5.8996, -0.0178, -0.3, 146066304.0],
        [1704211200000, 20000000, 5.9000, 5.9500, 5.8800, 5.9300, 0.0304, 0.52, 132000000.0],
        [1704297600000, 21000000, 5.9400, 5.9800, 5.9000, 5.9100, -0.0200, -0.34, 138000000.0],
    ]
    if extra_column:
        rows = [row + [0.2, None, None] for row in rows]
    return {"data": {"column": columns, "item": rows}, "error_code": 0, "error_description": ""}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("600000.SH", "SH600000"),
        ("000001.SZ", "SZ000001"),
        ("430047.BJ", "BJ430047"),
        ("SH600000", "SH600000"),
        ("sz000001", "SZ000001"),
        ("600000", "SH600000"),
        ("000001", "SZ000001"),
        ("300750", "SZ300750"),
        ("830799", "BJ830799"),
        ("000300.SH", "SH000300"),
    ],
)
def test_to_xueqiu_symbol(raw: str, expected: str) -> None:
    assert to_xueqiu_symbol(raw) == expected


def test_to_xueqiu_symbol_rejects_unknown_market() -> None:
    with pytest.raises(ValueError):
        to_xueqiu_symbol("600000.XX")


def test_xueqiu_get_daily_builds_standard_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    src = XueQiuSource()
    captured: dict[str, str] = {}

    def fake_request(url: str) -> dict[str, Any]:
        captured["url"] = url
        return _xq_payload()

    monkeypatch.setattr(src, "_request", fake_request)

    df = src.get_daily("600000.SH", date(2024, 1, 2), date(2024, 1, 4), adjust="qfq")

    assert list(df.columns) == STANDARD_COLUMNS
    assert len(df) == 3
    assert df["datetime"].tolist() == [
        pd.Timestamp("2024-01-02"),
        pd.Timestamp("2024-01-03"),
        pd.Timestamp("2024-01-04"),
    ]
    assert df["open"].iloc[0] == pytest.approx(5.9264)
    assert df["close"].iloc[-1] == pytest.approx(5.91)
    assert df["volume"].iloc[0] == pytest.approx(22066700.0)
    assert df["amount"].iloc[0] == pytest.approx(146066304.0)

    assert "symbol=SH600000" in captured["url"]
    assert "type=before" in captured["url"]
    assert "period=day" in captured["url"]


@pytest.mark.parametrize(
    ("adjust", "expected"),
    [("qfq", "before"), ("hfq", "after"), ("none", "normal")],
)
def test_xueqiu_adjust_mapping(
    monkeypatch: pytest.MonkeyPatch, adjust: str, expected: str
) -> None:
    src = XueQiuSource()
    urls: list[str] = []

    def fake_request(url: str) -> dict[str, Any]:
        urls.append(url)
        return _xq_payload()

    monkeypatch.setattr(src, "_request", fake_request)
    src.get_daily("600000.SH", date(2024, 1, 2), date(2024, 1, 4), adjust=adjust)
    assert f"type={expected}" in urls[0]


def test_xueqiu_get_daily_filters_range(monkeypatch: pytest.MonkeyPatch) -> None:
    src = XueQiuSource()
    monkeypatch.setattr(src, "_request", lambda url: _xq_payload())

    df = src.get_daily("600000.SH", date(2024, 1, 3), date(2024, 1, 3))
    assert df["datetime"].tolist() == [pd.Timestamp("2024-01-03")]


def test_xueqiu_empty_payload_returns_empty_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    src = XueQiuSource()
    monkeypatch.setattr(src, "_request", lambda url: {"data": {}, "error_code": 0})

    df = src.get_daily("999999.SH", date(2024, 1, 1), date(2024, 1, 31))
    assert df.empty
    assert list(df.columns) == STANDARD_COLUMNS


def test_xueqiu_request_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    src = XueQiuSource(retries=2, retry_interval=0)

    def boom(req: Any, timeout: float | None = None) -> Any:
        raise OSError("network down")

    monkeypatch.setattr(src, "_init_session", lambda: None)
    monkeypatch.setattr(src._opener, "open", boom)
    with pytest.raises(ConnectionError, match="雪球行情请求失败"):
        src.get_daily("600000.SH", date(2024, 1, 2), date(2024, 1, 4))


def test_get_data_source_factory() -> None:
    assert isinstance(get_data_source("xueqiu"), XueQiuSource)
    assert isinstance(get_data_source("XueQiu", token="fake"), XueQiuSource)
    with pytest.raises(ValueError):
        get_data_source("unknown")


@pytest.mark.skipif(
    not os.environ.get("QT_LIVE_TEST"),
    reason="联网测试，设置环境变量 QT_LIVE_TEST=1 后运行",
)
def test_xueqiu_live_download() -> None:  # pragma: no cover - 联网测试
    src = XueQiuSource()
    df = src.get_daily("600000.SH", date(2023, 1, 1), date(2023, 12, 31))
    assert len(df) > 200
    assert df["close"].min() > 0
    assert df["datetime"].is_monotonic_increasing
