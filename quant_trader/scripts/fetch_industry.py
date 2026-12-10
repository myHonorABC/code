"""抓取申万一级行业指数与成分股（akshare）。

生成：

- ``data_industry/sw_industries.csv``：行业代码、行业名称；
- ``data_industry/sw_index/{行业代码}.csv``：行业指数日线（date, close）；
- ``data_industry/sw_members.csv``：code, name, industry_code, industry_name。

数据为供应商当前口径（行业分类与成分股为最新版本），存在一定的存续偏差，
与项目现有基本面快照的口径一致。

用法::

    python scripts/fetch_industry.py
    python scripts/fetch_industry.py --out-dir data_industry
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

import pandas as pd


def _import_akshare():
    try:
        import akshare as ak  # type: ignore
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise RuntimeError("未安装 akshare，请先执行: pip install akshare") from exc
    return ak


def _industry_code(raw: str) -> str:
    """``801010.SI`` -> ``801010``。"""

    return str(raw).split(".")[0].strip()


def fetch_all(out_dir: str | Path = "data_industry", sleep: float = 0.3) -> dict:
    ak = _import_akshare()
    root = Path(out_dir)
    index_dir = root / "sw_index"
    index_dir.mkdir(parents=True, exist_ok=True)

    industries = ak.index_first_info_sw()
    rows = [
        {
            "industry_code": _industry_code(item["行业代码"]),
            "industry_name": str(item["行业名称"]).strip(),
        }
        for _, item in industries.iterrows()
    ]
    pd.DataFrame(rows).to_csv(root / "sw_industries.csv", index=False, encoding="utf-8")
    print(f"申万一级行业 {len(rows)} 个")

    members: list[dict] = []
    saved = 0
    for item in rows:
        code, name = item["industry_code"], item["industry_name"]
        try:
            hist = ak.index_hist_sw(symbol=code, period="day")
            if hist is None or hist.empty:
                raise RuntimeError("行业指数无数据")
            hist = hist.rename(columns={"日期": "date", "收盘": "close"})[["date", "close"]]
            hist.to_csv(index_dir / f"{code}.csv", index=False, encoding="utf-8")
            saved += 1
        except Exception as exc:  # noqa: BLE001 - 单行业失败继续
            print(f"[warn] 行业指数 {code} {name} 抓取失败: {exc}")

        try:
            cons = ak.index_component_sw(symbol=code)
            for _, row in cons.iterrows():
                stock_code = str(row["证券代码"]).strip().zfill(6)
                members.append(
                    {
                        "code": stock_code,
                        "name": str(row["证券名称"]).strip(),
                        "industry_code": code,
                        "industry_name": name,
                    }
                )
        except Exception as exc:  # noqa: BLE001 - 单行业失败继续
            print(f"[warn] 行业成分股 {code} {name} 抓取失败: {exc}")
        time.sleep(sleep)

    frame = pd.DataFrame(members).drop_duplicates(subset=["code"])
    frame.to_csv(root / "sw_members.csv", index=False, encoding="utf-8")
    print(f"行业指数 {saved}/{len(rows)} 个，成分股 {len(frame)} 只")
    return {"industries": len(rows), "index_files": saved, "members": len(frame)}


def main() -> None:
    parser = argparse.ArgumentParser(description="抓取申万一级行业指数与成分股")
    parser.add_argument("--out-dir", default="data_industry", help="输出目录")
    parser.add_argument("--sleep", type=float, default=0.3, help="相邻请求间隔（秒）")
    args = parser.parse_args()
    result = fetch_all(out_dir=args.out_dir, sleep=args.sleep)
    print(f"完成：{result}")


if __name__ == "__main__":
    main()
