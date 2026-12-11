from dataclasses import replace

import pytest

from app.services.portfolio.sync import PortfolioState
from app.services.regime.engine import RegimeSnapshot
from app.services.signals.engine import SignalDecision
from app.services.signals.features import MarketFeatureCalculator
from app.services.sizing.engine import SizingDecision
from app.services.trading.decision import TradeDecisionResult
from app.services.trading.variants import DemoRuleVariantShadowTester, ShadowPortfolio


def completed_cycles(returns: list[float], *, stops: int = 0) -> ShadowPortfolio:
    cash = 1_000_000.0
    return ShadowPortfolio(
        cash_balance=cash,
        asset_balance=0.0,
        avg_buy_price=0.0,
        realized_pnl=cash * sum(returns),
        trade_count=len(returns),
        completed_cycle_count=len(returns),
        cycle_returns=returns,
        win_count=sum(rate > 0 for rate in returns),
        loss_count=sum(rate <= 0 for rate in returns),
        stop_loss_count=stops,
        gross_profit=cash * sum(max(rate, 0.0) for rate in returns),
        gross_loss=cash * sum(max(-rate, 0.0) for rate in returns),
    )


def evaluate(tester: DemoRuleVariantShadowTester) -> dict[str, object]:
    features = MarketFeatureCalculator().calculate(
        prices=[1_000.0] * 20, traded_values=[0.0] * 20, spread_bps=8.0,
        orderbook_imbalance=0.0, liquidity_score=0.5, regime_score=0.5,
    )
    decision = TradeDecisionResult(
        features=features,
        signal=SignalDecision(score=0.0, level="weak", blocked=True, reason_codes=[]),
        regime=RegimeSnapshot(label="neutral", score=0.5, size_multiplier=1.0, entry_allowed=False, reason_codes=[]),
        sizing=SizingDecision(allowed=False, order_side="buy", buy_ratio=0.0, buy_amount=0.0, buy_quantity=0.0),
    )
    return tester.evaluate(
        decision=decision,
        current_price=1_000.0,
        portfolio=PortfolioState(cash_balance=1_000_000.0, asset_currency="XRP", asset_balance=0.0, avg_buy_price=0.0),
    )


@pytest.mark.parametrize("ineligible", [
    completed_cycles([0.01] * 4),
    completed_cycles([-0.2, -0.2, 0.04, 0.04, 0.04]),
    completed_cycles([0.04] * 5, stops=3),
    replace(completed_cycles([0.04] * 5), gross_loss=210_000.0),
    completed_cycles([0.2, 0.2, -0.04, -0.04, -0.04]),
])
def test_new_or_incumbent_leader_must_still_meet_all_criteria(ineligible: ShadowPortfolio) -> None:
    tester = DemoRuleVariantShadowTester(variants=DemoRuleVariantShadowTester.DEFAULT_VARIANTS[:1])
    tester._initial_equity = 1_000_000.0
    tester._portfolios["A"] = ineligible
    startup = evaluate(tester)
    assert startup["leader_key"] is None
    assert startup["promotion_eligible"] is False
    assert startup["selection_changed"] is False

    tester._portfolios["A"] = completed_cycles([0.01] * 5, stops=2)
    qualified = evaluate(tester)
    assert qualified["leader_key"] == "A"
    assert qualified["promotion_eligible"] is True
    assert qualified["selection_changed"] is True
    assert evaluate(tester)["selection_changed"] is False

    tester._portfolios["A"] = ineligible
    demoted = evaluate(tester)
    assert demoted["leader_key"] is None
    assert demoted["previous_variant_key"] == "A"
    assert demoted["selection_changed"] is True
    assert "적용을 해제" in demoted["leader_reason"]


def test_eligible_runner_up_leads_when_best_recent_return_has_lifetime_loss() -> None:
    tester = DemoRuleVariantShadowTester(variants=DemoRuleVariantShadowTester.DEFAULT_VARIANTS[:2])
    tester._initial_equity = 1_000_000.0
    tester._portfolios["A"] = completed_cycles([-0.2, -0.2, 0.04, 0.04, 0.04])
    tester._portfolios["B"] = completed_cycles([0.01] * 5)
    report = evaluate(tester)
    assert report["candidate_leader_key"] == "A"
    assert report["applied_variant_key"] == "B"
    assert report["promotion_eligible"] is True
