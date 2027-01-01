"""Optional public-data warm start. Never write to live forecast or execution records."""
import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import time

import httpx

from app.ai.data import HORIZON, STEP, WEEK, connect, market_root
from app.ai.target_windows import WINDOW, prints


def seed(db, client, market, cutoff, hours):
    end = cutoff-HORIZON-WINDOW
    rows = db.execute("""SELECT CAST(ts/300 AS INTEGER)*300 AS bucket, min(ts) FROM ticks
                        WHERE ts>=? AND ts<=? GROUP BY 1 ORDER BY 1 DESC""",
                      (end-hours*HORIZON, end)).fetchall()
    skip = {r[0] for r in db.execute("SELECT bucket FROM price_windows UNION SELECT bucket FROM historical_touches")}
    added = trades = 0
    for bucket, issued in rows:
        if bucket in skip or issued-bucket > 15:
            continue
        due = issued+HORIZON
        for delay in (30, 60, 0):
            try:
                values = [v for _, v in prints(client, market, due)]
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 429 or not delay:
                    raise
                time.sleep(max(delay, int(exc.response.headers.get("Retry-After", 0))))
        if values:
            with db:
                db.execute("INSERT OR IGNORE INTO historical_touches VALUES(?,?,?,?,?)",
                           (bucket, due, math.fsum(values)/len(values), len(values),
                            json.dumps(sorted(set(values)), separators=(",", ":"))))
            added += 1
            trades += len(values)
    return dict(market=market, windows=added, trades=trades)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("storage"))
    parser.add_argument("--market", nargs="+", required=True)
    parser.add_argument("--hours", type=int, default=30, choices=range(1, 161))
    parser.add_argument("--cutoff", type=int, default=int(time.time()//STEP)*STEP)
    args = parser.parse_args()
    if args.cutoff > time.time() or time.time()-args.cutoff+args.hours*HORIZON+WINDOW > WEEK:
        parser.error("Requested trades are outside the public history window")
    # Historical fetches have lower priority than the running grading service.
    with httpx.Client(base_url="https://api.upbit.com", timeout=8,
                      event_hooks={"request": [lambda _: time.sleep(.4)]}) as client:
        for market in args.market:
            with closing(connect(market_root(args.root, market))) as db:
                print(seed(db, client, market, args.cutoff, args.hours), flush=True)


if __name__ == "__main__":
    main()
