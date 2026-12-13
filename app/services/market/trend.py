from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from math import isfinite
from statistics import median
from typing import Any

from app.services.learning.service import LearningEvent
from app.services.market.store import MarketPriceSnapshot


@dataclass(frozen=True)
class MarketTrendSnapshot:
    recent_change_pct: float
    market_state: str
    market_state_label: str
    box_range_low: float | None = None
    box_range_high: float | None = None
    learning_sample_count: int = 0
    learning_confidence: float = 0.0
    source: str = "price_history"
    forecast_change_3m: float | None = None


class MarketTrendClassifier:
    """Describe the current local price path using only observations available now."""

    STATE_LOOKBACK_POINTS = 288
    WINDOW_SECONDS = 12 * 60
    BIN_SECONDS = 30
    MAX_GAP_SECONDS = 90
    FORECAST_SECONDS = 180
    BOX_THRESHOLD_PCT = 0.001
    MIN_TRADEABLE_BOX_WIDTH_PCT = 0.005

    def classify(
        self,
        *,
        current_price: float,
        history: list[MarketPriceSnapshot],
        learning_events: list[LearningEvent] | None = None,
        reference_change_pct: float | None = None,
    ) -> MarketTrendSnapshot:
        observations = self._recent_observations(history, current_price)
        prices = [price for _, price in observations]
        low = high = None
        change = 0.0
        forecast_change = None
        state = "box"
        source = "insufficient_price_history"
        if len(prices) < 2:
            if prices and reference_change_pct is not None and isfinite(reference_change_pct):
                change = reference_change_pct
                state = self._direction(change, self.BOX_THRESHOLD_PCT)
                source = "ticker_reference"
        else:
            # Anchor buckets to the most recent observation. Every occupied half
            # minute gets one vote, regardless of the number of dashboard polls.
            latest = observations[-1][0]
            bins = [
                (-bucket, median(price for _, price in group))
                for bucket, group in groupby(
                    observations, key=lambda item: int((latest - item[0]) // self.BIN_SECONDS),
                )
            ]
            if len(bins) >= 4:
                state, change, slope = self._fitted_direction(bins)
                # A sustained recent countertrend can signal a reversal before
                # the longer window has rolled past the old trend.
                if len(bins) >= 12:
                    short, short_change, short_slope = self._fitted_direction(
                        bins[-6:], min_move=0.003, min_r_squared=0.75,
                    )
                    if short != "box" and short != state:
                        state, change, slope = short, short_change, short_slope
                source = "directional_price_history"
                if len(bins) >= 6 and latest - observations[0][0] >= self.FORECAST_SECONDS:
                    # Express the fitted price change over the next three minutes
                    # relative to the last real quote. A range projects flat.
                    delta = slope * self.FORECAST_SECONDS / self.BIN_SECONDS
                    if prices[-1] + delta > 0 and isfinite(delta):
                        forecast_change = delta / prices[-1]
            else:
                # During warmup a single tick on an established flat price
                # should not set the direction of the whole window.
                edge = max(1, len(prices) // 4)
                start, end = median(prices[:edge]), median(prices[-edge:])
                change = (end - start) / start
                state = self._direction(change, self.BOX_THRESHOLD_PCT)
                source = "price_history"

            if state == "box":
                low, high = self._confirmed_bounds(prices)
                change = 0.0
                source = "confirmed_price_box" if low is not None else "stable_price_box"

        # These events contain previous classifier outputs. Keep their summary
        # as telemetry without feeding those labels back into the decision.
        _, confidence, sample_count = self._learned_market_state(learning_events or [])
        return MarketTrendSnapshot(
            recent_change_pct=round(change, 4),
            market_state=state,
            market_state_label={"bull": "상승장", "bear": "하락장", "box": "박스권"}[state],
            box_range_low=low,
            box_range_high=high,
            learning_sample_count=sample_count,
            learning_confidence=confidence,
            source=source,
            forecast_change_3m=forecast_change,
        )

    @classmethod
    def _recent_observations(
        cls, history: list[MarketPriceSnapshot], current_price: float,
    ) -> list[tuple[float, float]]:
        # A restart can leave hourly bootstrap candles next to live 3s quotes.
        # Stop at the first long gap; never fit a single line across that gap.
        recent: list[tuple[float, float]] = []
        for item in reversed(history[-cls.STATE_LOOKBACK_POINTS:]):
            if not isfinite(item.price) or item.price <= 0:
                continue
            try:
                stamp = datetime.fromisoformat(item.recorded_at).timestamp()
            except (ValueError, TypeError, OverflowError, OSError):
                continue
            if recent:
                if stamp > recent[-1][0]:
                    continue
                if recent[0][0] - stamp >= cls.WINDOW_SECONDS or recent[-1][0] - stamp > cls.MAX_GAP_SECONDS:
                    break
            recent.append((stamp, item.price))
        recent.reverse()
        if isfinite(current_price) and current_price > 0 and (not recent or current_price != recent[-1][1]):
            recent.append((recent[-1][0] if recent else 0.0, current_price))
        return recent

    @staticmethod
    def _direction(change: float, threshold: float) -> str:
        if change >= threshold:
            return "bull"
        if change <= -threshold:
            return "bear"
        return "box"

    @classmethod
    def _fitted_direction(
        cls, bins: list[tuple[int, float]], *, min_move: float = 0.002, min_r_squared: float = 0.45,
    ) -> tuple[str, float, float]:
        count = len(bins)
        mean_x = sum(x for x, _ in bins) / count
        mean_y = sum(y for _, y in bins) / count
        xx = sum((x - mean_x) ** 2 for x, _ in bins)
        yy = sum((y - mean_y) ** 2 for _, y in bins)
        if xx == 0 or yy == 0:
            return "box", 0.0, 0.0
        xy = sum((x - mean_x) * (y - mean_y) for x, y in bins)
        fitted_move = xy / xx * (bins[-1][0] - bins[0][0]) / mean_y
        r_squared = xy * xy / (xx * yy)
        # Also require the ends of the observed path to agree with the fit.
        edge = max(1, count // 4)
        first = median(price for _, price in bins[:edge])
        last = median(price for _, price in bins[-edge:])
        change = (last - first) / first
        direction = cls._direction(fitted_move, min_move)
        if direction == "box" or r_squared < min_r_squared or cls._direction(change, min_move * 0.75) != direction:
            return "box", 0.0, 0.0
        return direction, change, xy / xx

    @classmethod
    def _confirmed_bounds(cls, prices: list[float]) -> tuple[float | None, float | None]:
        if len(prices) < 4:
            return None, None
        ordered = sorted(prices)
        # Use observed prices inside the extreme tails for longer windows.
        trim = len(prices) // 20
        low, high = ordered[trim], ordered[len(prices) - 1 - trim]
        width = high - low
        if width < prices[-1] * cls.MIN_TRADEABLE_BOX_WIDTH_PCT:
            return None, None
        tolerance = width * 0.1
        if not low - tolerance <= prices[-1] <= high + tolerance:
            return None, None
        # Require two distinct visits to each side. Repeated ticks at one edge
        # or a single excursion past it cannot establish a tradeable range.
        previous = None
        alternations = 0
        for price in prices:
            side = "low" if price <= low + tolerance else "high" if price >= high - tolerance else None
            if side is not None and side != previous:
                previous = side
                alternations += 1
                if alternations >= 4:
                    return round(low, 4), round(high, 4)
        return None, None

    @staticmethod
    def _learned_market_state(events: list[LearningEvent]) -> tuple[str | None, float, int]:
        weighted_counts = {"bull": 0.0, "bear": 0.0, "box": 0.0}
        sample_count = 0
        for event in events[-200:]:
            payload: dict[str, Any] = event.payload if isinstance(event.payload, dict) else {}
            state = payload.get("market_state")
            if state not in weighted_counts:
                continue
            weight = 1.0
            status = str(payload.get("status") or "")
            reason = str(payload.get("reason") or "")
            if status == "filled":
                weight += 0.35
            if reason in {"POSITION_EXIT_TRIGGERED", "DEMO_CASH_LIMIT", "REENTRY_BLOCK_ACTIVE"}:
                weight += 0.15
            weighted_counts[str(state)] += weight
            sample_count += 1
        if sample_count <= 0:
            return None, 0.0, 0
        learned_state, weight = max(weighted_counts.items(), key=lambda item: item[1])
        total_weight = sum(weighted_counts.values())
        confidence = 0.0 if total_weight <= 0 else round(weight / total_weight, 3)
        return learned_state, confidence, sample_count
