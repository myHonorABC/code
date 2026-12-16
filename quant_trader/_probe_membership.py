# -*- coding: utf-8 -*-
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path("src").resolve()))
import akshare as ak
from quant_trader.data.fundamentals_fetch import get_constituents

code = "399673"
print("=== get_constituents ===")
try:
    cur = get_constituents(ak, code)
    print("count:", len(cur), "first5:", cur[:5])
except Exception as e:
    print("get_constituents FAILED:", type(e).__name__, e)
    cur = []

print("=== probe columns of each source ===")
for fname, kwargs in [("index_stock_cons_csindex", {"symbol": code}), ("index_stock_cons", {"symbol": code})]:
    func = getattr(ak, fname, None)
    if func is None:
        print(fname, ": not available"); continue
    try:
        df = func(**kwargs)
        print(f"{fname}: OK rows={len(df)} cols={list(df.columns)}")
        for col in df.columns:
            if any(k in str(col) for k in ["日期", "date", "Date", "生效", "纳入", "调整"]):
                vals = df[col].dropna().unique()[:5]
                print(f"   date-like col '{col}': sample={list(vals)}")
    except Exception as e:
        print(f"{fname}: FAILED {type(e).__name__}: {str(e)[:120]}")

print("=== compare with latest membership period ===")
raw = json.loads(Path("data_cache/cyb50_membership.json").read_text(encoding="utf-8"))
latest_day = max(raw)
latest = set(s.split(".")[0] for s in raw[latest_day])
cur_set = set(cur)
print("latest period:", latest_day, "count:", len(latest))
print("current count:", len(cur_set))
print("added (in current, not latest):", sorted(cur_set - latest)[:10])
print("removed (in latest, not current):", sorted(latest - cur_set)[:10])
print("identical:", latest == cur_set)
