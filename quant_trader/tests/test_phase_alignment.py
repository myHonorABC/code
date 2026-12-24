"""相位起点对齐：起点早于池内首个可交易日时必须上移，否则相位平均会退化。"""

from __future__ import annotations

from datetime import date

from quant_trader.web.service import align_phase_base, phase_start_dates


class _WeekdayCalendar:
    """仅按工作日判断交易日的最小日历替身。"""

    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5


def test_phase_starts_align_to_first_tradable_day() -> None:
    calendar = _WeekdayCalendar()
    # 科创板首只股票 2019-07-22 才上市：2017-09-18 起跑会被引擎跳过空窗期，
    # 各相位都压缩到首个可交易日开始，相位平均退化为单次回测。
    first_tradable = date(2019, 7, 22)
    base = align_phase_base(date(2017, 9, 18), first_tradable)
    assert base == first_tradable

    starts = phase_start_dates(base, 10, calendar, date(2026, 12, 10))
    assert len(starts) == 10
    assert starts[0] == first_tradable
    # 起点互不相同才意味着各相位的调仓节奏真正错开
    assert len(set(starts)) == 10
    assert all(day >= first_tradable for day in starts)

    # 起点已在有效区间内时不改动；池内无缓存（None）时也不改动
    assert align_phase_base(date(2020, 1, 2), first_tradable) == date(2020, 1, 2)
    assert align_phase_base(date(2017, 9, 18), None) == date(2017, 9, 18)
