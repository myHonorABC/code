"""账户与组合管理。

维护现金、持仓、成交记录与净值快照，处理 A股 T+1 结算逻辑：
当日买入的股票次日才可卖出（``available`` 字段）。
"""

from __future__ import annotations

from datetime import datetime

from quant_trader.data.models import (
    AccountSnapshot,
    OrderSide,
    Position,
    Trade,
)


class Account:
    """交易账户。"""

    def __init__(self, initial_capital: float) -> None:
        self.initial_capital = initial_capital
        self.cash = initial_capital
        self.positions: dict[str, Position] = {}
        self.trades: list[Trade] = []
        self.snapshots: list[AccountSnapshot] = []
        # 当日买入的持仓，收盘后转为可卖
        self._bought_today: dict[str, int] = {}

    # ---------- 查询 ----------
    def get_position(self, symbol: str) -> Position:
        if symbol not in self.positions:
            self.positions[symbol] = Position(symbol=symbol)
        return self.positions[symbol]

    @property
    def market_value(self) -> float:
        """持仓总市值；空仓（如已清仓标的）直接跳过，避免无谓的属性访问。"""

        total = 0.0
        for pos in self.positions.values():
            quantity = pos.quantity
            if quantity:
                total += quantity * pos.last_price
        return total

    @property
    def total_value(self) -> float:
        return self.cash + self.market_value

    # ---------- 行情更新 ----------
    def update_price(self, symbol: str, price: float) -> None:
        pos = self.get_position(symbol)
        pos.last_price = price

    # ---------- 成交处理 ----------
    def apply_trade(self, trade: Trade) -> None:
        """将成交应用到账户。"""

        pos = self.get_position(trade.symbol)
        if trade.side == OrderSide.BUY:
            total_cost = trade.amount + trade.total_cost
            new_qty = pos.quantity + trade.quantity
            pos.avg_price = (pos.cost + trade.amount) / new_qty if new_qty else 0.0
            pos.quantity = new_qty
            pos.last_price = trade.price
            self.cash -= total_cost
            self._bought_today[trade.symbol] = self._bought_today.get(trade.symbol, 0) + trade.quantity
        else:  # SELL
            proceeds = trade.amount - trade.total_cost
            pos.quantity -= trade.quantity
            pos.available -= trade.quantity
            pos.last_price = trade.price
            self.cash += proceeds
            if pos.quantity <= 0:
                pos.quantity = 0
                pos.available = 0
                pos.avg_price = 0.0
        self.trades.append(trade)

    # ---------- 日终结算 ----------
    def settle(self) -> None:
        """日终结算：当日买入转为可卖（T+1）。"""

        for symbol, qty in self._bought_today.items():
            pos = self.get_position(symbol)
            pos.available += qty
        self._bought_today.clear()

    def snapshot(self, dt: datetime) -> AccountSnapshot:
        market_value = self.market_value
        # Position 只含标量字段，直接构造比 deepcopy（走通用序列化路径）快数倍
        positions = {
            symbol: Position(
                symbol=pos.symbol,
                quantity=pos.quantity,
                avg_price=pos.avg_price,
                available=pos.available,
                last_price=pos.last_price,
            )
            for symbol, pos in self.positions.items()
            if pos.quantity > 0
        }
        snap = AccountSnapshot(
            datetime=dt,
            cash=self.cash,
            market_value=market_value,
            total_value=self.cash + market_value,
            positions=positions,
        )
        self.snapshots.append(snap)
        return snap
