"""配置管理。

使用 pydantic 定义强类型配置，支持从 YAML 文件加载，并允许环境变量覆盖
（前缀 ``QT_``）。所有回测参数集中在此，便于批量实验与复现。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class STPeriod(BaseModel):
    """风险警示（ST/*ST）区间。"""

    symbol: str
    start: date
    end: date

    @field_validator("symbol")
    @classmethod
    def _normalize_symbol(cls, value: str) -> str:
        return value.upper()


class DataConfig(BaseModel):
    """数据层配置。"""

    source: Literal["xueqiu", "tushare", "akshare", "csv"] = "xueqiu"
    cache_dir: str = "data_cache"
    adjust: Literal["qfq", "hfq", "none"] = "qfq"
    # 数据源 token：雪球为浏览器 Cookie 中的 xq_a_token（可留空，首次请求自动获取）；
    # tushare 为 API token。也可通过环境变量 QT_DATA__TOKEN 提供
    token: str | None = None
    # 风险警示（ST/*ST）区间：沪深主板在此期间按 5% 计算涨跌停，
    # 创业板/科创板（20%）、北交所（30%）不受影响
    st_periods: list[STPeriod] = Field(default_factory=list)


class CostConfig(BaseModel):
    """交易成本配置（A股默认值）。"""

    commission_rate: float = Field(0.00025, description="佣金费率，双边")
    min_commission: float = Field(5.0, description="单笔最低佣金")
    stamp_tax_rate: float = Field(0.0005, description="印花税，仅卖出")
    transfer_fee_rate: float = Field(0.00001, description="过户费，双边")
    slippage_bps: float = Field(5.0, description="滑点，单位基点(bp)")


class RiskConfig(BaseModel):
    """风控配置。"""

    max_position_pct: float = Field(0.2, description="单票最大仓位占比")
    max_total_position_pct: float = Field(0.95, description="总仓位上限")
    max_drawdown_stop: float = Field(
        1.0, description="最大回撤熔断阈值，1.0 表示关闭（默认关闭）"
    )
    drawdown_cooldown_days: int = Field(
        20,
        ge=0,
        description="回撤熔断后暂停开仓的交易日数，0 表示永久熔断",
    )
    stop_loss_pct: float | None = Field(None, description="个股止损比例")
    take_profit_pct: float | None = Field(None, description="个股止盈比例")
    vote_threshold: float = Field(
        0.5,
        ge=0.0,
        le=1.0,
        description="多相位投票的支持率阈值：> 该比例才采纳信号，0.5 表示过半",
    )


class BacktestConfig(BaseSettings):
    """回测总配置。

    支持从 YAML 加载，也支持环境变量覆盖，例如 ``QT_INITIAL_CAPITAL=2000000``。
    """

    model_config = SettingsConfigDict(
        env_prefix="QT_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    start_date: date
    end_date: date
    # 行情预热自然日数：起点前只加载历史行情、不推进策略、不交易，让均线/动量/RSRS 等指标在
    # 回测首日即为有效值，避免不同起点因"指标未就绪"产生结果漂移；0 表示不预热
    warmup_days: int = Field(
        400, ge=0, description="行情预热自然日数，仅加载历史，不推进策略、不交易、不计净值"
    )
    initial_capital: float = 1_000_000.0
    # 空仓现金的年化收益率：按交易日折算逐日计息（默认 0 关闭，历史结果不受影响）。
    # 择时类策略长期有 20%~30% 的闲置资金，开启后更贴近货币基金的真实收益
    cash_annual_rate: float = Field(0.0, ge=0.0, description="现金年化收益率，0 表示不计息")
    benchmark: str = "000300.SH"
    # 额外对比基准（只用于报告图表，不参与超额收益计算）
    benchmarks: list[str] = Field(default_factory=list)
    universe: list[str] = Field(default_factory=list)
    # 标的列表文件：universe 为空时从该文件逐行读取（# 开头为注释）
    universe_file: str | None = None
    # 按指数历史成分动态回测：指向成分时间轴 JSON（{"YYYY-MM-DD": [代码...]}）
    # 设置后 universe 自动取时间轴并集，调出成分的持仓会在下一交易日开盘清仓
    membership_file: str | None = None
    # 成分调出后是否强制清仓（默认不清仓，仅禁止新开仓）
    membership_force_sell: bool = False
    # 组合波动率目标：目标年化波动率（0.15 表示 15%），None 或 0 表示关闭。
    # 开启后暴露系数 = 目标波动 / 组合已实现波动（截断到 [0, 1]），买入按系数缩减，
    # 实际仓位明显高于目标时按比例降仓
    portfolio_vol_target: float | None = Field(
        0.15, ge=0.0, description="组合目标年化波动率，None/0 关闭波动率目标"
    )
    vol_window: int = Field(20, ge=2, description="计算组合已实现波动的交易日窗口")
    # 池自然波动自动定标默认关闭，保持既有固定目标回测结果不变。
    pool_vol_auto: bool = Field(
        False, description="按池等权自然波动自动调整组合目标波动率"
    )
    pool_vol_window: int = Field(
        126, ge=60, le=756, description="池自然波动定标的滚动交易日窗口"
    )
    # 绩效动态目标：候选账户按截至上一交易日的 252 日夏普/卡玛排名，
    # 实际目标以 60 日 EMA 向领先候选靠拢；portfolio_vol_target 是初始值与冷启动回退值。
    dynamic_vol_target: bool = Field(
        False, description="按历史夏普和卡玛缓慢调整组合目标波动率"
    )
    # 候选档位每多一档就多一次完整回测，档位越少越快。
    dynamic_vol_levels: list[float] | None = Field(
        None,
        description=(
            "绩效动态目标的候选目标波动率档位，留空用内置 7 档"
            "（0.10/0.125/0.15/0.175/0.20/0.225/0.25）"
        ),
    )
    vol_scaler_tolerance: float = Field(
        0.0,
        ge=0.0,
        le=1.0,
        description=(
            "暴露系数死区：新系数相对当前值的变化不足该比例时沿用当前值，"
            "用于抑制日频缩放带来的换手（0 表示每日更新）"
        ),
    )
    # 同日「先卖后买」：买单的总仓位上限按「卖出后仓位」校验（默认关闭）。
    # 开启后，队列中待成交卖单的市值会先从账户持仓市值中扣除，
    # 避免先卖后买时买单被卖出前的持仓占满；撮合时序不变（卖单先成交、买单同一开盘价）。
    risk_check_after_sell: bool = False
    # 买单延迟到卖单成交后再提交（默认关闭）。
    # 开启后，同一根 K 线上先提交的卖单撮合成交、资金到账后，买单才进入撮合队列，
    # 买入成交推迟一根 K 线；可避免「先卖后买」调仓时买单被卖出前的持仓市值卡住。
    # 对回测与模拟交易（含回放）统一生效。
    defer_buy_until_sold: bool = False








    frequency: Literal["1d", "1m"] = "1d"
    strategy: str = "dual_ma"
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    # 相位平均（起点稳健性）默认参数：10 相位 + 多数投票，可在 YAML 或前端覆盖
    phase_average: bool = True
    phase_count: int = Field(10, ge=0, description="相位数量，0 表示按 rebalance_days 自动生成")
    phase_return_mode: str = "vote"
    data: DataConfig = Field(default_factory=DataConfig)
    cost: CostConfig = Field(default_factory=CostConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    report_dir: str = "reports"

    @model_validator(mode="after")
    def _check_vol_target_modes(self) -> "BacktestConfig":
        if self.dynamic_vol_target and self.pool_vol_auto:
            raise ValueError("绩效动态目标与池自然波动自动定标不能同时启用")
        if self.dynamic_vol_target and not self.portfolio_vol_target:
            raise ValueError("启用绩效动态目标时，portfolio_vol_target 必须大于 0 作为初始值")
        if self.dynamic_vol_levels is not None and any(
            level <= 0 for level in self.dynamic_vol_levels
        ):
            raise ValueError("dynamic_vol_levels 中的目标波动率必须大于 0")
        return self

    @field_validator("end_date")
    @classmethod
    def _check_dates(cls, v: date, info: Any) -> date:
        start = info.data.get("start_date")
        if start is not None and v < start:
            raise ValueError("end_date 不能早于 start_date")
        return v


def load_config(path: str | Path) -> BacktestConfig:
    """从 YAML 文件加载回测配置。"""

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"配置文件不存在: {path}")
    with path.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    config = BacktestConfig(**raw)
    if config.universe_file and not config.universe:
        universe_path = Path(config.universe_file)
        if not universe_path.is_absolute():
            universe_path = path.parent / universe_path
        if not universe_path.exists():
            raise FileNotFoundError(f"标的列表文件不存在: {universe_path}")
        lines = universe_path.read_text(encoding="utf-8").splitlines()
        config.universe = [
            line.strip() for line in lines if line.strip() and not line.strip().startswith("#")
        ]
    if config.membership_file:
        from quant_trader.strategy.membership import IndexMembership

        membership_path = Path(config.membership_file)
        if not membership_path.is_absolute():
            local = path.parent / membership_path
            membership_path = local if local.exists() else membership_path
        config.membership_file = str(membership_path)
        config.universe = IndexMembership.from_file(membership_path).union()
    return config
