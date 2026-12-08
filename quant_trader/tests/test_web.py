"""Web 控制台测试：配置读写、下载/回测服务与 HTTP 接口。"""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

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
    assert result["report"]["url"].startswith("/reports/")
    assert service.resolve_report(result["report"]["name"]) == report_path.resolve()
    reports = service.list_reports(str(report_dir))
    assert reports and reports[0]["name"] == result["report"]["name"]
    assert service.bootstrap()["last_result"] is not None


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
