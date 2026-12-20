"""成分时间轴「官方调样生效日」计算的单元测试。"""

from __future__ import annotations

from datetime import date

from quant_trader.data.fundamentals_fetch import (
    _adjust_months,
    _is_official_day,
    _latest_official_day,
    _next_official_day,
    _second_friday,
)
from quant_trader.data.trade_calendar import TradeCalendar


def test_second_friday() -> None:
    assert _second_friday(2026, 6) == date(2026, 6, 12)
    assert _second_friday(2026, 12) == date(2026, 12, 11)


def test_adjust_months() -> None:
    assert _adjust_months("000300") == (6, 12)
    assert _adjust_months("899050") == (3, 6, 9, 12)


def test_official_day_is_next_trading_day(tmp_path) -> None:
    calendar = TradeCalendar(tmp_path)  # 无缓存时按工作日推算

    assert _latest_official_day(calendar, "000300", date(2026, 12, 20)) == date(
        2026, 12, 14
    )
    assert _is_official_day(calendar, "000300", date(2026, 12, 14))
    assert not _is_official_day(calendar, "000300", date(2026, 12, 20))


def test_next_official_day_skips_until_effective(tmp_path) -> None:
    calendar = TradeCalendar(tmp_path)

    # 第二个星期五（12-11）当天：生效日仍是下一个交易日 12-14
    assert _next_official_day(calendar, "000300", date(2026, 12, 11)) == date(
        2026, 12, 14
    )
    # 已过 12-14，则下一个生效日是次年 6 月
    assert _next_official_day(calendar, "000300", date(2026, 12, 14)) == date(
        2027, 6, 14
    )
