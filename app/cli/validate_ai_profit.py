"""Compare v3, v4 and error-adjusted demo entries on archived KRW-XRP candles."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from multiprocessing import get_context
from pathlib import Path
import sys
import time

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from app.ai.data import DAY, HORIZON, STEP, WEEK, windows
from app.ai.model import REFIT, WARMUP, breakout, calibrate, entry_estimate, entry_margins, fit_policy, walk_forward
from app.ai.policy import Account, Limits

KST = timezone(timedelta(hours=9))
START = int(datetime(2021, 12, 27, tzinfo=KST).timestamp())
END = int(datetime(2026, 12, 27, tzinfo=KST).timestamp())
SPAN = WEEK - WARMUP
BARS = WEEK // STEP
N = HORIZON // STEP
LIMITS = Limits()
STRESS = replace(LIMITS, slippage=2 * LIMITS.slippage)


def load_bars(root, start, end):
    # Local archives are named by the exclusive end of each file in Unix seconds.
    paths = [path for folder in ("krw-xrp-earlier-5m", "krw-xrp-5m")
             for path in (root / folder).glob("*.csv")
             if path.stem.isdigit() and start < int(path.stem) <= end]
    if not paths:
        raise ValueError("Missing cached XRP five-minute candles")
    paths.sort(key=lambda path: int(path.stem))
    bars = np.vstack([np.loadtxt(path, delimiter=",", ndmin=2) for path in paths])
    bars = bars[(bars[:, 0] >= start) & (bars[:, 0] < end)]
    t, op, high, low, close, volume = bars.T
    if (not len(t) or not np.isfinite(bars).all() or np.any(np.diff(t) <= 0) or np.any(t % STEP)
            or np.any(volume < 0) or np.any(low <= 0) or np.any(high < np.maximum(op, close))
            or np.any(low > np.minimum(op, close)) or t[-1] != end - STEP or t[0] != start):
        raise ValueError("Incomplete or invalid candle archive")
    grid = np.full(((end-start)//STEP, 6), np.nan)
    grid[:, 0] = np.arange(start, end, STEP)
    grid[(t.astype(int)-start)//STEP] = bars
    return grid


def training_data(bars):
    # Only the OHLC and total turnover reach the feature builder. No estimated
    # within-bar prices are used for the labels, shock checks or execution.
    t, op, high, low, close, volume = bars.T
    quotes = np.zeros((len(bars), 5, 3))
    quotes[:, :, 0] = t[:, None] + np.arange(5) * 60
    quotes[:, :, 1] = np.column_stack([op, high, low, close, close])
    quotes[:, 0, 2] = volume
    prices = quotes[np.isfinite(op)].reshape(-1, 3)
    w = windows(prices, int(t[-1]) + STEP)
    y = np.full(len(w.boundaries), np.nan)
    # A gap at the start shortens the feature window.
    y[:-1] = candle_outcomes(bars)[len(bars) + 1 - len(y):]
    y[~w.valid] = np.nan
    return w, y


def candle_outcomes(bars):
    """One-hour net labels. Incomplete future intervals have no outcome."""
    op, low = bars[:, 1], bars[:, 3]
    y = np.full(len(bars), np.nan)
    if len(bars) <= N:
        return y
    valid = sliding_window_view(np.isfinite(op), N+1).all(axis=1)
    i = np.flatnonzero(valid)
    threshold = op[i] * (1 - LIMITS.stop)
    crossed = sliding_window_view(low, N)[i] <= threshold[:, None]
    stop_fill = np.minimum(threshold, op[i + crossed.argmax(axis=1)])
    exits = np.where(crossed.any(axis=1), stop_fill, op[i+N])
    y[i] = exits / op[i] * LIMITS.factor - 1
    return y


def fit_block(task):
    index, bars = task
    w, y = training_data(bars)
    v3, folds = walk_forward(w, y)
    v4, _, _ = calibrate(w, y, v3, LIMITS, STRESS)
    part = slice(-(SPAN // STEP) - 1, -1)
    return index, folds, np.column_stack([w.boundaries[part], v3[part], v4[part],
                                         breakout(w.features[part]), y[part]])


def datasets(root, start=START, end=END):
    count = (end - start + SPAN - 1) // SPAN
    first = end - count * SPAN - WARMUP
    data = load_bars(root, first, end)
    return data, count


def fit_all(data, count, jobs, path):
    path.mkdir(parents=True, exist_ok=True)
    began = time.monotonic()
    offsets = range(0, count * (SPAN // STEP), SPAN // STEP)
    tasks = [(i, data[offset:offset+BARS]) for i, offset in enumerate(offsets)]
    with get_context("spawn").Pool(jobs) as pool:
        for j, (i, folds, block) in enumerate(pool.imap_unordered(fit_block, tasks), 1):
            np.savez(path / f"{i:04d}.npz", folds=folds, values=block)
            if j <= jobs or j % 10 == 0 or j == len(tasks):
                print(f"{j}/{len(tasks)} blocks, {time.monotonic()-began:.1f}s", file=sys.stderr, flush=True)


def load_predictions(cache, count, start, end):
    pieces = []
    folds = 0
    for i in range(count):
        with np.load(cache / f"{i:04d}.npz", allow_pickle=False) as result:
            pieces.append(result["values"])
            folds += int(result["folds"])
    values = np.vstack(pieces)
    values = values[(values[:, 0] >= start) & (values[:, 0] < end)]
    if not np.array_equal(values[:, 0], np.arange(start, end, STEP)):
        raise ValueError("Overlapping or missing test windows")
    if not np.array_equal(np.isfinite(values[:, 1]), np.isfinite(values[:, 2])):
        raise ValueError("Mismatched forecast coverage")
    return values, folds


def rally_counts(op, bought, held):
    """Ex post attribution only. Never feed the event dates to a trading decision."""
    n = 15 * 60 // STEP
    valid = sliding_window_view(np.isfinite(op), n + 1).all(axis=1)
    starts = []
    for i in np.flatnonzero(valid & (op[n:] >= 1.01 * op[:-n])):
        if not starts or i >= starts[-1] + n:
            starts.append(i)

    def observed(mask):
        return int(sliding_window_view(mask, n)[starts].any(axis=1).sum())

    return dict(events=len(starts), entered=observed(bought), exposed=observed(held))


def replay(bars, forecasts, limits=LIMITS, *, margins=None, worst_stop=False, prior_close=False,
           fill_log=None):
    """Continuous demo ledger. Each decision sees at most the new bar's open.

    An opening gap is filled at the open. If the low subsequently touches
    the stop, fill at the threshold or, for a sensitivity check, at the low.
    Keep the position across gaps and five-day test boundaries.
    """
    if len(bars) != len(forecasts) or (margins is not None and len(bars) != len(margins)):
        raise ValueError("Each bar needs a forecast slot")
    t, op, _, low, close, _ = bars.T
    cash = limits.initial
    account = Account(cash, cash)
    curve = np.full(len(t), np.nan)
    available = np.isfinite(op)
    signal = np.isfinite(forecasts) & (forecasts > limits.edge)
    previous = np.roll(close if prior_close else op, 1)
    previous[0] = op[0]
    move = op / previous - 1
    entries, realized, costs = [], [], []
    exits = {"stop": 0, "time": 0, "model": 0}
    blocked = {}
    pnl = fees = drag = 0.
    carried = 0
    held = np.zeros(len(bars), dtype=bool)

    def fill(result):
        nonlocal pnl, fees, drag
        decision, trade = result
        if trade is None:
            if not account.qty:
                blocked[decision.reason] = blocked.get(decision.reason, 0) + 1
            return
        if fill_log is not None:
            fill_log.append(trade)
        fees += trade[4]
        impact = limits.drag if decision.side == "buy" else -limits.drag
        drag += trade[2] * trade[3] * limits.drag / (1 + impact)
        if decision.side == "buy":
            entries.append(int(trade[0]))
            costs.append(account.cost)
            pnl = 0.
        else:
            pnl += trade[7]
            if not account.qty:
                realized.append(pnl)
                exits[decision.reason] += 1

    # No order or change in equity is possible between signals while flat.
    # Iterate on the raw time grid so no bars disappear during a position.
    value = cash
    for i in range(len(t)):
        if not available[i]:
            carried += int(bool(account.qty))
        elif account.qty or signal[i]:
            now, price = float(t[i]), float(op[i])
            result = account.protect(now, price, limits, 0)
            if result:
                fill(result)
            elif np.isfinite(forecasts[i]):
                margin = None if margins is None else float(margins[i])
                fill(account.decide(now, price, float(forecasts[i]), 0, float(move[i]), limits,
                                    entry_buffer=margin))
            if account.qty:
                held[i] = True
                threshold = account.entry * (1 - limits.stop)
                if low[i] <= threshold:
                    stop_price = float(low[i]) if worst_stop else threshold
                    fill(account.protect(now + STEP - 1, stop_price, limits, 0))
            value = account.equity(float(close[i]), limits)
        curve[i] = value
    pnl_sum = sum(realized) + (pnl + value - account.cash - account.cost if account.qty else 0.)
    if not np.isclose(value - cash, pnl_sum, rtol=1e-10, atol=.001):
        raise ValueError("Ledger imbalance")
    if account.qty:
        # End-of-test valuation already includes both hypothetical exit costs.
        mark = close[np.flatnonzero(available)[-1]] * account.qty
        drag += mark * limits.drag
        fees += mark * (1 - limits.drag) * limits.fee
    negatives = -sum(x for x in realized if x < 0)
    entries = np.asarray(entries, dtype=int)
    rallies = rally_counts(op, np.isin(t, entries), held) if len(bars) >= 4 else None
    best = max(realized, default=0.)
    return curve, dict(entries=len(entries), closed=account.closed, wins=account.wins,
                       open=bool(account.qty), gross_buys=sum(costs), fees=fees, drag=drag,
                       price_pnl=value - cash + fees + drag, exits=exits,
                       best_trade=best, pnl_without_best=value - cash - best,
                       best_entry=int(entries[realized.index(best)]) if realized else None,
                       pnl_per_buy_krw=(value - cash) / sum(costs) if costs else None,
                       signals=int((signal & available).sum()), blocked=blocked,
                       profit_factor=sum(x for x in realized if x > 0) / negatives if negatives else None,
                       bars_exposed=int(held.sum()), missing_while_open=carried, rallies=rallies), entries


def metrics(curve, initial):
    peak = np.maximum.accumulate(np.maximum(initial, curve))
    return dict(net=float(curve[-1] / initial - 1), pnl=float(curve[-1] - initial),
                drawdown=float(np.max(1 - curve / peak)))


def compare_months(monthly, *, draws=20000):
    """Paired resampling, keeping each group of three adjacent months intact."""
    if monthly.shape != (60, 2):
        raise ValueError("Expected five full years of paired monthly returns")
    groups = np.log1p(monthly).reshape(20, 3, 2).sum(axis=1)
    indices = np.random.default_rng(20261230).integers(0, len(groups), size=(draws, len(groups)))
    totals = np.expm1(groups[indices].sum(axis=1))
    delta = totals[:, 1] - totals[:, 0]
    return dict(draws=draws, groups=len(groups),
                paired_delta=np.quantile(delta, [.025, .5, .975]).tolist(),
                candidate_net=np.quantile(totals[:, 1], [.025, .5, .975]).tolist(),
                improved_months=int((monthly[:, 1] > monthly[:, 0]).sum()),
                tied_months=int((monthly[:, 1] == monthly[:, 0]).sum()),
                candidate_positive_months=int((monthly[:, 1] > 0).sum()),
                candidate_flat_months=int((monthly[:, 1] == 0).sum()))


def month_boundaries():
    return np.array([datetime(2021 + i // 12, i % 12 + 1, 27, tzinfo=KST).timestamp()
                     for i in range(11, 72)])


def attribution(old, new):
    """Arithmetic decomposition only. No ex-post turnover enters an order."""
    delta = new["pnl"] - old["pnl"]
    costs_saved = (old["fees"] + old["drag"]) - (new["fees"] + new["drag"])
    result = dict(delta_krw=delta, costs_saved=costs_saved, price_pnl_change=new["price_pnl"] - old["price_pnl"])
    if old["gross_buys"] and new["gross_buys"]:
        notional = new["gross_buys"] - old["gross_buys"]
        scale = notional * old["pnl_per_buy_krw"]
        result.update(turnover_effect=scale, rate_effect=delta - scale)
    return result


def refit_day(data, start):
    """Recheck a single day with a full trailing week per hour as on the server."""
    offset = np.searchsorted(data[:, 0], start)
    if offset < BARS + 1 or offset + DAY // STEP > len(data):
        raise ValueError("Full week and test day required")
    test, _ = training_data(data[offset-BARS:offset+DAY//STEP])
    predictions = np.full(DAY // STEP, np.nan)
    margins = np.full_like(predictions, np.nan)
    for hour in range(start, start + DAY, REFIT):
        # The hourly model must be ready at the hour, with one bar left for fitting.
        end = np.searchsorted(data[:, 0], hour - STEP)
        w, y = training_data(data[end-BARS:end])
        network, entry, *_ = fit_policy(w, y, LIMITS)
        use = (test.boundaries >= hour) & (test.boundaries < hour + REFIT) & test.valid
        indices = (test.boundaries[use] - start) // STEP
        predictions[indices] = network.predict(test.features[use])
        margins[indices] = entry["buffer"]
    return predictions, margins


def rolling_margins(values):
    """Sensitivity check using the previous five days across fold boundaries."""
    t, _, predictions, _, outcomes = values.T
    errors = predictions - outcomes
    candidates = predictions > LIMITS.edge
    length = REFIT // STEP
    margins = np.full(len(t), np.nan)
    for i in range(0, len(t), length):
        # On the complete five-minute grid: t >= cutoff - SPAN and t + HORIZON < cutoff.
        # Missing price or label rows stay in the grid but never enter an estimate.
        cutoff = i - 1
        past = slice(max(0, cutoff - SPAN // STEP), max(0, cutoff - N))
        valid = np.isfinite(errors[past])
        if valid.any():
            estimate = entry_estimate(errors[past][valid], candidates[past][valid])
            margins[i:i+length] = estimate["buffer"]
    return margins


def evaluate(data, values, margins, rolling):
    t, v3, v4, detected, y = values.T
    bars = data[(data[:, 0] >= START) & (data[:, 0] < END)]
    if not np.array_equal(t, bars[:, 0]):
        raise ValueError("Predictions and execution inputs must align")
    eligible = np.isfinite(v3) & np.isfinite(bars[:, 1])
    test = eligible & np.isfinite(y)
    boosts = detected.astype(bool) & eligible & (v4 > v3)
    output = dict(first=int(t[0]), end=int(t[-1]+STEP), quotes=int(np.isfinite(bars[:, 1]).sum()),
                  missing=int(np.isnan(bars[:, 1]).sum()), prediction_count=int(eligible.sum()),
                  scored=int(test.sum()), breakouts=int((detected.astype(bool) & eligible).sum()),
                  boosted=int(boosts.sum()), extra_crossings=int((boosts & (v3 <= LIMITS.edge)
                                                               & (v4 > LIMITS.edge)).sum()),
                  mae_v3=float(np.mean(abs(v3[test]-y[test]))), mae_v4=float(np.mean(abs(v4[test]-y[test]))))
    years = {}
    monthly = []
    bounds = month_boundaries()
    edges = np.searchsorted(t, bounds)
    assert edges[0] == 0 and edges[-1] == len(t)
    annual = edges[::12]
    for name, predictions, limits, options in (
        ("v3", v3, LIMITS, {}), ("v4", v4, LIMITS, {}),
        ("v3_stress", v3, STRESS, {}), ("v4_stress", v4, STRESS, {}),
        ("v3_low", v3, LIMITS, {"worst_stop": True}), ("v4_low", v4, LIMITS, {"worst_stop": True}),
        ("v3_gap", v3, LIMITS, {"prior_close": True}), ("v4_gap", v4, LIMITS, {"prior_close": True}),
        ("v4_no_boost", np.where(boosts, v3, v4), LIMITS, {}),
        ("guard", v4, LIMITS, {"margins": margins}),
        ("guard_stress", v4, STRESS, {"margins": margins}),
        ("guard_low", v4, LIMITS, {"margins": margins, "worst_stop": True}),
        ("guard_gap", v4, LIMITS, {"margins": margins, "prior_close": True}),
        ("guard_wait", v4, LIMITS, {"margins": np.where(margins == 0, np.nan, margins)}),
        ("guard_rolling", v4, LIMITS, {"margins": rolling}),
    ):
        curve, result, entries = replay(bars, predictions, limits, **options)
        result.update(metrics(curve, limits.initial))
        result["boosted_entries"] = int(np.isin(entries, t[boosts]).sum())
        if name == "guard":
            result["zero_margin_buys"] = int(np.isin(entries, t[margins == 0]).sum())
        output[name] = result
        levels = np.r_[limits.initial, curve[edges[1:] - 1]]
        if name in ("v3", "v4", "guard", "v3_stress", "v4_stress", "guard_stress",
                    "v3_low", "v4_low", "guard_low"):
            result["monthly_equity_krw"] = levels.round(2).tolist()
        if name in ("guard_wait", "guard_rolling"):
            result["last_two_years"] = metrics(curve[annual[-3]:], levels[-25])
        if name in ("v3", "v4", "guard"):
            monthly.append(levels[1:] / levels[:-1] - 1)
            for i, (a, b) in enumerate(zip(annual, annual[1:])):
                period = years.setdefault(2022+i, {})
                period[name] = metrics(curve[a:b], levels[12*i])
                period[name]["entries"] = int(((entries >= bounds[12*i]) & (entries < bounds[12*(i+1)])).sum())
            result["last_two_years"] = metrics(curve[annual[-3]:], levels[-25])
    # Identical initial exposure limit, no rebalancing. Value after liquidation costs.
    close = bars[:, 4]
    last_index = np.maximum.accumulate(np.where(np.isfinite(close), np.arange(len(close)), 0))
    hold = LIMITS.initial * (1 - LIMITS.max_weight +
                             LIMITS.max_weight * LIMITS.factor * close[last_index] / bars[0, 1])
    output["hold10"] = metrics(hold, LIMITS.initial)
    output["attribution"] = attribution(output["v3"], output["v4"])
    output["guard_attribution"] = attribution(output["v4"], output["guard"])
    output["annual"] = years
    output["bootstrap"] = compare_months(np.column_stack(monthly[:2]))
    output["guard_bootstrap"] = compare_months(np.column_stack(monthly[1:]))
    # Ex post sensitivity only. Leave the signals and exits intact, but skip
    # all new entries on the KST day that produced the largest closed profit.
    if output["guard"]["best_entry"] is not None:
        day = (output["guard"]["best_entry"] - START) // DAY
        start = START + day * DAY
        skipped = (t - START) // DAY == day
        curve, result, _ = replay(bars, v4, margins=np.where(skipped, np.nan, margins))
        output["guard_skip_best_day"] = dict(metrics(curve, LIMITS.initial), entries=result["entries"],
                                             start=start)
        if start >= data[0, 0] + WEEK + STEP:
            alternate, buffers = v4.copy(), margins.copy()
            alternate[skipped], buffers[skipped] = refit_day(data, start)
            for name, allowance in (("v4", None), ("guard", buffers)):
                curve, result, entries = replay(bars, alternate, margins=allowance)
                output[name + "_refit_best_day"] = dict(
                    metrics(curve, LIMITS.initial), start=start, entries=result["entries"],
                    best_trade=result["best_trade"], best_entry=result["best_entry"],
                    fees=result["fees"], drag=result["drag"],
                    monthly_equity_krw=np.r_[LIMITS.initial, curve[edges[1:]-1]].round(2).tolist(),
                    retained_entry=bool(output["guard"]["best_entry"] in entries))
    return output


def report(data, count, directory):
    # Keep all five days for calibration, including pre-test rows of block 0.
    values, folds = load_predictions(directory, count, END-count*SPAN, END)
    buffers = []
    for part in np.split(values, count):
        t, _, pred, _, y = part.T
        buffers.append(entry_margins(t, y, pred, LIMITS, int(t[-1]+STEP))[0])
    test = values[:, 0] >= START
    result = evaluate(data, values[test], np.concatenate(buffers)[test], rolling_margins(values)[test])
    result.update(blocks=count, fitted_hours=folds, grid_sha256=hashlib.sha256(data.tobytes()).hexdigest())
    return result


def main():
    from tempfile import TemporaryDirectory
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("storage/backtests"))
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=2)
    args = parser.parse_args()
    data, count = datasets(args.root)
    with TemporaryDirectory(prefix="orbit-validation-") as directory:
        cache = Path(directory)
        fit_all(data, count, args.jobs, cache)
        print(json.dumps(report(data, count, cache), allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
