"""数据源适配器。

采用适配器模式，将不同数据源（雪球 / Tushare / AkShare / CSV）统一为返回
``pandas.DataFrame`` 的接口，列名标准化为：
``datetime, open, high, low, close, volume, amount``。

雪球（XueQiu）为默认数据源，直接走其公开行情接口，仅依赖标准库，无需
注册账号与安装第三方包；Tushare / AkShare 采用惰性导入，未安装时给出清晰
提示，不影响框架其他部分。
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.parse
from abc import ABC, abstractmethod
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pandas as pd

from quant_trader.data.models import Bar

STANDARD_COLUMNS = ["datetime", "open", "high", "low", "close", "volume", "amount"]

# 中国市场固定时区（UTC+8），避免依赖系统 tzdata
_CN_TZ = timezone(timedelta(hours=8))

# 交易所前缀（雪球 / 大部分行情源通用）
_EXCHANGES = ("SH", "SZ", "BJ")


class DataSource(ABC):
    """数据源抽象基类。"""

    @abstractmethod
    def get_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        adjust: str = "qfq",
    ) -> pd.DataFrame:
        """获取日线数据，返回标准列 DataFrame。"""
        raise NotImplementedError


def _normalize(df: pd.DataFrame, dt_col: str) -> pd.DataFrame:
    """标准化列名与类型。"""

    df = df.rename(columns={dt_col: "datetime"})
    for col in STANDARD_COLUMNS:
        if col not in df.columns:
            df[col] = 0.0
    df = df[STANDARD_COLUMNS].copy()
    df["datetime"] = pd.to_datetime(df["datetime"])
    numeric = ["open", "high", "low", "close", "volume", "amount"]
    df[numeric] = df[numeric].apply(pd.to_numeric, errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return df


def _infer_exchange(code: str) -> str:
    """按代码规则推断交易所：6/9 开头为沪市，4/8 开头为北交所，其余深市。"""

    if code.startswith(("6", "9")):
        return "SH"
    if code.startswith(("4", "8")):
        return "BJ"
    return "SZ"


def _limit_pct(symbol: str) -> float:
    """按板块返回涨跌停幅度：北交所 30%，创业板/科创板 20%，其余 10%。"""

    code = symbol.split(".")[0]
    upper = symbol.upper()
    if upper.endswith(".BJ") or code.startswith(("4", "8")):
        return 0.30
    if upper.endswith(".SZ") and code.startswith(("300", "301")):
        return 0.20
    if upper.endswith(".SH") and code.startswith(("688", "689")):
        return 0.20
    return 0.10


def from_xueqiu_symbol(xq_symbol: str) -> str:
    """把 ``SH600000`` 转回 ``600000.SH`` 形式。"""

    s = xq_symbol.strip().upper()
    if len(s) > 2 and s[:2] in _EXCHANGES:
        return f"{s[2:]}.{s[:2]}"
    return s


def to_xueqiu_symbol(symbol: str) -> str:
    """把标的代码转换为雪球格式。

    支持三种常见写法，统一转为 ``SH600000`` 形式::

        "600000.SH" -> "SH600000"
        "SH600000"  -> "SH600000"
        "600000"    -> "SH600000"   # 按代码规则推断交易所
    """

    s = symbol.strip().upper()
    if "." in s:
        code, _, market = s.partition(".")
        if market in _EXCHANGES:
            return f"{market}{code}"
        if code in _EXCHANGES:
            return f"{code}{market}"
        raise ValueError(f"无法识别的标的代码: {symbol}")
    if len(s) > 2 and s[:2] in _EXCHANGES:
        return s
    return f"{_infer_exchange(s)}{s}"


def _to_ms(d: date, end_of_day: bool = False) -> int:
    """按北京时间把日期转为毫秒时间戳（雪球行情接口使用）。"""

    dt = datetime(d.year, d.month, d.day, tzinfo=_CN_TZ)
    if end_of_day:
        dt += timedelta(hours=23, minutes=59, seconds=59)
    return int(dt.timestamp() * 1000)


class _KeepAliveClient:
    """线程内的 HTTP 长连接与 Cookie 共享（纯标准库）。

    雪球行情接口单次 TCP + TLS 握手约 70ms，批量下载数百个标的时握手开销
    可达数十秒。这里按线程缓存 ``HTTPSConnection`` 复用连接，并把 Cookie
    集中管理，使多个线程可以并发请求而互不干扰。
    """

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        self._local = threading.local()
        self._cookies: dict[str, str] = {}
        self._cookie_lock = threading.Lock()

    # ---------- Cookie ----------
    def set_cookie(self, name: str, value: str) -> None:
        with self._cookie_lock:
            self._cookies[name] = value

    def cookie_header(self) -> str:
        with self._cookie_lock:
            return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def has_cookie(self, name: str) -> bool:
        with self._cookie_lock:
            return name in self._cookies

    def clear_cookies(self) -> None:
        with self._cookie_lock:
            self._cookies.clear()

    def _absorb(self, items: list[str]) -> None:
        for raw in items:
            pair = raw.split(";", 1)[0]
            name, _, value = pair.partition("=")
            if name.strip() and value.strip():
                self.set_cookie(name.strip(), value.strip())

    # ---------- 连接 ----------
    def _conns(self) -> dict[str, http.client.HTTPSConnection]:
        pool = getattr(self._local, "conns", None)
        if pool is None:
            pool = {}
            self._local.conns = pool
        return pool

    def _drop(self, netloc: str) -> None:
        conn = self._conns().pop(netloc, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响后续重连
                pass

    def close(self) -> None:
        for netloc in list(self._conns()):
            self._drop(netloc)

    def get(self, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        """发送 GET 请求，连接被服务端关闭时自动重连一次。

        雪球页面会先返回 301（同时种下风控 Cookie），因此这里跟随最多 3 次跳转，
        与 ``urllib`` 默认行为保持一致。
        """

        for _ in range(4):
            status, body, location = self._request_once(url, headers)
            if status in (301, 302, 303, 307, 308) and location:
                url = urllib.parse.urljoin(url, location)
                continue
            return status, body
        return status, body

    def _request_once(
        self, url: str, headers: dict[str, str]
    ) -> tuple[int, bytes, str | None]:
        parts = urlsplit(url)
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        hdrs = dict(headers)
        cookie = self.cookie_header()
        if cookie:
            hdrs["Cookie"] = cookie
        last_exc: Exception | None = None
        for _ in range(2):
            pool = self._conns()
            conn = pool.get(parts.netloc)
            if conn is None:
                conn = http.client.HTTPSConnection(parts.netloc, timeout=self._timeout)
                pool[parts.netloc] = conn
            try:
                conn.request("GET", target, headers=hdrs)
                resp = conn.getresponse()
                body = resp.read()
                self._absorb(resp.headers.get_all("Set-Cookie") or [])
                location = resp.headers.get("Location")
                if resp.will_close:
                    self._drop(parts.netloc)
                return resp.status, body, location
            except (http.client.HTTPException, OSError) as exc:
                last_exc = exc
                self._drop(parts.netloc)
        raise ConnectionError(f"HTTP 请求失败: {url} ({last_exc})") from last_exc


class XueQiuSource(DataSource):
    """雪球（xueqiu.com）数据源。

    直接调用雪球公开行情接口 ``/v5/stock/chart/kline.json``：

    - 无需注册账号：首次请求会自动访问雪球行情页获取 ``xq_a_token`` Cookie，
      之后复用同一会话；若被限流（HTTP 400/429）会自动重建会话并重试；
    - 注意：雪球首页 ``/`` 已不再下发 ``xq_a_token``，必须访问 ``/hq`` 或
      ``/about`` 才会种下该 Cookie，否则行情接口统一返回 400（错误码 400016）；
    - 也可在配置中显式提供 ``data.token``（即浏览器 Cookie 中的
      ``xq_a_token`` 值），适合无首页访问权限或频繁请求的场景；
    - 单次请求即可返回上万根日线，长区间回测无需分页。

    约定：``volume`` 单位为股（非手），``amount`` 单位为元；
    ``adjust`` 映射关系为 ``qfq`` -> 前复权、``hfq`` -> 后复权、
    ``none`` -> 不复权。
    """

    name = "xueqiu"

    BASE_URL = "https://stock.xueqiu.com/v5/stock/chart/kline.json"
    QUOTE_URL = "https://stock.xueqiu.com/v5/stock/quote.json"
    # 雪球首页已不再种下 xq_a_token，/hq 与 /about 才会下发鉴权 Cookie
    HOME_URL = "https://xueqiu.com/hq"
    WARMUP_URLS = ("https://xueqiu.com/hq", "https://xueqiu.com/about")
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    _ADJUST_TYPE = {"qfq": "before", "hfq": "after", "none": "normal"}

    def __init__(
        self,
        token: str | None = None,
        timeout: float = 20.0,
        retries: int = 3,
        retry_interval: float = 1.0,
    ) -> None:
        self._token = token
        self._timeout = timeout
        self._retries = max(1, retries)
        self._retry_interval = retry_interval
        self._http = _KeepAliveClient(timeout)
        self._session_ready = False
        self._session_lock = threading.Lock()
        if token:
            self._http.set_cookie("xq_a_token", token)

    # ------------------------------------------------------------------ 会话
    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Referer": self.HOME_URL,
        }

    def _init_session(self) -> None:
        """访问雪球页面以获取行情接口所需的 Cookie。

        首页 ``/`` 不再下发 ``xq_a_token``，这里依次尝试 ``/hq``、``/about``，
        确认拿到鉴权 Cookie 后再发起行情请求。多个下载线程共用同一把锁，
        只会真正执行一次预热。
        """

        if self._session_ready:
            return
        with self._session_lock:
            if self._session_ready:
                return
            if self._token:
                self._session_ready = True
                return
            last_exc: Exception | None = None
            for url in self.WARMUP_URLS:
                try:
                    self._http.get(url, self._headers())
                except (ConnectionError, OSError) as exc:
                    last_exc = exc
                    continue
                if self._http.has_cookie("xq_a_token"):
                    self._session_ready = True
                    return
            if last_exc is not None:
                raise ConnectionError(f"访问雪球页面失败，请检查网络: {last_exc}") from last_exc
            raise ConnectionError(
                "雪球未下发鉴权 Cookie（xq_a_token），请稍后重试或在配置中填写 data.token"
            )

    def _request(self, url: str) -> dict[str, Any]:
        """带重试的 GET 请求，返回解析后的 JSON。"""

        last_exc: Exception | None = None
        for attempt in range(self._retries):
            try:
                # 首页会话也纳入重试：首页偶发 400/限流时重建会话再试
                self._init_session()
                status, body = self._http.get(url, self._headers())
                if status >= 400:
                    raise ConnectionError(f"HTTP {status}")
                return json.loads(body.decode("utf-8"))
            except (
                ConnectionError,
                OSError,
                ValueError,
            ) as exc:
                last_exc = exc
                # Cookie 失效 / 被限流：作废会话后重试
                self._session_ready = False
                self._http.clear_cookies()
                if self._token:
                    self._http.set_cookie("xq_a_token", self._token)
                if attempt + 1 < self._retries:
                    time.sleep(self._retry_interval)
        raise ConnectionError(f"雪球行情请求失败: {url} ({last_exc})") from last_exc

    # ------------------------------------------------------------------ 行情
    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        xq_symbol = to_xueqiu_symbol(symbol)
        params = urllib.parse.urlencode(
            {
                "symbol": xq_symbol,
                "begin": str(_to_ms(start)),
                "end": str(_to_ms(end, end_of_day=True)),
                "period": "day",
                "type": self._ADJUST_TYPE.get(adjust, "before"),
                "count": "-10000",
                "indicator": "kline",
            }
        )
        payload = self._request(f"{self.BASE_URL}?{params}")
        return self._to_frame(payload, start, end)

    def get_quotes(self, symbols: list[str]) -> dict[str, Bar]:
        """逐个获取实时报价（雪球 ``quote.json`` 接口）。

        ``quotec`` 批量接口当前返回空响应，因此按标的一次请求；返回
        ``symbol -> Bar``，``open/high/low/close`` 均为最新价。无有效报价的
        标的不会出现在结果中。
        """

        result: dict[str, Bar] = {}
        last_exc: Exception | None = None
        for symbol in dict.fromkeys(s for s in symbols if s):
            xq_symbol = to_xueqiu_symbol(symbol)
            params = urllib.parse.urlencode({"symbol": xq_symbol, "extend": "detail"})
            try:
                payload = self._request(f"{self.QUOTE_URL}?{params}")
            except Exception as exc:  # noqa: BLE001 - 单只失败不影响其他标的
                last_exc = exc
                continue
            inner = payload.get("data") or {}
            rows: list[dict[str, Any]]
            if isinstance(inner, dict):
                quote = inner.get("quote")
                rows = [quote] if isinstance(quote, dict) else []
            elif isinstance(inner, list):
                rows = [row for row in inner if isinstance(row, dict)]
            else:
                rows = []
            for row in rows:
                bar = self._quote_to_bar(row)
                if bar is not None:
                    result[bar.symbol] = bar
        if not result and last_exc is not None:
            raise last_exc
        return result

    @staticmethod
    def _quote_to_bar(row: dict[str, Any]) -> Bar | None:
        try:
            xq_symbol = str(row.get("symbol") or "")
            current = float(row.get("current") or 0.0)
        except (TypeError, ValueError):
            return None
        if not xq_symbol or current <= 0:
            return None
        symbol = from_xueqiu_symbol(xq_symbol)

        def number(key: str, default: float | None = None) -> float | None:
            value = row.get(key)
            if value in (None, "", "-"):
                return default
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        last_close = number("last_close")
        limit_up = number("limit_up")
        limit_down = number("limit_down")
        if limit_up is None and last_close:
            limit_up = round(last_close * (1 + _limit_pct(symbol)), 2)
        if limit_down is None and last_close:
            limit_down = round(last_close * (1 - _limit_pct(symbol)), 2)
        timestamp = number("timestamp")
        if timestamp:
            dt = datetime.fromtimestamp(timestamp / 1000.0, tz=_CN_TZ).replace(tzinfo=None)
        else:
            dt = datetime.now(_CN_TZ).replace(tzinfo=None)
        return Bar(
            symbol=symbol,
            datetime=dt,
            open=number("open", current) or current,
            high=number("high", current) or current,
            low=number("low", current) or current,
            close=current,
            volume=number("volume", 0.0) or 0.0,
            amount=number("amount", 0.0) or 0.0,
            limit_up=limit_up,
            limit_down=limit_down,
            prev_close=last_close,
        )

    @staticmethod
    def _to_frame(payload: dict[str, Any], start: date, end: date) -> pd.DataFrame:
        """把雪球返回的 ``column/item`` 结构转换为标准列 DataFrame。"""

        inner = payload.get("data") or {}
        columns = inner.get("column") or []
        rows = inner.get("item") or []
        if not columns or not rows or "timestamp" not in columns:
            return pd.DataFrame(columns=STANDARD_COLUMNS)

        df = pd.DataFrame(rows, columns=columns)
        # 雪球时间戳为该交易日北京时间 00:00 对应的 UTC 毫秒值，加 8 小时还原日期
        stamps = pd.to_datetime(df["timestamp"].astype("int64"), unit="ms", utc=True)
        df["datetime"] = (stamps.dt.tz_localize(None) + pd.Timedelta(hours=8)).dt.normalize()

        df = _normalize(df, "datetime").sort_values("datetime").reset_index(drop=True)
        mask = (df["datetime"].dt.date >= start) & (df["datetime"].dt.date <= end)
        return df.loc[mask].reset_index(drop=True)


class TushareSource(DataSource):
    """Tushare 数据源。"""

    name = "tushare"

    def __init__(self, token: str | None = None) -> None:
        try:
            import tushare as ts  # type: ignore
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise ImportError("未安装 tushare，请执行: pip install tushare") from exc
        if token:
            ts.set_token(token)
        self._pro = ts.pro_api()

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        adj = "" if adjust == "none" else adjust
        df = self._pro.daily(
            ts_code=symbol,
            start_date=start.strftime("%Y%m%d"),
            end_date=end.strftime("%Y%m%d"),
        )
        if df is None or df.empty:
            return pd.DataFrame(columns=STANDARD_COLUMNS)
        df = df.rename(columns={"trade_date": "datetime", "vol": "volume"})
        df["datetime"] = pd.to_datetime(df["datetime"], format="%Y%m%d")
        # tushare 返回倒序，统一升序
        df = df.sort_values("datetime")
        if adj:
            df = self._apply_adjust(df, symbol, start, end, adj)
        return _normalize(df, "datetime")

    def _apply_adjust(
        self, df: pd.DataFrame, symbol: str, start: date, end: date, adj: str
    ) -> pd.DataFrame:  # pragma: no cover - 需真实接口
        try:
            factors = self._pro.adj_factor(
                ts_code=symbol,
                start_date=start.strftime("%Y%m%d"),
                end_date=end.strftime("%Y%m%d"),
            )
            if factors is None or factors.empty:
                return df
            factors = factors.rename(columns={"trade_date": "datetime"})
            factors["datetime"] = pd.to_datetime(factors["datetime"], format="%Y%m%d")
            df = df.merge(factors[["datetime", "adj_factor"]], on="datetime", how="left")
            df["adj_factor"] = df["adj_factor"].ffill().bfill()
            base = df["adj_factor"].iloc[-1] if adj == "qfq" else df["adj_factor"].iloc[0]
            ratio = df["adj_factor"] / base
            for col in ["open", "high", "low", "close"]:
                df[col] = df[col] * ratio
        except Exception:
            pass
        return df


class AkShareSource(DataSource):
    """AkShare 数据源。"""

    name = "akshare"

    def __init__(self, token: str | None = None) -> None:
        try:
            import akshare as ak  # type: ignore
        except ImportError as exc:  # pragma: no cover - 依赖缺失路径
            raise ImportError("未安装 akshare，请执行: pip install akshare") from exc
        self._ak = ak

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        adj = "" if adjust == "none" else adjust
        code = symbol.split(".")[0]
        market = symbol.split(".")[-1].upper() if "." in symbol else ""
        is_index = (market == "SH" and code.startswith("000")) or (
            market == "SZ" and code.startswith("399")
        )
        if is_index:
            index_hist = getattr(self._ak, "index_zh_hist_em", None) or getattr(
                self._ak, "index_zh_a_hist"
            )
            df = index_hist(
                symbol=code,
                period="daily",
                start_date=start.strftime("%Y%m%d"),
                end_date=end.strftime("%Y%m%d"),
            )
        else:
            stock_hist = getattr(self._ak, "stock_zh_a_hist_em", None) or getattr(
                self._ak, "stock_zh_a_hist"
            )
            df = stock_hist(
                symbol=code,
                period="daily",
                start_date=start.strftime("%Y%m%d"),
                end_date=end.strftime("%Y%m%d"),
                adjust=adj,
            )
        if df is None or df.empty:
            return pd.DataFrame(columns=STANDARD_COLUMNS)
        df = df.rename(
            columns={
                "日期": "datetime",
                "开盘": "open",
                "最高": "high",
                "最低": "low",
                "收盘": "close",
                "成交量": "volume",
                "成交额": "amount",
            }
        )
        return _normalize(df, "datetime")


class CSVSource(DataSource):
    """本地 CSV 数据源，用于离线回测与测试。

    约定文件名：``{cache_dir}/{symbol}.csv``，需含标准列。
    """

    name = "csv"

    def __init__(self, cache_dir: str = "data_cache") -> None:
        self.cache_dir = Path(cache_dir)

    def get_daily(self, symbol: str, start: date, end: date, adjust: str = "qfq") -> pd.DataFrame:
        path = self.cache_dir / f"{symbol}.csv"
        if not path.exists():
            raise FileNotFoundError(f"CSV 数据不存在: {path}")
        df = pd.read_csv(path)
        df = _normalize(df, "datetime")
        mask = (df["datetime"].dt.date >= start) & (df["datetime"].dt.date <= end)
        return df.loc[mask].reset_index(drop=True)


def get_data_source(name: str, token: str | None = None, cache_dir: str = "data_cache") -> DataSource:
    """数据源工厂。"""

    name = name.lower()
    if name == "xueqiu":
        return XueQiuSource(token=token)
    if name == "tushare":
        return TushareSource(token=token)
    if name == "akshare":
        return AkShareSource(token=token)
    if name == "csv":
        return CSVSource(cache_dir=cache_dir)
    raise ValueError(f"未知数据源: {name}")
