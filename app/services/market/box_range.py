from math import isfinite

from app.services.execution.costs import estimated_execution_drag


BOX_EDGE_ZONE_RATIO = 0.25
BOX_MIN_NET_PROFIT_PCT = 0.004


def box_entry_covers_costs(
    *, price: float, low: float | None, high: float | None,
    fee_rate: float, spread_bps: float, slippage_bps: float,
) -> bool:
    """Check whether buying at the lower edge can pay at the upper exit zone."""
    if low is None or high is None or not 0 < low < high:
        return False
    if not all(isfinite(x) for x in (price, low, high, fee_rate, spread_bps, slippage_bps)):
        return False
    edge_width = (high - low) * BOX_EDGE_ZONE_RATIO
    if not low <= price <= low + edge_width:
        return False
    if not 0 <= fee_rate < 1 or spread_bps < 0 or slippage_bps < 0:
        return False
    drag = estimated_execution_drag(spread_bps=spread_bps, slippage_bps=slippage_bps)
    entry_cost = price * (1 + drag) * (1 + fee_rate)
    exit_proceeds = (high - edge_width) * (1 - drag) * (1 - fee_rate)
    return exit_proceeds >= entry_cost * (1 + max(BOX_MIN_NET_PROFIT_PCT, 2 * fee_rate))
