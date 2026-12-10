"""日线回放运行器。

直接复用 ``BacktestEngine`` 的撮合与策略执行逻辑，通过引擎新增的
``on_step`` / ``pace`` / ``should_stop`` 钩子实现逐日推进、暂停与停止。
"""

from __future__ import annotations

import time
from datetime import timedelta

from quant_trader.config import BacktestConfig
from quant_trader.data.trade_calendar import TradeCalendar
from quant_trader.engine.engine import BacktestEngine
from quant_trader.paper.session import PaperSession


def run_replay(session: PaperSession, resume: bool = False) -> None:
    """在后台线程中执行回放；异常由管理器统一捕获。"""

    config = BacktestConfig(**session.config)
    warmup_days = int(session.paper.get("warmup_days", 400))
    speed = float(session.paper.get("speed", 2.0))
    interval = 1.0 / speed if speed > 0 else 0.0
    fast_forward = session.current_date if resume else None

    session.mark_running()
    if resume and fast_forward is not None:
        session.log(f"正在重建回放状态至 {fast_forward}，随后继续…")
    else:
        session.log(
            f"日线回放开始：{config.start_date} ~ {config.end_date}，"
            f"速度 {speed if speed > 0 else '全速'} 交易日/秒"
        )

    engine = BacktestEngine(
        config,
        warm_start=config.start_date - timedelta(days=warmup_days),
        log=session.log,
        log_label="回放",
        calendar=TradeCalendar(config.data.cache_dir),
    )

    def pace() -> None:
        # 暂停时以 0.1s 粒度等待，停止事件可立即打断
        while session.pause_event.is_set() and not session.stop_event.is_set():
            time.sleep(0.1)
        if interval > 0 and not session.stop_event.is_set():
            session.stop_event.wait(interval)

    def should_stop() -> bool:
        return session.stop_event.is_set()

    def on_step(dt, account, done, total) -> None:
        session.update_from_account(dt, account, done, total)
        session.persist()

    engine.run(
        on_step=on_step,
        should_stop=should_stop,
        pace=pace,
        fast_forward_until=fast_forward,
    )
    if session.stop_event.is_set():
        return
    session.mark_finished()
