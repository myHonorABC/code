"""模拟盘成分时间轴热加载的单元测试。"""

from __future__ import annotations

import json
import os
import time
from datetime import date
from pathlib import Path

from quant_trader.config import BacktestConfig
from quant_trader.paper.core import PaperTradingCore


def _config(membership: Path) -> BacktestConfig:
    return BacktestConfig(
        start_date=date(2021, 1, 1),
        end_date=date(2021, 12, 31),
        universe=["600519.SH"],
        strategy="dual_ma",
        membership_file=str(membership),
    )


def test_refresh_membership_hot_reload(tmp_path: Path) -> None:
    data_cache = tmp_path / "data_cache"
    data_cache.mkdir(parents=True)
    membership = data_cache / "demo_membership.json"
    membership.write_text(
        json.dumps({"2020-01-02": ["600519.SH"]}, ensure_ascii=False), encoding="utf-8"
    )
    core = PaperTradingCore(_config(membership))

    # 文件未变化：不返回结果
    assert core.refresh_membership() is None

    membership.write_text(
        json.dumps(
            {"2020-01-02": ["600519.SH"], "2021-06-15": ["600519.SH", "000858.SZ"]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    later = time.time() + 5
    os.utime(membership, (later, later))

    info = core.refresh_membership()
    assert info is not None
    assert info["periods"] == 2
    assert info["latest"] == "2021-06-15"
    assert "000858.SZ" in info["union"]
    # 包装策略里的成分表已换新，无需重启会话
    assert core._membership_wrapper.membership.members(date(2021, 6, 15)) == {
        "600519.SH",
        "000858.SZ",
    }
    # 再次调用不会重复加载
    assert core.refresh_membership() is None
