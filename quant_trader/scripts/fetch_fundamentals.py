"""抓取指数成分股与基本面快照（akshare）命令行入口。

生成：

- ``data_fundamentals/fundamentals_{指数代码}_YYYY-MM-DD.csv``：季度财报快照，
  文件日期为“报告期 + 45 天”，作为可用日期；不同指数写入不同文件，
  已存在的快照会跳过，不会重复下载或覆盖；
- ``configs/hs300_universe.txt``：指定指数（默认沪深300）的当前成分股 + 指数本身；
  非 000300 指数自动改用 ``configs/universe_{指数代码}.txt``。

用法::

    python scripts/fetch_fundamentals.py --quarters 13 --end 2024-12-31
    python scripts/fetch_fundamentals.py --index-code 000905

``--index-code`` 可指定任意指数（默认 000300 沪深300，如 000905 中证500、
000016 上证50），供后续各类基本面策略复用。

口径与局限：

- PB 来自百度股市通的历史市净率序列（逐只股票），其余指标来自东财业绩报表；
- akshare 未提供 ROA，这里用“净资产收益率”替代；扣非净利润用“净利润 > 0”
  近似。两者都会让选股结果与聚宽原版存在差异。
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
