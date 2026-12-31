"""Read-only price forecast comparison. No server, orders or training writes."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sqlite3

import numpy as np

from app.ai.data import MARKET, STEP, WEEK, market_root, observations, windows
from app.ai.model import calibrate, outcomes, settled_returns, walk_forward
from app.ai.price import PriceStudy
from app.ai.policy import Limits
from app.cli.validate_ai_profit import BARS, KST, datasets, training_data


def compare(base, actual, predicted):
    absolute = np.abs(predicted - actual)
    rounded = np.floor(predicted + .5)
    return dict(count=len(base), mae=float(absolute.mean()),
                rounded_mae=float(np.abs(rounded - np.floor(actual + .5)).mean()),
                exact=int(np.sum(rounded == np.floor(actual + .5))),
                same=int(np.sum(rounded == np.floor(base + .5))), up=int(np.sum(rounded > np.floor(base + .5))),
                direction=float(np.mean(np.sign(predicted - base) == np.sign(actual - base))))


def measurements(w, y, limits, db=None):
    price = PriceStudy(w, db)
    raw, _ = walk_forward(w, y, price=price)
    old, _, _ = calibrate(w, y, raw, limits, replace(limits, slippage=limits.slippage*2))
    use = np.isfinite(price.actual) & np.isfinite(price.forecasts) & np.isfinite(old)
    if not use.any():
        raise ValueError("No paired predictions")
    base, actual = price.base[use], price.actual[use]
    prior = base * (1 + old[use]) / limits.factor
    direct = base * np.exp(price.forecasts[use])
    return np.column_stack((base, actual, prior, direct))


def report(values):
    base, actual, old, new = values.T
    return {name: compare(base, actual, pred) for name, pred in
            (("unchanged", base), ("implied", old), ("direct", new))}


def weeks(root, months):
    bars, _ = datasets(root / "backtests")
    for year in range(2022, 2027):
        for month in months:
            cutoff = int(datetime(year, month, 15, tzinfo=KST).timestamp())
            i = np.searchsorted(bars[:, 0], cutoff)
            yield f"{year}-{month:02}", bars[i-BARS:i]


def archive_inputs(bars):
    w, y = training_data(bars)
    # Archives have only turnover per candle. Approximate base volume
    # with turnover / typical price. Leave OHLC and total turnover intact.
    ticks = w.ticks.reshape(-1, 5, 3)
    prices = ticks[:, 1:4, 1]
    ticks[:, 1:4, 2] = ticks[:, :1, 2] * prices / prices.sum(axis=1, keepdims=True)
    ticks[:, 0, 2] = 0
    return w, y


def archive(root):
    blocks = {key: measurements(*archive_inputs(bars), Limits()) for key, bars in weeks(root, (3, 6, 9, 12))}
    return dict(weeks={k: report(v) for k, v in blocks.items()}, overall=report(np.vstack(list(blocks.values()))))


def recent(root, market, cutoff):
    path = (market_root(root, market) / "trader.sqlite3").resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT cutoff,report FROM models WHERE cutoff<=? ORDER BY cutoff DESC LIMIT 1",
                         (cutoff or 2**62,)).fetchone()
        if not row:
            raise ValueError("No saved training window")
        limits = Limits(**json.loads(row[1])["limits"])
        end = cutoff or row[0]
        if end % STEP:
            raise ValueError("Use a five-minute boundary")
        w = windows(observations(db, end-WEEK, end), end)
        y, _ = outcomes(w, limits, settled_returns(db, end))
        has_volume = db.execute("SELECT 1 FROM sqlite_master WHERE name='price_volumes'").fetchone()
        return dict(market=market, cutoff=end, **report(measurements(w, y, limits, db if has_volume else None)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("storage"))
    parser.add_argument("--market", default=MARKET)
    parser.add_argument("--cutoff", type=int)
    parser.add_argument("--archive", action="store_true")
    args = parser.parse_args()
    result = archive(args.root) if args.archive else recent(args.root, args.market, args.cutoff)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
