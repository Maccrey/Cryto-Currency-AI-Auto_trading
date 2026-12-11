from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict


class ExitQuantity(TypedDict):
    quantity: float
    exit_ratio: float
    blocked_reason: str | None


@dataclass(frozen=True)
class UpbitOrderRules:
    """Exchange order constraints that must be enforced before execution."""

    min_order_amount_krw: float = 5_000.0

    def applies_to_market(self, market: str) -> bool:
        return market.upper().startswith("KRW-")

    def notional(self, *, price: float, quantity: float) -> float:
        return max(float(price), 0.0) * max(float(quantity), 0.0)

    def is_allowed(self, *, market: str, price: float, quantity: float) -> bool:
        if not self.applies_to_market(market):
            return True
        return self.notional(price=price, quantity=quantity) >= self.min_order_amount_krw

    def resolve_exit_quantity(
        self, *, quantity: float, current_price: float, requested_exit_ratio: float,
    ) -> ExitQuantity:
        """Expand a partial exit to a full exit if either leg falls below the minimum."""
        if self.notional(price=current_price, quantity=quantity) < self.min_order_amount_krw:
            return {"quantity": 0.0, "exit_ratio": 0.0, "blocked_reason": "MIN_ORDER_AMOUNT_SELL"}

        requested_quantity = round(quantity * requested_exit_ratio, 8)
        requested_amount = self.notional(price=current_price, quantity=requested_quantity)
        remaining_quantity = round(quantity - requested_quantity, 8)
        remaining_amount = self.notional(price=current_price, quantity=remaining_quantity)
        if requested_amount < self.min_order_amount_krw or (
            remaining_quantity > 0 and remaining_amount < self.min_order_amount_krw
        ):
            return {"quantity": quantity, "exit_ratio": 1.0, "blocked_reason": None}

        return {"quantity": requested_quantity, "exit_ratio": requested_exit_ratio, "blocked_reason": None}
