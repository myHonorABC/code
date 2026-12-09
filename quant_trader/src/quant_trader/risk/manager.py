"""风控管理器。

在订单提交前进行校验，返回 ``RiskDecision``：
- 单票仓位上限
- 总仓位上限
- 最大回撤熔断（触发后禁止开新仓）
- 个股止损/止盈（由引擎在每根 K 线检查并生成平仓单）
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from quant_trader.config import RiskConfig
from quant_trader.data.models import Order, OrderSide

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RiskDecision:
    """风控决策结果。"""

    approved: bool
    reason: str = ""
    adjusted_quantity: int | None = None


class RiskManager:
    """风控管理器。"""

    def __init__(self, config: RiskConfig) -> None:
        self.config = config
        self._peak_value: float = 0.0
        self._halted: bool = False

    def update_equity(self, total_value: float) -> None:
        """更新净值峰值并判断是否触发回撤熔断。"""

        self._peak_value = max(self._peak_value, total_value)
        if self._peak_value > 0:
            drawdown = 1 - total_value / self._peak_value
            if drawdown >= self.config.max_drawdown_stop and not self._halted:
                self._halted = True
                logger.warning(
                    "净值回撤 %.2f%% 达到熔断阈值 %.2f%%，后续禁止开仓",
                    drawdown * 100,
                    self.config.max_drawdown_stop * 100,
                )

    @property
    def halted(self) -> bool:
        return self._halted

    def check_order(
        self,
        order: Order,
        total_value: float,
        position_value: float,
        current_price: float,
        total_position_value: float = 0.0,
    ) -> RiskDecision:
        """校验订单是否通过风控。"""

        # 卖出不受开仓限制
        if order.side == OrderSide.SELL:
            return RiskDecision(approved=True)

        if self._halted:
            return RiskDecision(approved=False, reason="回撤熔断，禁止开仓")
        if current_price <= 0:
            return RiskDecision(approved=False, reason="价格非法")

        order_value = current_price * order.quantity
        # 允许新增的市值上限：单票上限与总仓位上限取更严格者
        allowed_value = float("inf")
        if total_value > 0:
            allowed_value = min(
                allowed_value,
                self.config.max_position_pct * total_value - position_value,
            )
            allowed_value = min(
                allowed_value,
                self.config.max_total_position_pct * total_value - total_position_value,
            )
        if order_value <= allowed_value:
            return RiskDecision(approved=True)

        max_qty = int(allowed_value / current_price // 100 * 100) if allowed_value > 0 else 0
        if max_qty <= 0:
            return RiskDecision(approved=False, reason="超过仓位上限")
        return RiskDecision(
            approved=True,
            reason="仓位超限，已缩减",
            adjusted_quantity=max_qty,
        )

    def check_stop(self, pnl_pct: float) -> str | None:
        """检查止损止盈，返回触发原因或 None。"""

        if self.config.stop_loss_pct is not None and pnl_pct <= -self.config.stop_loss_pct:
            return "止损"
        if self.config.take_profit_pct is not None and pnl_pct >= self.config.take_profit_pct:
            return "止盈"
        return None
