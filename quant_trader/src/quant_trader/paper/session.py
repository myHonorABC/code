"""模拟交易会话与生命周期管理。

``PaperSession`` 保存可被 Web 轮询的实时状态；``PaperSessionManager`` 负责
创建会话、启动后台线程、暂停/继续/停止，以及服务重启后的恢复。
"""

from __future__ import annotations

import copy
import math
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from quant_trader.config import BacktestConfig
from quant_trader.paper.store import SessionStore

STATUS_TEXT = {
    "pending": "排队中",
    "running": "运行中",
    "paused": "已暂停",
    "stopped": "已停止",
    "finished": "已完成",
    "error": "失败",
}

_MAX_LOGS = 1000
_MAX_TRADES = 5000
_MAX_EQUITY = 5000


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class PaperSession:
    """单个模拟交易会话的线程安全状态。"""

    def __init__(
        self,
        session_id: str,
        config: dict[str, Any],
        paper: dict[str, Any],
        store: SessionStore,
    ) -> None:
        self.id = session_id
        self.mode = str(paper.get("mode") or "replay")
        self.status = "pending"
        self.created_at = _now_text()
        self.updated_at = self.created_at
        self.config = config
        self.paper = paper
        self.progress: dict[str, Any] = {
            "current_date": None,
            "done_days": 0,
            "total_days": 0,
            "percent": 0.0,
        }
        initial = float(config.get("initial_capital") or 0.0)
        self.account: dict[str, Any] = {
            "initial_capital": initial,
            "cash": initial,
            "market_value": 0.0,
            "total_value": initial,
            "total_return": 0.0,
            "drawdown": 0.0,
            "position_count": 0,
            "trade_count": 0,
        }
        self.positions: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.equity: list[dict[str, Any]] = []
        self.quotes: list[dict[str, Any]] = []
        self.quotes_updated_at: str | None = None
        self.logs: list[str] = []
        self.error: str | None = None
        self.restored = False

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread: threading.Thread | None = None
        self._store = store
        self._trade_cursor = 0
        self._last_persist = 0.0

    # ------------------------------------------------------------------ 事件
    @property
    def stop_event(self) -> threading.Event:
        return self._stop

    @property
    def pause_event(self) -> threading.Event:
        return self._pause

    @property
    def current_date(self) -> date | None:
        with self._lock:
            raw = self.progress.get("current_date")
        if not raw:
            return None
        try:
            return date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None

    # ------------------------------------------------------------------ 状态
    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": 1,
                "id": self.id,
                "mode": self.mode,
                "status": self.status,
                "status_text": STATUS_TEXT.get(self.status, self.status),
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "config": copy.deepcopy(self.config),
                "paper": copy.deepcopy(self.paper),
                "progress": copy.deepcopy(self.progress),
                "account": copy.deepcopy(self.account),
                "positions": [dict(item) for item in self.positions],
                "trades": [dict(item) for item in self.trades],
                "equity": [dict(item) for item in self.equity],
                "quotes": [dict(item) for item in self.quotes],
                "quotes_updated_at": self.quotes_updated_at,
                "logs": list(self.logs),
                "error": self.error,
                "restored": self.restored,
            }

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "mode": self.mode,
                "status": self.status,
                "status_text": STATUS_TEXT.get(self.status, self.status),
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "progress": copy.deepcopy(self.progress),
                "total_value": self.account.get("total_value", 0.0),
                "total_return": self.account.get("total_return", 0.0),
                "restored": self.restored,
            }

    def log(self, message: str) -> None:
        with self._lock:
            self.logs.append(f"[{datetime.now():%H:%M:%S}] {message}")
            if len(self.logs) > _MAX_LOGS:
                del self.logs[:-_MAX_LOGS]
            self.updated_at = _now_text()

    def _set_status(self, status: str, message: str | None = None) -> None:
        with self._lock:
            self.status = status
            self.updated_at = _now_text()
        if message:
            self.log(message)

    def mark_running(self) -> None:
        self._set_status("running")

    def mark_paused(self) -> None:
        self._pause.set()
        self._set_status("paused", "会话已暂停")

    def resume(self) -> None:
        self._pause.clear()
        self._set_status("running", "会话继续")

    def stop(self) -> None:
        self._stop.set()
        self._pause.set()
        if self.status not in {"finished", "error"}:
            self._set_status("stopped", "会话已停止")
        self.persist(force=True)

    def mark_finished(self) -> None:
        self._set_status("finished", "回放已完成")
        self.persist(force=True)

    def mark_error(self, exc: Exception) -> None:
        with self._lock:
            self.status = "error"
            self.error = f"{type(exc).__name__}: {exc}"
            self.updated_at = _now_text()
        self.log(f"会话失败：{self.error}")
        self.persist(force=True)

    def mark_restored(self) -> None:
        """服务重启后加载：运行中的会话转为暂停，等待用户继续。"""

        with self._lock:
            was_active = self.status in {"running", "pending"}
            self.status = "paused"
            self.restored = True
            self.updated_at = _now_text()
        if was_active:
            self.log("服务重启，会话已暂停，可点击继续")
        self.persist(force=True)

    # ------------------------------------------------------------------ 状态更新
    def update_from_account(
        self,
        dt: datetime,
        account: Any,
        done_days: int | None = None,
        total_days: int | None = None,
    ) -> None:
        """把引擎/撮合核心的账户状态同步到可轮询的会话状态。"""

        initial = float(self.config.get("initial_capital") or account.initial_capital or 0.0)
        with self._lock:
            total_value = float(account.total_value)
            positions = []
            for position in account.positions.values():
                if position.quantity <= 0:
                    continue
                positions.append(
                    {
                        "symbol": position.symbol,
                        "quantity": int(position.quantity),
                        "available": int(position.available),
                        "avg_price": round(float(position.avg_price), 4),
                        "last_price": round(float(position.last_price), 4),
                        "market_value": round(float(position.market_value), 2),
                        "unrealized_pnl": round(float(position.unrealized_pnl), 2),
                        "pnl_pct": round(float(position.pnl_pct), 6),
                    }
                )
            self.positions = positions

            new_trades = account.trades[self._trade_cursor :]
            for trade in new_trades:
                self.trades.append(self._trade_dict(trade))
            self._trade_cursor = len(account.trades)
            if len(self.trades) > _MAX_TRADES:
                del self.trades[:-_MAX_TRADES]

            label = (
                dt.strftime("%Y-%m-%d")
                if self.mode == "replay"
                else dt.strftime("%Y-%m-%d %H:%M")
            )
            value = total_value / initial if initial else 0.0
            if self.equity and self.equity[-1].get("date") == label:
                self.equity[-1]["value"] = round(value, 6)
            else:
                self.equity.append({"date": label, "value": round(value, 6)})
            if len(self.equity) > _MAX_EQUITY:
                del self.equity[:-_MAX_EQUITY]

            peak = max((float(item["value"]) for item in self.equity), default=value)
            drawdown = (value / peak - 1.0) if peak else 0.0
            self.account = {
                "initial_capital": round(initial, 2),
                "cash": round(float(account.cash), 2),
                "market_value": round(float(account.market_value), 2),
                "total_value": round(total_value, 2),
                "total_return": round(total_value / initial - 1.0, 6) if initial else 0.0,
                "drawdown": round(drawdown, 6),
                "position_count": len(positions),
                "trade_count": len(self.trades),
            }

            if self.mode == "replay":
                done = int(done_days or 0)
                total = int(total_days or 0)
                self.progress = {
                    "current_date": dt.strftime("%Y-%m-%d"),
                    "done_days": done,
                    "total_days": total,
                    "percent": round(done / total, 4) if total else 0.0,
                }
            else:
                self.progress = {
                    "current_date": dt.strftime("%Y-%m-%d %H:%M"),
                    "done_days": 0,
                    "total_days": 0,
                    "percent": 0.0,
                }
            self.updated_at = _now_text()

    def update_quotes(
        self,
        dt: datetime,
        bars: dict[str, Any],
        live_symbols: set[str] | None = None,
    ) -> None:
        """更新实时报价快照，供页面展示标的股票最新价格。"""

        live = live_symbols or set()
        quotes: list[dict[str, Any]] = []
        for symbol in sorted(bars):
            bar = bars[symbol]
            close = float(bar.close)
            prev_close = getattr(bar, "prev_close", None)
            if prev_close is not None:
                prev_close = float(prev_close)
                if not math.isfinite(prev_close) or prev_close <= 0:
                    prev_close = None
            change = close - prev_close if prev_close is not None else None
            change_pct = change / prev_close if change is not None else None
            quote_time = getattr(bar, "datetime", None) or dt
            quotes.append(
                {
                    "symbol": symbol,
                    "price": round(close, 3),
                    "prev_close": round(prev_close, 3) if prev_close is not None else None,
                    "change": round(change, 3) if change is not None else None,
                    "change_pct": round(change_pct, 6) if change_pct is not None else None,
                    "open": round(float(bar.open), 3),
                    "high": round(float(bar.high), 3),
                    "low": round(float(bar.low), 3),
                    "volume": round(float(bar.volume), 2),
                    "amount": round(float(bar.amount), 2),
                    "time": quote_time.strftime("%H:%M:%S")
                    if hasattr(quote_time, "strftime")
                    else str(quote_time),
                    "source": "live" if symbol in live else "fallback",
                }
            )
        with self._lock:
            self.quotes = quotes
            self.quotes_updated_at = dt.strftime("%Y-%m-%d %H:%M:%S")
            self.updated_at = _now_text()

    @staticmethod
    def _trade_dict(trade: Any) -> dict[str, Any]:
        return {
            "datetime": trade.datetime.strftime("%Y-%m-%d %H:%M")
            if getattr(trade.datetime, "hour", 0) or getattr(trade.datetime, "minute", 0)
            else trade.datetime.strftime("%Y-%m-%d"),
            "symbol": trade.symbol,
            "side": trade.side.value,
            "quantity": int(trade.quantity),
            "price": round(float(trade.price), 4),
            "amount": round(float(trade.amount), 2),
            "commission": round(float(trade.commission), 2),
            "tax": round(float(trade.tax), 2),
            "cost": round(float(trade.total_cost), 2),
        }

    # ------------------------------------------------------------------ 持久化
    def persist(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_persist < 1.0:
            return
        self._last_persist = now
        data = self.to_dict()
        try:
            self._store.save(data)
        except OSError:
            pass

    # ------------------------------------------------------------------ 恢复
    def load_account(self, account: Any) -> None:
        """实时会话恢复：用持久化状态重建账户。"""

        from quant_trader.data.models import OrderSide, Trade

        with self._lock:
            account.cash = float(self.account.get("cash", account.cash))
            for item in self.positions:
                position = account.get_position(item["symbol"])
                position.quantity = int(item.get("quantity", 0))
                position.available = int(item.get("available", 0))
                position.avg_price = float(item.get("avg_price", 0.0))
                position.last_price = float(item.get("last_price", 0.0))
            trades: list[Trade] = []
            for index, item in enumerate(self.trades):
                try:
                    trade_dt = datetime.fromisoformat(str(item.get("datetime")))
                except ValueError:
                    continue
                trades.append(
                    Trade(
                        trade_id=f"restored-{index}",
                        order_id="restored",
                        symbol=str(item.get("symbol")),
                        side=OrderSide(str(item.get("side"))),
                        quantity=int(item.get("quantity", 0)),
                        price=float(item.get("price", 0.0)),
                        commission=float(item.get("commission", 0.0)),
                        tax=float(item.get("tax", 0.0)),
                        datetime=trade_dt,
                    )
                )
            account.trades = trades
            self._trade_cursor = len(trades)

    @classmethod
    def from_dict(cls, data: dict[str, Any], store: SessionStore) -> "PaperSession":
        session = cls(
            str(data["id"]),
            data.get("config") or {},
            data.get("paper") or {},
            store,
        )
        with session._lock:
            session.status = str(data.get("status") or "paused")
            session.created_at = str(data.get("created_at") or session.created_at)
            session.updated_at = str(data.get("updated_at") or session.updated_at)
            session.progress = {**session.progress, **(data.get("progress") or {})}
            session.account = {**session.account, **(data.get("account") or {})}
            session.positions = list(data.get("positions") or [])
            session.trades = list(data.get("trades") or [])
            session.equity = list(data.get("equity") or [])
            session.quotes = list(data.get("quotes") or [])
            session.quotes_updated_at = data.get("quotes_updated_at")
            session.logs = list(data.get("logs") or [])
            session.error = data.get("error")
            session.restored = bool(data.get("restored"))
            session._trade_cursor = len(session.trades)
        return session


class PaperSessionManager:
    """模拟交易会话管理器（同一时间只允许一个活动会话）。"""

    def __init__(
        self,
        root: str | Path,
        quote_provider: Callable[[list[str], str | None], dict[str, Any]] | None = None,
    ) -> None:
        self.store = SessionStore(root)
        self._quote_provider = quote_provider
        self._sessions: dict[str, PaperSession] = {}
        self._lock = threading.Lock()
        self._load_existing()

    def _load_existing(self) -> None:
        for data in self.store.list():
            try:
                session = PaperSession.from_dict(data, self.store)
            except Exception:  # noqa: BLE001 - 单个损坏文件不影响其他会话
                continue
            if session.status in {"running", "pending", "paused"}:
                session.mark_restored()
            self._sessions[session.id] = session

    # ------------------------------------------------------------------ 查询
    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            sessions = list(self._sessions.values())
        sessions.sort(key=lambda item: item.updated_at, reverse=True)
        return [item.summary() for item in sessions]

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._get(session_id).to_dict()

    def _get(self, session_id: str) -> PaperSession:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise FileNotFoundError(f"模拟交易会话不存在: {session_id}")
        return session

    def _has_active(self) -> bool:
        with self._lock:
            return any(
                item.status in {"running", "pending", "paused"}
                for item in self._sessions.values()
            )

    # ------------------------------------------------------------------ 生命周期
    def start(self, config: BacktestConfig, options: dict[str, Any]) -> dict[str, Any]:
        paper = self._normalize_options(options)
        if self._has_active():
            raise ValueError("已有模拟交易会话在运行或暂停中，请先停止后再启动")

        today = date.today()
        if paper["mode"] == "live":
            config = config.model_copy(
                update={"start_date": today, "end_date": today}
            )
        session = PaperSession(
            uuid.uuid4().hex[:12],
            config.model_dump(mode="json"),
            paper,
            self.store,
        )
        mode_label = "日线回放" if paper["mode"] == "replay" else "实时行情"
        session.log(
            f"会话已创建：{mode_label} | 策略 {config.strategy} | "
            f"标的 {len(config.universe)} 个 | 初始资金 {config.initial_capital:,.0f}"
        )
        session.persist(force=True)
        with self._lock:
            self._sessions[session.id] = session
        self._spawn(session, resume=False)
        return session.to_dict()

    def control(self, session_id: str, action: str) -> dict[str, Any]:
        session = self._get(session_id)
        if action == "pause":
            if session.status != "running":
                raise ValueError("当前会话不在运行中，无法暂停")
            session.mark_paused()
            session.persist(force=True)
        elif action == "resume":
            if session.status != "paused":
                raise ValueError("当前会话不在暂停状态，无法继续")
            if self._has_other_active(session):
                raise ValueError("已有其他模拟交易会话在运行，无法继续")
            session.resume()
            thread = session._thread
            if thread is None or not thread.is_alive():
                # 服务重启后的会话：需要重新构造运行器并恢复
                if session.mode == "replay":
                    session.log("正在快速重建回放进度…")
                self._spawn(session, resume=True)
            else:
                session.persist(force=True)
        elif action == "stop":
            session.stop()
        else:
            raise ValueError(f"不支持的控制操作: {action}")
        return session.to_dict()

    def delete_session(self, session_id: str) -> None:
        """删除已结束的会话（运行中/暂停中需先停止）。"""

        session = self._get(session_id)
        if session.status in {"running", "pending", "paused"}:
            raise ValueError("会话仍在运行或暂停中，请先停止再删除")
        self.store.delete(session_id)
        with self._lock:
            self._sessions.pop(session_id, None)

    def batch(self, action: str, session_ids: list[str]) -> dict[str, Any]:
        """批量停止或删除会话，逐条返回成功与失败结果。"""

        action = str(action or "").lower()
        if action not in {"delete", "stop"}:
            raise ValueError("批量操作仅支持 delete 或 stop")
        if not session_ids:
            raise ValueError("请至少选择一个会话")
        result: dict[str, Any] = {"action": action, "succeeded": [], "errors": []}
        for session_id in dict.fromkeys(str(item) for item in session_ids if item):
            try:
                if action == "delete":
                    self.delete_session(session_id)
                else:
                    self.control(session_id, "stop")
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其他会话
                result["errors"].append({"id": session_id, "error": str(exc)})
            else:
                result["succeeded"].append(session_id)
        return result

    def _has_other_active(self, session: PaperSession) -> bool:
        with self._lock:
            return any(
                item.id != session.id and item.status in {"running", "pending", "paused"}
                for item in self._sessions.values()
            )

    def _spawn(self, session: PaperSession, resume: bool) -> None:
        def target() -> None:
            try:
                if session.mode == "replay":
                    from quant_trader.paper.replay import run_replay

                    run_replay(session, resume=resume)
                else:
                    from quant_trader.paper.live import run_live

                    run_live(session, quote_provider=self._quote_provider, resume=resume)
            except Exception as exc:  # noqa: BLE001 - 需要把异常回传前端
                if session.status != "stopped":
                    session.mark_error(exc)

        thread = threading.Thread(
            target=target,
            name=f"paper-{session.id}",
            daemon=True,
        )
        session._thread = thread
        thread.start()

    @staticmethod
    def _normalize_options(options: dict[str, Any]) -> dict[str, Any]:
        options = dict(options or {})
        mode = str(options.get("mode") or "replay").lower()
        if mode not in {"replay", "live"}:
            raise ValueError("模拟交易模式仅支持 replay 或 live")
        quote_source = str(options.get("quote_source") or "snowball").lower()
        if quote_source not in {"snowball", "qmt"}:
            raise ValueError("实时报价源仅支持 snowball 或 qmt")
        try:
            speed = float(options.get("speed", 2.0))
            poll_seconds = float(options.get("poll_seconds", 30))
            warmup_days = int(options.get("warmup_days", 400))
        except (TypeError, ValueError) as exc:
            raise ValueError("速度、轮询间隔与预热天数必须是数字") from exc
        if speed < 0:
            raise ValueError("回放速度不能为负数")
        if poll_seconds < 1:
            raise ValueError("实时轮询间隔不能小于 1 秒")
        if not 0 <= warmup_days <= 1500:
            raise ValueError("预热天数需在 0 ~ 1500 之间（0 表示不预热）")
        return {
            "mode": mode,
            "quote_source": quote_source,
            "speed": speed,
            "poll_seconds": poll_seconds,
            "warmup_days": warmup_days,
        }
