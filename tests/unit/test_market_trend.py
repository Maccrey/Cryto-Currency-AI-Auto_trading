from datetime import datetime, timedelta, timezone
from itertools import count

import pytest

from app.services.learning.service import LearningEvent
from app.services.market.store import MarketPriceStore
from app.services.market.trend import MarketTrendClassifier


def _price_store(*, seconds_per_tick: int = 3) -> MarketPriceStore:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    elapsed = count(0, seconds_per_tick)
    return MarketPriceStore(
        timestamp_provider=lambda: (start + timedelta(seconds=next(elapsed))).isoformat(),
    )


def test_subthreshold_rise_is_sideways_without_tradeable_bounds() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=800.0)
    store.save(market="KRW-XRP", price=800.3)
    store.save(market="KRW-XRP", price=800.6)

    trend = MarketTrendClassifier().classify(
        current_price=800.6,
        history=store.list_history("KRW-XRP"),
    )

    assert abs(trend.recent_change_pct) < 0.001
    assert trend.market_state == "box"
    assert trend.market_state_label == "박스권"
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_market_trend_classifier_marks_confirmed_box_after_repeated_touches() -> None:
    store = _price_store()
    for bucket_price in [100.0, 101.0, 102.0, 101.0] * 6:
        for _ in range(10):
            store.save(market="KRW-XRP", price=bucket_price)

    trend = MarketTrendClassifier().classify(
        current_price=101.0,
        history=store.list_history("KRW-XRP"),
    )

    assert trend.market_state == "box"
    assert trend.market_state_label == "박스권"
    assert trend.box_range_low == 100.0
    assert trend.box_range_high == 102.0
    assert trend.source == "confirmed_price_box"


def test_market_trend_classifier_reacts_to_modest_price_move() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=800.0)
    store.save(market="KRW-XRP", price=800.5)
    store.save(market="KRW-XRP", price=801.0)

    trend = MarketTrendClassifier().classify(
        current_price=801.0,
        history=store.list_history("KRW-XRP"),
    )

    assert trend.recent_change_pct == 0.0013
    assert trend.market_state == "bull"
    assert trend.market_state_label == "상승장"
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_two_nearby_quotes_cannot_establish_a_tradeable_range() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=2108.0)
    store.save(market="KRW-XRP", price=2110.0)

    trend = MarketTrendClassifier().classify(
        current_price=2110.0,
        history=store.list_history("KRW-XRP"),
    )

    assert trend.market_state == "box"
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_single_quote_uses_ticker_reference_as_provisional_direction() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=2110.0)

    trend = MarketTrendClassifier().classify(
        current_price=2110.0,
        history=store.list_history("KRW-XRP"),
        reference_change_pct=0.012,
    )

    assert trend.source == "ticker_reference"
    assert trend.recent_change_pct == 0.012
    assert trend.market_state == "bull"
    assert trend.market_state_label == "상승장"
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_market_trend_classifier_marks_bull_and_bear() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=800.0)
    store.save(market="KRW-XRP", price=804.0)

    bull = MarketTrendClassifier().classify(
        current_price=804.0,
        history=store.list_history("KRW-XRP"),
    )

    store = _price_store()
    store.save(market="KRW-XRP", price=804.0)
    store.save(market="KRW-XRP", price=800.0)

    bear = MarketTrendClassifier().classify(
        current_price=800.0,
        history=store.list_history("KRW-XRP"),
    )

    assert bull.market_state == "bull"
    assert bull.market_state_label == "상승장"
    assert bear.market_state == "bear"
    assert bear.market_state_label == "하락장"


def test_market_trend_classifier_does_not_let_learning_data_override_current_price_state() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=800.0)
    store.save(market="KRW-XRP", price=800.6)
    learning_events = [
        LearningEvent(
            event_name="auto_trade_cycle",
            market="KRW-XRP",
            mode="demo",
            payload={"market_state": "bull", "status": "filled"},
        )
        for _ in range(6)
    ]

    trend = MarketTrendClassifier().classify(
        current_price=800.6,
        history=store.list_history("KRW-XRP"),
        learning_events=learning_events,
    )

    assert trend.market_state == "box"
    assert trend.market_state_label == "박스권"
    assert trend.learning_sample_count == 6


def test_market_trend_classifier_uses_price_history_when_reference_is_flat() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=2033.0)
    store.save(market="KRW-XRP", price=2030.0)

    trend = MarketTrendClassifier().classify(
        current_price=2030.0,
        history=store.list_history("KRW-XRP"),
        reference_change_pct=0.0,
    )

    assert trend.recent_change_pct == -0.0015
    assert trend.market_state == "bear"
    assert trend.market_state_label == "하락장"
    assert trend.source == "price_history"


def test_market_trend_classifier_uses_recent_drop_over_positive_reference() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=2040.0)
    store.save(market="KRW-XRP", price=2037.0)
    store.save(market="KRW-XRP", price=2034.0)
    store.save(market="KRW-XRP", price=2031.0)

    trend = MarketTrendClassifier().classify(
        current_price=2031.0,
        history=store.list_history("KRW-XRP"),
        reference_change_pct=0.018,
    )

    assert trend.recent_change_pct == -0.0044
    assert trend.market_state == "bear"
    assert trend.market_state_label == "하락장"
    assert trend.source == "price_history"


def test_market_trend_classifier_treats_weak_rebound_inside_bear_reference_as_bull() -> None:
    store = _price_store()
    for price in [1912.0, 1913.0, 1914.0, 1915.0, 1916.0]:
        store.save(market="KRW-XRP", price=price)

    trend = MarketTrendClassifier().classify(
        current_price=1916.0,
        history=store.list_history("KRW-XRP"),
        reference_change_pct=-0.024,
    )

    assert trend.market_state == "bull"
    assert trend.market_state_label == "상승장"
    assert trend.source == "price_history"


def test_market_trend_classifier_allows_strong_recovery_over_bear_reference() -> None:
    store = _price_store()
    for price in [1900.0, 1903.0, 1906.0, 1909.0, 1912.0]:
        store.save(market="KRW-XRP", price=price)

    trend = MarketTrendClassifier().classify(
        current_price=1912.0,
        history=store.list_history("KRW-XRP"),
        reference_change_pct=-0.024,
    )

    assert trend.recent_change_pct == 0.0063
    assert trend.market_state == "bull"
    assert trend.market_state_label == "상승장"
    assert trend.source == "price_history"


def test_observed_flat_prices_take_priority_over_daily_return_and_previous_labels() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=800.0)
    store.save(market="KRW-XRP", price=800.0)
    learning_events = [
        LearningEvent(
            event_name="auto_trade_cycle",
            market="KRW-XRP",
            mode="demo",
            payload={"market_state": "bull", "status": "filled"},
        )
        for _ in range(8)
    ]

    trend = MarketTrendClassifier().classify(
        current_price=800.0,
        history=store.list_history("KRW-XRP"),
        learning_events=learning_events,
        reference_change_pct=-0.0012,
    )

    assert trend.market_state == "box"
    assert trend.recent_change_pct == 0.0
    assert trend.learning_sample_count == 8
    assert trend.learning_confidence == 1.0


def test_market_trend_classifier_uses_medium_trend_over_single_tick_pullback() -> None:
    store = _price_store()
    for price in [1000.0, 1008.0, 1015.0, 1022.0, 1028.0, 1026.0]:
        store.save(market="KRW-XRP", price=price)

    trend = MarketTrendClassifier().classify(
        current_price=1026.0,
        history=store.list_history("KRW-XRP"),
    )

    assert trend.market_state == "bull"
    assert trend.market_state_label == "상승장"
    assert trend.recent_change_pct > 0


def test_market_trend_classifier_keeps_stable_recent_range_as_box_over_learning_bear() -> None:
    store = _price_store()
    # Six full oscillations between 1710 and 1720 over 12 minutes.
    for bucket_price in [1710.0, 1715.0, 1720.0, 1715.0] * 6:
        for _ in range(10):
            store.save(market="KRW-XRP", price=bucket_price)
    learning_events = [
        LearningEvent(
            event_name="auto_trade_cycle",
            market="KRW-XRP",
            mode="demo",
            payload={"market_state": "bear", "status": "blocked"},
        )
        for _ in range(80)
    ]

    trend = MarketTrendClassifier().classify(
        current_price=1715.0,
        history=store.list_history("KRW-XRP"),
        learning_events=learning_events,
    )

    assert trend.market_state == "box"
    assert trend.market_state_label == "박스권"
    assert trend.source == "confirmed_price_box"
    assert trend.box_range_low is not None
    assert trend.box_range_high is not None


def test_market_trend_classifier_prefers_broad_rise_over_old_box_touches() -> None:
    store = _price_store()
    prices = [1770.0, 1780.0, 1771.0, 1779.0] * 8
    remaining = 288 - len(prices)
    prices.extend(
        1771.0 + (6.0 * index / (remaining - 1))
        for index in range(remaining)
    )
    for price in prices:
        store.save(market="KRW-XRP", price=price)

    trend = MarketTrendClassifier().classify(
        current_price=1777.0,
        history=store.list_history("KRW-XRP"),
    )

    assert trend.market_state == "bull"
    assert trend.market_state_label == "상승장"
    assert trend.recent_change_pct > 0
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_short_narrow_oscillation_has_no_tradeable_box_bounds() -> None:
    store = _price_store()
    for price in [1711.0, 1710.0, 1710.0, 1711.0, 1710.0, 1711.0]:
        store.save(market="KRW-XRP", price=price)
    learning_events = [
        LearningEvent(
            event_name="auto_trade_cycle",
            market="KRW-XRP",
            mode="demo",
            payload={"market_state": "bear", "status": "blocked"},
        )
        for _ in range(80)
    ]

    trend = MarketTrendClassifier().classify(
        current_price=1711.0,
        history=store.list_history("KRW-XRP"),
        learning_events=learning_events,
    )

    assert trend.market_state == "box"
    assert trend.source != "confirmed_price_box"
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_small_two_quote_change_does_not_manufacture_a_trend() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=1710.0)
    store.save(market="KRW-XRP", price=1711.0)

    trend = MarketTrendClassifier().classify(
        current_price=1711.0,
        history=store.list_history("KRW-XRP"),
    )

    assert abs(trend.recent_change_pct) < 0.001
    assert trend.market_state == "box"
    assert trend.market_state_label == "박스권"


@pytest.mark.parametrize(("direction", "expected"), [(1, "bull"), (-1, "bear")])
@pytest.mark.parametrize("seconds_per_tick", [3, 15])
def test_sustained_trend_tracks_the_same_price_path_at_different_sampling_rates(
    direction: int, expected: str, seconds_per_tick: int,
) -> None:
    store = _price_store(seconds_per_tick=seconds_per_tick)
    for elapsed in range(0, 720, seconds_per_tick):
        # A 1.15% staircase with small countertrend fluctuations.
        bucket = elapsed // 30
        price = 1000.0 + direction * (0.5 * bucket + (0.1 if elapsed % 30 < 15 else -0.1))
        store.save(market="KRW-XRP", price=price)
    history = store.list_history("KRW-XRP")
    previous_label = "bear" if expected == "bull" else "bull"
    event = LearningEvent(
        event_name="auto_trade_cycle", market="KRW-XRP", mode="demo",
        payload={"market_state": previous_label, "status": "filled"},
    )
    trend = MarketTrendClassifier().classify(
        current_price=history[-1].price, history=history, reference_change_pct=-direction * 0.09,
        learning_events=[event] * 20,
    )

    assert trend.market_state == expected
    assert direction * trend.recent_change_pct > 0
    assert trend.learning_sample_count == 20
    assert trend.learning_confidence == 1.0
    assert trend.box_range_low is None
    assert trend.box_range_high is None


@pytest.mark.parametrize("spike_price", [1015.0, 985.0])
def test_one_quote_spike_does_not_create_a_trend_or_tradeable_box(spike_price: float) -> None:
    store = _price_store()
    for _ in range(240):
        store.save(market="KRW-XRP", price=1000.0)
    store.save(market="KRW-XRP", price=spike_price)
    classifier = MarketTrendClassifier()
    for current_price in [spike_price, 1000.0]:
        if current_price != spike_price:
            store.save(market="KRW-XRP", price=current_price)
        trend = classifier.classify(current_price=current_price, history=store.list_history("KRW-XRP"))
        assert trend.market_state == "box"
        assert trend.box_range_low is None
        assert trend.box_range_high is None


def test_single_quote_without_daily_reference_has_no_directional_evidence() -> None:
    store = _price_store()
    store.save(market="KRW-XRP", price=1000.0)
    trend = MarketTrendClassifier().classify(current_price=1000.0, history=store.list_history("KRW-XRP"))

    assert trend.market_state == "box"
    assert trend.source == "insufficient_price_history"
    assert trend.recent_change_pct == 0.0
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_prices_from_before_a_feed_gap_do_not_set_current_range() -> None:
    store = _price_store()
    for index in range(240):
        store.save(market="KRW-XRP", price=950.0 + index * 0.2)

    start = datetime(2026, 1, 1, 1, tzinfo=timezone.utc)
    for index in range(50):
        store.save_at(
            market="KRW-XRP", price=1001.0, recorded_at=(start + timedelta(seconds=3 * index)).isoformat(),
        )
    trend = MarketTrendClassifier().classify(
        current_price=1001.0, history=store.list_history("KRW-XRP"), reference_change_pct=0.05,
    )

    assert trend.market_state == "box"
    assert trend.box_range_low is None
    assert trend.box_range_high is None


def test_one_long_visit_at_each_edge_does_not_confirm_tradeable_bounds() -> None:
    store = _price_store()
    bucket_prices = [100.0] * 6 + [99.0] * 2 + [100.0] * 6 + [101.0] * 2 + [100.0] * 8
    for bucket_price in bucket_prices:
        for _ in range(10):
            store.save(market="KRW-XRP", price=bucket_price)
    trend = MarketTrendClassifier().classify(current_price=100.0, history=store.list_history("KRW-XRP"))

    assert trend.market_state == "box"
    assert trend.box_range_low is None
    assert trend.box_range_high is None


@pytest.mark.parametrize(("direction", "first_state", "last_state"), [(1, "bull", "bear"), (-1, "bear", "bull")])
def test_sustained_reversal_changes_the_label_before_prior_trend_leaves_window(
    direction: int, first_state: str, last_state: str,
) -> None:
    store = _price_store()
    classifier = MarketTrendClassifier()
    for index in range(180):
        store.save(market="KRW-XRP", price=1000.0 + direction * 0.1 * index)
    history = store.list_history("KRW-XRP")
    assert classifier.classify(current_price=history[-1].price, history=history).market_state == first_state

    peak = history[-1].price
    for index in range(1, 61):
        store.save(market="KRW-XRP", price=peak - direction * 0.2 * index)
    history = store.list_history("KRW-XRP")
    assert classifier.classify(current_price=history[-1].price, history=history).market_state == last_state


@pytest.mark.parametrize("direction", [-1, 1])
def test_three_minute_projection_scales_linear_trend_to_the_forecast_horizon(direction: int) -> None:
    store = _price_store()
    for elapsed in range(0, 721, 3):
        # One won per minute in either direction, so three minutes implies ±3 won.
        store.save(market="KRW-XRP", price=1000.0 + direction * elapsed / 60.0)
    history = store.list_history("KRW-XRP")
    price = history[-1].price
    trend = MarketTrendClassifier().classify(current_price=price, history=history)

    assert trend.forecast_change_3m is not None
    assert trend.forecast_change_3m * price == pytest.approx(direction * 3.0, rel=0.1)


def test_projection_requires_three_elapsed_minutes_even_with_dense_quotes_and_daily_reference() -> None:
    store = _price_store(seconds_per_tick=1)
    for elapsed in range(180):
        store.save(market="KRW-XRP", price=1000.0 + elapsed * 0.1)
    history = store.list_history("KRW-XRP")
    trend = MarketTrendClassifier().classify(
        current_price=history[-1].price, history=history, reference_change_pct=0.1,
    )

    assert trend.forecast_change_3m is None


def test_stable_box_projection_is_zero_with_sufficient_observations() -> None:
    store = _price_store()
    for bucket_price in [1000.0, 1010.0, 1020.0, 1010.0] * 6:
        for _ in range(10):
            store.save(market="KRW-XRP", price=bucket_price)
    history = store.list_history("KRW-XRP")
    trend = MarketTrendClassifier().classify(current_price=history[-1].price, history=history)

    assert trend.market_state == "box"
    assert trend.forecast_change_3m == 0.0


def test_projection_discards_pre_gap_history_until_new_observations_span_three_minutes() -> None:
    store = _price_store()
    for index in range(101):
        store.save(market="KRW-XRP", price=1000.0 + index * 0.1)
    history = store.list_history("KRW-XRP")
    classifier = MarketTrendClassifier()
    assert classifier.classify(current_price=history[-1].price, history=history).forecast_change_3m is not None

    restart = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
    for elapsed in range(0, 180, 3):
        store.save_at(
            market="KRW-XRP", price=1011.0 + elapsed * 0.03,
            recorded_at=(restart + timedelta(seconds=elapsed)).isoformat(),
        )
    history = store.list_history("KRW-XRP")
    assert classifier.classify(current_price=history[-1].price, history=history).forecast_change_3m is None
