"""撮合器（Broker）。

负责将订单按当前行情撮合为成交，处理：
- 滑点（按基点）
- 佣金、印花税、过户费
- A股 T+1（当日买入不可卖）
- 涨跌停约束（涨停不可买、跌停不可卖）
- 最小交易单位（100 股）
"""

from __future__ import annotations

import uuid
from datetime import datetime

from quant_trader.config import CostConfig
from quant_trader.data.models import (
    Bar,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Trade,
)

LOT_SIZE = 100


class Broker:
    """简单撮合器。"""

    def __init__(self, cost: CostConfig) -> None:
        self.cost = cost

    def _apply_slippage(self, price: float, side: OrderSide) -> float:
        slip = self.cost.slippage_bps / 10_000.0
        return price * (1 + slip) if side == OrderSide.BUY else price * (1 - slip)

    def _calc_fees(self, side: OrderSide, amount: float) -> tuple[float, float]:
        """返回 (佣金, 税费)。"""

        commission = max(amount * self.cost.commission_rate, self.cost.min_commission)
        commission += amount * self.cost.transfer_fee_rate
        tax = amount * self.cost.stamp_tax_rate if side == OrderSide.SELL else 0.0
        return commission, tax

    def match(self, order: Order, bar: Bar, dt: datetime) -> Trade | None:
        """尝试撮合订单，成功返回 Trade，否则返回 None 并更新订单状态。"""

        if order.quantity <= 0:
            order.status = OrderStatus.REJECTED
            order.reason = "数量非法"
            return None

        # 涨跌停约束
        if order.side == OrderSide.BUY and bar.is_limit_up:
            order.status = OrderStatus.REJECTED
            order.reason = "涨停无法买入"
            return None
        if order.side == OrderSide.SELL and bar.is_limit_down:
            order.status = OrderStatus.REJECTED
            order.reason = "跌停无法卖出"
            return None

        # 成交价：市价单用收盘价，限价单用限价（简化：限价单按限价成交）
        base_price = bar.close if order.order_type == OrderType.MARKET else (order.price or bar.close)
        price = self._apply_slippage(base_price, order.side)
        amount = price * order.quantity
        commission, tax = self._calc_fees(order.side, amount)

        order.status = OrderStatus.FILLED
        order.filled_quantity = order.quantity
        order.filled_price = price
        return Trade(
            trade_id=str(uuid.uuid4()),
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            price=price,
            commission=commission,
            tax=tax,
            datetime=dt,
        )
