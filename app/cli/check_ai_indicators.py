"""Paired walk-forward checks of local error estimates on archived XRP candles."""
from __future__ import annotations

import argparse
import json
from multiprocessing import get_context
from pathlib import Path

import numpy as np

from app.ai.data import STEP
from app.ai.indicators import calibrate_errors
from app.ai.model import calibrate, entry_margins, walk_forward
from app.ai.price import PriceStudy
from app.cli.check_price_forecasts import archive_inputs, weeks
from app.cli.validate_ai_profit import LIMITS, SPAN, STRESS, replay

GROUPS = {"original": (3, 6, 9, 12), "additional": (1, 4, 7, 10)}


def check_week(task):
    label, bars = task
    w, y = archive_inputs(bars)
    price = PriceStudy(w)
    raw, _ = walk_forward(w, y, price=price)
    predicted, _, _ = calibrate(w, y, raw, LIMITS, STRESS)
    fixed, _ = entry_margins(w.boundaries, y, predicted, LIMITS, w.boundaries[-1])
    adjusted, reviews = calibrate_errors(price, predicted, y, fixed)
    for item in reviews.values():
        item.pop("fit", None)
    # Each non-contiguous week starts from the same capital and no open orders.
    count = SPAN // STEP
    part = slice(-count-1, -1)
    if not np.array_equal(w.boundaries[part], bars[-count:, 0]):
        raise ValueError("Incomplete test period")
    for name, margin in (("fixed", fixed), ("applied", adjusted)):
        curve, ledger, _ = replay(bars[-count:], predicted[part], margins=margin[part])
        reviews[name] = dict(buys=ledger["entries"], closed=ledger["closed"], wins=ledger["wins"],
                             net=float(curve[-1]/LIMITS.initial - 1))
    return label, reviews


def summarize(rows, key):
    items = [r[key] for r in rows.values() if r[key]["samples"]]
    total = sum(r["samples"] for r in items)
    if not total:
        raise ValueError("No matched forecasts")

    def mean(field):
        return sum(r["samples"] * r[field] for r in items) / total

    base, applied = mean("fixed_loss"), mean("applied_loss")
    summary = dict(samples=total, fixed_loss=base, applied_loss=applied,
                   improvement=1 - applied/base if base else None,
                   weeks_better=sum(r["applied_loss"] < r["fixed_loss"] for r in items))
    if key == "band":
        summary.update(coverage=mean("coverage"), fixed_coverage=mean("fixed_coverage"))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("storage"))
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    result = {}
    with get_context("spawn").Pool(args.jobs) as pool:
        for group, months in GROUPS.items():
            rows = dict(pool.imap(check_week, weeks(args.root, months)))
            result[group] = dict(entry=summarize(rows, "entry"), band=summarize(rows, "band"), weeks=rows)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
