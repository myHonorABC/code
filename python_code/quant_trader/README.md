# quant-trader

A股/期货量化回测框架（Python），以「数据 → 策略 → 风控 → 回测引擎 → 绩效分析」为核心闭环，AI 模块以抽象接口预留，后续可无缝接入 ML/LLM 预测器。

## 特性

- **事件驱动回测引擎**：回测与未来实盘共用策略代码
- **A股规则内置**：T+1、涨跌停、印花税、佣金、过户费、100 股最小单位
- **多数据源适配**：Tushare / AkShare / CSV，Parquet 本地缓存
- **策略注册机制**：内置双均线、动量、均值回归示例策略
- **风控层**：单票/总仓位限制、最大回撤熔断、止损止盈
- **绩效分析**：收益、年化、夏普、最大回撤、卡玛、胜率、换手率
- **HTML 报告**：净值曲线、回撤曲线、成交明细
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
│   └── templates/           # HTML 报告模板
└── tests/                   # 单元测试
```

## 安装

```bash
cd quant_trader
pip install -e ".[dev]"          # 基础 + 开发依赖
pip install -e ".[data]"         # 可选：安装 tushare / akshare
```

> 若访问 pypi.org 超时，可加国内镜像：
> `pip install -e ".[dev]" -i https://pypi.tuna.tsinghua.edu.cn/simple`

## 快速开始

### 1. 生成示例数据并回测（离线）

```bash
python scripts/gen_sample_data.py
python run.py backtest -c configs/dual_ma.yaml
```

回测结束后会在 `reports/` 下生成 HTML 报告。

> `run.py` 是免安装入口（自动把 `src` 加入路径）。若已 `pip install -e .`，
> 也可直接使用 `quant-trader backtest -c configs/dual_ma.yaml`。

### 2. 使用真实数据源

修改 `configs/dual_ma.yaml` 中 `data.source` 为 `tushare` 或 `akshare`，并配置 token：

```yaml
data:
  source: "tushare"
  token: "你的token"
```

先下载数据再回测：

```bash
quant-trader download -c configs/dual_ma.yaml
quant-trader backtest -c configs/dual_ma.yaml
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
| `data.source` | 数据源：csv / tushare / akshare |
| `cost.*` | 佣金、印花税、过户费、滑点 |
| `risk.*` | 仓位、回撤熔断、止损止盈 |

## 免责声明

本项目仅用于量化研究与教学，不构成任何投资建议。实盘交易风险自负。
