# quant-trader

A股/期货量化回测框架（Python），以「数据 → 策略 → 风控 → 回测引擎 → 绩效分析」为核心闭环，AI 模块以抽象接口预留，后续可无缝接入 ML/LLM 预测器。

## 特性

- **事件驱动回测引擎**：回测与未来实盘共用策略代码
- **A股规则内置**：T+1、涨跌停、印花税、佣金、过户费、100 股最小单位
- **多数据源适配**：雪球（默认，免 token）/ Tushare / AkShare / CSV，Parquet 本地缓存
- **策略注册机制**：内置双均线、动量、均值回归示例策略
- **风控层**：单票/总仓位限制、最大回撤熔断、止损止盈
- **绩效分析**：收益、年化、夏普、最大回撤、卡玛、胜率、换手率
- **HTML 报告**：净值曲线、回撤曲线、成交明细
- **Web 控制台**：浏览器内完成行情下载、参数配置、回测与报告查看（标准库实现，零额外依赖）
- **AI 接口预留**：`Predictor` / `FeaturePipeline` 抽象，模型可插拔

## 目录结构

```
quant_trader/
├── pyproject.toml
├── configs/                 # YAML 回测配置
│   └── dual_ma.yaml
├── scripts/
│   └── gen_sample_data.py   # 生成示例行情
├── src/quant_trader/
│   ├── config.py            # 配置管理
│   ├── cli.py               # 命令行入口
│   ├── data/                # 数据层：模型/数据源/缓存/馈送
│   ├── engine/              # 回测引擎：撮合/账户/主循环
│   ├── strategy/            # 策略层：基类/注册/内置策略
│   ├── risk/                # 风控层
│   ├── analysis/            # 绩效分析与报告
│   ├── ai/                  # AI 接口层（预留）
│   ├── web/                 # 本地 Web 控制台（标准库 HTTP + 原生前端）
│   └── templates/           # HTML 报告模板
└── tests/                   # 单元测试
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

启动本地 Web 界面，浏览器内完成「下载行情 → 配置参数 → 运行回测 → 查看报告」：

```bash
python run.py web                    # 默认 http://127.0.0.1:8000/
python run.py web --port 9000        # 指定端口
python run.py web --no-browser       # 不自动打开浏览器
```

> 若已 `pip install -e .`，也可使用 `quant-trader web`。
> Web 服务仅监听本机回环地址，无鉴权，请勿直接暴露到公网。

界面包含三个页签：

| 页签 | 功能 |
|---|---|
| **数据下载** | 选择数据源/复权方式/日期与标的，后台下载并展示进度、日志、本地缓存列表 |
| **回测配置** | 配置区间、初始资金、标的、策略及参数、交易成本、风控；支持载入/保存 YAML |
| **回测报告** | 绩效指标卡、净值曲线、回撤曲线（支持鼠标悬停）、成交明细搜索、历史 HTML 报告 |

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

在 YAML 中设置 `strategy: "my_strategy"` 即可使用。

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
| `universe` | 标的列表 |
| `strategy` / `strategy_params` | 策略名与参数 |
| `data.source` | 数据源：xueqiu（默认，雪球）/ csv / tushare / akshare |
| `data.adjust` | 复权方式：qfq 前复权 / hfq 后复权 / none 不复权 |
| `data.token` | 雪球可填 `xq_a_token`（可留空）；tushare 填 API token |
| `cost.*` | 佣金、印花税、过户费、滑点 |
| `risk.*` | 仓位、回撤熔断、止损止盈 |

## 免责声明

本项目仅用于量化研究与教学，不构成任何投资建议。实盘交易风险自负。
