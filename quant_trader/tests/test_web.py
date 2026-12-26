"""Web 控制台测试：配置读写、下载/回测服务与 HTTP 接口。"""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import date
from pathlib import Path

import pytest
import pandas as pd

from quant_trader.web.server import create_server
from quant_trader.web.service import WebService


class _DummyTask:
    """最小任务对象，满足服务层对 log / set_progress 的调用。"""

    def __init__(self) -> None:
        self.logs: list[str] = []
        self.progress = 0.0
        self.message = ""
        self.cancel_requested = False

    def raise_if_cancelled(self) -> None:
        """与 Task 保持一致：未请求取消时什么都不做。"""

    def log(self, message: str) -> None:
        self.logs.append(message)

    def set_progress(self, progress: float, message: str | None = None) -> None:
        self.progress = progress
        if message:
            self.message = message


def test_default_config_and_strategies(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    config = service.default_config()

    assert config["start_date"] < config["end_date"]
    assert config["universe"]
    assert config["strategy"] == "dual_ma"
    assert service.build_config(config).strategy == "dual_ma"
    assert "dual_ma" in {item["name"] for item in service.list_strategies()}


def test_save_and_load_yaml_config(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    config = service.default_config()
    config["initial_capital"] = 2_000_000
    config["warmup_days"] = 400
    assert service.build_config(config).warmup_days == 400

    name = service.save_config("web_test", config)
    assert name == "web_test"
    assert "web_test" in service.list_configs()
    assert (tmp_path / "configs" / "web_test.yaml").exists()

    loaded = service.load_config_data("web_test")
    assert loaded["initial_capital"] == 2_000_000
    assert loaded["warmup_days"] == 400
    assert loaded["universe"] == config["universe"]


def test_create_custom_pool(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    created = service.create_custom_pool(
        {"name": "消费白马20", "symbols": "600519, 000858.SZ\n300750 sh600000 920045"}
    )

    assert created["label"] == "消费白马20" and created["count"] == 5
    target = tmp_path / "data_cache" / "消费白马20_membership.json"
    data = json.loads(target.read_text(encoding="utf-8"))
    assert list(data) == ["2017-09-18"]
    assert set(data["2017-09-18"]) == {
        "600519.SH",
        "000858.SZ",
        "300750.SZ",
        "600000.SH",
        "920045.BJ",
    }

    with pytest.raises(ValueError):
        service.create_custom_pool({"name": "消费白马20", "symbols": "600519"})
    with pytest.raises(ValueError):
        service.create_custom_pool({"name": "static_50", "symbols": "600519"})
    with pytest.raises(ValueError):
        service.create_custom_pool({"name": "坏池", "symbols": "abc"})

    items = service.list_membership_files("data_cache")["items"]
    item = next(entry for entry in items if entry["name"] == "消费白马20_membership.json")
    assert item["kind"] == "custom" and item["label"] == "消费白马20"


def test_auto_update_pools_writes_state(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    (tmp_path / "data_cache").mkdir(parents=True, exist_ok=True)

    results = service.auto_update_pools(force=True)

    assert [item["group"] for item in results] == [
        "leader",
        "index",
        "board",
        "static",
    ]
    state = json.loads(
        (tmp_path / "data_cache" / ".pool_auto_update.json").read_text(encoding="utf-8")
    )
    assert state["last"]


def test_submit_rebuild_pools_rejects_unknown_group(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)

    with pytest.raises(ValueError, match="group"):
        service.submit_rebuild_pools({"group": "unknown"})


def test_rebuild_leader_pool_requires_registry(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    data_cache = tmp_path / "data_cache"
    data_cache.mkdir(parents=True, exist_ok=True)
    (data_cache / "leader_dyn_20_3_membership.json").write_text(
        json.dumps({"2020-01-02": ["600519.SH"]}, ensure_ascii=False), encoding="utf-8"
    )

    # 未登记为龙头池（缺 leader_pools.json 条目）时拒绝更新
    with pytest.raises(ValueError, match="未登记为行业龙头池"):
        service.submit_rebuild_pool(
            {"membership_file": "data_cache/leader_dyn_20_3_membership.json"}
        )


def test_delete_custom_pool(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    data_cache = tmp_path / "data_cache"
    data_cache.mkdir(parents=True, exist_ok=True)
    service.create_custom_pool({"name": "临时池", "symbols": "600519 000858"})
    target = data_cache / "临时池_membership.json"
    board_pool = data_cache / "board_cyb_50_membership.json"
    board_pool.write_text(json.dumps({"2017-09-18": ["300001.SZ"]}), encoding="utf-8")
    other_dir = tmp_path / "reports"
    other_dir.mkdir(parents=True, exist_ok=True)
    outside = other_dir / "外部_membership.json"
    outside.write_text(json.dumps({"2017-09-18": ["300001.SZ"]}), encoding="utf-8")
    not_pool = data_cache / "hs300_universe.json"
    not_pool.write_text("{}", encoding="utf-8")

    with pytest.raises(ValueError):
        service.delete_custom_pool({"membership_file": "reports/外部_membership.json"})
    with pytest.raises(ValueError):
        service.delete_custom_pool({"membership_file": "data_cache/hs300_universe.json"})
    with pytest.raises(FileNotFoundError):
        service.delete_custom_pool({"membership_file": "data_cache/不存在_membership.json"})

    result = service.delete_custom_pool({"membership_file": "data_cache/临时池_membership.json"})
    assert result["label"] == "临时池"
    assert not target.exists()

    # 板块池 / 指数成分等内置池同样可删除
    board_result = service.delete_custom_pool(
        {"membership_file": "data_cache/board_cyb_50_membership.json"}
    )
    assert board_result["label"] == "board_cyb_50"
    assert not board_pool.exists()


def test_list_data_uses_index_cache(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    cache = tmp_path / "data_cache"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / "000001_SZ_qfq_xueqiu.parquet"
    pd.DataFrame(
        {"datetime": pd.to_datetime(["2024-01-02", "2024-01-03"]), "close": [1.0, 2.0]}
    ).to_parquet(target, index=False)

    first = service.list_data()
    assert len(first) == 1 and first[0]["rows"] == 2
    assert first[0]["start"] == "2024-01-02" and first[0]["end"] == "2024-01-03"
    assert (cache / ".data_index.json").exists()

    pd.DataFrame(
        {
            "datetime": pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"]),
            "close": [1.0, 2.0, 3.0],
        }
    ).to_parquet(target, index=False)
    refreshed = WebService(root=tmp_path).list_data()
    assert refreshed[0]["rows"] == 3 and refreshed[0]["end"] == "2024-01-04"


def test_membership_detail(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    data_cache = tmp_path / "data_cache"
    data_cache.mkdir(parents=True, exist_ok=True)
    (data_cache / "自选池_membership.json").write_text(
        json.dumps(
            {"2017-09-18": ["600000.SH", "000001.SZ"], "2018-06-11": ["000001.SZ"]}
        ),
        encoding="utf-8",
    )

    detail = service.membership_detail("data_cache/自选池_membership.json")
    assert [period["date"] for period in detail["periods"]] == ["2017-09-18", "2018-06-11"]
    assert detail["periods"][0]["count"] == 2
    assert detail["union"] == ["000001.SZ", "600000.SH"]
    assert detail["union_count"] == 2

    with pytest.raises(ValueError):
        service.membership_detail("data_cache/notes.txt")
    with pytest.raises(FileNotFoundError):
        service.membership_detail("data_cache/不存在_membership.json")


def test_list_fundamentals_pit_summary(tmp_path: Path) -> None:
    directory = tmp_path / "data_fundamentals_pit"
    directory.mkdir()
    (directory / "fundamentals_2023-03-31.csv").write_text(
        "code,report_end,announce_date\n"
        "000001,2023-03-31,2023-04-20\n",
        encoding="utf-8-sig",
    )
    (directory / "fundamentals_2023-06-30.csv").write_text(
        "code,report_end,announce_date\n"
        "000002,2023-06-30,2023-08-25\n",
        encoding="utf-8-sig",
    )
    service = WebService(root=tmp_path)
    items = service.list_fundamentals_files()["items"]
    assert [item["report_range"] for item in items] == ["2023-03-31", "2023-06-30"]
    assert items[0]["rows"] == 1
    assert items[0]["codes"] == 1
    assert items[0]["announce_range"] == "2023-04-20 ~ 2023-04-20"
    assert items[1]["announce_range"] == "2023-08-25 ~ 2023-08-25"


def test_download_and_backtest_with_csv(
    tmp_path: Path,
    sample_bars,
) -> None:
    cache_dir = tmp_path / "cache"
    report_dir = tmp_path / "reports"
    cache_dir.mkdir()
    symbol = "000001.SZ"
    sample_bars.to_csv(cache_dir / f"{symbol}.csv", index=False)

    service = WebService(root=tmp_path)
    config = service.default_config()
    config.update(
        {
            "start_date": "2023-01-01",
            "end_date": "2023-12-31",
            "initial_capital": 1_000_000,
            "universe": [symbol],
            "strategy": "dual_ma",
            "strategy_params": {"short": 3, "long": 8, "weight": 0.5},
            "data": {"source": "csv", "cache_dir": str(cache_dir), "adjust": "qfq", "token": None},
            "risk": {
                "max_position_pct": 0.6,
                "max_total_position_pct": 0.95,
                "max_drawdown_stop": 0.9,
                "stop_loss_pct": None,
                "take_profit_pct": None,
            },
            "report_dir": str(report_dir),
        }
    )
    payload = service.build_config(config).model_dump(mode="json")

    download_result = service.run_download(payload, _DummyTask())
    assert download_result["downloaded"][0]["symbol"] == symbol
    assert download_result["downloaded"][0]["rows"] > 0
    assert download_result["errors"] == []
    assert any(item["symbol"] == symbol for item in download_result["data"])

    # 默认已开启 10 相位 + 多数投票；这里验证单账户口径的次日建议，显式关闭相位平均
    payload.update({"phase_average": False, "phase_count": 0})
    result = service.run_backtest(payload, _DummyTask())
    assert result["meta"]["strategy"] == "dual_ma"
    assert result["meta"]["warmup_days"] == 400
    assert result["equity"]
    assert result["drawdown"]
    report_path = report_dir / result["report"]["name"]
    assert report_path.exists()
    assert "次日交易建议" in report_path.read_text(encoding="utf-8")
    assert result["next_trade"]["signal_date"]
    assert result["next_trade"]["trade_date"] > result["next_trade"]["signal_date"]
    assert isinstance(result["next_trade"]["trades"], list)
    assert result["report"]["url"].startswith("/reports/")
    assert service.resolve_report(result["report"]["name"]) == report_path.resolve()
    reports = service.list_reports(str(report_dir))
    assert reports and reports[0]["name"] == result["report"]["name"]
    assert service.bootstrap()["last_result"] is not None


def test_delete_and_batch_reports(tmp_path: Path) -> None:
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    first = report_dir / "report_a.html"
    second = report_dir / "report_b.html"
    first.write_text("<html>a</html>", encoding="utf-8")
    second.write_text("<html>b</html>", encoding="utf-8")

    service = WebService(root=tmp_path)
    assert {item["name"] for item in service.list_reports()} == {
        "report_a.html",
        "report_b.html",
    }

    assert service.delete_report("report_a.html") == {
        "name": "report_a.html",
        "deleted": True,
    }
    assert not first.exists()
    with pytest.raises(FileNotFoundError):
        service.delete_report("../report_a.html")

    result = service.batch_delete_reports(["report_b.html", "missing.html"])
    assert result["succeeded"] == ["report_b.html"]
    assert result["errors"] and result["errors"][0]["name"] == "missing.html"
    assert not second.exists()
    assert service.list_reports() == []


def test_http_report_delete_routes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    for name in ("report_x.html", "report_y.html"):
        (report_dir / name).write_text("<html></html>", encoding="utf-8")

    server = create_server("127.0.0.1", 0, WebService())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    try:
        request = urllib.request.Request(
            f"{base}/api/reports/report_x.html/delete",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            deleted = json.loads(response.read().decode("utf-8"))
        assert deleted["deleted"] is True
        assert not (report_dir / "report_x.html").exists()

        body = json.dumps({"names": ["report_y.html"]}).encode("utf-8")
        request = urllib.request.Request(
            f"{base}/api/reports/batch",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["succeeded"] == ["report_y.html"]
        assert not (report_dir / "report_y.html").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_trade_calendar_view(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    view = service.trade_calendar_view("2026-12")
    assert view["month"] == "2026-12"
    assert view["days"][0]["date"] == "2026-12-01"
    assert len(view["days"]) == 31
    assert view["status"]
    assert isinstance(view["is_trading_day"], bool)
    with pytest.raises(ValueError):
        service.trade_calendar_view("2026-13")


def test_refresh_trade_calendar_failure(tmp_path: Path) -> None:
    service = WebService(root=tmp_path)
    with pytest.raises(RuntimeError):
        service.refresh_trade_calendar("2026-12")


def test_refresh_trade_calendar_success(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "quant_trader.data.trade_calendar._fetch_akshare",
        lambda: {date(2026, 12, 10), date(2026, 12, 11)},
    )
    service = WebService(root=tmp_path)
    view = service.refresh_trade_calendar("2026-12")
    assert view["count"] == 2
    assert view["start_date"] == "2026-12-10"
    assert view["end_date"] == "2026-12-11"
    assert view["updated_at"]
    assert view["refresh"]["count"] == 2
    assert view["refresh"]["elapsed_ms"] >= 0
    assert (tmp_path / "data_cache" / "trade_calendar.json").exists()


def test_http_bootstrap_and_save_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    server = create_server("127.0.0.1", 0, WebService())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    try:
        with urllib.request.urlopen(f"{base}/api/bootstrap", timeout=5) as response:
            bootstrap = json.loads(response.read().decode("utf-8"))
        assert bootstrap["strategies"]
        assert bootstrap["default_config"]["strategy"]

        with urllib.request.urlopen(f"{base}/", timeout=5) as response:
            html = response.read().decode("utf-8")
        assert "Quant Trader" in html
        assert "/static/app.js" in html
        assert 'id="cfgPoolVolAuto"' in html
        assert 'id="cfgPoolVolWindow"' in html
        assert 'id="cfgDynamicVolTarget"' in html
        assert 'id="cfgDynamicVolLevels"' in html
        assert "留空用默认 7 档" in html
        assert 'value="weighted_vote"' in html
        assert 'value="smooth_weighted_vote"' in html

        with urllib.request.urlopen(f"{base}/static/app.js", timeout=5) as response:
            assert response.status == 200
            app_js = response.read().decode("utf-8")
            assert "function init" in app_js
            assert "pool_vol_window" in app_js
            assert "dynamic_vol_target" in app_js
            assert "dynamic_vol_levels" in app_js
            assert "function parseVolLevels" in app_js
            assert "weighted_vote" in app_js
        with urllib.request.urlopen(f"{base}/static/style.css", timeout=5) as response:
            assert response.status == 200

        with urllib.request.urlopen(
            f"{base}/api/trade-calendar?month=2026-12", timeout=5
        ) as response:
            calendar_view = json.loads(response.read().decode("utf-8"))
        assert calendar_view["month"] == "2026-12"
        assert len(calendar_view["days"]) == 31

        body = json.dumps(
            {"name": "smoke", "config": bootstrap["default_config"]},
            ensure_ascii=False,
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{base}/api/configs",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            saved = json.loads(response.read().decode("utf-8"))
        assert saved["name"] == "smoke"
        assert (tmp_path / "configs" / "smoke.yaml").exists()

        with urllib.request.urlopen(f"{base}/api/configs/smoke", timeout=5) as response:
            loaded = json.loads(response.read().decode("utf-8"))
        assert loaded["strategy"] == bootstrap["default_config"]["strategy"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_run_config_items_lists_phase_and_overrides(tmp_path: Path) -> None:
    """报告里的运行配置块应记录相位口径，并只列与默认值不同的策略参数。"""

    from quant_trader.web.service import _run_config_items

    service = WebService(root=tmp_path)
    cfg = service.build_config(
        {
            "start_date": "2024-01-02",
            "end_date": "2024-06-28",
            "universe": ["600000.SH", "000001.SZ"],
            "strategy": "multi_factor",
            # num_stocks 偏离默认 10；max_per_industry 与默认 2 相同，应被省略
            "strategy_params": {"num_stocks": 15, "max_per_industry": 2},
        }
    )
    items = dict(
        _run_config_items(
            cfg, strategy_label="多因子", phase_count=10, return_mode="vote"
        )
    )
    assert items["相位平均"].startswith("10 相位")
    assert "投票阈值" in items["相位平均"]
    assert items["策略参数"] == "num_stocks=15"
    assert items["标的池"].startswith("自选 2 只")


def test_run_config_items_pool_vol_auto(tmp_path: Path) -> None:
    """报告明确区分池定标窗口、组合波动窗口与冷启动目标。"""

    from quant_trader.web.service import _run_config_items

    service = WebService(root=tmp_path)
    cfg = service.build_config(
        {
            "start_date": "2024-01-02",
            "end_date": "2024-06-28",
            "universe": ["600000.SH", "000001.SZ"],
            "portfolio_vol_target": 0.15,
            "vol_window": 20,
            "pool_vol_auto": True,
            "pool_vol_window": 126,
        }
    )
    items = dict(_run_config_items(cfg))
    assert "池 126 日定标" in items["风控"]
    assert "冷启动 15%" in items["风控"]
    assert "组合 20 日窗口" in items["风控"]


def test_dynamic_vol_target_report_and_phase_conflict(tmp_path: Path) -> None:
    from quant_trader.web.service import _run_config_items

    service = WebService(root=tmp_path)
    payload = {
        "start_date": "2024-01-02",
        "end_date": "2024-06-28",
        "universe": ["600000.SH"],
        "portfolio_vol_target": 0.18,
        "dynamic_vol_target": True,
    }
    cfg = service.build_config(payload)
    items = dict(_run_config_items(cfg))
    assert "绩效动态" in items["风控"]
    assert "252 日夏普/卡玛" in items["风控"]
    assert "初始 18%" in items["风控"]

    with pytest.raises(ValueError, match="仅支持静态多数投票"):
        service._run_backtest_phase_average(
            payload, _DummyTask(), phase_count=2, return_mode="median"
        )


def test_run_config_items_single_phase(tmp_path: Path) -> None:
    """未启用相位平均时明确标注为单相位，避免与相位平均结果混淆。"""

    from quant_trader.web.service import _run_config_items

    service = WebService(root=tmp_path)
    cfg = service.build_config(
        {
            "start_date": "2024-01-02",
            "end_date": "2024-06-28",
            "universe": ["600000.SH"],
            "strategy": "momentum",
        }
    )
    items = dict(_run_config_items(cfg))
    assert "单相位" in items["相位平均"]
    assert items["策略参数"] == "全部使用默认值"
