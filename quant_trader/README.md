# quant-trader

A股/期货量化回测框架（Python），以「数据 → 策略 → 风控 → 回测引擎 → 绩效分析」为核心闭环，内置 10 个策略、行业龙头动态股票池与指数成分时间轴，配套本地 Web 控制台与实时模拟交易。

## 特性

- **事件驱动回测引擎**：回测与实盘/模拟盘共用策略代码
- **A股规则内置**：T+1、涨跌停、印花税、佣金、过户费、100 股最小单位
- **多数据源适配**：雪球（默认，免 token）/ Tushare / AkShare / CSV，Parquet 本地缓存
- **10 个内置策略**：双均线、动量、均值回归、个股趋势突破、利弗莫尔、白马攻防、多因子指数增强、格雷厄姆成长、价值 + RSRS 择时、行业 ETF 轮动
- **行业龙头股票池**：申万一级行业内四因子百分位打分，5 套权重方案 × 4 档规模，按年/半年重检，全程 PIT（只用当日可见数据）
- **指数成分时间轴**：动态标的池，调出成分默认不强平、仅禁止再买入，可配置调出即清仓
- **PIT 数据管道**：按报告期 + 实际公告日落盘的基本面、每日历史市值
- **风控层**：单票/总仓位限制、最大回撤熔断、止损止盈
- **绩效分析**：收益、年化、夏普、最大回撤、卡玛、胜率、换手率
- **HTML 报告**：净值曲线、回撤曲线、成交明细、次日交易计划
- **Web 控制台**：浏览器内完成交易日历、行情下载、龙头池生成、参数配置、回测与报告查看（标准库实现，零额外依赖）
- **模拟交易**：实时轮询行情 + 与回测同一套撮合/风控规则
- **AI 接口预留**：`Predictor` / `FeaturePipeline` 抽象，模型可插拔

## 目录结构

```
quant_trader/
├── pyproject.toml
├── run.py                    # 免安装入口（自动把 src 加入路径）
├── configs/                  # YAML 回测配置 + 标的池 txt
├── scripts/                  # 数据抓取、龙头池生成、策略对比与参数验证
├── data_cache/               # 行情 Parquet 缓存、成分时间轴、龙头池登记表
├── data_fundamentals_pit/    # PIT 基本面（按报告期，含实际公告日）
├── data_industry/            # 申万行业与成分映射
├── docs/                     # 架构、策略说明、模拟交易指南
├── reports/                  # HTML 报告与多策略对比结果
├── paper_sessions/           # 模拟交易会话记录
├── src/quant_trader/
│   ├── config.py             # 配置管理
│   ├── cli.py                # 命令行入口
│   ├── data/                 # 数据层：模型/数据源/缓存/馈送
│   ├── engine/               # 回测引擎：撮合/账户/主循环
│   ├── strategy/             # 策略层：基类/注册/10 个策略/成分与 ST 过滤
│   ├── leader/               # 行业龙头动态股票池
│   ├── risk/                 # 风控层
│   ├── analysis/             # 绩效分析与报告
│   ├── paper/                # 实时模拟交易（行情轮询/撮合/会话）
│   ├── ai/                   # AI 接口层（预留）
│   ├── web/                  # 本地 Web 控制台（标准库 HTTP + 原生前端）
│   └── templates/            # HTML 报告模板
└── tests/                    # 单元测试
```

## 安装

```bash
cd quant_trader
pip install -e ".[dev]"          # 基础 + 开发依赖（雪球数据源无需额外依赖）
pip install -e ".[data]"         # 可选：安装 tushare / akshare
```

> 若访问 pypi.org 超时，可加国内镜像：
> `pip install -e ".[dev]" -i https://pypi.tuna.tsinghua.edu.cn/simple`

## Web 控制台（推荐）

启动本地 Web 界面，浏览器内完成「下载行情 → 生成龙头池 → 配置参数 → 运行回测 → 查看报告」：

```bash
python run.py web                    # 默认 http://127.0.0.1:8000/
python run.py web --port 9000        # 指定端口
python run.py web --no-browser       # 不自动打开浏览器
```

> 若已 `pip install -e .`，也可使用 `quant-trader web`。
> Web 服务仅监听本机回环地址，无鉴权，请勿直接暴露到公网。

界面包含六个页签：

| 页签 | 功能 |
|---|---|
| **交易日历** | 查看/刷新交易日历，供回测区间与交易日校验 |
| **数据下载** | 选择数据源/复权方式/日期与标的，后台下载并展示进度、日志、本地缓存列表；可一并下载 PIT 基本面 |
| **回测配置** | 配置区间、初始资金、标的池（universe / 成分时间轴）、策略及参数、交易成本、风控；含**行业龙头池生成面板**，支持载入/保存 YAML |
| **回测报告** | 绩效指标卡、净值曲线、回撤曲线（支持鼠标悬停）、次日交易计划、成交明细搜索、历史 HTML 报告 |
| **策略说明** | 各策略的信号逻辑与参数文档 |
| **模拟交易** | 启动模拟会话、实时报价、持仓/成交/历史会话查看 |

Web 端与 CLI 共用同一套配置模型、数据缓存与回测引擎；在界面中保存的配置会写入
`configs/*.yaml`，生成的报告会写入 `reports/`，与 CLI 完全互通。

## 快速开始

### 1. 生成示例数据并回测（离线）

```bash
python scripts/gen_sample_data.py                 # 生成 data_cache/*.csv
python run.py backtest -c configs/dual_ma.yaml    # 需先把 data.source 改为 "csv"
```

回测结束后会在 `reports/` 下生成 HTML 报告。

> `run.py` 是免安装入口（自动把 `src` 加入路径）。若已 `pip install -e .`，
> 也可直接使用 `quant-trader backtest -c configs/dual_ma.yaml`。

### 2. 使用真实数据源（默认雪球）

`configs/dual_ma.yaml` 默认从**雪球**下载行情，无需注册、无需 token（首次请求
自动获取雪球 Cookie），仅使用 Python 标准库，无需额外安装依赖：

```yaml
data:
  source: "xueqiu"     # 默认数据源
  cache_dir: "data_cache"
  adjust: "qfq"        # 前复权
  token: null          # 可留空；如需固定会话可填浏览器 Cookie 的 xq_a_token
```

先下载数据再回测：

```bash
python run.py download -c configs/dual_ma.yaml
python run.py backtest -c configs/dual_ma.yaml
```

也可以直接一行跑通（默认同样走雪球）：

```bash
python run.py quickstart --symbol 000001.SZ --start 2023-01-01 --end 2023-12-31
```

若需换用其他数据源，把 `data.source` 改为 `tushare` / `akshare` 并配置 token：

```yaml
data:
  source: "tushare"
  token: "你的token"
```

### 3. 列出内置策略

```bash
quant-trader list-strategies
```

## 内置策略

所有策略共用同一套 `StrategyContext` 下单接口，均支持大盘过滤参数
`index_symbol`（默认 `000300.SH`）、`index_ma`（默认 200）、`use_index_filter`，
以及 `weight`（单策略目标仓位）。

| 策略名 | 思路 | 关键参数（默认值） | 数据依赖 |
|---|---|---|---|
| `dual_ma` | 短均线上穿长均线买入、下穿卖出；多标的时按金叉顺序持仓至 `max_positions` | `short=10`、`long=20` | 行情 |
| `momentum` | 每 `rebalance_days` 按近 `lookback` 日涨幅排序，取前 `max_positions` 只等权 | `lookback=20`、`rebalance_days=20`、`max_positions=10` | 行情 |
| `mean_reversion` | 价格偏离均线的 Z 值跌破阈值买入、回归后卖出，叠加趋势均线与个股止损 | `window=10`、`entry_z=2.0`、`exit_z=-0.5`、`trend_ma=60`、`stop_loss_pct=0.08` | 行情 |
| `stock_trend` | 唐奇安通道突破入场 + ATR 移动止损，可剔除过度延伸与低波动标的 | `entry_days=20`、`atr_stop=3.0`、`min_atr_pct=0.015`、`extension_atr=0` | 行情 |
| `livermore` | 关键点突破试仓 + 盈利加仓，跌破关键低点或止损位离场 | `entry_days=20`、`stop_loss_pct=0.10`、`add_profit_pct=0.05`、`initial_weight=0.5` | 行情 |
| `white_horse` | 白马攻防：市场温度（沪深300 区间位置 + MA100/MA200）决定持仓数与动量上限，PB/ROA/现金流/增速初筛后按动量精选 | `num_stock_bull=8`、`num_stock_bear=4`、`momentum_days=40`、`min_r_sq=0.4`、`momentum_cap=0.15` | PIT 基本面 |
| `multi_factor` | 成分股内价值/质量/成长/动量/低波五因子横截面打分，取前 `num_stocks` 只等权 | `num_stocks=20`、`rebalance_days=20`、`momentum_days=60`、`w_value=0.15`、`w_quality=0.30`、`w_growth=0.15`、`w_momentum=0.35`、`w_lowvol=0.10` | PIT 基本面 |
| `graham_growth` | 格雷厄姆成长公式 `V = EPS × (8.5 + 2g)` 估算内在价值，`V/P` 越高越优 | `num_stocks=10`、`min_roe=8`、`min_ratio=1.0`、`growth_cap=30` | PIT 基本面 |
| `value_rsrs` | 价值因子选股 + RSRS 斜率择时（自适应分位阈值），带调仓缓冲带减少换手 | `n_days=18`、`stock_num=10`、`hold_buffer=3`、`threshold_mode=adaptive` | PIT 基本面 |
| `industry_rotation` | 行业/主题 ETF 动量轮动：取动量前 `top_n` 等权，指数跌破 MA 清仓 | `momentum_days=20`、`rebalance_days=40`、`top_n=3`、`min_momentum=0` | 行情 + `universe` 传 ETF 列表 |

> 标注「PIT 基本面」的策略需要 `data_fundamentals_pit/`（默认 `fundamental_dir`），
> 首次使用可执行 `python scripts/fetch_fundamentals.py` 下载。
> `industry_rotation` 是 ETF 轮动策略，需在 `universe` 中显式给出行业/主题 ETF 代码。

另有两个可叠加的策略包装器（不改写策略本身逻辑）：

- `MembershipFilterStrategy`：按成分时间轴限制每日可选标的（引擎在配置 `membership_file` 时自动包裹）
- `STFilterStrategy`：持仓遇 ST 次日开盘清仓、选股遇 ST 从当日可选池剔除（脚本中按 `STTimeline` 手动包裹，见 `scripts/compare_sz50_st_filter.py`；配置里的 `data.st_periods` 则由数据层按 ST 的 5% 涨跌停幅度处理）

## 标的池：龙头股与指数成分

回测的标的池有三种给法，可任选其一：

| 方式 | 配置 | 说明 |
|---|---|---|
| 固定列表 | `universe: [...]` | 直接给出代码列表 |
| 文本文件 | `universe_file: ../configs/hs300_universe.txt` | 每行一个代码 |
| 成分时间轴 | `membership_file: ../data_cache/leader_dyn_100_3_membership.json` | 逐日生效的动态成分/龙头池 |

### 指数成分时间轴（membership_file）

时间轴为 JSON：`{"生效日": ["300001.SZ", ...], ...}`，每个日期表示该日**生效后**的成分。
回测时引擎自动包裹成分过滤：

- 非成分股当日不可买入；
- 调出成分**默认不强制卖出**，持仓按策略自身逻辑择机离场（避免指数调样带来的额外成本）；
- 设 `membership_force_sell: true` 可改为「调出即市价清仓」。

时间轴由 Web 控制台「回测配置 → 标的池」中的**更新成分股 / 更新动态成分**按钮按指数增量追加调样期别
（对应接口 `POST /api/update-constituents`、`POST /api/update-membership`），产物写入
`data_cache/*_membership.json`（如 `cyb50_membership.json`、`sh50_membership.json`、
`star50_membership.json`）。

已有时间轴后，可用脚本做成分池的全策略横向对比：

```bash
python scripts/compare_cyb50_dynamic.py      # 创业板50 动态成分
python scripts/compare_sh50_dynamic.py       # 上证50 动态成分
python scripts/compare_star50_dynamic.py     # 科创50 动态成分
```

### 行业龙头动态股票池

龙头不是简单取「市值最大的几只」，而是在**申万一级行业**内对四个因子做百分位打分后加权：

| 因子 | 说明 |
|---|---|
| 总市值 | 当日历史总市值（`data_cache/marketcap_hist/`；缺失时按当前市值与价格折算近似） |
| 净利润 | PIT 年报净利润 |
| ROE | PIT 年报 ROE |
| 净利润增速 | PIT 年报净利润同比 |

5 套权重方案（`S1` 市值主导 → `S5` 质量主导）：

| 方案 | 总市值 | 净利润 | ROE | 净利润增速 |
|---|---|---|---|---|
| S1 市值主导 | 0.70 | 0.15 | 0.10 | 0.05 |
| S2 偏市值 | 0.55 | 0.20 | 0.15 | 0.10 |
| S3 均衡 | 0.45 | 0.25 | 0.20 | 0.10 |
| S4 偏盈利 | 0.35 | 0.30 | 0.25 | 0.10 |
| S5 质量主导 | 0.25 | 0.25 | 0.30 | 0.20 |

其他规则：

- **规模**：20 / 50 / 100 / 200 只四档；
- **行业分散**：按各行业容量分配名额（`dynamic_slots` 可让名额随行业容量浮动），名额内按综合得分取龙头；
- **重检频率**：`annual`（每年首个交易日）/ `semi`（每年 1 月、7 月首个交易日）；
- **PIT 约束**：重检时只使用当日可见数据——基本面取**公告日不晚于检测日**的最新一期年报（只取年报，避免季报累计口径差异），市值用当日价格折算，避免前视偏差；
- **入池过滤**：ST/退市、无申万行业分类、上市过晚（次新）、K 线过短、最新行情缺失的标的均不入池。

产物：

- 成分时间轴 `data_cache/leader_dyn_{规模}_{方案}_membership.json`（半年度池带 `_semi` 后缀）；
- 登记表 `data_cache/leader_pools.json`：记录每套池的规模、方案、因子权重、重检方式、期数与起止期，Web 端据此列出可选池。

三种生成方式：

```bash
# 1) 脚本直接生成 / 补跑（--force 忽略 1 月、7 月上旬的重检窗口）
python scripts/update_leader_pools.py --force
python scripts/update_leader_pools.py --detect annual --sizes 20,50

# 2) Web 控制台 → 回测配置 → 龙头池 → 选择规模/方案/重检方式 → 生成
#    对应接口 POST /api/build-leader-pool

# 3) Windows 计划任务（scripts/run_leader_update.cmd，每天 18:00 触发）
#    脚本自身只在 1 月/7 月上旬真正重检，机器漏跑一天可在次日补上
```

数据前置（首次使用或需要更新时）：

```bash
python scripts/fetch_fundamentals.py        # PIT 基本面 → data_fundamentals_pit/
python scripts/fetch_history_marketcap.py   # 每日历史总市值 → data_cache/marketcap_hist/
python scripts/fetch_industry.py            # 申万行业与成分 → data_industry/
```

生成后直接把 `membership_file` 指向该时间轴即可回测，例如
`configs/multi_factor.yaml` 使用的 `../data_cache/leader_dyn_100_3_membership.json`。

> 注意：`leader_pools.json` 中的 `periods` / `start_period` / `end_period` 显示该池
> 实际覆盖的调仓期；若回测区间超出，超出部分按最后一期成分沿用。

### 多策略对比与验证脚本

| 脚本 | 用途 |
|---|---|
| `scripts/random_universe_compare.py` | 20/50/100/200 只 × 5 次抽样 × 10 策略对比，`--mode random / leader / leader_pit` 分别对应随机选股、静态行业龙头、每年初市值重排龙头 |
| `scripts/leader_dynamic_compare.py` | 龙头池 4 档规模 × 5 套龙头定义 × 10 策略全面对比 |
| `scripts/walk_forward.py` | Walk-forward 验证：2 年训练窗 + 季度滚动 + 参数平滑 |
| `scripts/walk_forward_multi_factor.py` | 多因子专用参数网格滚动验证 |
| `scripts/compare_*_random.py` / `compare_*_dynamic.py` | 各大指数（上证50、科创50、创业板50、北证50、中证500 等）全策略横向对比 |
| `scripts/portfolio_combo.py` | 多策略收益对齐、组合权重与相关性分析 |
| `scripts/optimize_value_rsrs.py` | 价值 + RSRS 参数粗网格与训练/测试分割 |

## 自定义策略

继承 `Strategy` 并注册：

```python
from datetime import datetime
from quant_trader.data.models import Bar
from quant_trader.strategy.base import Strategy, register_strategy

@register_strategy
class MyStrategy(Strategy):
    name = "my_strategy"

    def on_bar(self, dt: datetime, bars: dict[str, Bar]) -> None:
        for symbol, bar in bars.items():
            pos = self.ctx.position(symbol)
            if bar.close > 10 and pos.quantity == 0:
                self.ctx.buy(symbol, 100)
```

在 YAML 中设置 `strategy: "my_strategy"` 即可使用。策略内可通过
`self.ctx.allowed_buy_symbols` / `non_tradable_symbols` 获取当日可买与不可交易集合，
指数代码不会被当作个股买入。

## 模拟交易

`src/quant_trader/paper/` 用同一套 `Account` / `Broker` / `RiskManager` 规则驱动实时模拟盘：
按轮询周期拉取实时报价（雪球，可选 miniQMT 行情），策略信号与回测完全一致，
会话与成交记录落盘到 `paper_sessions/`。

```bash
python run.py web        # → 模拟交易页签：启动会话、看报价/持仓/成交/历史
```

详细步骤见 [docs/paper-trading-guide.md](docs/paper-trading-guide.md)。

## 接入 AI 模型（预留）

实现 `Predictor` 并注册，然后在策略中通过 `get_predictor` 获取：

```python
from quant_trader.ai import Predictor, register_predictor

@register_predictor
class MyModel(Predictor):
    name = "my_model"

    def fit(self, features, target):
        ...

    def predict(self, features):
        ...
```

## 运行测试

```bash
pytest
```

## 配置说明

| 字段 | 说明 |
|---|---|
| `start_date` / `end_date` | 回测区间 |
| `initial_capital` | 初始资金 |
| `benchmark` | 主基准（用于净值对比与超额计算） |
| `benchmarks` | 附加基准列表（报告中多曲线对比） |
| `universe` / `universe_file` | 固定标的列表 / 从 txt 读取标的 |
| `membership_file` | 成分时间轴或龙头池 JSON（动态标的池） |
| `membership_force_sell` | 调出成分是否强制清仓，默认 `false`（仅禁止再买入） |
| `frequency` | 回测频率：`1d` / `1m` |
| `strategy` / `strategy_params` | 策略名与参数（见「内置策略」表） |
| `data.source` | 数据源：xueqiu（默认，雪球）/ csv / tushare / akshare |
| `data.adjust` | 复权方式：qfq 前复权 / hfq 后复权 / none 不复权 |
| `data.token` | 雪球可填 `xq_a_token`（可留空）；tushare 填 API token |
| `data.st_periods` | ST 区间列表，风险警示期间按 5% 涨跌停幅度撮合 |
| `cost.*` | 佣金、印花税、过户费、滑点 |
| `risk.*` | 仓位、回撤熔断、止损止盈 |

使用龙头池 + 多基准的完整示例（见 `configs/multi_factor.yaml`）：

```yaml
start_date: '2017-01-03'
end_date: '2026-12-10'
initial_capital: 1000000.0
benchmark: 000300.SH
benchmarks:
- 000300.SH
universe: []
membership_file: ../data_cache/leader_dyn_100_3_membership.json
membership_force_sell: false
strategy: multi_factor
strategy_params:
  index_symbol: 000300.SH
  fundamental_dir: data_fundamentals_pit
  num_stocks: 20
  rebalance_days: 20
  momentum_days: 20
```

## 文档

- [docs/architecture.md](docs/architecture.md)：模块与数据流
- [docs/paper-trading-guide.md](docs/paper-trading-guide.md)：模拟交易使用说明
- [docs/walk-forward-report.md](docs/walk-forward-report.md)：滚动验证结果
- `docs/white-horse/`、`docs/usage-guide/`：单个策略的详细说明与使用指引

## 免责声明

本项目仅用于量化研究与教学，不构成任何投资建议。实盘交易风险自负。
