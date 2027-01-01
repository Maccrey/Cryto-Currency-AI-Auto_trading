"""Paired, chronological checks of the KRW quote rule and the four-hour direction readout."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import json
import math
from multiprocessing import get_context
from pathlib import Path
import sqlite3

import httpx
import numpy as np

from app.ai.data import HORIZON, WEEK, market_root, observations, windows
from app.ai.forecasts import paired_scores
from app.ai.model import outcomes, settled_returns, walk_forward
from app.ai.policy import Limits
from app.ai.price import PriceStudy
from app.ai.price_levels import evaluate, submit
from app.ai.target_windows import prints
from app.cli.check_price_forecasts import archive_inputs
from app.cli.validate_ai_profit import BARS, KST, datasets


def measure(w, y, db=None, *, since=None):
    p = PriceStudy(w, db, with_direction=True)
    walk_forward(w, y, price=p)
    rules, levels = evaluate(w.boundaries, p.base, p.actual, p.observed, p.forecasts, p.extra, traded=p.traded)
    rows = p.direction.replay(w.boundaries[-1])
    if since is not None:
        # Freeze the chronological outputs before any exchange lookup.
        eligible = ((w.boundaries >= since) & (p.observed < w.boundaries[-1]) & np.isfinite(p.forecasts))
        levels = []
        for i in np.flatnonzero(eligible):
            raw = p.base[i]*math.exp(p.forecasts[i])
            estimate = int(submit(raw, p.extra[i], int(rules[i])))
            levels.append((p.direction.issued[i]+HORIZON, p.base[i], estimate))
        rows = [row for row in rows if row[0] >= since]
    up = sum(actual > base for _, base, _, actual, _ in rows)
    flat = sum(actual == base for _, base, _, actual, _ in rows)
    hits = sum(actual != base and ((prob >= .5) == (actual > base)) for _, base, prob, actual, _ in rows)
    return dict(price=levels, direction=dict(scored=len(rows), hits=hits, up=up, down=len(rows)-up-flat,
                                              flat=flat, calls_up=sum(p >= .5 for _, _, p, _, _ in rows)))


def check(task):
    name, bars = task
    return name, measure(*archive_inputs(bars))


def blocks(root):
    data, _ = datasets(root / "backtests")
    for year in range(2022, 2027):
        for month in range(1, 13):
            end = int(datetime(year, month, 8, tzinfo=KST).timestamp())
            i = data[:, 0].searchsorted(end)
            yield f"{year}-{month:02}", data[i-BARS:i]


def recent(root, market, cutoff, *, public_since=None):
    uri = (market_root(root, market) / "trader.sqlite3").resolve().as_uri()
    with closing(sqlite3.connect(uri+"?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT cutoff,report FROM models WHERE cutoff<=? ORDER BY cutoff DESC LIMIT 1",
                         (cutoff or 2**62,)).fetchone()
        if not row:
            raise ValueError("No saved window for this cutoff")
        t = cutoff or row[0]
        limits = Limits(**json.loads(row[1])["limits"])
        w = windows(observations(db, t-WEEK, t), t)
        y, _ = outcomes(w, limits, settled_returns(db, t))
        result = measure(w, y, db, since=public_since)
    if public_since is not None:
        observations_count = 0
        paired = []
        with httpx.Client(base_url="https://api.upbit.com", timeout=8) as client:
            for due, base, estimate in result["price"]:
                trades = prints(client, market, due)
                if trades:
                    quotes = [v for _, v in trades]
                    paired.append((base, estimate, math.fsum(quotes)/len(quotes),
                                   estimate in quotes, base in quotes))
                    observations_count += len(quotes)
        result["price"] = dict(**paired_scores(paired), trades=observations_count,
                               missing=len(result["price"])-len(paired))
        result["public_since"] = public_since
    return dict(market=market, cutoff=t, **result)


def aggregate(rows):
    data = [v["price"] for v in rows.values()]
    samples = sum(p["samples"] for p in data)
    total = dict(samples=samples, adjusted=sum(p["adjusted"] for p in data))
    for name in ("flat", "previous", "nearest", "selected"):
        total[name] = dict(hits=sum(p[name]["hits"] for p in data), same=sum(p[name]["same"] for p in data),
                           mae=sum(p[name]["mae"]*p["samples"] for p in data)/samples)
    directions = [v["direction"] for v in rows.values()]
    return dict(price=total, direction={key: sum(d[key] for d in directions) for key in directions[0]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("storage"))
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--market")
    parser.add_argument("--cutoff", type=int)
    parser.add_argument("--public-since", type=int,
                        help="Check issues since this Unix time against Upbit public trades (network)")
    args = parser.parse_args()
    if args.public_since is not None and not (args.market and args.cutoff and
                                               args.cutoff-WEEK <= args.public_since < args.cutoff):
        parser.error("--public-since requires --market and --cutoff and must be within the study week")
    if args.market:
        result = recent(args.root, args.market, args.cutoff, public_since=args.public_since)
    else:
        with get_context("spawn").Pool(args.jobs) as pool:
            rows = dict(pool.imap(check, blocks(args.root)))
        result = dict(overall=aggregate(rows), weeks=rows)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
