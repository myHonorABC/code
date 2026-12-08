"""抓取沪深300 基本面快照（akshare）。

生成两类文件：

- ``data_fundamentals/fundamentals_YYYY-MM-DD.csv``：季度财报快照，
  文件日期为“报告期 + 45 天”，作为可用日期；
- ``configs/hs300_universe.txt``：当前沪深300 成分股（6 位代码 + 交易所后缀），
  供回测配置通过 ``universe_file`` 引用。

用法::

    python scripts/fetch_fundamentals.py --quarters 8

说明与局限：

- PB 来自百度股市通的历史市净率序列（逐只股票），其余指标来自东财业绩报表；
- akshare 未提供 ROA，这里用“净资产收益率”替代；扣非净利润用“净利润 > 0”
  近似。两者都会让选股结果与聚宽原版存在差异。
- 需要网络与 akshare 依赖（``pip install akshare``）。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

INDEX_CODE = "000300"


def _import_akshare():
    try:
        import akshare as ak  # type: ignore
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise SystemExit("未安装 akshare，请先执行: pip install akshare") from exc
    return ak


def _exchange_suffix(code: str) -> str:
    if code.startswith("6"):
        return "SH"
    if code.startswith(("0", "3")):
        return "SZ"
    return "BJ"


def get_constituents(ak) -> list[str]:
    """获取沪深300 当前成分股（6 位代码）。"""

    candidates = [
        (getattr(ak, "index_stock_cons_csindex", None), {"symbol": INDEX_CODE}),
        (getattr(ak, "index_stock_cons", None), {"symbol": INDEX_CODE}),
    ]
    for func, kwargs in candidates:
        if func is None:
            continue
        try:
            df = func(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 网络/接口异常统一降级
            print(f"[warn] 成分股接口 {func.__name__} 失败: {exc}")
            continue
        for col in ("成分券代码", "品种代码", "证券代码"):
            if col in df.columns:
                return sorted({str(v).strip().zfill(6) for v in df[col]})
    raise SystemExit("无法获取沪深300 成分股，请检查网络或 akshare 版本")


def get_pb_history(ak, codes: list[str]) -> dict[str, pd.Series]:
    """逐只股票获取历史市净率（百度股市通），返回 code -> Series(index=日期)。"""

    history: dict[str, pd.Series] = {}
    total = len(codes)
    for index, code in enumerate(codes, 1):
        try:
            df = ak.stock_zh_valuation_baidu(symbol=code, indicator="市净率", period="全部")
        except Exception as exc:  # noqa: BLE001 - 单只失败不影响整体
            print(f"[warn] PB 获取失败 {code}: {exc}")
            continue
        if df is None or df.empty or "value" not in df.columns:
            continue
        values = pd.to_numeric(df["value"], errors="coerce")
        dates = pd.to_datetime(df["date"], errors="coerce")
        series = pd.Series(values.to_numpy(), index=dates).dropna().sort_index()
        if not series.empty:
            history[code] = series
        if index % 50 == 0:
            print(f"PB 进度 {index}/{total}")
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
        raise SystemExit(f"业绩报表缺少营收同比列，可用列: {list(raw.columns)}")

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
        raise SystemExit(f"业绩报表缺少列 {missing}，可用列: {list(raw.columns)}")

    df = raw[list(rename)].rename(columns=rename).copy()
    df["code"] = df["code"].astype(str).str.zfill(6)
    for col in ("net_profit", "profit_yoy", "inc_return", "roa", "eps", "cfps"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["cash_flow_ratio"] = df["cfps"] / df["eps"].where(df["eps"] > 0)
    df["pb_ratio"] = df["code"].map(lambda code: pb_on(pb_map[code], day) if code in pb_map else float("nan"))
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


def main() -> None:
    parser = argparse.ArgumentParser(description="抓取沪深300 基本面快照")
    parser.add_argument("--quarters", type=int, default=8, help="抓取最近几个报告期")
    parser.add_argument(
        "--end", default=None, help="报告期截止日期 YYYY-MM-DD，默认取今天（回测历史区间时需指定）"
    )
    parser.add_argument("--out-dir", default="data_fundamentals", help="快照输出目录")
    parser.add_argument(
        "--universe-file", default="configs/hs300_universe.txt", help="成分股列表输出路径"
    )
    args = parser.parse_args()

    ak = _import_akshare()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    codes = get_constituents(ak)
    print(f"沪深300 成分股: {len(codes)} 只")
    universe_path = Path(args.universe_file)
    universe_path.parent.mkdir(parents=True, exist_ok=True)
    symbols = [f"{INDEX_CODE}.SH"] + [f"{code}.{_exchange_suffix(code)}" for code in codes]
    universe_path.write_text("\n".join(symbols) + "\n", encoding="utf-8")
    print(f"已写入成分股列表: {universe_path}")

    print("抓取历史市净率（逐只股票，约需数分钟）...")
    pb_map = get_pb_history(ak, codes)
    print(f"PB 覆盖 {len(pb_map)}/{len(codes)} 只")

    end_date = date.fromisoformat(args.end) if args.end else date.today()
    for end in recent_quarter_ends(args.quarters, end_date):
        effective = end + timedelta(days=45)
        try:
            raw = ak.stock_yjbb_em(date=end.strftime("%Y%m%d"))
            df = normalize_report(raw, pb_map, effective)
        except SystemExit as exc:
            print(f"[warn] {end} 跳过: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - 接口异常时继续下一期
            print(f"[warn] {end} 抓取失败: {exc}")
            continue
        df = df[df["code"].isin(codes)]
        path = out_dir / f"fundamentals_{effective.isoformat()}.csv"
        df.to_csv(path, index=False, encoding="utf-8-sig")
        print(f"{end} -> {path.name}（{len(df)} 只）")


if __name__ == "__main__":
    sys.exit(main())
