"""Web 控制台测试：配置读写、下载/回测服务与 HTTP 接口。"""

from __future__ import annotations

import json
import threading
import urllib.request
from datetime import date
from pathlib import Path

import pytest

from quant_trader.web.server import create_server
from quant_trader.web.service import WebService


class _DummyTask:
    """最小任务对象，满足服务层对 log / set_progress 的调用。"""

    def __init__(self) -> None:
        self.logs: list[str] = []
        self.progress = 0.0
        self.message = ""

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

    name = service.save_config("web_test", config)
    assert name == "web_test"
    assert "web_test" in service.list_configs()
    assert (tmp_path / "configs" / "web_test.yaml").exists()

    loaded = service.load_config_data("web_test")
    assert loaded["initial_capital"] == 2_000_000
    assert loaded["universe"] == config["universe"]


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

    result = service.run_backtest(payload, _DummyTask())
    assert result["meta"]["strategy"] == "dual_ma"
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

        with urllib.request.urlopen(f"{base}/static/app.js", timeout=5) as response:
            assert response.status == 200
            assert "function init" in response.read().decode("utf-8")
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
