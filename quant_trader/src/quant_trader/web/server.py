"""本地 Web 服务（标准库实现）。

使用 ``http.server.ThreadingHTTPServer`` 提供 REST API 与静态页面，避免引入
Flask/FastAPI 等额外依赖。默认仅监听 ``127.0.0.1``，适合本机研究与教学使用。

主要接口：
- ``GET  /api/bootstrap``       初始化数据（策略、默认配置、缓存、报告）
- ``POST /api/download``        创建行情下载任务
- ``POST /api/backtest``        创建回测任务
- ``GET  /api/tasks/{id}``      轮询任务进度
- ``GET/POST /api/configs``     读取/保存 YAML 配置
- ``GET  /api/data``            本地行情缓存列表
- ``GET  /api/reports``         历史报告列表
- ``POST /api/update-membership`` 更新指数成分时间轴（追加调样期别）
- ``GET  /api/leader-pools``    已生成的行业龙头池
- ``POST /api/build-leader-pool`` 按配置生成行业龙头池
- ``GET  /reports/{name}``      查看完整 HTML 报告
"""

from __future__ import annotations

import json
import mimetypes
import threading
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from quant_trader.web.service import WebService

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_FILE = STATIC_DIR / "index.html"
_MAX_BODY_BYTES = 2 * 1024 * 1024


class QuantTraderHTTPServer(ThreadingHTTPServer):
    """携带 WebService 的 HTTP 服务器。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], service: WebService) -> None:
        super().__init__(server_address, WebRequestHandler)
        self.service = service


class WebRequestHandler(BaseHTTPRequestHandler):
    """路由与响应处理。"""

    server: QuantTraderHTTPServer
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ 响应
    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        status: int = HTTPStatus.OK,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path: Path, content_type: str | None = None) -> None:
        if not path.exists() or not path.is_file():
            raise FileNotFoundError(f"文件不存在: {path.name}")
        ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in {"application/javascript", "application/json"}:
            ctype = f"{ctype}; charset=utf-8"
        self._send_bytes(path.read_bytes(), ctype)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > _MAX_BODY_BYTES:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("请求体不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return payload

    def _discard_body(self) -> None:
        """消费不需要读取的请求体，避免 keep-alive 连接下污染下一个请求。"""

        length = int(self.headers.get("Content-Length") or 0)
        if 0 < length <= _MAX_BODY_BYTES:
            self.rfile.read(length)

    def _handle_error(self, exc: Exception) -> None:
        if isinstance(exc, FileNotFoundError):
            self._send_json({"detail": str(exc)}, HTTPStatus.NOT_FOUND)
        elif isinstance(exc, ValueError):
            self._send_json({"detail": str(exc)}, HTTPStatus.BAD_REQUEST)
        else:
            traceback.print_exc()
            self._send_json(
                {"detail": f"服务器内部错误: {exc}"},
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            if path in {"/", "/index.html"}:
                self._send_file(INDEX_FILE, "text/html; charset=utf-8")
                return
            if path.startswith("/static/"):
                self._send_static(path[len("/static/") :])
                return
            if path.startswith("/reports/"):
                self._send_report(path[len("/reports/") :])
                return
            if path == "/api/bootstrap":
                self._send_json(self.server.service.bootstrap())
                return
            if path == "/api/strategies":
                self._send_json(self.server.service.list_strategies())
                return
            if path == "/api/strategy-docs":
                self._send_json(self.server.service.list_strategy_docs())
                return
            if path == "/api/configs":
                self._send_json(self.server.service.list_configs())
                return
            if path.startswith("/api/configs/"):
                name = path[len("/api/configs/") :]
                self._send_json(self.server.service.load_config_data(name))
                return
            if path == "/api/data":
                cache_dir = (query.get("cache_dir") or [None])[0]
                self._send_json(self.server.service.list_data(cache_dir))
                return
            if path == "/api/universe-files":
                directory = (query.get("dir") or [None])[0]
                self._send_json(self.server.service.list_universe_files(directory))
                return
            if path == "/api/membership-files":
                directory = (query.get("dir") or [None])[0]
                self._send_json(self.server.service.list_membership_files(directory))
                return
            if path == "/api/membership-detail":
                membership_file = (query.get("file") or [""])[0]
                self._send_json(self.server.service.membership_detail(membership_file))
                return
            if path == "/api/leader-pools":
                self._send_json(self.server.service.list_leader_pools())
                return
            if path == "/api/pool-warmup-coverage":
                membership_file = (query.get("file") or [""])[0]
                try:
                    warmup_days = int((query.get("warmup_days") or ["400"])[0])
                except ValueError:
                    warmup_days = 400
                self._send_json(
                    self.server.service.pool_warmup_coverage(membership_file, warmup_days)
                )
                return
            if path == "/api/fundamentals-files":
                directory = (query.get("dir") or [None])[0]
                self._send_json(self.server.service.list_fundamentals_files(directory))
                return
            if path == "/api/reports":
                report_dir = (query.get("report_dir") or [None])[0]
                self._send_json(self.server.service.list_reports(report_dir))
                return
            if path == "/api/trade-calendar":
                month = (query.get("month") or [None])[0]
                self._send_json(self.server.service.trade_calendar_view(month))
                return
            if path == "/api/paper/sessions":
                self._send_json(self.server.service.list_paper_sessions())
                return
            if path.startswith("/api/paper/sessions/"):
                session_id = path[len("/api/paper/sessions/") :]
                self._send_json(self.server.service.get_paper_session(session_id))
                return
            if path == "/api/tasks":
                self._send_json(self.server.service.tasks.list())
                return
            if path.startswith("/api/tasks/"):
                task_id = path[len("/api/tasks/") :]
                # logs_from: 只回传该下标之后的新增日志，长任务轮询更轻量
                try:
                    logs_from = int((query.get("logs_from") or ["0"])[0] or 0)
                except ValueError:
                    logs_from = 0
                task = self.server.service.tasks.get(task_id, logs_from=logs_from)
                if task is None:
                    raise FileNotFoundError(f"任务不存在: {task_id}")
                self._send_json(task)
                return
            self._send_json({"detail": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # noqa: BLE001 - 统一转换为 JSON 错误
            self._handle_error(exc)

    def _send_static(self, relative: str) -> None:
        base = STATIC_DIR.resolve()
        candidate = (base / relative).resolve()
        if not candidate.is_relative_to(base) or not candidate.is_file():
            raise FileNotFoundError(f"静态资源不存在: {relative}")
        self._send_file(candidate)

    def _send_report(self, name: str) -> None:
        candidate = self.server.service.resolve_report(name)
        self._send_file(candidate, "text/html; charset=utf-8")

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        try:
            service = self.server.service
            if path == "/api/download":
                payload = self._read_json()
                task = service.submit_download(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/backtest":
                payload = self._read_json()
                task = service.submit_backtest(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/select-tickers":
                payload = self._read_json()
                result = service.select_tickers(payload)
                self._send_json(result)
                return
            if path == "/api/fundamentals":
                payload = self._read_json()
                task = service.submit_fundamentals(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/update-constituents":
                payload = self._read_json()
                task = service.submit_update_constituents(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/update-membership":
                payload = self._read_json()
                task = service.submit_update_membership(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/build-leader-pool":
                payload = self._read_json()
                task = service.submit_build_leader_pool(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/rebuild-pool":
                payload = self._read_json()
                task = service.submit_rebuild_pool(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/warmup-pool":
                payload = self._read_json()
                membership_file = str(payload.get("membership_file") or "")
                warmup_days = int(payload.get("warmup_days") or 400)
                task = service.submit_warmup_pool(membership_file, warmup_days)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/rebuild-pools":
                payload = self._read_json()
                task = service.submit_rebuild_pools(payload)
                self._send_json(task, HTTPStatus.ACCEPTED)
                return
            if path == "/api/create-pool":
                payload = self._read_json()
                created = service.create_custom_pool(payload)
                self._send_json(created, HTTPStatus.CREATED)
                return
            if path == "/api/pools/delete":
                payload = self._read_json()
                self._send_json(service.delete_custom_pool(payload))
                return
            if path == "/api/configs":
                payload = self._read_json()
                name = payload.get("name") or ""
                config = payload.get("config") or {}
                saved = service.save_config(name, config)
                self._send_json(
                    {
                        "name": saved,
                        "configs": service.list_configs(),
                        "config_labels": service.config_labels(),
                    },
                    HTTPStatus.CREATED,
                )
                return
            if path == "/api/paper/start":
                payload = self._read_json()
                session = service.start_paper(payload)
                self._send_json(session, HTTPStatus.ACCEPTED)
                return
            if path == "/api/paper/batch":
                payload = self._read_json()
                result = service.batch_paper_sessions(
                    str(payload.get("action") or ""),
                    list(payload.get("ids") or []),
                )
                self._send_json(result)
                return
            if path == "/api/reports/batch":
                payload = self._read_json()
                result = service.batch_delete_reports(list(payload.get("names") or []))
                self._send_json(result)
                return
            if path == "/api/trade-calendar/refresh":
                payload = self._read_json()
                month = payload.get("month")
                self._send_json(service.refresh_trade_calendar(month))
                return
            if path.startswith("/api/tasks/"):
                parts = path[len("/api/tasks/") :].split("/")
                if len(parts) == 2 and parts[1] == "cancel":
                    self._discard_body()
                    task = service.tasks.cancel(parts[0])
                    if task is None:
                        raise FileNotFoundError(f"任务不存在: {parts[0]}")
                    self._send_json(task)
                    return
            if path.startswith("/api/reports/"):
                parts = path[len("/api/reports/") :].split("/")
                if len(parts) == 2 and parts[1] == "delete":
                    self._discard_body()
                    self._send_json(service.delete_report(parts[0]))
                    return
                if len(parts) == 2 and parts[1] == "rename":
                    payload = self._read_json()
                    self._send_json(
                        service.rename_report(parts[0], str(payload.get("new_name") or ""))
                    )
                    return
                if len(parts) == 2 and parts[1] == "move":
                    payload = self._read_json()
                    self._send_json(
                        service.move_report(parts[0], str(payload.get("action") or ""))
                    )
                    return
            if path.startswith("/api/paper/"):
                parts = path[len("/api/paper/") :].split("/")
                if len(parts) == 2 and parts[1] == "delete":
                    self._discard_body()
                    self._send_json(service.delete_paper_session(parts[0]))
                    return
                if len(parts) == 2 and parts[1] in {"pause", "resume", "stop"}:
                    self._discard_body()
                    session = service.control_paper(parts[0], parts[1])
                    self._send_json(session)
                    return
            self._discard_body()
            self._send_json({"detail": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # noqa: BLE001 - 统一转换为 JSON 错误
            self._handle_error(exc)

    # ------------------------------------------------------------------ 日志
    def log_message(self, format: str, *args: Any) -> None:
        """轮询任务接口时不打印访问日志，避免刷屏。"""

        if args and "/api/tasks/" in str(args[0]):
            return
        super().log_message(format, *args)


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    service: WebService | None = None,
) -> QuantTraderHTTPServer:
    """创建 HTTP 服务器（不启动）。``port=0`` 时由系统分配端口。"""

    return QuantTraderHTTPServer((host, port), service or WebService())


def run_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    open_browser: bool = True,
) -> None:
    """启动 Web 控制台并阻塞运行。"""

    httpd = create_server(host, port)
    httpd.service.start_pool_scheduler()
    real_host, real_port = httpd.server_address[:2]
    display_host = "127.0.0.1" if real_host in {"0.0.0.0", "::"} else real_host
    url = f"http://{display_host}:{real_port}/"
    print("=" * 60)
    print("Quant Trader Web 控制台已启动")
    print(f"访问地址: {url}")
    print("按 Ctrl+C 停止服务")
    print("=" * 60)
    if open_browser:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 Web 控制台…")
    finally:
        httpd.server_close()
