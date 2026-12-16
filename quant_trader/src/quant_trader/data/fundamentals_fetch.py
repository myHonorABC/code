"""逐股按实际公告日生效的基本面数据抓取与增量更新（akshare）。

供命令行脚本与 Web 控制台共用：

- 获取指定指数（默认沪深300）的成分股，写出成分股列表文件；
- 逐只获取历史 PB（百度股市通），结果缓存到 ``pb_history/{code}.csv``；
- 按报告期抓取东财业绩报表与全市场实际披露日期，每个报告期写一个
  ``data_fundamentals_pit/fundamentals_YYYY-MM-DD.csv`` 文件。

存储与更新约定：

- 文件名中的日期是该文件的报告期，每行对应一只股票在该报告期的数据，
  ``announce_date`` 为该股该期实际披露日，PB 取公告日当日或之前最近一个
  交易日的值；
- 所有指数共用同一目录，按 ``(code, report_end)`` 增量补充，不重复下载
  已覆盖记录、PB 历史与成分股列表；
- 已成功抓取但成分股在该期确实没有数据的期次记入 ``attempted_periods.json``
  （按指数区分），后续运行直接跳过，避免反复请求接口；
- 实际披露日缺失时回退到法定披露截止日，避免使用未公告数据。

数据口径说明见 ``scripts/fetch_fundamentals.py``。
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import time
from datetime import date
from pathlib import Path
from typing import Callable

import pandas as pd

DEFAULT_INDEX_CODE = "000300"
PIT_FILE_PREFIX = "fundamentals_"
ATTEMPT_FILENAME = "attempted_periods.json"
_PIT_NAME_RE = re.compile(r"^fundamentals_(\d{4}-\d{2}-\d{2})\.csv$")

# 东财接口偶发会长时间不返回，设置默认超时后会进入有限重试而不是一直挂起。
socket.setdefaulttimeout(30)


LogFunc = Callable[[str], None]
ProgressFunc = Callable[[float, str], None]


def _import_akshare():
    try:
        import akshare as ak  # type: ignore
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise RuntimeError("未安装 akshare，请先执行: pip install akshare") from exc
    return ak


def _call_with_retries(func, *, log: LogFunc | None = None, retries: int = 3, **kwargs):
    """对网络抖动的东财接口做有限次重试。"""

    log = log or (lambda _: None)
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return func(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 最后一次再交给调用方处理
            last_error = exc
            if attempt < retries:
                log(f"[warn] 接口调用失败，第 {attempt}/{retries} 次重试: {exc}")
                time.sleep(2 * attempt)
    raise last_error  # type: ignore[misc]


def _exchange_suffix(code: str) -> str:
    if code.startswith("6"):
        return "SH"
    if code.startswith(("0", "3")):
        return "SZ"
    return "BJ"


def _index_symbol(code: str) -> str:
    """把 6 位指数代码转换为带交易所后缀的形式。"""

    code = code.strip()
    if code.startswith("399"):
        return f"{code}.SZ"
    return f"{code}.SH"


def _universe_lines(index_code: str, codes: list[str]) -> list[str]:
    """成分股文件的统一行格式：首行为指数本身，其后为带后缀的成分股代码。"""

    return [_index_symbol(index_code)] + [
        f"{code}.{_exchange_suffix(code)}" for code in codes
    ]


def pit_file_name(report_end: date) -> str:
    """按报告期生成基本面文件名。"""

    return f"{PIT_FILE_PREFIX}{report_end.isoformat()}.csv"


def pit_file_path(out_dir: str | Path, report_end: date) -> Path:
    return Path(out_dir) / pit_file_name(report_end)


def _resolve_universe_path(universe_file: str | Path, index_code: str) -> Path:
    """避免不同指数的成分股列表互相覆盖。"""

    path = Path(universe_file)
    if index_code == DEFAULT_INDEX_CODE or index_code in path.stem:
        return path
    if path.name == "hs300_universe.txt":
        return path.with_name(f"universe_{index_code}.txt")
    return path.with_name(f"{path.stem}_{index_code}{path.suffix}")


def _load_universe_codes(path: Path, index_code: str) -> list[str]:
    """读取已保存的成分股列表；文件不存在时返回空列表。"""

    if not path.exists():
        return []
    codes: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        symbol = line.strip()
        if not symbol:
            continue
        code = symbol.split(".")[0]
        if not code.isdigit() or code == index_code:
            continue
        codes.add(code.zfill(6))
    return sorted(codes)


def get_constituents(ak, index_code: str = DEFAULT_INDEX_CODE) -> list[str]:
    """获取指定指数当前成分股（6 位代码）。"""

    candidates = [
        (getattr(ak, "index_stock_cons_csindex", None), {"symbol": index_code}),
        (getattr(ak, "index_stock_cons", None), {"symbol": index_code}),
    ]
    for func, kwargs in candidates:
        if func is None:
            continue
        try:
            df = func(**kwargs)
        except Exception:  # noqa: BLE001 - 接口异常时尝试下一个来源
            continue
        for col in ("成分券代码", "品种代码", "证券代码"):
            if col in df.columns:
                return sorted({str(v).strip().zfill(6) for v in df[col]})
    raise RuntimeError(f"无法获取指数 {index_code} 的成分股，请检查代码、网络或 akshare 版本")


def refresh_universe_file(
    universe_file: str | Path,
    index_code: str,
    *,
    log: LogFunc | None = None,
    progress: ProgressFunc | None = None,
) -> dict:
    """拉取指数最新成分股，与本地文件对比；有变化才写入，无变化保持原样。

    只更新成分股列表文件本身，不下载行情或基本面数据。返回：
    changed（是否改动）、count（成分股数量）、added/removed（6 位代码差量）、
    universe_file（实际写入路径）、index_code。
    """

    log = log or (lambda _: None)
    progress = progress or (lambda _f, _m: None)

    index_code = str(index_code).strip().zfill(6)
    universe_path = _resolve_universe_path(universe_file, index_code)
    ak = _import_akshare()

    progress(0.2, f"获取指数 {index_code} 最新成分股…")
    latest = get_constituents(ak, index_code)
    progress(0.6, "对比本地成分股…")

    existing = _load_universe_codes(universe_path, index_code)
    if existing == latest:
        progress(1.0, f"指数 {index_code} 成分股无调整，保持不变")
        log(f"指数 {index_code} 成分股无调整（{len(latest)} 只），文件未改动")
        return {
            "changed": False,
            "count": len(latest),
            "added": [],
            "removed": [],
            "universe_file": str(universe_path),
            "index_code": index_code,
        }

    added = sorted(set(latest) - set(existing))
    removed = sorted(set(existing) - set(latest))
    universe_path.parent.mkdir(parents=True, exist_ok=True)
    universe_path.write_text(
        "\n".join(_universe_lines(index_code, latest)) + "\n", encoding="utf-8"
    )
    progress(1.0, f"已更新成分股：新增 {len(added)} 调出 {len(removed)}")
    log(
        f"已更新 {universe_path.name}：新增 {len(added)} 只，调出 {len(removed)} 只，"
        f"当前共 {len(latest)} 只"
    )
    return {
        "changed": True,
        "count": len(latest),
        "added": added,
        "removed": removed,
        "universe_file": str(universe_path),
        "index_code": index_code,
    }


def _fetch_index_cons_with_date(ak, index_code: str) -> tuple[list[str], str]:
    """获取指数当前成分股代码，并尽量提取最新调样生效日（纳入日期）。

    返回 (codes, effective_date)；数据源不提供生效日时 effective_date 为空串。
    """

    code_cols = ("品种代码", "成分券代码", "证券代码", "成分股代码")
    date_keywords = ("纳入日期", "生效日期", "调整日期", "日期")
    date_re = re.compile(r"\d{4}-\d{2}-\d{2}")
    for func_name in ("index_stock_cons", "index_stock_cons_csindex"):
        func = getattr(ak, func_name, None)
        if func is None:
            continue
        try:
            df = func(symbol=index_code)
        except Exception:  # noqa: BLE001 - 接口异常时尝试下一个来源
            continue
        code_col = next((c for c in code_cols if c in df.columns), None)
        if code_col is None:
            continue
        codes = sorted({str(v).strip().zfill(6) for v in df[code_col] if str(v).strip()})
        if not codes:
            continue
        effective = ""
        date_col = next(
            (c for c in df.columns if any(k in str(c) for k in date_keywords)), None
        )
        if date_col is not None:
            parsed = [
                m.group(0)
                for v in df[date_col].dropna()
                if (m := date_re.search(str(v)))
            ]
            if parsed:
                effective = max(parsed)
        return codes, effective
    return get_constituents(ak, index_code), ""


def _resolve_membership_union(
    membership_path: Path, index_code: str, union_file: str | Path | None
) -> Path:
    if union_file:
        return Path(union_file)
    prefix = membership_path.stem
    if prefix.endswith("_membership"):
        prefix = prefix[: -len("_membership")]
    return membership_path.parent.parent / "configs" / f"{prefix}_dynamic_{index_code}.txt"


def refresh_membership(
    membership_file: str | Path,
    index_code: str,
    union_file: str | Path | None = None,
    *,
    log: LogFunc | None = None,
    progress: ProgressFunc | None = None,
) -> dict:
    """拉取指数最新成分与纳入日期，追加成分时间轴；无调整则不改动。

    与静态快照不同，这里保留历史期别：仅当当前成分与时间轴最新一期不同时，
    才以权威的最新``纳入日期``作为生效日追加一期，并同步重建并集文件。
    不重写、不删除任何历史期别。
    """

    log = log or (lambda _: None)
    progress = progress or (lambda _f, _m: None)
    index_code = str(index_code).strip().zfill(6)
    membership_path = Path(membership_file)
    raw: dict[str, list[str]] = {}
    if membership_path.exists():
        raw = json.loads(membership_path.read_text(encoding="utf-8"))

    ak = _import_akshare()
    progress(0.2, f"获取指数 {index_code} 当前成分与纳入日期…")
    codes, effective_date = _fetch_index_cons_with_date(ak, index_code)
    progress(0.6, "对比成分时间轴最新一期…")

    latest_day = max(raw) if raw else ""
    latest_set = set(raw.get(latest_day, [])) if latest_day else set()
    current = {f"{c}.{_exchange_suffix(c)}" for c in codes}

    if current and current == latest_set and latest_day:
        progress(1.0, f"指数 {index_code} 成分无调整（最新期 {latest_day}），保持不变")
        log(f"指数 {index_code} 成分无调整（最新期 {latest_day}，{len(current)} 只），时间轴未改动")
        return {
            "changed": False,
            "count": len(current),
            "periods": len(raw),
            "added": [],
            "removed": [],
            "new_date": "",
            "membership_file": str(membership_path),
            "index_code": index_code,
        }

    if not current:
        raise RuntimeError(f"未获取到指数 {index_code} 的成分股，无法更新时间轴")

    # 生效日优先用接口给出的最新纳入日期；缺失或与现有期别重复时用今天
    if not effective_date or effective_date in raw:
        effective_date = date.today().isoformat()
    added = sorted(current - latest_set)
    removed = sorted(latest_set - current)
    raw[effective_date] = sorted(current)
    membership_path.parent.mkdir(parents=True, exist_ok=True)
    membership_path.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    progress(0.85, "重建并集文件…")
    union_path = _resolve_membership_union(membership_path, index_code, union_file)
    union_symbols = sorted({s for vals in raw.values() for s in vals})
    union_path.parent.mkdir(parents=True, exist_ok=True)
    union_path.write_text("\n".join(union_symbols) + "\n", encoding="utf-8")
    progress(1.0, f"已追加期别 {effective_date}")
    log(
        f"已更新 {membership_path.name}：追加期别 {effective_date}，"
        f"新增 {len(added)} 调出 {len(removed)}，共 {len(raw)} 期；"
        f"并集 {len(union_symbols)} 只 -> {union_path.name}"
    )
    return {
        "changed": True,
        "count": len(current),
        "periods": len(raw),
        "added": added,
        "removed": removed,
        "new_date": effective_date,
        "membership_file": str(membership_path),
        "union_file": str(union_path),
        "index_code": index_code,
    }


def _to_pb_series(df: pd.DataFrame | None) -> pd.Series | None:
    if df is None or df.empty or "value" not in df.columns:
        return None
    values = pd.to_numeric(df["value"], errors="coerce")
    dates = pd.to_datetime(df["date"], errors="coerce")
    series = pd.Series(values.to_numpy(), index=dates).dropna().sort_index()
    return series if not series.empty else None


def get_pb_history(
    ak,
    codes: list[str],
    log: LogFunc | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, pd.Series]:
    """逐只股票获取历史市净率（百度股市通），返回 code -> Series(index=日期)。

    指定 ``cache_dir`` 时，已缓存的股票直接读本地文件，不再重复请求。
    """

    log = log or (lambda _: None)
    cache_path = Path(cache_dir) if cache_dir is not None else None
    if cache_path is not None:
        cache_path.mkdir(parents=True, exist_ok=True)

    history: dict[str, pd.Series] = {}
    total = len(codes)
    downloaded = 0
    for index, code in enumerate(codes, 1):
        cache_file = cache_path / f"{code}.csv" if cache_path is not None else None
        series: pd.Series | None = None
        if cache_file is not None and cache_file.exists():
            try:
                series = _to_pb_series(pd.read_csv(cache_file, encoding="utf-8-sig"))
            except Exception:  # noqa: BLE001 - 缓存损坏时重新下载
                series = None
        if series is None:
            try:
                df = ak.stock_zh_valuation_baidu(symbol=code, indicator="市净率", period="全部")
            except Exception as exc:  # noqa: BLE001 - 单只失败不影响整体
                log(f"[warn] PB 获取失败 {code}: {exc}")
                continue
            series = _to_pb_series(df)
            downloaded += 1
            if series is not None and cache_file is not None:
                series.rename("value").to_csv(
                    cache_file, index_label="date", encoding="utf-8-sig"
                )
        if series is not None:
            history[code] = series
        if index % 50 == 0:
            log(f"PB 进度 {index}/{total}（本次新下载 {downloaded} 只）")
    if downloaded:
        log(f"PB 新下载 {downloaded} 只，其余命中本地缓存")
    return history


def pb_on(series: pd.Series, day: date) -> float:
    """取 ``day`` 当日或之前最近的市净率。"""

    subset = series[series.index <= pd.Timestamp(day)]
    return float(subset.iloc[-1]) if not subset.empty else float("nan")


def recent_quarter_ends(count: int, today: date | None = None) -> list[date]:
    """返回最近 count 个已结束的报告期。"""

    today = today or date.today()
    ends: list[date] = []
    year = today.year
    while len(ends) < count:
        for month, day in ((12, 31), (9, 30), (6, 30), (3, 31)):
            end = date(year, month, day)
            if end <= today:
                ends.append(end)
            if len(ends) >= count:
                break
        year -= 1
    return sorted(ends)


def disclosure_period(report_end: date) -> str:
    """东财披露日期接口的报告期参数。"""

    names = {(3, 31): "一季", (6, 30): "半年报", (9, 30): "三季", (12, 31): "年报"}
    key = (report_end.month, report_end.day)
    if key not in names:
        raise ValueError(f"不是季度报告期: {report_end}")
    return f"{report_end.year}{names[key]}"


def legal_disclosure_deadline(report_end: date) -> date:
    """实际披露日缺失时使用的法定披露截止日。"""

    if (report_end.month, report_end.day) == (12, 31):
        return date(report_end.year + 1, 4, 30)
    deadlines = {(3, 31): (4, 30), (6, 30): (8, 31), (9, 30): (10, 31)}
    key = (report_end.month, report_end.day)
    if key not in deadlines:
        raise ValueError(f"不是季度报告期: {report_end}")
    month, day = deadlines[key]
    return date(report_end.year, month, day)


def normalize_report(
    raw: pd.DataFrame,
    disclosures: pd.DataFrame | None,
    pb_map: dict[str, pd.Series],
    report_end: date,
    log: LogFunc | None = None,
) -> pd.DataFrame:
    """把业绩报表转换为逐股、逐报告期的 PIT 记录。"""

    log = log or (lambda _: None)
    revenue_col = next(
        (col for col in ("营业总收入-同比增长", "营业收入-同比增长") if col in raw.columns),
        None,
    )
    if revenue_col is None:
        raise RuntimeError(f"业绩报表缺少营收同比列，可用列: {list(raw.columns)}")

    rename = {
        "股票代码": "code",
        "净利润-净利润": "net_profit",
        "净利润-同比增长": "profit_yoy",
        revenue_col: "inc_return",
        "净资产收益率": "roa",
        "每股收益": "eps",
        "每股经营现金流量": "cfps",
    }
    missing = [col for col in rename if col not in raw.columns]
    if missing:
        raise RuntimeError(f"业绩报表缺少列 {missing}，可用列: {list(raw.columns)}")

    disclosure_map: dict[str, pd.Timestamp] = {}
    if disclosures is not None and {"股票代码", "实际披露"}.issubset(disclosures.columns):
        disclosure_rows = disclosures[["股票代码", "实际披露"]].copy()
        disclosure_rows["code"] = disclosure_rows["股票代码"].astype(str).str.zfill(6)
        disclosure_rows["announce_date"] = pd.to_datetime(
            disclosure_rows["实际披露"], errors="coerce"
        )
        disclosure_rows = disclosure_rows.drop_duplicates(subset="code", keep="last")
        disclosure_map = disclosure_rows.set_index("code")["announce_date"].to_dict()

    df = raw[list(rename)].rename(columns=rename).copy()
    df["code"] = df["code"].astype(str).str.zfill(6)
    for col in ("net_profit", "profit_yoy", "inc_return", "roa", "eps", "cfps"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["cash_flow_ratio"] = df["cfps"] / df["eps"].where(df["eps"] > 0)

    announce_dates = pd.to_datetime(df["code"].map(disclosure_map), errors="coerce")
    fallback_count = int(announce_dates.isna().sum())
    if fallback_count:
        fallback = legal_disclosure_deadline(report_end)
        log(f"[warn] {report_end} 有 {fallback_count} 只缺少实际披露日，回退为 {fallback}")
        announce_dates = announce_dates.fillna(pd.Timestamp(fallback))
    df["pb_ratio"] = [
        pb_on(pb_map[code], announced.date()) if code in pb_map else float("nan")
        for code, announced in zip(df["code"], announce_dates)
    ]
    df["report_end"] = report_end.isoformat()
    df["announce_date"] = announce_dates.dt.strftime("%Y-%m-%d")
    columns = [
        "code",
        "report_end",
        "announce_date",
        "pb_ratio",
        "roa",
        "inc_return",
        "profit_yoy",
        "cash_flow_ratio",
        "net_profit",
    ]
    return df[columns].dropna(subset=["pb_ratio"])


def _covered_codes(path: Path) -> set[str]:
    """返回单个报告期文件已覆盖的股票代码。"""

    if not path.exists():
        return set()
    try:
        df = pd.read_csv(path, usecols=["code"], dtype={"code": str}, encoding="utf-8-sig")
    except Exception:  # noqa: BLE001 - 文件损坏时按未覆盖处理，重新下载
        return set()
    return set(df["code"].astype(str).str.zfill(6))


def _load_attempted(out_dir: Path) -> dict[str, set[str]]:
    """读取已尝试过的报告期，避免对确实无数据的期次反复请求。"""

    path = out_dir / ATTEMPT_FILENAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    attempts: dict[str, set[str]] = {}
    for index_code, periods in raw.items():
        if isinstance(periods, list):
            attempts[str(index_code)] = {str(period) for period in periods}
    return attempts


def _save_attempted(out_dir: Path, attempts: dict[str, set[str]]) -> None:
    path = out_dir / ATTEMPT_FILENAME
    payload = {code: sorted(periods) for code, periods in sorted(attempts.items())}
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _plan_downloads(
    targets: list[date],
    out_dir: Path,
    codes: list[str],
    index_code: str,
    attempted: dict[str, set[str]],
) -> tuple[list[dict], list[str]]:
    """按报告期文件与已尝试期次比较，返回待补充清单和已覆盖期次。"""

    code_set = set(codes)
    done = attempted.get(index_code, set())
    pending: list[dict] = []
    skipped: list[str] = []
    for report_end in targets:
        key = report_end.isoformat()
        if key in done:
            skipped.append(key)
            continue
        covered = _covered_codes(pit_file_path(out_dir, report_end))
        missing = sorted(code for code in code_set if code not in covered)
        if codes and not missing:
            skipped.append(key)
            continue
        pending.append({"report_end": report_end, "missing": missing})
    return pending, skipped


def _write_pit_rows(path: Path, new_rows: pd.DataFrame) -> int:
    """把新增记录合并进对应报告期文件，以股票代码去重。"""

    frames = [new_rows]
    if path.exists():
        try:
            frames.insert(0, pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001 - 旧文件不可读时直接重写
            pass
    merged = pd.concat(frames, ignore_index=True)
    merged["code"] = merged["code"].astype(str).str.zfill(6)
    merged = merged.drop_duplicates(subset=["code"], keep="last")
    merged = merged.sort_values(["report_end", "code"])
    temp = path.with_suffix(".csv.tmp")
    merged.to_csv(temp, index=False, encoding="utf-8-sig")
    temp.replace(path)
    return len(merged)


def fetch_all(
    out_dir: str | Path = "data_fundamentals_pit",
    universe_file: str | Path = "configs/hs300_universe.txt",
    quarters: int = 8,
    end: date | None = None,
    index_code: str = DEFAULT_INDEX_CODE,
    refresh_universe: bool = False,
    log: LogFunc | None = None,
    progress: ProgressFunc | None = None,
) -> dict:
    """增量更新按报告期分文件、按实际公告日生效的基本面数据，返回统计信息。"""

    log = log or (lambda _: None)
    progress = progress or (lambda _f, _m: None)

    index_code = str(index_code).strip().zfill(6)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    universe_path = _resolve_universe_path(universe_file, index_code)
    targets = recent_quarter_ends(quarters, end or date.today())

    codes = [] if refresh_universe else _load_universe_codes(universe_path, index_code)
    if codes:
        log(f"使用已保存的成分股列表 {universe_path.name}（{len(codes)} 只，不重复下载）")

    attempted = _load_attempted(out_path)
    pending, skipped = _plan_downloads(targets, out_path, codes, index_code, attempted)
    if not pending:
        log(f"{len(targets)} 个报告期均已覆盖指数 {index_code} 成分股，无需更新")
        progress(1.0, "基本面数据已是最新，无需下载")
        return {
            "codes": len(codes),
            "pb_covered": 0,
            "universe_file": str(universe_path),
            "out_dir": str(out_path),
            "snapshots": [],
            "skipped": len(skipped),
            "existing": skipped,
        }

    ak = _import_akshare()
    if not codes:
        progress(0.02, f"获取指数 {index_code} 成分股…")
        codes = get_constituents(ak, index_code)
        log(f"指数 {index_code} 成分股: {len(codes)} 只")
        universe_path.parent.mkdir(parents=True, exist_ok=True)
        symbols = _universe_lines(index_code, codes)
        universe_path.write_text("\n".join(symbols) + "\n", encoding="utf-8")
        log(f"已写入成分股列表: {universe_path}")
        pending, skipped = _plan_downloads(
            targets, out_path, codes, index_code, attempted
        )

    if skipped:
        log(f"已覆盖、跳过的报告期: {len(skipped)} 期")
    if not pending:
        progress(1.0, "基本面数据已是最新，无需下载")
        return {
            "codes": len(codes),
            "pb_covered": 0,
            "universe_file": str(universe_path),
            "out_dir": str(out_path),
            "snapshots": [],
            "skipped": len(skipped),
            "existing": skipped,
        }

    needed = sorted({code for item in pending for code in item["missing"]})
    progress(0.05, f"准备 {len(needed)} 只股票的历史市净率…")
    pb_map = get_pb_history(ak, needed, log=log, cache_dir=out_path / "pb_history")
    log(f"PB 覆盖 {len(pb_map)}/{len(needed)} 只")

    snapshots: list[dict] = []
    attempted_new = 0
    total = len(pending)
    for index, item in enumerate(pending, 1):
        report_end = item["report_end"]
        missing = item["missing"]
        progress(0.1 + 0.85 * index / total, f"更新 {report_end} 财报与实际披露日…")
        if not missing:
            continue
        try:
            raw = _call_with_retries(
                ak.stock_yjbb_em,
                log=log,
                date=report_end.strftime("%Y%m%d"),
            )
        except Exception as exc:  # noqa: BLE001 - 单期失败继续下一期
            log(f"[warn] {report_end} 业绩报表获取失败，跳过: {exc}")
            continue
        try:
            disclosures = _call_with_retries(
                ak.stock_report_disclosure,
                log=log,
                market="沪深京",
                period=disclosure_period(report_end),
            )
        except Exception as exc:  # noqa: BLE001 - 披露日接口失败时采用保守回退
            log(f"[warn] {report_end} 披露日期获取失败，全部回退法定截止日: {exc}")
            disclosures = None
        try:
            df = normalize_report(raw, disclosures, pb_map, report_end, log=log)
        except Exception as exc:  # noqa: BLE001 - 单期失败继续下一期
            log(f"[warn] {report_end} 数据整理失败，跳过: {exc}")
            continue
        new_rows = df[df["code"].isin(missing)]
        if new_rows.empty:
            # 该期已成功取到数据，只是这些成分股确实没有记录，记录下来避免下次重复请求
            log(f"[warn] {report_end} 没有可补充的数据")
            attempted.setdefault(index_code, set()).add(report_end.isoformat())
            _save_attempted(out_path, attempted)
            attempted_new += 1
            continue
        path = pit_file_path(out_path, report_end)
        rows = _write_pit_rows(path, new_rows)
        attempted.setdefault(index_code, set()).add(report_end.isoformat())
        _save_attempted(out_path, attempted)
        attempted_new += 1
        log(f"{report_end} -> {path.name}（补充 {len(new_rows)} 条，共 {rows} 条）")
        snapshots.append(
            {
                "report_end": report_end.isoformat(),
                "file": path.name,
                "rows": rows,
                "added": len(new_rows),
            }
        )

    if not snapshots and not skipped and not attempted_new:
        raise RuntimeError("未生成任何基本面记录，请检查网络、报告期或 akshare 接口状态")

    progress(1.0, "基本面更新完成")
    return {
        "codes": len(codes),
        "pb_covered": len(pb_map),
        "universe_file": str(universe_path),
        "out_dir": str(out_path),
        "snapshots": snapshots,
        "skipped": len(skipped),
        "existing": skipped,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="增量更新指数成分股与逐股公告日 PIT 基本面")
    parser.add_argument("--quarters", type=int, default=8, help="覆盖最近几个报告期")
    parser.add_argument(
        "--end", default=None, help="报告期截止日期 YYYY-MM-DD，默认取今天（回测历史区间时需指定）"
    )
    parser.add_argument("--index-code", default=DEFAULT_INDEX_CODE, help="指数代码，默认 000300")
    parser.add_argument("--out-dir", default="data_fundamentals_pit", help="PIT 基本面输出目录")
    parser.add_argument(
        "--universe-file", default="configs/hs300_universe.txt", help="成分股列表输出路径"
    )
    parser.add_argument(
        "--refresh-universe", action="store_true", help="重新拉取指数成分股（默认复用本地列表）"
    )
    args = parser.parse_args()
    end = date.fromisoformat(args.end) if args.end else None
    result = fetch_all(
        out_dir=args.out_dir,
        universe_file=args.universe_file,
        quarters=args.quarters,
        end=end,
        index_code=args.index_code,
        refresh_universe=args.refresh_universe,
        log=print,
    )
    print(
        f"完成：{result['codes']} 只成分股，更新 {len(result['snapshots'])} 期，"
        f"跳过 {result['skipped']} 期"
    )
