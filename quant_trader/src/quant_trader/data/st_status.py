"""按公告重建个股 ST 状态时间线（含预警期）。

数据来源：东方财富公告接口的「风险提示」分类（``f_node=3``）。

状态事件：
- ``warn``：标题含「可能被实施/实行风险警示」——进入预警期；
- ``on``：标题含「实施/实行风险警示」且不含「可能」——正式 ST；
- ``off``：标题含「撤销风险警示」——解除。

预警期从公告次日起算，默认持续 ``WARNING_WINDOW_DAYS`` 个自然日；
期间若正式实施则无缝转为 ST，若出现撤销则提前结束。
"""

from __future__ import annotations

import json
from bisect import bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

_ANN_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
_SKIP_WORDS = ("申请", "独立意见", "受托管理")
WARNING_WINDOW_DAYS = 120


def _classify(title: str) -> str | None:
    """返回 ``warn`` / ``on`` / ``off``，非相关公告返回 None。"""
    if "风险警示" not in title:
        return None
    if any(word in title for word in _SKIP_WORDS):
        return None
    if "可能" in title:
        return "warn" if ("实施" in title or "实行" in title) else None
    if "实施" in title or "实行" in title:
        return "on"
    if "撤销" in title:
        return "off"
    return None


def fetch_st_events(
    symbols: list[str],
    cache_path: str | Path,
    log=print,
) -> dict[str, list[list[str]]]:
    """抓取并缓存事件，返回 {symbol: [[生效日, "warn"/"on"/"off"], ...]}。"""
    cache_path = Path(cache_path)
    cached: dict[str, list[list[str]]] = {}
    if cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))

    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})
    updated = dict(cached)

    for i, symbol in enumerate(symbols, 1):
        code = symbol.split(".")[0]
        if symbol in cached:
            continue
        events: list[list[str]] = []
        for page in range(1, 7):
            params = {
                "sr": -1,
                "page_size": 100,
                "page_index": page,
                "ann_type": "A",
                "client_source": "web",
                "stock_list": code,
                "f_node": 3,
                "s_node": 0,
            }
            try:
                resp = session.get(_ANN_URL, params=params, timeout=15)
                rows = ((resp.json().get("data") or {}).get("list")) or []
            except Exception as exc:  # noqa: BLE001
                log(f"  [{i}/{len(symbols)}] {symbol} 公告抓取失败：{exc}")
                rows = []
            if not rows:
                break
            for row in rows:
                title = row.get("title") or ""
                state = _classify(title)
                if state is None:
                    continue
                notice = (row.get("notice_date") or "")[:10]
                if not notice:
                    continue
                effective = (datetime.strptime(notice, "%Y-%m-%d") + timedelta(days=1)).date()
                events.append([effective.isoformat(), state])
            if len(rows) < 100:
                break

        events.sort(key=lambda item: item[0])
        # 同日多事件：on 优先于 warn，warn 优先于 off
        priority = {"off": 0, "warn": 1, "on": 2}
        dedup: dict[str, str] = {}
        for day, state in events:
            if day not in dedup or priority[state] > priority[dedup[day]]:
                dedup[day] = state
        updated[symbol] = [[day, dedup[day]] for day in sorted(dedup)]
        log(f"  [{i}/{len(symbols)}] {symbol} 事件 {len(updated[symbol])} 条")

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(updated, ensure_ascii=False, indent=1), encoding="utf-8")
    return updated


class STTimeline:
    """按日期查询个股是否处于 ST 或预警期。"""

    def __init__(self, events: dict[str, list[list[str]]]) -> None:
        self._intervals: dict[str, list[tuple[date, date | None]]] = {}
        for symbol, items in events.items():
            self._intervals[symbol] = self._build_intervals(items)
        self._starts: dict[str, list[date]] = {
            symbol: [start for start, _ in spans] for symbol, spans in self._intervals.items()
        }

    @staticmethod
    def _build_intervals(items: list[list[str]]) -> list[tuple[date, date | None]]:
        spans: list[tuple[date, date | None]] = []
        start: date | None = None
        end: date | None = None
        for day_str, state in items:
            day = date.fromisoformat(day_str)
            if state == "warn":
                warn_end = day + timedelta(days=WARNING_WINDOW_DAYS)
                if start is None:
                    start, end = day, warn_end
                elif end is not None:
                    end = max(end, warn_end)
            elif state == "on":
                if start is None:
                    start, end = day, None
                else:
                    end = None
            else:  # off
                if start is not None:
                    spans.append((start, day))
                    start, end = None, None
        if start is not None:
            spans.append((start, end))
        return spans

    def is_st(self, symbol: str, day: date) -> bool:
        starts = self._starts.get(symbol)
        if not starts:
            return False
        pos = bisect_right(starts, day)
        if pos == 0:
            return False
        start, end = self._intervals[symbol][pos - 1]
        return end is None or day <= end

    def st_periods(self, symbol: str) -> list[tuple[str, str | None]]:
        return [
            (start.isoformat(), end.isoformat() if end else None)
            for start, end in self._intervals.get(symbol, [])
        ]
