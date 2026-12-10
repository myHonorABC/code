"""统一数据模型。

所有数据源最终都转换为这里的标准结构，保证引擎与策略不依赖具体数据源。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class OrderSide(str, Enum):
    """买卖方向。"""

    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    """订单类型。"""

    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(str, Enum):
    """订单状态。"""

    PENDING = "pending"
    FILLED = "filled"
    PARTIAL = "partial"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class Bar:
    """K 线数据（日线或分钟线）。"""

    symbol: str
    datetime: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float = 0.0
    # 涨跌停价（A股），用于撮合约束；None 表示不限制
    limit_up: float | None = None
    limit_down: float | None = None
    # 上一交易日收盘价，实时报价用于计算涨跌幅；回测数据可为空
    prev_close: float | None = None

    @property
    def is_limit_up(self) -> bool:
        return self.limit_up is not None and self.close >= self.limit_up - 1e-6

    @property
    def is_limit_down(self) -> bool:
        return self.limit_down is not None and self.close <= self.limit_down + 1e-6

    @property
    def is_sealed_limit_up(self) -> bool:
        """全天封死涨停：最低价也触及涨停价。"""

        return self.limit_up is not None and self.low >= self.limit_up - 1e-6

    @property
    def is_sealed_limit_down(self) -> bool:
        """全天封死跌停：最高价也触及跌停价。"""

        return self.limit_down is not None and self.high <= self.limit_down + 1e-6


@dataclass(slots=True)
class Order:
    """订单。"""

    order_id: str
    symbol: str
    side: OrderSide
    quantity: int
    order_type: OrderType = OrderType.MARKET
    price: float | None = None
    status: OrderStatus = OrderStatus.PENDING
    created_at: datetime | None = None
    filled_quantity: int = 0
    filled_price: float = 0.0
    reason: str = ""
    # 止损/止盈委托遇到跌停无法卖出时，保留在待撮合队列中持续重试
    retry_until_filled: bool = False


@dataclass(slots=True)
class Trade:
    """成交记录。"""

    trade_id: str
    order_id: str
    symbol: str
    side: OrderSide
    quantity: int
    price: float
    commission: float
    tax: float
    datetime: datetime

    @property
    def total_cost(self) -> float:
        return self.commission + self.tax

    @property
    def amount(self) -> float:
        return self.price * self.quantity


@dataclass(slots=True)
class Position:
    """持仓。"""

    symbol: str
    quantity: int = 0
    avg_price: float = 0.0
    # 当日可卖数量（A股 T+1）
    available: int = 0
    last_price: float = 0.0

    @property
    def market_value(self) -> float:
        return self.quantity * self.last_price

    @property
    def cost(self) -> float:
        return self.quantity * self.avg_price

    @property
    def unrealized_pnl(self) -> float:
        return self.market_value - self.cost

    @property
    def pnl_pct(self) -> float:
        if self.avg_price <= 0:
            return 0.0
        return self.last_price / self.avg_price - 1.0


@dataclass(slots=True)
class AccountSnapshot:
    """账户某一时刻的快照，用于净值曲线。"""

    datetime: datetime
    cash: float
    market_value: float
    total_value: float
    positions: dict[str, Position] = field(default_factory=dict)
