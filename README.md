# code

个人代码仓库，汇总量化交易、数据分析、人工智能训练与 Python 课程练习等若干项目。

## 项目一览

| 目录 | 说明 | 主要技术 | 入口 |
|---|---|---|---|
| [quant_trader](quant_trader/) | A股/期货量化回测框架 | Python 3.10+、pandas、YAML、原生 HTTP | `python run.py web` / `python run.py backtest` |
| [AI_trainer](AI_trainer/) | 人工智能训练师比赛资料（标注与训练工具、比赛流程） | Python、labelImg、YOLOv5 | 见子目录 |
| [BigData](BigData/) | 地铁客流数据检查与可视化实训 | Jupyter、pandas、ECharts | `*.ipynb` |
| [Grade_manage](Grade_manage/) | 学生成绩管理系统（菜单式命令行）与语法练习 | Python 标准库 | `project/menu_manager.py` |
| [python_code](python_code/) | Python 练手工程：爬虫、订单数据、地铁线路抓取 | requests、pandas、PyCharm | `subwayData/main.py` |

## quant_trader（核心项目）

以「数据 → 策略 → 风控 → 回测引擎 → 绩效分析」为核心闭环的量化回测框架，内置 A 股交易规则（T+1、涨跌停、印花税、佣金、过户费、100 股最小单位）、多数据源适配（雪球 / Tushare / AkShare / CSV，Parquet 本地缓存）、策略注册机制与本地 Web 控制台。

```bash
cd quant_trader
pip install -e ".[dev]"      # 可选：pip install -e ".[data]" 安装 tushare / akshare

python run.py web            # 启动 Web 控制台 http://127.0.0.1:8000/
python run.py backtest -c configs/dual_ma.yaml
```

完整说明（目录结构、策略列表、配置项、报告字段）见 [quant_trader/README.md](quant_trader/README.md)。

## 其他项目

- **AI_trainer**：人工智能训练师比赛相关材料，`AI.zip` 内含 labelImg、YOLOv5 等标注与训练工具，另有比赛流程文档。
- **BigData**：大数据课程实训，对地铁客流数据集做缺失/分布检查（`checkDataSet.ipynb`、`checkSubwaySet.ipynb`），并用 `bar.html`、`scatter.html` 输出柱状图与散点图。
- **Grade_manage**：按菜单组织的学生成绩管理系统，拆分为 `menu_manager`（菜单）、`student_manager`（学生信息）、`code_manager`（成绩）、`data_analyse`（统计）、`file_handle`（文件读写）等模块；根目录另有基础语法练习脚本。
- **python_code**：多个 PyCharm 练手工程，`subwayData/main.py` 抓取全国地铁站点数据并导出各城市 Excel/CSV，其余为爬虫、订单数据处理的零散练习。

## 目录结构

```
code/
├── AI_trainer/          # 人工智能训练师比赛资料
├── BigData/             # 地铁客流数据分析实训
├── Grade_manage/        # 学生成绩管理系统
├── python_code/         # Python 练手工程
├── quant_trader/        # 量化回测框架（含 Web 控制台）
├── LICENSE              # Academic Free License v3.0
└── README.md
```

## 环境说明

- Python >= 3.10（`quant_trader` 以此为准，其余项目为 3.8+ 可运行）
- 各子项目依赖相互独立，按需安装；`quant_trader` 的基础功能仅依赖 pandas / PyYAML 等轻量库
- 仓库中包含部分数据与工具压缩包（如 `AI_trainer/AI.zip`），克隆体积较大

## 许可证

本项目采用 [Academic Free License v3.0](LICENSE)。
