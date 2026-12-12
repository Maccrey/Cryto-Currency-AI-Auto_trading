from dataclasses import replace

import pytest

from app.services.execution.rules import UpbitOrderRules
from app.services.portfolio.sync import PortfolioState
from app.services.regime.engine import RegimeSnapshot
from app.services.signals.engine import SignalDecision
from app.services.signals.features import MarketFeatureCalculator
from app.services.sizing.engine import SizingDecision
from app.services.trading.decision import TradeDecisionResult
from app.services.trading.variants import DemoRuleVariantShadowTester, ShadowPortfolio


PORTFOLIO = PortfolioState(cash_balance=100_000, asset_currency="XRP", asset_balance=0, avg_buy_price=0)


def decision(market_state: str, *, buy_amount: float = 20_000) -> TradeDecisionResult:
    return TradeDecisionResult(
        features=MarketFeatureCalculator().calculate(
            prices=[990, 1_000], traded_values=[100, 100], spread_bps=8,
            orderbook_imbalance=0.1, liquidity_score=0.8, regime_score=0.7,
        ),
        signal=SignalDecision(score=0.8, level="strong", blocked=False, reason_codes=[]),
        regime=RegimeSnapshot(
            label="risk_on", score=0.7, size_multiplier=1, entry_allowed=True,
            reason_codes=[], market_state=market_state,
        ),
        sizing=SizingDecision(
            allowed=True, order_side="buy", buy_ratio=0.2, buy_amount=buy_amount,
            buy_quantity=buy_amount / 1_000, sell_ratio=1,
        ),
    )


@pytest.mark.parametrize(("spread", "slippage", "exit_price", "qualifies"), [
    (0, 0, 1_002, True),
    (8, 12, 1_002, False),
    (8, 12, 1_010, True),
])
def test_promotion_uses_realized_pnl_after_both_fills(spread, slippage, exit_price, qualifies):
    tester = DemoRuleVariantShadowTester(
        variants=DemoRuleVariantShadowTester.DEFAULT_VARIANTS[:1],
        spread_bps=spread, slippage_bps=slippage, trading_fee_rate=0.0005,
    )
    drag = (spread / 2 + slippage) / 10_000
    for cycle in range(1, tester.MIN_PROMOTION_TRADES + 1):
        entry = tester.evaluate(decision=decision("bull"), current_price=1_000, portfolio=PORTFOLIO)["results"][0]
        assert entry["last_action"] == "buy"
        quantity = entry["asset_balance"]
        entry_amount = quantity * 1_000 * (1 + drag)
        assert 19_999.99 <= entry_amount <= 20_000
        cost = entry_amount + round(entry_amount * 0.0005, 2)
        assert entry["cash_balance"] == pytest.approx(PORTFOLIO.cash_balance - cost, abs=0.005)
        liquidation_value = quantity * 1_000 * (1 - drag) * (1 - 0.0005)
        assert entry["equity"] == pytest.approx(entry["cash_balance"] + liquidation_value, abs=0.005)
        assert entry["open_return_rate"] == pytest.approx(liquidation_value / cost - 1, abs=0.0000005)

        report = tester.evaluate(decision=decision("bear"), current_price=exit_price, portfolio=PORTFOLIO)
        exit_row = report["results"][0]
        proceeds = quantity * exit_price * (1 - drag)
        pnl = round(proceeds - round(proceeds * 0.0005, 2) - cost, 2)
        assert exit_row["realized_pnl"] == pytest.approx(cycle * pnl)
        cycle_return = round(pnl / PORTFOLIO.cash_balance, 6)
        assert exit_row["profit_rate"] == cycle_return
        assert exit_row["comparison_profit_rate"] == (cycle_return if cycle >= tester.MIN_RULE_SELECTION_CYCLES else 0)
        assert exit_row["asset_balance"] == 0
        assert exit_row["completed_cycle_count"] == cycle
        assert (report["leader_key"] == "A") is (qualifies and cycle >= tester.MIN_PROMOTION_TRADES)


def test_buy_respects_cash_after_fee_and_zero_budget():
    tester = DemoRuleVariantShadowTester(
        variants=DemoRuleVariantShadowTester.DEFAULT_VARIANTS[:1],
        spread_bps=8, slippage_bps=12, order_rules=UpbitOrderRules(min_order_amount_krw=0),
    )
    empty_budget = tester.evaluate(decision=decision("bull", buy_amount=0), current_price=1_000, portfolio=PORTFOLIO)
    assert empty_budget["results"][0]["last_action"] == "hold"
    full_budget = tester.evaluate(decision=decision("bull", buy_amount=200_000), current_price=1_000, portfolio=PORTFOLIO)
    entry = full_budget["results"][0]
    assert entry["cash_balance"] == 0
    assert entry["asset_balance"] == pytest.approx(100_000 / (1_001.6 * 1.0005), abs=1e-8)


def test_estimated_sell_fill_must_meet_exchange_minimum():
    tester = DemoRuleVariantShadowTester(
        variants=DemoRuleVariantShadowTester.DEFAULT_VARIANTS[:1], spread_bps=8, slippage_bps=12,
    )
    tester._portfolios["A"] = ShadowPortfolio(cash_balance=100_000, asset_balance=5, avg_buy_price=1_000)
    report = tester.evaluate(decision=decision("bear"), current_price=1_000, portfolio=PORTFOLIO)
    held = report["results"][0]
    assert held["last_action"] == "hold"
    assert held["asset_balance"] == 5
    assert held["realized_pnl"] == 0


def test_candidates_start_from_liquidation_value_without_counting_inherited_profit():
    tester = DemoRuleVariantShadowTester(
        variants=DemoRuleVariantShadowTester.DEFAULT_VARIANTS[:2], spread_bps=8, slippage_bps=12,
    )
    portfolio = replace(PORTFOLIO, asset_balance=10, avg_buy_price=1_000)
    report = tester.evaluate(decision=decision("bear"), current_price=1_100, portfolio=portfolio)
    for candidate in report["results"]:
        assert candidate["cash_balance"] == round(100_000 + 10 * 1_100 * 0.9984 * 0.9995, 2)
        assert candidate["asset_balance"] == 0
        assert candidate["completed_cycle_count"] == 0
        assert candidate["realized_pnl"] == 0


@pytest.mark.parametrize(("net_return", "expected"), [(-0.0006, "hold"), (0.00029, "hold"), (0.00031, "sell")])
def test_timed_profit_exit_requires_003_percent_after_costs(net_return, expected):
    tester = DemoRuleVariantShadowTester(
        variants=DemoRuleVariantShadowTester.DEFAULT_VARIANTS[:1], spread_bps=8, slippage_bps=12,
    )
    entry = tester.evaluate(decision=decision("bull"), current_price=1_000, portfolio=PORTFOLIO)["results"][0]
    assert entry["last_action"] == "buy"
    tester._portfolios["A"].holding_ticks = tester.SCALPING_MAX_HOLD_TICKS - 1
    quote = entry["avg_buy_price"] * (1 + net_return) / (0.9984 * 0.9995)
    exit_row = tester.evaluate(decision=decision("bull"), current_price=quote, portfolio=PORTFOLIO)["results"][0]
    assert exit_row["last_action"] == expected
    assert (exit_row["realized_pnl"] > 0) == (expected == "sell")
