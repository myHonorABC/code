"""基本面快照抓取（akshare）。

供命令行脚本与 Web 控制台共用：

- 获取指定指数（默认沪深300）的当前成分股，写出成分股列表文件；
- 逐只获取历史 PB（百度股市通）；
- 按报告期抓取业绩报表（东财），生成
  ``data_fundamentals/fundamentals_{指数代码}_{可用日期}.csv``
  （报告期 + 45 天为可用日期）。

不同指数代码写入不同文件；目标文件已存在时直接跳过，不重复下载、不覆盖。
数据口径说明见 ``scripts/fetch_fundamentals.py``。
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import pandas as pd

DEFAULT_INDEX_CODE = "000300"

LogFunc = Callable[[str], None]
ProgressFunc = Callable[[float, str], None]


def _import_akshare():
    try:
        import akshare as ak  # type: ignore
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise RuntimeError("未安装 akshare，请先执行: pip install akshare") from exc
    return ak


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


def snapshot_filename(index_code: str, effective: date) -> str:
    """基本面快照文件名：不同指数代码写入不同文件。"""

    return f"fundamentals_{index_code}_{effective.isoformat()}.csv"


def _existing_snapshot(
    out_path: Path, index_code: str, effective: date
) -> Path | None:
    """返回已存在的快照文件；000300 兼容旧版无指数代码的文件名。"""

    path = out_path / snapshot_filename(index_code, effective)
    if path.exists():
        return path
    if index_code == DEFAULT_INDEX_CODE:
        legacy = out_path / f"fundamentals_{effective.isoformat()}.csv"
        if legacy.exists():
            return legacy
    return None


def _resolve_universe_path(universe_file: str | Path, index_code: str) -> Path:
    """避免不同指数的成分股列表互相覆盖。"""

    path = Path(universe_file)
    if index_code == DEFAULT_INDEX_CODE or index_code in path.stem:
        return path
    if path.name == "hs300_universe.txt":
        return path.with_name(f"universe_{index_code}.txt")
    return path.with_name(f"{path.stem}_{index_code}{path.suffix}")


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


def get_pb_history(ak, codes: list[str], log: LogFunc | None = None) -> dict[str, pd.Series]:
    """逐只股票获取历史市净率（百度股市通），返回 code -> Series(index=日期)。"""

    log = log or (lambda _: None)
    history: dict[str, pd.Series] = {}
    total = len(codes)
    for index, code in enumerate(codes, 1):
        try:
            df = ak.stock_zh_valuation_baidu(symbol=code, indicator="市净率", period="全部")
        except Exception as exc:  # noqa: BLE001 - 单只失败不影响整体
            log(f"[warn] PB 获取失败 {code}: {exc}")
            continue
        if df is None or df.empty or "value" not in df.columns:
            continue
        values = pd.to_numeric(df["value"], errors="coerce")
        dates = pd.to_datetime(df["date"], errors="coerce")
        series = pd.Series(values.to_numpy(), index=dates).dropna().sort_index()
        if not series.empty:
            history[code] = series
        if index % 50 == 0:
            log(f"PB 进度 {index}/{total}")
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


def normalize_report(raw: pd.DataFrame, pb_map: dict[str, pd.Series], day: date) -> pd.DataFrame:
    """把 akshare 业绩报表转换为策略所需的快照格式。"""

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

    df = raw[list(rename)].rename(columns=rename).copy()
    df["code"] = df["code"].astype(str).str.zfill(6)
    for col in ("net_profit", "profit_yoy", "inc_return", "roa", "eps", "cfps"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["cash_flow_ratio"] = df["cfps"] / df["eps"].where(df["eps"] > 0)
    df["pb_ratio"] = df["code"].map(
        lambda code: pb_on(pb_map[code], day) if code in pb_map else float("nan")
    )
    columns = [
        "code",
        "pb_ratio",
        "roa",
        "inc_return",
        "profit_yoy",
        "cash_flow_ratio",
        "net_profit",
    ]
    return df[columns].dropna(subset=["pb_ratio"])


def fetch_all(
    out_dir: str | Path = "data_fundamentals",
    universe_file: str | Path = "configs/hs300_universe.txt",
    quarters: int = 8,
    end: date | None = None,
    index_code: str = DEFAULT_INDEX_CODE,
    log: LogFunc | None = None,
    progress: ProgressFunc | None = None,
) -> dict:
    """抓取指定指数成分股与季度基本面快照，返回统计信息。

    目标快照文件已存在时跳过，因此重复执行不会覆盖旧文件，也不会重复
    请求已下载报告期的财报接口。
    """

    log = log or (lambda _: None)
    progress = progress or (lambda _f, _m: None)

    index_code = str(index_code).strip().zfill(6)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    universe_path = _resolve_universe_path(universe_file, index_code)
    ends = recent_quarter_ends(quarters, end or date.today())
    targets: list[tuple[date, date, Path]] = []
    for report_end in ends:
        effective = report_end + timedelta(days=45)
        targets.append(
            (report_end, effective, out_path / snapshot_filename(index_code, effective))
        )

    missing: list[tuple[date, date, Path]] = []
    existing: list[str] = []
    for report_end, effective, path in targets:
        found = _existing_snapshot(out_path, index_code, effective)
        if found is None:
            missing.append((report_end, effective, path))
        else:
            existing.append(found.name)
    skipped = len(existing)
    if skipped:
        preview = "、".join(existing[:10])
        suffix = f" 等 {skipped} 期" if skipped > 10 else ""
        log(f"指数 {index_code} 已有 {skipped} 期快照，跳过：{preview}{suffix}")

    if not missing:
        log(f"指数 {index_code} 的全部 {len(targets)} 期快照均已存在，未重复下载")
        progress(1.0, "基本面数据已存在，无需下载")
        return {
            "codes": 0,
            "pb_covered": 0,
            "universe_file": str(universe_path),
            "out_dir": str(out_path),
            "snapshots": [],
            "skipped": skipped,
            "existing": existing,
        }

    ak = _import_akshare()
    progress(0.02, f"获取指数 {index_code} 成分股…")
    codes = get_constituents(ak, index_code)
    log(f"指数 {index_code} 成分股: {len(codes)} 只")

    if universe_path != Path(universe_file):
        log(f"为避免覆盖，成分股列表改写到: {universe_path}")
    universe_path.parent.mkdir(parents=True, exist_ok=True)
    symbols = [_index_symbol(index_code)] + [
        f"{code}.{_exchange_suffix(code)}" for code in codes
    ]
    universe_path.write_text("\n".join(symbols) + "\n", encoding="utf-8")
    log(f"已写入成分股列表: {universe_path}")

    progress(0.05, "抓取历史市净率…")
    pb_map = get_pb_history(ak, codes, log=log)
    log(f"PB 覆盖 {len(pb_map)}/{len(codes)} 只")

    snapshots: list[dict] = []
    total_missing = max(len(missing), 1)
    for index, (report_end, effective, path) in enumerate(missing, 1):
        progress(0.1 + 0.85 * index / total_missing, f"抓取 {report_end} 财报…")
        found = _existing_snapshot(out_path, index_code, effective)
        if found is not None:
            skipped += 1
            existing.append(found.name)
            log(f"{found.name} 已存在，跳过")
            continue
        try:
            raw = ak.stock_yjbb_em(date=report_end.strftime("%Y%m%d"))
            df = normalize_report(raw, pb_map, effective)
        except Exception as exc:  # noqa: BLE001 - 单期失败继续下一期
            log(f"[warn] {report_end} 跳过: {exc}")
            continue
        df = df[df["code"].isin(codes)]
        temp = path.with_suffix(".csv.tmp")
        df.to_csv(temp, index=False, encoding="utf-8-sig")
        temp.replace(path)
        log(f"{report_end} -> {path.name}（{len(df)} 只）")
        snapshots.append({"report_end": report_end.isoformat(), "file": path.name, "rows": len(df)})

    if not snapshots and skipped == 0:
        raise RuntimeError("未生成任何基本面快照，请检查网络、报告期或 akshare 接口状态")

    progress(1.0, "基本面下载完成")
    return {
        "codes": len(codes),
        "pb_covered": len(pb_map),
        "universe_file": str(universe_path),
        "out_dir": str(out_path),
        "snapshots": snapshots,
        "skipped": skipped,
        "existing": existing,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="抓取指数成分股与基本面快照")
    parser.add_argument("--quarters", type=int, default=8, help="抓取最近几个报告期")
    parser.add_argument(
        "--end", default=None, help="报告期截止日期 YYYY-MM-DD，默认取今天（回测历史区间时需指定）"
    )
    parser.add_argument("--index-code", default=DEFAULT_INDEX_CODE, help="指数代码，默认 000300")
    parser.add_argument("--out-dir", default="data_fundamentals", help="快照输出目录")
    parser.add_argument(
        "--universe-file", default="configs/hs300_universe.txt", help="成分股列表输出路径"
    )
    args = parser.parse_args()
    end = date.fromisoformat(args.end) if args.end else None
    result = fetch_all(
        out_dir=args.out_dir,
        universe_file=args.universe_file,
        quarters=args.quarters,
        end=end,
        index_code=args.index_code,
        log=print,
    )
    print(f"完成：{result['codes']} 只成分股，{len(result['snapshots'])} 期快照")
