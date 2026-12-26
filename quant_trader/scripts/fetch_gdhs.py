"""抓取全市场股东户数（季度），落到 data_cache/gdhs/{统计截止日}.parquet。

用途：构造「筹码集中度」因子——股东户数减少意味着筹码集中，历史上对后续收益有预测力，
且与行情/财务字段不同源（属于正交数据）。

接口：akshare ``stock_zh_a_gdhs(symbol="YYYYMMDD")``，参数是股东户数统计截止日，
返回全市场约 5000 只股票的本次/上次户数、增减比例、户均持股与公告日期。
PIT 使用方式：以 ``公告日期`` 为准，回测某日只能用公告日期不晚于该日的数据。
"""

from __future__ import annotations

import argparse
import time
from datetime import date
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = PROJECT_ROOT / "data_cache" / "gdhs"

#: 需要抓取的统计截止日：2017 年起每个季末
QUARTER_ENDS = [
    date(year, month, day)
    for year in range(2017, date.today().year + 1)
    for month, day in ((3, 31), (6, 30), (9, 30), (12, 31))
]

COLUMNS = {
    "代码": "code",
    "股东户数-本次": "holders",
    "股东户数-上次": "holders_prev",
    "股东户数-增减比例": "holders_chg",
    "户均持股市值": "avg_mv",
    "户均持股数量": "avg_shares",
    "总市值": "total_mv",
    "总股本": "total_shares",
    "股东户数统计截止日-本次": "report_date",
    "公告日期": "announce_date",
}


def fetch(day: date, out_dir: Path, log=print) -> Path | None:
    import akshare as ak

    path = out_dir / f"{day.isoformat()}.parquet"
    if path.exists():
        log(f"  {day} 已存在，跳过")
        return path
    try:
        raw = ak.stock_zh_a_gdhs(symbol=day.strftime("%Y%m%d"))
    except Exception as exc:  # noqa: BLE001
        log(f"  {day} 抓取失败：{type(exc).__name__} {exc}")
        return None
    if raw is None or raw.empty:
        log(f"  {day} 返回空")
        return None
    frame = raw.rename(columns=COLUMNS)
    keep = [value for value in COLUMNS.values() if value in frame.columns]
    frame = frame[keep].copy()
    frame["code"] = frame["code"].astype(str).str.zfill(6)
    for name in ("report_date", "announce_date"):
        if name in frame.columns:
            frame[name] = pd.to_datetime(frame[name], errors="coerce")
    out_dir.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(path, index=False)
    log(f"  {day} 已保存 {len(frame)} 行（公告日期 {frame['announce_date'].min()} ~ {frame['announce_date'].max()}）")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取全市场股东户数（季度）")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--sleep", type=float, default=1.0)
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    print(f"统计截止日 {len(QUARTER_ENDS)} 个，输出目录 {out_dir}")
    ok = 0
    for day in QUARTER_ENDS:
        print(f"[{day}]")
        if fetch(day, out_dir) is not None:
            ok += 1
        time.sleep(max(args.sleep, 0.0))
    print(f"完成：成功 {ok}/{len(QUARTER_ENDS)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
