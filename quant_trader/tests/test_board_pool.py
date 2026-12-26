"""板块池 / 静态抽样池重建逻辑的单元测试。"""

from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from quant_trader.data.board_pool import parse_pool_stem, rebuild


def _write_cap(cache_dir, code, market, caps: dict[str, float]) -> None:
    target = cache_dir / "marketcap_hist" / f"{code}_{market}.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(
        {
            "datetime": pd.to_datetime(sorted(caps)),
            "total_mv": [caps[key] for key in sorted(caps)],
        }
    )
    frame.to_parquet(target, index=False)


def test_parse_pool_stem() -> None:
    board = parse_pool_stem("board_cyb_50_membership")
    assert board and board["kind"] == "board" and board["size"] == 50
    assert board["prefixes"] == ("300", "301")
    static = parse_pool_stem("static_20_s7_membership")
    assert static and static["kind"] == "static" and static["seed"] == 7
    annual = parse_pool_stem("board_mom_y_300_membership")
    assert annual and annual["board"] == "mom_y" and annual["size"] == 300
    assert annual["label"] == "动量年更宽池300只"
    assert parse_pool_stem("leader_dyn_20_3_membership") is None
    assert parse_pool_stem("hs300_membership") is None


def test_momentum_annual_pool_uses_june_dates(tmp_path) -> None:
    """动量年更宽池只在每年 6 月的调样日重排（而非半年一次）。"""

    cache = tmp_path / "data_cache"
    for offset, code in enumerate(["600000", "600001", "600002"]):
        cap = 5e10 - offset * 1e10
        _write_cap(cache, code, "SH", {"2017-05-31": cap, "2018-06-01": cap})

    pool = cache / "board_mom_y_3_membership.json"
    result = rebuild(pool, cache, date(2018, 7, 10), start=date(2017, 6, 1))

    assert result["kind"] == "board" and result["periods"] == 3
    data = json.loads(pool.read_text(encoding="utf-8"))
    assert sorted(data) == ["2017-06-01", "2017-06-12", "2018-06-11"]
    assert all(len(symbols) == 3 for symbols in data.values())


def test_board_rebuild_ranks_by_cap(tmp_path) -> None:
    cache = tmp_path / "data_cache"
    _write_cap(cache, "300001", "SZ", {"2017-09-01": 1e10, "2018-07-01": 1e10})
    _write_cap(cache, "300002", "SZ", {"2017-09-01": 3e10, "2018-07-01": 2e10})
    _write_cap(cache, "300003", "SZ", {"2017-09-01": 2e10, "2018-07-01": 3e10})
    _write_cap(cache, "600000", "SH", {"2017-09-01": 9e10, "2018-07-01": 9e10})

    pool = cache / "board_cyb_2_membership.json"
    result = rebuild(pool, cache, date(2018, 7, 10))

    assert result["kind"] == "board" and result["changed"] is True
    data = json.loads(pool.read_text(encoding="utf-8"))
    assert sorted(data) == ["2017-09-18", "2017-12-11", "2018-06-11"]
    assert data["2017-09-18"] == ["300002.SZ", "300003.SZ"]
    assert data["2017-09-18"] == ["300002.SZ", "300003.SZ"]
    assert data["2018-06-11"] == ["300002.SZ", "300003.SZ"]

    again = rebuild(pool, cache, date(2018, 7, 10))
    assert again["changed"] is False


def test_pool_excludes_non_stock_symbols(tmp_path) -> None:
    """市值缓存里混入的指数 / 重复标的（如 000001.SH）不应进入板块池与静态池。"""

    cache = tmp_path / "data_cache"
    _write_cap(cache, "000001", "SZ", {"2017-09-01": 1e10})
    _write_cap(cache, "000002", "SZ", {"2017-09-01": 2e10})
    _write_cap(cache, "000016", "SH", {"2017-09-01": 9e11})

    board = cache / "board_sz_main_2_membership.json"
    rebuild(board, cache, date(2017, 12, 20))
    assert json.loads(board.read_text(encoding="utf-8"))["2017-09-18"] == [
        "000002.SZ",
        "000001.SZ",
    ]

    static = cache / "static_2_s1_membership.json"
    rebuild(static, cache, date(2017, 12, 20))
    picked = json.loads(static.read_text(encoding="utf-8"))["2017-09-18"]
    assert picked and all(symbol.endswith(".SZ") for symbol in picked)


def test_static_rebuild_is_deterministic(tmp_path) -> None:
    cache = tmp_path / "data_cache"
    for offset, code in enumerate(["000001", "000002", "000003", "000004", "000005"]):
        _write_cap(cache, code, "SZ", {"2017-09-01": float(offset + 1)})

    pool = cache / "static_3_s7_membership.json"
    first = rebuild(pool, cache, date(2018, 1, 10))
    second = rebuild(pool, cache, date(2018, 1, 10))
    assert first["count"] == 3 and first["changed"] is True
    assert second["changed"] is False
    assert len(json.loads(pool.read_text(encoding="utf-8"))["2017-09-18"]) == 3


def test_static_rebuild_rejects_too_few(tmp_path) -> None:
    cache = tmp_path / "data_cache"
    _write_cap(cache, "000001", "SZ", {"2017-09-01": 1.0})
    with pytest.raises(ValueError):
        rebuild(cache / "static_5_s1_membership.json", cache, date(2018, 1, 10))
