import pytest

from app.services.market.box_range import box_entry_covers_costs
from app.services.portfolio.sync import PortfolioState
from app.services.regime.engine import RegimeEngine
from app.services.signals.engine import SignalDecision, SignalEngine
from app.services.signals.features import FeatureSnapshot, MarketFeatureCalculator
from app.services.sizing.engine import SizingEngine
from app.services.trading.decision import TradeDecisionRequest, TradeDecisionService


@pytest.mark.parametrize(
    ("price", "low", "high", "eligible"),
    [
        (100.0, 100.0, 104.0, True),
        (101.0, 100.0, 104.0, True),
        (101.01, 100.0, 104.0, False),
        (99.99, 100.0, 104.0, False),
        (100.0, None, 104.0, False),
        (100.0, 100.0, None, False),
        (100.0, 104.0, 100.0, False),
        (100.0, 100.0, 100.0, False),
    ],
)
def test_entry_must_be_inside_lower_quarter(
    price: float, low: float | None, high: float | None, eligible: bool,
) -> None:
    assert box_entry_covers_costs(
        price=price, low=low, high=high,
        fee_rate=0.0005, spread_bps=8.0, slippage_bps=12.0,
    ) is eligible


@pytest.mark.parametrize(
    ("high", "fee_rate", "spread", "slippage", "eligible"),
    [
        pytest.param(101.0, 0.0005, 8.0, 12.0, False, id="upper-zone-after-two-fills"),
        pytest.param(101.0, 0.0005, 8.0, 0.0, True, id="same-box-lower-slippage"),
        pytest.param(101.0, 0.0005, 0.0, 12.0, True, id="same-box-no-spread"),
        pytest.param(102.0, 0.005, 0.0, 0.0, False, id="net-target-rises-with-fees"),
        pytest.param(103.0, 0.005, 0.0, 0.0, True, id="wider-box-covers-higher-fees"),
    ],
)
def test_upper_quarter_must_cover_round_trip_costs_and_exit_profit_floor(
    high: float, fee_rate: float, spread: float, slippage: float, eligible: bool,
) -> None:
    assert box_entry_covers_costs(
        price=100.0, low=100.0, high=high,
        fee_rate=fee_rate, spread_bps=spread, slippage_bps=slippage,
    ) is eligible


@pytest.mark.parametrize(("high", "eligible"), [(754.0, True), (753.999, False)])
def test_exit_target_includes_exact_profit_floor(high: float, eligible: bool) -> None:
    # At entry 750, the 0.4% minimum gain requires exit proceeds of 753.
    assert box_entry_covers_costs(
        price=750.0, low=750.0, high=high,
        fee_rate=0.0, spread_bps=0.0, slippage_bps=0.0,
    ) is eligible


@pytest.mark.parametrize(
    ("observed_state", "high", "fee_rate", "initial_level", "initial_score", "expected_level"),
    [
        ("box", 104.0, 0.0005, "weak", 0.28, "medium"),
        ("box", 101.0, 0.0005, "weak", 0.28, "weak"),
        ("box", 104.0, 0.01, "weak", 0.28, "weak"),
        ("box", None, 0.0005, "weak", 0.28, "weak"),
        (None, 104.0, 0.0005, "weak", 0.28, "weak"),
        ("box", 101.0, 0.0005, "strong", 0.69, "strong"),
    ],
)
def test_decision_promotes_only_weak_signals_with_observed_box_headroom(
    monkeypatch: pytest.MonkeyPatch, observed_state: str | None, high: float | None,
    fee_rate: float, initial_level: str, initial_score: float, expected_level: str,
) -> None:
    features = FeatureSnapshot(
        ret_1s=0.0, ret_5s=0.0, ret_30s=0.0, volume_multiple=1.0,
        traded_value_multiple=1.0, spread_bps=8.0, orderbook_imbalance=0.1,
        short_volatility=0.001, regime_score=0.7, liquidity_score=0.9,
        bollinger_position=0.3,
    )
    initial = SignalDecision(level=initial_level, score=initial_score, blocked=False, reason_codes=[])
    calculator = MarketFeatureCalculator()
    signals = SignalEngine()
    monkeypatch.setattr(calculator, "calculate", lambda **kwargs: features)
    monkeypatch.setattr(signals, "evaluate", lambda snapshot, **kwargs: initial)
    service = TradeDecisionService(
        feature_calculator=calculator, signal_engine=signals, regime_engine=RegimeEngine(),
        sizing_engine=SizingEngine(
            min_cash_reserve=100_000.0, max_spread_bps=15.0, max_slippage_bps=20.0,
            trading_fee_rate=fee_rate,
        ),
    )
    result = service.evaluate(TradeDecisionRequest(
        prices=[100.0] * 4, traded_values=[1_000_000.0] * 4, current_price=100.0,
        spread_bps=8.0, slippage_bps=12.0, orderbook_imbalance=0.1,
        liquidity_score=0.9, regime_score=0.7, recent_loss_streak=0, safe_mode=False,
        portfolio=PortfolioState(
            cash_balance=500_000.0, asset_currency="XRP", asset_balance=0.0, avg_buy_price=0.0,
        ),
        observed_market_state=observed_state, observed_box_range_low=100.0, observed_box_range_high=high,
    ))

    assert result.regime.market_state == "box"
    assert result.signal.level == expected_level
    promoted = "BOX_RANGE_VALUE_ENTRY_BOOST" in result.signal.reason_codes
    assert promoted is (expected_level == "medium")
