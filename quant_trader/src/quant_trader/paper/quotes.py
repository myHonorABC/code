"""实时行情报价获取。"""

from __future__ import annotations

from typing import Any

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
