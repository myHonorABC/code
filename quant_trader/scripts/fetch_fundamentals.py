"""抓取指数成分股与逐股实际公告日 PIT 基本面（akshare）。

生成：

- ``data_fundamentals_pit/fundamentals_YYYY-MM-DD.csv``：每个报告期一个文件，
  每行是一只股票在该报告期的数据，包含实际披露日 ``announce_date``，公告次日
  生效；所有指数共用同一目录，按 ``(code, report_end)`` 增量补充，不重复下载
  已覆盖记录；
- ``data_fundamentals_pit/pb_history/{code}.csv``：历史 PB 缓存，命中后不再重复下载；
- ``data_fundamentals_pit/attempted_periods.json``：已抓取但成分股无数据的期次，
  按指数记录，后续运行不再重复请求；
- ``configs/hs300_universe.txt``：指定指数（默认沪深300）的当前成分股 + 指数本身；
  非 000300 指数自动改用 ``configs/universe_{指数代码}.txt``。成分股列表默认复用
  本地文件，``--refresh-universe`` 可强制重新拉取。

用法::

    python scripts/fetch_fundamentals.py --quarters 13 --end 2024-12-31
    python scripts/fetch_fundamentals.py --index-code 000905

``--index-code`` 可指定任意指数（默认 000300 沪深300，如 000905 中证500、
000016 上证50），供后续各类基本面策略复用。

口径与局限：

- 实际披露日来自东财全市场披露日期表；缺失时回退到法定披露截止日；
- PB 来自百度股市通，取公告日当日或之前最近交易日；其余指标来自东财业绩报表；
- akshare 未提供 ROA，这里用“净资产收益率”替代；扣非净利润用“净利润 > 0”
  近似。两者都会让选股结果与聚宽原版存在差异；
- 需要网络与 akshare 依赖（``pip install akshare``）。

实际抓取逻辑在 ``quant_trader.data.fundamentals_fetch``，Web 控制台共用同一实现。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from quant_trader.data.fundamentals_fetch import main  # noqa: E402

if __name__ == "__main__":
    main()
