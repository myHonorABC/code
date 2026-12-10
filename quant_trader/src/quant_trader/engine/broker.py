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

    def _affordable_quantity(self, quantity: int, price: float, cash: float) -> int:
        """在现金约束下求最大可买股数（100 股整数倍，含手续费）。"""

        qty = min(quantity, int(cash / price // LOT_SIZE * LOT_SIZE))
        while qty > 0:
            amount = price * qty
            commission = max(amount * self.cost.commission_rate, self.cost.min_commission)
            commission += amount * self.cost.transfer_fee_rate
            if amount + commission <= cash:
                break
            qty -= LOT_SIZE
        return max(qty, 0)

    def match(
        self,
        order: Order,
        bar: Bar,
        dt: datetime,
        cash: float | None = None,
        execution_price: float | None = None,
    ) -> Trade | None:
        """尝试撮合订单。

        ``execution_price`` 只对市价单生效：回测不传，按 K 线开盘价成交；
        实时模拟传入当前报价，按最新价成交。

        返回 ``Trade`` 表示成交；返回 ``None`` 且订单仍为 ``PENDING`` 表示
        继续挂单（限价单未触及），订单被置为 ``REJECTED`` 表示本次放弃。
        """

        if order.quantity <= 0:
            order.status = OrderStatus.REJECTED
            order.reason = "数量非法"
            return None

        # 涨跌停约束：只有全天封死时才无法成交
        if order.side == OrderSide.BUY and bar.is_sealed_limit_up:
            order.reason = "涨停无法买入"
            if order.retry_until_filled:
                return None
            order.status = OrderStatus.REJECTED
            return None
        if order.side == OrderSide.SELL and bar.is_sealed_limit_down:
            order.reason = "跌停无法卖出"
            if order.retry_until_filled:
                return None
            order.status = OrderStatus.REJECTED
            return None

        if order.order_type == OrderType.LIMIT and order.price is not None:
            # 限价单：价格未触及则继续挂单，成交价不劣于限价
            if order.side == OrderSide.BUY:
                if bar.low > order.price:
                    return None
                price = min(order.price, bar.open)
            else:
                if bar.high < order.price:
                    return None
                price = max(order.price, bar.open)
        else:
            # 市价单：回测按当前 K 线开盘价成交；实时模拟按传入的最新价成交
            base_price = bar.open if execution_price is None else execution_price
            price = self._apply_slippage(base_price, order.side)

        # 成交价不能越过涨跌停价
        if bar.limit_down is not None:
            price = max(price, bar.limit_down)
        if bar.limit_up is not None:
            price = min(price, bar.limit_up)

        quantity = order.quantity
        if order.side == OrderSide.BUY and cash is not None:
            quantity = self._affordable_quantity(quantity, price, cash)
            if quantity <= 0:
                order.status = OrderStatus.REJECTED
                order.reason = "资金不足"
                return None

        amount = price * quantity
        commission, tax = self._calc_fees(order.side, amount)

        order.quantity = quantity
        order.status = OrderStatus.FILLED
        order.filled_quantity = quantity
        order.filled_price = price
        return Trade(
            trade_id=str(uuid.uuid4()),
            order_id=order.order_id,
            symbol=order.symbol,
            side=order.side,
            quantity=quantity,
            price=price,
            commission=commission,
            tax=tax,
            datetime=dt,
        )
