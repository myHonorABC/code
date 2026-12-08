# quant-trader 架构设计文档

## 1. 目标与定位

面向 A股/期货的量化回测框架，核心是「数据 → 策略 → 风控 → 回测引擎 → 绩效分析」的完整闭环。AI 模块以抽象接口预留，后续可无缝接入 ML/LLM 预测器，而无需改动引擎。

设计原则：

- **分层解耦**：数据、引擎、策略、风控、分析各层职责单一，通过接口通信
- **事件驱动**：回测与未来实盘共用策略代码
- **贴近真实**：内置 A股交易规则（T+1、涨跌停、税费、最小单位）
- **可扩展**：数据源、策略、预测器均采用注册机制，插件式接入

## 2. 总体架构

```mermaid
flowchart TD
    CLI[CLI 命令行入口] --> Config[配置管理 YAML + pydantic]
    Web[Web 控制台] --> Config
    Web --> Engine
    Config --> Engine[回测引擎 BacktestEngine]
    Data[数据层 DataFeed] --> Engine
    Engine --> Strategy[策略层 Strategy]
    Engine --> Risk[风控层 RiskManager]
    Engine --> Broker[撮合器 Broker]
    Engine --> Account[账户 Account]
    Strategy --> AI[AI 接口层 Predictor 预留]
    Account --> Perf[绩效分析 metrics]
    Perf --> Report[HTML 报告]
```

## 3. 模块说明

### 3.1 配置层（`config.py`）

- 使用 pydantic 定义强类型配置：`BacktestConfig`、`DataConfig`、`CostConfig`、`RiskConfig`
- 支持 YAML 加载（`load_config`）与环境变量覆盖（前缀 `QT_`）
- 所有回测参数集中管理，便于批量实验与复现

### 3.2 数据层（`data/`）

| 文件 | 职责 |
|---|---|
| `models.py` | 统一数据模型：`Bar`、`Order`、`Trade`、`Position`、`AccountSnapshot` |
| `sources.py` | 数据源适配器：`XueQiuSource`（默认，雪球）、`TushareSource`、`AkShareSource`、`CSVSource`，统一输出标准列 DataFrame；`to_xueqiu_symbol` 负责代码格式转换 |
| `cache.py` | Parquet 本地缓存，按标的存储，命中则读取、未命中回源落盘 |
| `feed.py` | `DataFeed`：多标的加载、统一时间轴、按时间推进吐出 `Bar` |

雪球数据源要点：

- 接口：`https://stock.xueqiu.com/v5/stock/chart/kline.json`，`period=day`
- 鉴权：首次请求访问雪球首页获取 `xq_a_token` Cookie，失败自动重建会话重试；
  也可在配置 `data.token` 中直接给出该 Cookie 值（仅用标准库 `urllib`，无第三方依赖）
- 代码格式：`600000.SH` / `SH600000` / `600000` 三种写法均可，内部转为 `SH600000`
- 复权映射：`qfq` -> `type=before`，`hfq` -> `type=after`，`none` -> `type=normal`
- 时间戳：接口返回北京时间零点的毫秒值，统一还原为本地日线日期（naive `datetime`）
- 单位：`volume` 为股，`amount` 为元

数据流：

```mermaid
flowchart LR
    Source[数据源 雪球(默认)/Tushare/AkShare/CSV] --> Cache[Parquet 缓存]
    Cache --> Feed[DataFeed]
    Feed --> Engine[引擎逐根迭代]
```

### 3.3 回测引擎（`engine/`）

| 文件 | 职责 |
|---|---|
| `broker.py` | 撮合器：滑点、佣金、印花税、过户费、涨跌停约束 |
| `account.py` | 账户：现金、持仓、T+1 结算、净值快照 |
| `engine.py` | 主循环：事件驱动，串联数据、风控、撮合、策略 |

单根 K 线处理流程：

```mermaid
sequenceDiagram
    participant E as Engine
    participant A as Account
    participant R as RiskManager
    participant B as Broker
    participant S as Strategy
    E->>A: 更新持仓最新价
    E->>R: 止损止盈检查
    E->>B: 撮合上一根 K 线订单
    B->>A: 应用成交
    E->>S: on_bar 策略逻辑
    S->>E: 提交订单(进入待撮合)
    E->>A: 日终结算(T+1) + 快照
    E->>R: 更新净值峰值
```

### 3.4 策略层（`strategy/`）

- `base.py`：`Strategy` 抽象基类 + `StrategyContext` 上下文 + 注册表
- 生命周期钩子：`on_init` / `on_bar` / `on_order` / `on_finish`
- `builtin.py`：内置双均线、动量、均值回归示例策略
- 策略通过 `StrategyContext` 访问行情、账户与下单接口，不直接依赖引擎

### 3.5 风控层（`risk/`）

- `RiskManager`：订单提交前校验
- 规则：单票仓位上限、总仓位上限、最大回撤熔断、止损止盈
- 返回 `RiskDecision`，支持缩减下单数量或拒绝

### 3.6 绩效分析（`analysis/`）

- `metrics.py`：总收益、年化收益、年化波动、夏普、最大回撤、卡玛、胜率、换手率
- `report.py`：生成 HTML 报告，内嵌净值曲线、回撤曲线（matplotlib base64）与成交明细

### 3.7 Web 控制台（`web/`）

- `service.py`：业务层，封装行情下载、回测执行、YAML 配置读写、缓存/报告列表与后台任务管理
- `server.py`：基于标准库 `http.server` 的本地 HTTP 服务，提供 REST API 与静态资源
- `static/`：原生 HTML / CSS / JavaScript 单页界面，无第三方前端依赖
- 与 CLI 共用 `BacktestConfig`、`BacktestEngine`、`DataCache` 与报告生成逻辑，数据完全互通
- 默认仅监听 `127.0.0.1`，下载/回测在后台线程执行，前端轮询任务进度
- 主要接口：`/api/download`、`/api/backtest`、`/api/tasks/{id}`、`/api/configs`、`/api/data`、`/api/reports`

```mermaid
flowchart LR
    Browser[浏览器 UI] --> HTTP[标准库 HTTP Server]
    HTTP --> Service[WebService]
    Service --> Data[数据层 / DataCache]
    Service --> Engine[回测引擎]
    Service --> Report[HTML 报告 / JSON 指标]
```

### 3.8 AI 接口层（`ai/`，预留）

- `Predictor` 抽象基类：`fit` / `predict` / `load` / `save`
- `FeaturePipeline` 抽象：原始行情 → 特征矩阵
- 注册机制：`register_predictor` / `get_predictor`
- 框架不实现具体模型，策略通过依赖注入消费预测信号

未来接入示例：

```mermaid
flowchart LR
    Bars[行情] --> FP[FeaturePipeline]
    FP --> P[Predictor LSTM/XGBoost/LLM]
    P --> Signal[预测信号]
    Signal --> Strategy[策略决策]
```

## 4. 关键设计决策

| 决策 | 理由 |
|---|---|
| 事件驱动而非向量化 | 回测与实盘共用策略代码，便于后续接入模拟盘/实盘 |
| 订单下一根 K 线撮合 | 避免未来函数，贴近真实下单延迟 |
| A股规则内置 | T+1、涨跌停、税费、100 股单位，保证回测可信度 |
| 注册机制 | 数据源/策略/预测器插件化，扩展无需改核心 |
| 配置驱动 | 参数 YAML 化，便于批量实验与复现 |
| AI 接口抽象 | 先做扎实回测框架，AI 后续可插拔接入 |

## 5. 扩展路线

1. **期货支持**：增加保证金、合约乘数、多空双向持仓模型
2. **组合优化**：引入权重分配与再平衡
3. **AI 接入**：实现具体 `Predictor`（LSTM/XGBoost），增加特征工程管道
4. **实盘对接**：基于事件驱动抽象接入券商/交易所 API
5. **Web 实时监控**：在现有控制台上扩展实盘/模拟盘实时净值与持仓监控
