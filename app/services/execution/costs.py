def estimated_execution_drag(*, spread_bps: float, slippage_bps: float) -> float:
    """One side of a market order, measured relative to the reference price."""
    return (max(spread_bps, 0.0) * 0.5 + max(slippage_bps, 0.0)) / 10_000
