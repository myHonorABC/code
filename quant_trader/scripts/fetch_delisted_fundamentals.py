"""退市股基本面补全：巨潮资讯抓取财务 + 百度估值补 PB。

背景
----
在市股票的 PIT 基本面由 ``data/fundamentals_fetch.py`` 从东财业绩报表抓取，
但东财业绩报表不覆盖已退市公司，导致成分时间轴里出现约 3% 的“结构性缺失”
（这些公司当年在指数里，却永远进不了基本面策略的候选池）。

数据来源（不使用 Tushare）
--------------------------
- 财务：巨潮资讯（cninfo）定期报告 PDF，解析“主要会计数据和财务指标”表；
- 市净率：akshare 的百度估值接口 ``stock_zh_valuation_baidu``，退市股有完整
  历史；取不到时退化为“未复权收盘价 ÷ 每股净资产”。

产出按 ``code`` 覆盖合并进 ``data_fundamentals_pit``，不删除已有在市股票数据。
PDF 与 PB 缓存落在 ``data_cache/delisted_fetch/``（随 data_cache 一并被 git 忽略）。

用法
----
    python scripts/fetch_delisted_fundamentals.py                 # 自动识别成分时间轴里的退市缺口
    python scripts/fetch_delisted_fundamentals.py --codes 600485,000413
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pandas as pd  # noqa: E402

FUND_DIR = ROOT / "data_fundamentals_pit"
CACHE = ROOT / "data_cache"
WORK = CACHE / "delisted_fetch"
PB_CACHE = WORK / "pb"
PDF_CACHE = WORK / "pdf"

#: 成分时间轴文件：用于自动识别“曾是指数成分但已退市”的缺口
MEMBERSHIPS = (
    "hs300_membership.json",
    "sh50_membership.json",
    "star50_membership.json",
    "cyb50_membership.json",
    "sh180_proxy_membership.json",
)

COLUMNS = [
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

#: 只补该报告期及之后的数据：回测 2017-09-18 起、预热 400 天，2016 中报已够用
REPORT_FROM = "2016-06-30"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

#: 巨潮定期报告分类 → 报告期日
CNINFO_CATEGORIES = {
    "annual": ("category_ndbg_szsh", "12-31"),
    "h1": ("category_bndbg_szsh", "06-30"),
    "q1": ("category_yjdbg_szsh", "03-31"),
    "q3": ("category_sjdbg_szsh", "09-30"),
}


# ---------------------------------------------------------------------------
# 缺口识别
# ---------------------------------------------------------------------------
def covered_codes() -> set[str]:
    """PIT 目录里已有记录的股票代码。"""

    codes: set[str] = set()
    for path in sorted(FUND_DIR.glob("fundamentals_*.csv")):
        try:
            frame = pd.read_csv(path, usecols=["code"], dtype={"code": str})
        except (OSError, ValueError):
            continue
        codes |= {str(value).strip().zfill(6) for value in frame["code"].dropna()}
    return codes


def listed_codes() -> set[str]:
    """当前仍在市交易的代码（baostock 快照）；取不到时返回空集，不阻断流程。"""

    try:
        import baostock as bs

        login = bs.login()
        if login.error_code != "0":
            return set()
        try:
            result = bs.query_all_stock(day=date.today().isoformat())
            out: set[str] = set()
            while result.next():
                out.add(str(result.get_row_data()[0])[3:9])
            return out
        finally:
            bs.logout()
    except Exception:  # noqa: BLE001 - 离线环境退化为按缺口全部处理
        return set()


def discover(codes: list[str] | None) -> list[str]:
    """显式指定代码时直接用；否则取“成分并集里 PIT 没记录且已退市”的代码。"""

    if codes:
        return sorted({code.strip().zfill(6) for code in codes if code.strip()})
    have = covered_codes()
    listed = listed_codes()
    missing: set[str] = set()
    for name in MEMBERSHIPS:
        path = CACHE / name
        if not path.exists():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        for symbol in {item for members in raw.values() for item in members}:
            bare = symbol.split(".")[0]
            if bare not in have and (not listed or bare not in listed):
                missing.add(bare)
    return sorted(missing)


# ---------------------------------------------------------------------------
# 巨潮资讯：公告目录与 PDF 解析
# ---------------------------------------------------------------------------
def _get(url: str, timeout: int = 60) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _post(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(payload).encode(),
        headers={
            "User-Agent": UA,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    with urllib.request.urlopen(request, timeout=40) as response:
        return json.loads(response.read().decode("utf-8"))


def cninfo_org_ids(codes: list[str]) -> dict[str, str]:
    """深市 orgId 取自股票清单（含退市股）；沪市用 ``gssh0+代码`` 规则。"""

    mapping: dict[str, str] = {}
    try:
        raw = json.loads(
            _get("http://www.cninfo.com.cn/new/data/szse_stock.json").decode("utf-8")
        )
        items = raw.get("stockList") or raw
        mapping = {str(i.get("code")): str(i.get("orgId")) for i in items if i.get("code")}
    except Exception:  # noqa: BLE001
        mapping = {}
    out: dict[str, str] = {}
    for code in codes:
        if code in mapping:
            out[code] = mapping[code]
        elif code.startswith("6"):
            out[code] = f"gssh0{code}"
    return out


def cninfo_reports(code: str, org: str) -> list[dict]:
    entries: list[dict] = []
    for kind, (category, _) in CNINFO_CATEGORIES.items():
        try:
            data = _post(
                "http://www.cninfo.com.cn/new/hisAnnouncement/query",
                {
                    "pageNum": "1",
                    "pageSize": "100",
                    "column": "szse",
                    "tabName": "fulltext",
                    "stock": f"{code},{org}",
                    "category": category,
                    "seDate": "2016-01-01~2026-12-31",
                    "isHLtitle": "true",
                },
            )
        except Exception:  # noqa: BLE001 - 单类失败继续其他报告类型
            continue
        for item in data.get("announcements") or []:
            title = str(item.get("announcementTitle", ""))
            if "摘要" in title or "英文" in title or "已取消" in title:
                continue
            entries.append(
                {
                    "code": code,
                    "kind": kind,
                    "title": title,
                    "time": item.get("announcementTime"),
                    "url": "https://static.cninfo.com.cn/" + str(item.get("adjunctUrl")),
                }
            )
    return entries


_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def _flatten(text: str) -> str:
    """去掉所有空白并统一全半角，便于跨板块匹配表头。"""

    flat = re.sub(r"\s+", "", text)
    return flat.replace("（", "(").replace("）", ")").replace("：", ":").replace("，", ",")


def _nums(flat: str, labels: tuple[str, ...], count: int = 6) -> list[float]:
    for label in labels:
        index = flat.find(label)
        if index < 0:
            continue
        window = flat[index + len(label) : index + len(label) + 300]
        values: list[float] = []
        for raw in _NUM.findall(window)[:count]:
            try:
                values.append(float(raw.replace(",", "")))
            except ValueError:
                continue
        if values:
            return values
    return []


def parse_report(path: Path) -> dict:
    """解析一份定期报告 PDF 的主要会计数据（单位：元，与万元表头自动换算）。"""

    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(path.read_bytes()))
    text = "\n".join((page.extract_text() or "") for page in reader.pages[:20])
    flat = _flatten(text)
    return {
        "revenue": _nums(
            flat, ("营业收入(元)", "营业总收入(元)", "营业收入", "营业总收入")
        ),
        "profit": _nums(
            flat,
            (
                "归属于上市公司股东的净利润(元)",
                "归属于上市公司股东的净利润",
                "净利润(元)",
                "净利润",
            ),
        ),
        "cash": _nums(flat, ("经营活动产生的现金流量净额(元)", "经营活动产生的现金流量净额")),
        "assets": _nums(flat, ("总资产(元)", "资产总额(元)", "总资产", "资产总额")),
        "bvps": _nums(
            flat,
            (
                "归属于上市公司股东的每股净资产(元/股)",
                "每股净资产(元/股)",
                "每股净资产",
            ),
        ),
        "wan": "单位:万元" in flat[:6000],
    }


def _pick(values: list[float], kind: str, scale: float) -> float | None:
    """取累计口径：季报首列是本报告期，三季报的“年初至报告期末”在第 4 列。"""

    if not values:
        return None
    if kind == "q3" and len(values) >= 4 and values[3] >= values[0]:
        return values[3] * scale
    return values[0] * scale


# ---------------------------------------------------------------------------
# 财务抓取
# ---------------------------------------------------------------------------
def fetch_cninfo(codes: list[str]) -> pd.DataFrame:
    PDF_CACHE.mkdir(parents=True, exist_ok=True)
    orgs = cninfo_org_ids(codes)
    rows: list[dict] = []
    for index, code in enumerate(codes, 1):
        org = orgs.get(code)
        if not org:
            print(f"[{index}/{len(codes)}] {code} 无 orgId，跳过")
            continue
        entries = cninfo_reports(code, org)
        print(f"[{index}/{len(codes)}] {code} 报告 {len(entries)} 份")
        for entry in entries:
            # 报告期早于预热窗口的报告直接跳过，不必下载 PDF
            match = re.search(r"(\d{4})\s*年", entry["title"])
            if not match:
                continue
            report_end = f"{match.group(1)}-{CNINFO_CATEGORIES[entry['kind']][1]}"
            if report_end < REPORT_FROM:
                continue
            digest = hashlib.md5(entry["url"].encode()).hexdigest()[:16]
            path = PDF_CACHE / f"{digest}.pdf"
            try:
                if not path.exists():
                    path.write_bytes(_get(entry["url"]))
                parsed = parse_report(path)
            except Exception:  # noqa: BLE001 - 单份失败不影响其他报告
                continue
            scale = 10000.0 if parsed["wan"] else 1.0
            rows.append(
                {
                    "code": code,
                    "report_end": report_end,
                    "announce_date": pd.Timestamp(
                        int(entry["time"]), unit="ms", tz="Asia/Shanghai"
                    ).date().isoformat(),
                    "net_profit": _pick(parsed["profit"], entry["kind"], scale),
                    "revenue": _pick(parsed["revenue"], entry["kind"], scale),
                    "cash": _pick(parsed["cash"], entry["kind"], scale),
                    "assets": _pick(parsed["assets"], entry["kind"], scale),
                    "bvps": parsed["bvps"][0] if parsed["bvps"] else None,
                }
            )

    if not rows:
        return pd.DataFrame(columns=COLUMNS)

    frame = pd.DataFrame(rows).dropna(subset=["net_profit", "revenue"])
    frame = frame.sort_values(["code", "report_end", "announce_date"]).drop_duplicates(
        subset=["code", "report_end"], keep="first"
    )
    frame = frame[
        (frame["revenue"].abs() >= 1e6) & (frame["net_profit"].abs() >= 1e4)
    ].copy()

    priors = frame.set_index(["code", "report_end"])
    frame["roa"] = (frame["net_profit"] / frame["assets"] * 100).where(frame["assets"] > 0)
    frame["cash_flow_ratio"] = (frame["cash"] / frame["net_profit"]).where(
        frame["net_profit"] != 0
    )
    frame["inc_return"] = [
        _yoy(row.revenue, row.code, row.report_end, priors["revenue"])
        for row in frame.itertuples(index=False)
    ]
    frame["profit_yoy"] = [
        _yoy(row.net_profit, row.code, row.report_end, priors["net_profit"])
        for row in frame.itertuples(index=False)
    ]
    return fill_pb(frame)


def _yoy(value: float, code: str, report_end: str, series: pd.Series) -> float | None:
    """与自身上年同期比较，避免直接解析“增减”列带来的口径错误。"""

    prior_key = (code, f"{int(report_end[:4]) - 1}{report_end[4:]}")
    base = series.get(prior_key)
    if base is None or pd.isna(base) or base == 0:
        return None
    return (value / base - 1) * 100


# ---------------------------------------------------------------------------
# 市净率
# ---------------------------------------------------------------------------
def fill_pb(frame: pd.DataFrame) -> pd.DataFrame:
    """按公告日对齐百度估值的历史市净率；缺失时用未复权价 ÷ 每股净资产。"""

    import akshare as ak

    PB_CACHE.mkdir(parents=True, exist_ok=True)
    frame["pb_ratio"] = None
    for code, group in frame.groupby("code"):
        cache_file = PB_CACHE / f"{code}.parquet"
        if cache_file.exists():
            history = pd.read_parquet(cache_file)
        else:
            try:
                history = ak.stock_zh_valuation_baidu(
                    symbol=code, indicator="市净率", period="全部"
                )
            except Exception:  # noqa: BLE001
                continue
            if history is None or history.empty:
                continue
            history = history.rename(columns={"date": "trade_date", "value": "pb"})
            history["trade_date"] = pd.to_datetime(history["trade_date"])
            history.to_parquet(cache_file, index=False)
        history = history.sort_values("trade_date")
        for row in group.itertuples():
            day = pd.Timestamp(row.announce_date)
            window = history[history["trade_date"] <= day]
            if len(window) and pd.notna(window["pb"].iloc[-1]):
                value = float(window["pb"].iloc[-1])
                if 0 < value < 500:
                    frame.loc[row.Index, "pb_ratio"] = value
                    continue
            if pd.notna(row.bvps) and row.bvps and row.bvps > 0:
                market = "SH" if code.startswith("6") else "SZ"
                price_file = CACHE / f"{code}_{market}_none_xueqiu.parquet"
                if not price_file.exists():
                    continue
                prices = pd.read_parquet(price_file)
                prices = prices.set_index(pd.to_datetime(prices["datetime"])).sort_index()
                window = prices[prices.index <= day]
                if len(window):
                    frame.loc[row.Index, "pb_ratio"] = (
                        float(window["close"].iloc[-1]) / float(row.bvps)
                    )
    return frame


# ---------------------------------------------------------------------------
# 合并
# ---------------------------------------------------------------------------
def merge(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 0
    frame = frame.copy()
    frame["code"] = frame["code"].astype(str).str.zfill(6)
    frame["report_end"] = pd.to_datetime(frame["report_end"]).dt.strftime("%Y-%m-%d")
    for column in COLUMNS:
        if column not in frame:
            frame[column] = None
    written = 0
    for report_end, group in frame.groupby("report_end"):
        path = FUND_DIR / f"fundamentals_{report_end}.csv"
        new_rows = group[COLUMNS].copy()
        if path.exists():
            old = pd.read_csv(path, dtype={"code": str}, encoding="utf-8-sig")
            old["code"] = old["code"].str.zfill(6)
            merged = pd.concat(
                [old[~old["code"].isin(new_rows["code"])], new_rows], ignore_index=True
            )
        else:
            merged = new_rows
        merged.sort_values("code").to_csv(path, index=False, encoding="utf-8-sig")
        written += len(new_rows)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="退市股基本面补全（巨潮财务 + 百度估值 PB）")
    parser.add_argument("--codes", default="", help="逗号分隔的股票代码；留空则自动识别")
    args = parser.parse_args()

    codes = [item for item in args.codes.replace("，", ",").split(",") if item.strip()]
    targets = discover(codes)
    if not targets:
        print("没有需要补全的退市股（成分时间轴均已覆盖）")
        return
    preview = ", ".join(targets[:10]) + (" …" if len(targets) > 10 else "")
    print(f"待补全 {len(targets)} 只：{preview}")

    frame = fetch_cninfo(targets)
    if frame.empty:
        print("巨潮未取到可用数据")
        return
    hit = frame["pb_ratio"].notna().sum()
    print(f"解析 {len(frame)} 行，PB 命中 {hit}/{len(frame)}")
    written = merge(frame)
    print(f"已写入 {written} 行，覆盖 {frame['report_end'].nunique()} 个报告期")


if __name__ == "__main__":
    main()
