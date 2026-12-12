from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from app.services.learning.jsonl import tail_jsonl_objects


@dataclass(frozen=True)
class ReplayTick:
    timestamp: str
    price: float
    traded_value: float
    spread_bps: float | None
    orderbook_imbalance: float
    liquidity_score: float
    regime_score: float
    market_state: str | None = None
    box_range_low: float | None = None
    box_range_high: float | None = None


class ReplayFixtureLoader:
    """Load historical replay ticks from JSON fixtures."""

    def load(self, path: Path) -> list[ReplayTick]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return [
            ReplayTick(
                timestamp=str(item["timestamp"]),
                price=float(item["price"]),
                traded_value=float(item["traded_value"]),
                spread_bps=None if item.get("spread_bps") is None else float(item["spread_bps"]),
                orderbook_imbalance=float(item["orderbook_imbalance"]),
                liquidity_score=float(item["liquidity_score"]),
                regime_score=float(item["regime_score"]),
                market_state=None if item.get("market_state") is None else str(item["market_state"]),
                box_range_low=None if item.get("box_range_low") is None else float(item["box_range_low"]),
                box_range_high=None if item.get("box_range_high") is None else float(item["box_range_high"]),
            )
            for item in payload
        ]

    def load_market_observations(self, path: Path, *, limit: int = 500) -> list[ReplayTick]:
        rows = tail_jsonl_objects(path, limit=max(limit, 0))
        ticks: list[ReplayTick] = []
        for item in rows:
            try:
                ticks.append(
                    ReplayTick(
                        timestamp=str(item.get("recorded_at") or item.get("timestamp") or ""),
                        price=float(item["trade_price"]),
                        traded_value=float(item.get("traded_value", 0.0)),
                        spread_bps=None if item.get("spread_bps") is None else float(item["spread_bps"]),
                        orderbook_imbalance=float(item.get("orderbook_imbalance", 0.0)),
                        liquidity_score=float(item.get("liquidity_score", 0.5)),
                        regime_score=float(item.get("regime_score", 0.5)),
                        market_state=None if item.get("market_state") is None else str(item["market_state"]),
                        box_range_low=None if item.get("box_range_low") is None else float(item["box_range_low"]),
                        box_range_high=None if item.get("box_range_high") is None else float(item["box_range_high"]),
                    ),
                )
            except (KeyError, TypeError, ValueError):
                continue
        return ticks
