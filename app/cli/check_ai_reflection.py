"""Read-only, paired XRP replays with and without feedback from simulated fills."""
from __future__ import annotations

import argparse
import json
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from app.ai import reflection
from app.ai.data import HORIZON, STEP
from app.ai.indicators import calibrate_errors
from app.ai.model import breakout, calibrate, entry_margins, walk_forward
from app.ai.price import PriceStudy
from app.cli.check_ai_indicators import GROUPS
from app.cli.check_price_forecasts import archive_inputs, weeks
from app.cli.validate_ai_profit import LIMITS, SPAN, STRESS, replay


def forecasts(w, y, losses=None):
    study = PriceStudy(w)
    raw, _ = walk_forward(w, y, price=study, losses=losses)
    predicted, _, _ = calibrate(w, y, raw, LIMITS, STRESS)
    return study, predicted


def evaluate(bars, w, original, first, *, learn):
    # Both versions already replace simulated labels with completed positions.
    # Reconstruct the causal path by replaying until the closed ledgers agree.
    # A fill at t can only affect folds starting AFTER t + 1h + one full bar.
    # No choice of model or stopping rule depends on P&L.
    t = w.boundaries
    count = SPAN // STEP
    part = slice(-count-1, -1)
    if not np.array_equal(t[part], bars[-count:, 0]):
        raise ValueError("Incomplete test period")
    feedback = {}
    for iteration in range(SPAN // HORIZON + 1):
        y = original.copy()
        for ts, net in feedback.items():
            y[np.searchsorted(t, ts)] = net
        realized = np.isin(t, list(feedback))
        losses = realized & (y < 0)
        study, pred = first if not iteration else forecasts(w, y, losses if learn else None)
        if learn:
            pred, _, _ = reflection.learn(t, w.features, pred, y, neutral=LIMITS.factor-1,
                                          signals=breakout(w.features), realized=realized)
        fixed, _ = entry_margins(t, y, pred, LIMITS, t[-1])
        margins, _ = calibrate_errors(study, pred, y, fixed)
        log = []
        curve, ledger, _ = replay(bars[-count:], pred[part], margins=margins[part], fill_log=log)
        # Score on identical reference outcomes, independent of either ledger.
        error = abs(original - pred)
        row = dict(samples=int(np.isfinite(error).sum()), error=float(np.nansum(error)),
                   buys=ledger["entries"], wins=ledger["wins"], closed=ledger["closed"],
                   pnl=float(curve[-1]-LIMITS.initial), feedback=len(feedback), losses=int(losses.sum()))
        if not iteration:
            once = row
        settled = {p.bucket: p.net for p in reflection.completed(log)
                   if p.closed <= p.bucket + HORIZON + 15}
        if settled == feedback:
            return once, row
        feedback = settled
    raise ValueError("Non-causal replay did not converge")


def check_week(task):
    label, bars = task
    w, y = archive_inputs(bars)
    first = forecasts(w, y)
    previous, baseline = evaluate(bars, w, y, first, learn=False)
    corrected, recursive = evaluate(bars, w, y, first, learn=True)
    return label, dict(previous=previous, corrected=corrected, baseline=baseline, recursive=recursive)


def summarize(rows):
    result = {}
    for key in ("previous", "corrected", "baseline", "recursive"):
        data = [row[key] for row in rows.values()]
        totals = {name: sum(item[name] for item in data) for name in data[0]}
        totals["mae"] = totals.pop("error") / totals["samples"]
        result[key] = totals
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("storage"))
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    result = {}
    with get_context("spawn").Pool(args.jobs) as pool:
        for group, months in {**GROUPS, "holdout": (2, 5, 8, 11)}.items():
            rows = dict(pool.imap(check_week, weeks(args.root, months)))
            result[group] = dict(overall=summarize(rows), weeks=rows)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
