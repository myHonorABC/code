"""A 股交易日历。

优先使用 akshare 的新浪交易日历（覆盖到当年年末），并缓存到本地，
避免每次启动都联网；akshare 不可用或取数失败时回退到“周一至周五”。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

# A 股连续竞价时段（不含集合竞价），左闭右开
_MORNING = (clock_time(9, 30), clock_time(11, 30))
_AFTERNOON = (clock_time(13, 0), clock_time(15, 0))

#: 交易日历缓存文件名
CACHE_FILENAME = "trade_calendar.json"

#: 缓存超过该天数即视为可能过期（节假日调休安排通常在年初公布）
CACHE_TTL_DAYS = 30

#: 覆盖终点距今天不足该天数时，提前拉取下一年日历
COVER_LOOKAHEAD_DAYS = 15

Fetcher = Callable[[], "set[date] | None"]


def _fetch_akshare() -> set[date] | None:
    """从 akshare 获取全部交易日；失败时返回 None。"""

    try:
        import akshare as ak  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - akshare 属可选依赖
        return None
    # 新版本改名为 calendar_trade_date_hist_sina，兼容旧版本
    fetch = getattr(ak, "calendar_trade_date_hist_sina", None) or getattr(
        ak, "tool_trade_date_hist_sina", None
    )
    if not callable(fetch):
        return None
    try:
        frame = fetch()
    except Exception as exc:  # noqa: BLE001 - 取数失败时回退工作日判断
        logger.warning("获取交易日历失败，回退按工作日判断: %s", exc)
        return None
    if frame is None or getattr(frame, "empty", True):
        return None

    column = "trade_date" if "trade_date" in frame.columns else frame.columns[0]
    days: set[date] = set()
    for value in frame[column]:
        try:
            days.add(date.fromisoformat(str(value)[:10]))
        except ValueError:
            continue
    return days or None


class TradeCalendar:
    """交易日历查询，带本地缓存与工作日回退。"""

    def __init__(
        self,
        cache_dir: str | Path = "data_cache",
        fetcher: Fetcher | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self._cache_path = self.cache_dir / CACHE_FILENAME
        self._fetcher = fetcher
        self._days: set[date] | None = None
        self._loaded = False
        self._updated_at: str | None = None
        self._last_check_at: datetime | None = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 缓存
    def _read_cache(self) -> set[date] | None:
        try:
            payload = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if isinstance(payload, dict):
            raw = payload.get("days")
            updated = payload.get("updated_at")
            if isinstance(updated, str):
                self._updated_at = updated
        else:
            raw = payload
        days: set[date] = set()
        for item in raw or []:
            try:
                days.add(date.fromisoformat(str(item)[:10]))
            except ValueError:
                continue
        return days or None

    def _write_cache(self, days: set[date]) -> None:
        payload = {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "days": [item.isoformat() for item in sorted(days)],
        }
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._cache_path)
            self._updated_at = payload["updated_at"]
        except OSError:
            logger.warning("写入交易日历缓存失败: %s", self._cache_path)

    def refresh(self) -> bool:
        """强制从数据源更新交易日历并写入缓存。"""

        fetched = (self._fetcher or _fetch_akshare)()
        if not fetched:
            return False
        with self._lock:
            self._days = fetched
            self._loaded = True
            self._write_cache(fetched)
            return True

    # ------------------------------------------------------------------ 自动更新
    def _cache_age_days(self) -> float | None:
        """缓存距今的天数；缺少更新时间时退化为文件修改时间。"""

        raw = self._updated_at
        stamp: datetime | None = None
        if raw:
            try:
                stamp = datetime.fromisoformat(str(raw))
            except ValueError:
                stamp = None
        if stamp is None:
            try:
                stamp = datetime.fromtimestamp(self._cache_path.stat().st_mtime)
            except OSError:
                return None
        return (datetime.now() - stamp).total_seconds() / 86400

    def _needs_refresh(self, days: set[date] | None, today: date) -> bool:
        """缓存缺失、覆盖不到今天或放置过久时，视为需要重新拉取。"""

        if not days:
            return True
        if max(days) < today:
            return True
        # 年末前提前拉取次年日历：仅在缓存已覆盖到年末（12/28 之后）时触发
        last = max(days)
        if (
            last.month == 12
            and last.day >= 28
            and (last - today).days <= COVER_LOOKAHEAD_DAYS
        ):
            return True
        age = self._cache_age_days()
        return age is None or age > CACHE_TTL_DAYS

    def auto_refresh(
        self,
        *,
        today: date | None = None,
        min_interval_hours: float = 0.0,
    ) -> dict[str, object]:
        """自动检测日历是否需要更新；需要且取数成功时写回缓存。

        返回差值信息（新增/移除的交易日数量），便于调用方打日志。
        ``min_interval_hours`` 用于限制检测频率（长时间运行的会话）。
        """

        now = datetime.now()
        with self._lock:
            if (
                min_interval_hours > 0
                and self._last_check_at is not None
                and (now - self._last_check_at).total_seconds() < min_interval_hours * 3600
            ):
                return {"refreshed": False, "reason": "未到检测间隔"}
            self._last_check_at = now

            # 直接读缓存，避免 _load 先联网导致这里重复取数
            days = self._days if self._loaded else self._read_cache()
            target = today or date.today()
            if not self._needs_refresh(days, target):
                self._days = days
                self._loaded = True
                return {
                    "refreshed": False,
                    "reason": "缓存有效",
                    "end": max(days).isoformat() if days else None,
                }

            fetched = (self._fetcher or _fetch_akshare)()
            if not fetched:
                return {"refreshed": False, "reason": "取数失败"}
            old = days or set()
            added = fetched - old
            removed = old - fetched
            self._days = fetched
            self._loaded = True
            self._write_cache(fetched)
            return {
                "refreshed": True,
                "changed": bool(added or removed),
                "added": len(added),
                "removed": len(removed),
                "end": max(fetched).isoformat(),
            }

    def info(self) -> dict[str, object]:
        """返回日历覆盖范围、数量与缓存更新时间。"""

        days = self._load()
        if not days:
            return {
                "loaded": False,
                "count": 0,
                "start": None,
                "end": None,
                "updated_at": self._updated_at,
            }
        return {
            "loaded": True,
            "count": len(days),
            "start": min(days).isoformat(),
            "end": max(days).isoformat(),
            "updated_at": self._updated_at,
        }

    def _load(self) -> set[date] | None:
        with self._lock:
            if self._loaded:
                return self._days
            days = self._read_cache()
            # 缓存缺失、覆盖不足或放置过久时尝试更新；失败则沿用旧缓存
            if self._needs_refresh(days, date.today()):
                fetched = (self._fetcher or _fetch_akshare)()
                if fetched:
                    days = fetched
                    self._write_cache(fetched)
            self._days = days
            self._loaded = True
            return days

    # ------------------------------------------------------------------ 查询
    def is_trading_day(self, day: date) -> bool:
        """是否为交易日；日历未覆盖的日期回退到周一至周五。"""

        days = self._load()
        if days:
            if day in days:
                return True
            if day <= max(days):
                return False
        return day.weekday() < 5

    def is_trading_time(self, now: datetime) -> bool:
        """是否处于 A 股交易时段。"""

        if not self.is_trading_day(now.date()):
            return False
        current = now.time()
        if current.tzinfo is not None:
            current = current.replace(tzinfo=None)
        return any(start <= current < end for start, end in (_MORNING, _AFTERNOON))

    def next_trading_day(self, day: date) -> date | None:
        """返回 ``day`` 之后的下一个交易日。

        交易日历未覆盖到 ``day`` 之后时返回 ``None``，避免把未知的
        节假日误判为交易日；完全没有日历时回退到工作日推算。
        """

        days = self._load()
        if days and day >= max(days):
            return None
        candidate = day + timedelta(days=1)
        for _ in range(370):
            if self.is_trading_day(candidate):
                return candidate
            candidate += timedelta(days=1)
        return candidate

    def status_text(self) -> str:
        """日历加载状态，供日志展示；不会触发联网。"""

        days = self._days
        if not days:
            return "未加载交易日历，按周一至周五判断"
        return f"已加载 {min(days)} ~ {max(days)}"
