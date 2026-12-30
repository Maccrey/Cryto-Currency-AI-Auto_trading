import numpy as np
import pytest

from app.ai.data import DAY, HORIZON, LOOKBACK, STEP, WEEK
from app.ai.policy import Account
from app.cli import validate_ai_profit
from app.cli.validate_ai_profit import (
    END, LIMITS, N, START, STRESS, attribution, compare_months, load_bars, load_predictions, metrics,
    month_boundaries, rally_counts, replay, training_data,
)


def candles(n=100):
    bars = np.full((n, 6), 1000.)
    bars[:, 0] = START + np.arange(n)*STEP
    return bars


def test_labels_only_use_complete_future_and_features_only_past():
    data = candles()
    i = LOOKBACK
    data[i+N, 1:5] = 1020
    base, outcomes = training_data(data)
    assert outcomes[i] == pytest.approx(1.02 * LIMITS.factor - 1)
    assert not np.isfinite(outcomes[-N-1:]).any()
    data[i, 3] = 975
    data[i, 2] = 1100
    data[i, 5] = 9000
    after, stopped = training_data(data)
    np.testing.assert_array_equal(after.features[i], base.features[i])
    assert stopped[i] == pytest.approx((1 - LIMITS.stop) * LIMITS.factor - 1)
    data[i+2, 1:] = np.nan
    gap, missing = training_data(data)
    assert np.isnan(missing[i]) and not gap.valid[i+3]
    assert gap.valid[i]


def test_entry_exit_costs_and_stress():
    bars = candles(N+2)
    bars[N:, 1:5] = 1010
    predictions = np.full(len(bars), np.nan)
    predictions[0] = .025
    curve, stats, entries = replay(bars, predictions)
    assert entries.tolist() == [START]
    assert stats["exits"] == {"time": 1, "stop": 0, "model": 0}
    assert stats["closed"] == stats["wins"] == 1
    expected = stats["gross_buys"] * (1.01 * LIMITS.factor - 1)
    assert curve[-1] - LIMITS.initial == pytest.approx(expected)
    assert stats["price_pnl"] - stats["fees"] - stats["drag"] == pytest.approx(expected)
    assert stats["price_pnl"] == pytest.approx(
        .01 * stats["gross_buys"] / ((1 + LIMITS.drag) * (1 + LIMITS.fee)))
    assert replay(bars, predictions, STRESS)[0][-1] < curve[-1]
    assert not stats["open"] and stats["fees"] > 0
    assert metrics(curve, LIMITS.initial)["drawdown"] > 0


def test_stop_threshold_adverse_fill_and_opening_gap():
    data = candles()
    data[0, 3] = 960
    signals = np.full(len(data), np.nan)
    signals[0] = .025
    base, stats, _ = replay(data, signals)
    worst, _, _ = replay(data, signals, worst_stop=True)
    assert stats["exits"]["stop"] == 1
    assert base[-1] > worst[-1]
    data[0, 3] = 1000
    data[1, 1:] = np.nan
    data[2, 1:5] = 960
    gap, summary, _ = replay(data, signals)
    assert gap[-1] == worst[-1] and summary["missing_while_open"] == 1


def test_full_week_refit_checks_each_hour_before_trading(monkeypatch):
    bars = candles((WEEK + DAY) // STEP + 1)
    start = START + WEEK + STEP
    hours = []

    class Model:
        def predict(self, x):
            return np.full(len(x), len(hours) * .001)

    def capture(w, y, limits):
        hours.append(w.boundaries[-1] + STEP)
        assert w.boundaries[0] == hours[-1] - STEP - WEEK
        assert w.ticks[-1, 0] < hours[-1] - STEP
        assert np.isnan(y[-N-1:]).all()
        return Model(), {"buffer": .002}

    monkeypatch.setattr(validate_ai_profit, "fit_policy", capture)
    predictions, margins = validate_ai_profit.refit_day(bars, start)
    assert hours == list(range(start, start + DAY, HORIZON))
    np.testing.assert_allclose(predictions, np.repeat(np.arange(1, 25) * .001, N))
    np.testing.assert_allclose(margins, .002)
    with pytest.raises(ValueError, match="Full week"):
        validate_ai_profit.refit_day(bars[1:], start)


def test_rolling_errors_use_only_matured_previous_five_days_and_survive_window_change():
    span = validate_ai_profit.SPAN // STEP
    bars = candles(span + 4*N)[:, :5]
    bars[:, 2] = -.004
    bars[:, 4] = -.005
    first = validate_ai_profit.rolling_margins(bars)
    assert np.isnan(first[:2*N]).all()
    np.testing.assert_allclose(first[span:span+N], .001)
    cut = span + N
    bars[:cut-span-1, 4] = -.2
    bars[cut-N-1:, 4] = -.1
    later = validate_ai_profit.rolling_margins(bars)
    np.testing.assert_allclose(later[cut:cut+N], .001)
    assert later[cut+N] > .001


def test_skipping_new_entries_keeps_exit_rules_and_closed_trade_attribution():
    bars = candles(N+3)
    forecasts = np.full(len(bars), .02)
    bars[N:, 1:5] = 1010
    margins = np.full(len(bars), np.nan)
    margins[0] = .003
    _, report, _ = replay(bars, forecasts, margins=margins)
    assert report["entries"] == report["exits"]["time"] == 1
    assert report["best_entry"] == START
    assert report["best_trade"] > 0 and report["pnl_without_best"] == pytest.approx(0., abs=1e-6)
    assert report["blocked"] == {"history": 2}


def test_flat_curve_for_no_entries_and_unfinished_partial_exit():
    bars = candles(4)
    flat, stats, _ = replay(bars, np.full(4, LIMITS.edge))
    assert stats["entries"] == 0 and np.all(flat == LIMITS.initial)
    assert metrics(flat, LIMITS.initial) == {"net": 0., "pnl": 0., "drawdown": 0.}
    forecast = [.02, -.006, np.nan, np.nan]
    curve, report, _ = replay(bars, np.array(forecast))
    assert report["open"] and report["closed"] == 0
    account = Account(LIMITS.initial, LIMITS.initial)
    for i in (0, 1):
        account.decide(START+i*STEP, 1000, forecast[i], 0, 0, LIMITS)
    assert curve[-1] == pytest.approx(account.equity(1000, LIMITS))
    assert report["price_pnl"] == pytest.approx(0., abs=.000001)


def test_archive_preserves_gaps_and_rejects_duplicate_data(tmp_path):
    directory = tmp_path / "krw-xrp-5m"
    directory.mkdir()
    path = directory / f"{START+4*STEP}.csv"
    bars = candles(4)
    np.savetxt(path, bars[[0, 2, 3]], delimiter=",")
    grid = load_bars(tmp_path, START, START+4*STEP)
    assert np.isnan(grid[1, 1:]).all()
    np.testing.assert_array_equal(grid[:, 0], bars[:, 0])
    np.savetxt(path, bars[[0, 0, 2, 3]], delimiter=",")
    with pytest.raises(ValueError, match="invalid"):
        load_bars(tmp_path, START, START+4*STEP)


def test_entry_only_uses_open_and_respects_shock_guard():
    bars = candles(5)
    bars[0, 2] = bars[0, 4] = 1040.
    bars[1:, 1:5] = 1040.
    forecast = np.array([np.nan, .02, np.nan, np.nan, np.nan])
    base, stats, _ = replay(bars, forecast)
    assert stats["blocked"] == {"shock": 1}
    assert not stats["entries"] and np.all(base == LIMITS.initial)
    assert replay(bars, forecast, prior_close=True)[1]["entries"] == 1


def test_monthly_resampling_is_paired_and_covers_full_range():
    bounds = month_boundaries()
    assert bounds[0] == START and bounds[-1] == END and len(bounds) == 61
    both = np.column_stack([np.linspace(-.01, .01, 60)]*2)
    sample = compare_months(both, draws=100)
    assert sample["paired_delta"] == [0., 0., 0.]
    assert sample["tied_months"] == 60
    assert sample == compare_months(both, draws=100)


def test_lower_turnover_can_hide_worse_profit_per_won():
    old = dict(pnl=-10, price_pnl=0, fees=2, drag=8, gross_buys=1000, pnl_per_buy_krw=-.01)
    new = dict(pnl=-6, price_pnl=-1, fees=1, drag=4, gross_buys=500, pnl_per_buy_krw=-.012)
    effects = attribution(old, new)
    assert effects["price_pnl_change"] + effects["costs_saved"] == effects["delta_krw"] == 4
    assert effects["turnover_effect"] == 5 and effects["rate_effect"] == -1


def test_rallies_do_not_overlap_or_include_entry_at_the_end():
    op = np.array([100., 100., 100., 102., 102., 102., 104.])
    bought = np.arange(len(op)) == 3
    held = np.arange(len(op)) >= 2
    assert rally_counts(op, bought, held) == {"events": 2, "entered": 1, "exposed": 2}
    op[1] = np.nan
    assert rally_counts(op, bought, held) == {"events": 1, "entered": 1, "exposed": 1}


def test_missing_or_duplicate_test_windows_rejected(tmp_path):
    rows = np.ones((2, 5))
    rows[:, 0] = START
    np.savez(tmp_path / "0000.npz", folds=1, values=rows)
    with pytest.raises(ValueError, match="Overlapping"):
        load_predictions(tmp_path, 1, START, START+2*STEP)
    rows[1, 0] += STEP
    rows[1, 1] = np.nan
    np.savez(tmp_path / "0000.npz", folds=1, values=rows)
    with pytest.raises(ValueError, match="coverage"):
        load_predictions(tmp_path, 1, START, START+2*STEP)
