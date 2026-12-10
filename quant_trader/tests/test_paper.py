"""模拟交易：回放、持久化、实时行情与 HTTP 接口测试。"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant_trader.config import BacktestConfig
from quant_trader.data.models import Bar
from quant_trader.paper.session import PaperSessionManager
from quant_trader.web.server import create_server
from quant_trader.web.service import WebService


def _write_csv(cache_dir, symbol: str, frame: pd.DataFrame) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    frame.to_csv(cache_dir / f"{symbol}.csv", index=False)


def _paper_config(cache_dir, symbol: str, **updates) -> dict:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        initial_capital=1_000_000,
        universe=[symbol],
        strategy="dual_ma",
        strategy_params={"short": 3, "long": 8, "weight": 0.5},
        data={"source": "csv", "cache_dir": str(cache_dir), "adjust": "qfq"},
        risk={
            "max_position_pct": 0.6,
            "max_total_position_pct": 0.95,
            "max_drawdown_stop": 0.9,
        },
    )
    data = config.model_dump(mode="json")
    data.update(updates)
    return data


def _wait_status(manager: PaperSessionManager, session_id: str, statuses: set[str], timeout: float = 20.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = manager.get_session(session_id)
        if last["status"] in statuses:
            return last
        time.sleep(0.05)
    raise AssertionError(f"等待状态 {statuses} 超时，最后状态: {last}")


def test_replay_session_finishes_and_persists(tmp_path, sample_bars: pd.DataFrame) -> None:
    cache_dir = tmp_path / "cache"
    _write_csv(cache_dir, "000001.SZ", sample_bars)

    service = WebService(root=tmp_path)
    payload = _paper_config(cache_dir, "000001.SZ")
    payload["paper"] = {"mode": "replay", "speed": 0, "warmup_days": 60}
    session = service.start_paper(payload)
    done = _wait_status(service.paper, session["id"], {"finished", "error"})

    assert done["status"] == "finished", done.get("error")
    assert done["account"]["total_value"] > 0
    assert done["equity"]
    assert done["progress"]["done_days"] == done["progress"]["total_days"]
    assert (tmp_path / "paper_sessions" / f"{session['id']}.json").exists()

    # 重新加载（模拟服务重启）后仍可读取，已完成会话保持 finished
    manager = PaperSessionManager(tmp_path / "paper_sessions")
    restored = manager.get_session(session["id"])
    assert restored["status"] == "finished"
    assert restored["account"]["total_value"] == done["account"]["total_value"]
    assert manager.list_sessions()[0]["id"] == session["id"]


def test_delete_and_batch_sessions(tmp_path, sample_bars: pd.DataFrame) -> None:
    cache_dir = tmp_path / "cache"
    _write_csv(cache_dir, "000001.SZ", sample_bars)
    service = WebService(root=tmp_path)

    def start_finished() -> str:
        payload = _paper_config(cache_dir, "000001.SZ")
        payload["paper"] = {"mode": "replay", "speed": 0, "warmup_days": 60}
        session = service.start_paper(payload)
        done = _wait_status(service.paper, session["id"], {"finished", "error"})
        assert done["status"] == "finished", done.get("error")
        return session["id"]

    first = start_finished()
    second = start_finished()

    service.delete_paper_session(first)
    assert not (tmp_path / "paper_sessions" / f"{first}.json").exists()
    with pytest.raises(FileNotFoundError):
        service.get_paper_session(first)

    result = service.batch_paper_sessions("delete", [second])
    assert result["succeeded"] == [second]
    assert result["errors"] == []
    assert service.list_paper_sessions() == []
    assert not (tmp_path / "paper_sessions" / f"{second}.json").exists()


def test_live_session_with_fake_quotes(tmp_path) -> None:
    cache_dir = tmp_path / "cache"
    dates = pd.bdate_range(end=date.today(), periods=80)
    closes = 10 * np.cumprod(1 + np.linspace(-0.002, 0.003, len(dates)))
    frame = pd.DataFrame(
        {
            "datetime": dates,
            "open": closes,
            "high": closes * 1.01,
            "low": closes * 0.99,
            "close": closes,
            "volume": 1_000_000.0,
            "amount": closes * 1_000_000.0,
        }
    )
    _write_csv(cache_dir, "000001.SZ", frame)

    def provider(symbols, token):
        price = float(frame["close"].iloc[-1])
        return {
            "000001.SZ": Bar(
                symbol="000001.SZ",
                datetime=pd.Timestamp.now().to_pydatetime(),
                open=price,
                high=price,
                low=price,
                close=price,
                volume=1_000_000.0,
                amount=price * 1_000_000.0,
                limit_up=price * 1.1,
                limit_down=price * 0.9,
            )
        }

    manager = PaperSessionManager(tmp_path / "paper_sessions", quote_provider=provider)
    config = BacktestConfig(
        start_date=date.today(),
        end_date=date.today(),
        initial_capital=1_000_000,
        universe=["000001.SZ"],
        strategy="dual_ma",
        strategy_params={"short": 3, "long": 8, "weight": 0.5},
        data={"source": "csv", "cache_dir": str(cache_dir), "adjust": "qfq"},
        risk={"max_position_pct": 0.6, "max_drawdown_stop": 0.9},
    )
    session = manager.start(
        config,
        {"mode": "live", "poll_seconds": 1, "warmup_days": 60},
    )
    try:
        deadline = time.time() + 8
        current = None
        while time.time() < deadline:
            current = manager.get_session(session["id"])
            if current["equity"] and current["progress"]["current_date"]:
                break
            time.sleep(0.1)
        assert current is not None
        assert current["equity"], "实时会话应产生净值点"
        assert current["progress"]["current_date"]
        assert current["mode"] == "live"

        paused = manager.control(session["id"], "pause")
        assert paused["status"] == "paused"
        with pytest.raises(ValueError):
            manager.delete_session(session["id"])
    finally:
        manager.control(session["id"], "stop")
    stopped = manager.get_session(session["id"])
    assert stopped["status"] == "stopped"
    manager.delete_session(session["id"])
    assert manager.list_sessions() == []
    assert not (tmp_path / "paper_sessions" / f"{session['id']}.json").exists()


def test_http_paper_routes(tmp_path, sample_bars: pd.DataFrame, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    cache_dir = tmp_path / "cache"
    _write_csv(cache_dir, "000001.SZ", sample_bars)

    server = create_server("127.0.0.1", 0, WebService())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    try:
        payload = _paper_config(cache_dir, "000001.SZ")
        payload["paper"] = {"mode": "replay", "speed": 0, "warmup_days": 60}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{base}/api/paper/start",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            session = json.loads(response.read().decode("utf-8"))
        assert response.status == 202
        assert session["mode"] == "replay"

        deadline = time.time() + 20
        state = session
        while time.time() < deadline:
            with urllib.request.urlopen(
                f"{base}/api/paper/sessions/{session['id']}", timeout=10
            ) as response:
                state = json.loads(response.read().decode("utf-8"))
            if state["status"] in {"finished", "error"}:
                break
            time.sleep(0.1)
        assert state["status"] == "finished", state.get("error")
        assert state["equity"]

        with urllib.request.urlopen(f"{base}/api/paper/sessions", timeout=5) as response:
            items = json.loads(response.read().decode("utf-8"))
        assert items and items[0]["id"] == session["id"]

        # 控制接口带空 JSON 请求体时，必须消费 body，否则 keep-alive
        # 连接上的下一个请求会被解析成 "{}GET ..." 并返回 501
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            control_body = b"{}"
            conn.request(
                "POST",
                f"/api/paper/{session['id']}/stop",
                body=control_body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(control_body)),
                },
            )
            control_response = conn.getresponse()
            control_response.read()
            assert control_response.status == 200

            conn.request("GET", "/api/paper/sessions")
            list_response = conn.getresponse()
            listed = json.loads(list_response.read().decode("utf-8"))
            assert list_response.status == 200
            assert listed and listed[0]["id"] == session["id"]
        finally:
            conn.close()

        batch_body = json.dumps(
            {"action": "delete", "ids": [session["id"]]}, ensure_ascii=False
        ).encode("utf-8")
        batch_request = urllib.request.Request(
            f"{base}/api/paper/batch",
            data=batch_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(batch_request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["succeeded"] == [session["id"]]
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                f"{base}/api/paper/sessions/{session['id']}", timeout=5
            )
        assert exc_info.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
