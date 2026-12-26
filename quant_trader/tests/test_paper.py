"""模拟交易：回放、持久化、实时行情与 HTTP 接口测试。"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from quant_trader.config import BacktestConfig
from quant_trader.data.models import Bar, Order, OrderSide
from quant_trader.data.trade_calendar import TradeCalendar
from quant_trader.paper.core import PaperTradingCore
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


def test_live_session_with_fake_quotes(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(TradeCalendar, "is_trading_time", lambda self, now: True)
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
                prev_close=price / 1.01,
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
        quotes = current.get("quotes") or []
        assert quotes and quotes[0]["symbol"] == "000001.SZ"
        assert quotes[0]["source"] == "live"
        assert quotes[0]["prev_close"] is not None
        assert quotes[0]["change_pct"] is not None
        assert current.get("quotes_updated_at")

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


def test_trading_time_windows(tmp_path) -> None:
    calendar = TradeCalendar(tmp_path, fetcher=lambda: {date(2026, 12, 10)})

    def at(hour: int, minute: int) -> datetime:
        return datetime(2026, 12, 10, hour, minute)  # 周四

    assert not calendar.is_trading_time(at(9, 29))
    assert calendar.is_trading_time(at(9, 30))
    assert calendar.is_trading_time(at(11, 29))
    assert not calendar.is_trading_time(at(11, 30))
    assert not calendar.is_trading_time(at(12, 30))
    assert calendar.is_trading_time(at(13, 0))
    assert calendar.is_trading_time(at(14, 59))
    assert not calendar.is_trading_time(at(15, 0))
    assert not calendar.is_trading_time(datetime(2026, 12, 12, 10, 0))  # 周六


def test_trading_calendar_holiday(tmp_path) -> None:
    calendar = TradeCalendar(
        tmp_path,
        fetcher=lambda: {date(2026, 12, 9), date(2026, 12, 11)},
    )
    assert not calendar.is_trading_day(date(2026, 12, 10))
    assert not calendar.is_trading_time(datetime(2026, 12, 10, 10, 0))
    assert calendar.is_trading_day(date(2026, 12, 11))
    assert calendar.next_trading_day(date(2026, 12, 9)) == date(2026, 12, 11)
    assert calendar.next_trading_day(date(2026, 12, 11)) is None


def test_trading_calendar_uses_cache(tmp_path) -> None:
    today = date.today()
    calls = []

    def fetcher():
        calls.append(1)
        return {today}

    first = TradeCalendar(tmp_path, fetcher=fetcher)
    assert first.is_trading_day(today)
    assert (tmp_path / "trade_calendar.json").exists()

    def fail():
        raise AssertionError("命中缓存后不应再联网")

    second = TradeCalendar(tmp_path, fetcher=fail)
    assert second.is_trading_day(today)
    assert len(calls) == 1


def test_trading_calendar_refresh(tmp_path) -> None:
    calls = []

    def fetcher():
        calls.append(1)
        return {date(2026, 12, 10), date(2026, 12, 11)}

    calendar = TradeCalendar(tmp_path, fetcher=fetcher)
    assert calendar.refresh() is True
    info = calendar.info()
    assert info["loaded"] is True
    assert info["count"] == 2
    assert info["updated_at"]
    assert calendar.refresh() is True
    assert len(calls) == 2


def test_trading_calendar_refresh_failure(tmp_path) -> None:
    calendar = TradeCalendar(tmp_path, fetcher=lambda: None)
    assert calendar.refresh() is False


def test_live_outside_hours_only_updates_quotes(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(TradeCalendar, "is_trading_time", lambda self, now: False)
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
    price = float(frame["close"].iloc[-1])

    def provider(symbols, token):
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
                prev_close=price / 1.01,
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
            if current["quotes"]:
                break
            time.sleep(0.1)
        assert current is not None
        assert current["quotes"], "非交易时段仍应刷新行情展示"
        assert current["trades"] == [], "非交易时段不应产生成交"
    finally:
        manager.control(session["id"], "stop")
    manager.delete_session(session["id"])


def test_paper_core_stop_orders_deduplicated() -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        initial_capital=100_000,
        universe=["000001.SZ"],
        strategy="dual_ma",
        risk={"max_drawdown_stop": 0.9, "stop_loss_pct": 0.05, "take_profit_pct": 0.2},
    )
    core = PaperTradingCore(config)
    position = core.account.get_position("000001.SZ")
    position.quantity = 100
    position.available = 100
    position.avg_price = 10.0
    position.last_price = 9.0

    now = datetime(2026, 12, 10, 10, 0)
    bars = {
        "000001.SZ": Bar(
            symbol="000001.SZ",
            datetime=now,
            open=9.0,
            high=9.2,
            low=8.8,
            close=9.0,
            volume=1_000_000,
            amount=9_000_000,
        )
    }

    core.check_stops(now, bars)
    assert len(core.pending) == 1
    assert core.pending[0].side == OrderSide.SELL
    assert core.pending[0].reason == "止损"
    assert core.pending[0].quantity == 100
    assert core.pending[0].retry_until_filled is True

    # 已有待卖委托时不重复下单
    core.check_stops(now, bars)
    assert len(core.pending) == 1

    # 上一张卖单被撮合或撤销后，条件仍满足则重新生成
    core.pending.clear()
    core.check_stops(now, bars)
    assert len(core.pending) == 1

    # 止盈同样生效
    position.last_price = 12.5
    core.pending.clear()
    core.check_stops(now, bars)
    assert core.pending[0].reason == "止盈"


def test_paper_core_matches_at_latest_price() -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        initial_capital=100_000,
        universe=["000001.SZ"],
        strategy="dual_ma",
    )
    core = PaperTradingCore(config)
    position = core.account.get_position("000001.SZ")
    position.quantity = 100
    position.available = 100
    position.avg_price = 10.0
    position.last_price = 10.8
    core.pending.append(
        Order("sell-1", "000001.SZ", OrderSide.SELL, 100)
    )
    now = datetime(2026, 12, 10, 10, 0)
    bars = {
        "000001.SZ": Bar(
            symbol="000001.SZ",
            datetime=now,
            open=10.0,
            high=11.0,
            low=9.5,
            close=10.8,
            volume=1_000_000,
            amount=10_800_000,
        )
    }
    core.match_pending(now, bars)
    assert core.account.trades
    # 实时撮合按最新价 10.8 成交，而不是开盘价 10.0（滑点取配置值，不写死）
    trade = core.account.trades[-1]
    assert abs(trade.price - 10.8 * (1 - config.cost.slippage_bps / 10_000)) < 1e-6


def test_paper_core_defers_fill_to_next_trading_day() -> None:
    config = BacktestConfig(
        start_date=date(2023, 1, 1),
        end_date=date(2023, 12, 31),
        initial_capital=100_000,
        universe=["000001.SZ"],
        strategy="dual_ma",
        risk={"max_position_pct": 0.5, "max_drawdown_stop": 0.9},
    )
    core = PaperTradingCore(config)

    class _Feed:
        symbols: list[str] = []

    ctx = core.bind(_Feed())
    signal_at = datetime(2026, 12, 10, 14, 50)
    ctx.current_dt = signal_at
    bars = {
        "000001.SZ": Bar(
            symbol="000001.SZ",
            datetime=signal_at,
            open=10.0,
            high=10.2,
            low=9.9,
            close=10.0,
            volume=1_000_000,
            amount=10_000_000,
        )
    }
    ctx.current_bars = bars
    core._submit_order(
        Order(
            order_id="t1-buy",
            symbol="000001.SZ",
            side=OrderSide.BUY,
            quantity=100,
            created_at=signal_at,
        )
    )
    assert len(core.pending) == 1

    # 信号当日不成交：与回测「T 日信号、T+1 开盘成交」口径一致
    core.match_pending(signal_at, bars)
    assert core.account.trades == []
    assert len(core.pending) == 1

    # 次一交易日首次报价成交，价格基准为撮合时的最新价
    next_day = datetime(2026, 12, 11, 9, 31)
    next_bars = {
        "000001.SZ": Bar(
            symbol="000001.SZ",
            datetime=next_day,
            open=10.5,
            high=10.6,
            low=10.4,
            close=10.5,
            volume=1_000_000,
            amount=10_500_000,
        )
    }
    core.match_pending(next_day, next_bars)
    assert core.account.trades
    trade = core.account.trades[-1]
    assert abs(trade.price - 10.5 * (1 + config.cost.slippage_bps / 10_000)) < 1e-6
    assert core.pending == []


def test_paper_normalize_options_allows_zero_warmup() -> None:
    options = PaperSessionManager._normalize_options(
        {"mode": "replay", "speed": 0, "warmup_days": 0}
    )
    assert options["warmup_days"] == 0


def test_live_checks_stops_every_poll(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(TradeCalendar, "is_trading_time", lambda self, now: True)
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
    price = float(frame["close"].iloc[-1])

    def provider(symbols, token):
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
                prev_close=price / 1.01,
            )
        }

    calls = []
    original = PaperTradingCore.check_stops

    def counting(self, dt, bars):
        calls.append(dt)
        return original(self, dt, bars)

    monkeypatch.setattr(PaperTradingCore, "check_stops", counting)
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
        deadline = time.time() + 10
        while time.time() < deadline and len(calls) < 3:
            time.sleep(0.1)
        assert len(calls) >= 3, f"止损检查应每个轮询周期执行，实际 {len(calls)} 次"
    finally:
        manager.control(session["id"], "stop")
    manager.delete_session(session["id"])


def test_live_session_uses_qmt_quote_source(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(TradeCalendar, "is_trading_time", lambda self, now: True)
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
    price = float(frame["close"].iloc[-1])
    created: list = []

    class FakeQmtProvider:
        def __init__(self, log=None) -> None:
            self.closed = False
            created.append(self)

        def __call__(self, symbols, token=None):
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
                    prev_close=price / 1.01,
                )
            }

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr("quant_trader.paper.live.QmtQuoteProvider", FakeQmtProvider)
    manager = PaperSessionManager(tmp_path / "paper_sessions")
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
        {"mode": "live", "quote_source": "qmt", "poll_seconds": 1, "warmup_days": 60},
    )
    try:
        assert session["paper"]["quote_source"] == "qmt"
        deadline = time.time() + 8
        current = None
        while time.time() < deadline:
            current = manager.get_session(session["id"])
            if current["quotes"]:
                break
            time.sleep(0.1)
        assert current is not None
        assert current["quotes"], "QMT 报价源应产生实时报价"
        assert current["quotes"][0]["source"] == "live"
        assert created, "应通过 QmtQuoteProvider 获取报价"
    finally:
        manager.control(session["id"], "stop")
    manager.delete_session(session["id"])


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
