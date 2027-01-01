"""Turn one continuous AI price into a quoted KRW level before seeing the outcome."""
from __future__ import annotations

import numpy as np

from app.ai.data import HORIZON, STEP

# One means nearest venue quote. Zero changes the reference to the last
# closed candle while keeping the learned one-hour residual.
CLOSE = 0
MULTIPLES = (1, 5, 10, 25, 50, 100)
RULES = (*MULTIPLES, CLOSE)
MIN_SCORES = 288
# Upbit KRW price tiers, with the dashboard's one-won minimum resolution.
# https://docs.upbit.com/kr/docs/krw-market-info
TIERS = (5_000, 10_000, 50_000, 100_000, 500_000, 1_000_000)
UNITS = np.array((1, 5, 10, 50, 100, 500, 1_000))


def unit(price):
    return UNITS[np.searchsorted(TIERS, price, side="right")]


def quote(price, multiple=1):
    step = unit(price) * multiple
    return np.floor(price / step + .5) * step


def reference(extra):
    """Log change to the existing blend of the recent VWAP and close."""
    return .25 * extra[..., -1] - .35 * extra[..., 0]


def submit(raw, extra, rule):
    """Keep the unrounded network output available separately from the scored price."""
    if rule not in RULES:
        raise ValueError("Unknown price rule")
    value = raw * np.exp(-extra[..., 0] - reference(extra)) if rule == CLOSE else raw
    # An unusually large multiple must never round a small price down to zero.
    level = quote(value, rule or 1)
    return np.where(level > 0, level, quote(value))


def choose(hits, errors, flat_hits, flat_errors, steps):
    """Fit only on earlier, settled predictions. Break ties in favor of finer levels."""
    n = hits.shape[1]
    if n < MIN_SCORES:
        return 1
    totals = hits.sum(axis=1)
    first = hits[:, :n//2].sum(axis=1)
    second = totals - first
    mae = errors.mean(axis=1)
    # Demand extra exact matches in both time blocks, more than simply
    # holding spot, and a small error budget relative to the nearest tick.
    eligible = ((totals >= max(flat_hits.sum()+1, totals[0]+3, 6))
                & (first > first[0]) & (second > second[0])
                & (mae <= min(flat_errors.mean(), 1.005 * mae[0])))
    eligible[1:-1] &= np.asarray(MULTIPLES[1:]) * steps.max() <= .75 * mae[0]
    return RULES[np.argmax(np.where(eligible, totals, 0))] if eligible.any() else 1


def evaluate(times, base, actual, observed, forecasts, extra, *, traded=None):
    """Nested walk-forward. Both candidate selection and scoring respect the issue clock."""
    raw = base * np.exp(forecasts)
    levels = np.stack([submit(raw, extra, rule) for rule in RULES])
    truth = actual if traded is not None else np.floor(actual + .5)
    flat = np.floor(base + .5)
    errors = np.abs(levels - truth)
    def matched(predictions):
        if traded is None:
            return predictions == truth
        return np.fromiter((v in prices for v, prices in zip(predictions, traded, strict=True)),
                           dtype=bool, count=len(times))

    hits = np.stack([matched(v) for v in levels])
    flat_hits = matched(flat)
    flat_errors = abs(flat - truth)
    steps = unit(raw)
    end = int(times[-1])
    known = np.isfinite(raw) & np.isfinite(actual)
    rules = np.ones(len(times), dtype=int)
    issued = levels[0].copy()
    trial = levels[0].copy()
    tried = np.ones(len(times), dtype=int)
    first = end - ((end-int(times[0]))//HORIZON)*HORIZON
    for start in range(first, end+1, HORIZON):
        cutoff = start-STEP if start < end else end
        past = known & (observed < cutoff)
        choice = choose(hits[:, past], errors[:, past], flat_hits[past], flat_errors[past], steps[past])
        # A candidate can overfit the very observations used to select it.
        # Require independent, previously issued trial predictions of that
        # same rule to beat both benchmarks before using it for the next hour.
        rule = 1
        if choice != 1:
            tested = past & (tried == choice)
            if tested.sum() >= 72:
                loss = abs(trial[tested] - truth[tested])
                if (hits[RULES.index(choice), tested].sum() > max(hits[0, tested].sum(), flat_hits[tested].sum())
                        and loss.mean() <= min(errors[0, tested].mean(), flat_errors[tested].mean())):
                    rule = choice
        if start == end:
            break
        test = (times >= start) & (times < start+HORIZON)
        tried[test] = choice
        trial[test] = levels[RULES.index(choice), test]
        rules[test] = rule
        issued[test] = levels[RULES.index(rule), test]

    def score(prices):
        residual = np.abs(prices[past] - truth[past])
        return dict(hits=int(matched(prices)[past].sum()), same=int((prices[past] == flat[past]).sum()),
                    mae=float(residual.mean()) if residual.size else None)

    review = dict(samples=int(past.sum()), rule=rule, flat=score(flat), previous=score(np.floor(raw+.5)),
                  nearest=score(levels[0]), selected=score(issued),
                  adjusted=int((past & (rules != 1)).sum()))
    return rules, review
