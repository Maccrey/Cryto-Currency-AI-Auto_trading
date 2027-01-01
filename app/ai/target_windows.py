"""Complete, half-open five-minute windows for directional means and exact trades."""
from __future__ import annotations

from datetime import UTC, datetime
import json
import math
import time
from threading import Lock

import httpx
import numpy as np

from app.ai.data import STEP, WEEK

# The same deadline and boundaries apply to replay, training and newly issued calls.
WINDOW = STEP
PAGE = 500
_requests = Lock()
_next_request = 0.


def sample_windows(ts, prices, starts, cutoff):
    """Return the mean and the data availability time only for complete windows."""
    ends = starts + WINDOW
    left, right = np.searchsorted(ts, starts), np.searchsorted(ts, ends)
    count = right-left
    valid = (ends <= cutoff) & (count > 0)
    prefix = np.r_[0., np.cumsum(prices, dtype=np.float64)]
    mean = np.full(len(starts), np.nan)
    mean[valid] = (prefix[right[valid]]-prefix[left[valid]])/count[valid]
    # All quotes used here strictly precede the exclusive end of the window.
    observed = np.where(valid, np.nextafter(ends, -np.inf), np.nan)
    return mean, observed, left, right


def _page(client, params):
    global _next_request
    # The public trade group is shared across the configured markets.
    with _requests:
        time.sleep(max(0., _next_request-time.monotonic()))
        _next_request = time.monotonic()+.16
    response = client.get("/v1/trades/ticks", params=params)
    response.raise_for_status()
    return response.json()


def prints(client, market, due, *, now=None, stop=None):
    """Page backwards by cursor. Never infer a trade from an OHLC range."""
    end = due + WINDOW
    now = time.time() if now is None else now
    if now < end:
        raise ValueError("Incomplete trading window")
    today = int(now//86400)
    result = {}
    for day in range(int(due//86400), math.ceil(end/86400)):
        offset = today-day
        if not 0 <= offset <= 7:
            raise ValueError("Trade history unavailable")
        params = dict(market=market, count=PAGE)
        if offset:
            params["days_ago"] = offset
        if math.ceil(end) < (day+1)*86400:
            params["to"] = datetime.fromtimestamp(math.ceil(end), UTC).strftime("%H%M%S")
        for _ in range(80):
            if stop is not None and stop.is_set():
                raise ValueError("Stopping")
            rows = _page(client, params)
            if not isinstance(rows, list):
                raise ValueError("Malformed public trades")
            earliest = end
            for row in rows:
                ts = int(row["timestamp"])/1000
                price = float(row["trade_price"])
                if row["market"] != market or not math.isfinite(price) or price <= 0:
                    raise ValueError("Invalid public trade")
                earliest = min(ts, earliest)
                if due <= ts < end:
                    result[str(row["sequential_id"])] = (ts, price)
            if len(rows) < PAGE or earliest < due:
                break
            cursor = str(rows[-1]["sequential_id"])
            if params.get("cursor") == cursor:
                raise ValueError("Trade cursor stalled")
            params["cursor"] = cursor
        else:
            raise ValueError("Partial trade history")
    return sorted(result.values())


def ready(db, now):
    return db.execute("""SELECT f.bucket,f.due,f.estimate,f.base,w.attempts FROM price_windows w
                         JOIN price_forecasts f USING(bucket)
                         WHERE f.settled=0 AND f.due<=? AND w.retry<=?
                         ORDER BY f.due LIMIT 1""", (now-WINDOW, now)).fetchone()


def fetch(base_url, market, job, stop):
    with httpx.Client(base_url=base_url, timeout=5) as client:
        return prints(client, market, job[1], stop=stop)


def complete(db, job, rows, now):
    """Commit one immutable grade. Partial HTTP responses are never misses."""
    bucket, due, estimate, base, attempts = job
    if now < due+WINDOW:
        raise ValueError("Scoring before window close")
    if rows is None and attempts < 3 and now-due < WEEK:
        db.execute("UPDATE price_windows SET retry=?,attempts=attempts+1 WHERE bucket=? AND result IS NULL",
                   (now+15*2**attempts, bucket))
        return False
    if rows:
        rows = [(ts, price) for ts, price in rows if due <= ts < due + WINDOW]
    levels = sorted({price for _, price in rows or []})
    mean = math.fsum(price for _, price in rows)/len(rows) if rows else None
    result = dict(trades=len(rows or []), levels=levels, hit=estimate in levels, flat_hit=base in levels,
                  first_hit=next((ts for ts, price in rows or [] if price == estimate), None),
                  low=levels[0] if levels else None, high=levels[-1] if levels else None)
    changed = db.execute("""UPDATE price_forecasts SET observed=?,actual=?,settled=1
                           WHERE bucket=? AND settled=0""", (now if rows else None, mean, bucket)).rowcount
    if changed:
        db.execute("UPDATE price_windows SET result=? WHERE bucket=?",
                   (json.dumps(result, allow_nan=False, separators=(",", ":")), bucket))
    return bool(changed)
