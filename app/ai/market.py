"""Bounded chart cache. XRP trading volume is supplied by the exchange in base units."""
from __future__ import annotations

from datetime import UTC, datetime
import json
import math
from pathlib import Path
import threading
import time

import httpx

from app.ai.data import MARKET

INTERVALS = {"15m": "minutes/15", "30m": "minutes/30", "1h": "minutes/60",
             "4h": "minutes/240", "1d": "days"}


def parse_bars(rows, now):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 120:
        raise ValueError("Empty or invalid candles")
    candles = []
    for row in reversed(rows):
        ts = int(datetime.fromisoformat(row["candle_date_time_utc"]).replace(tzinfo=UTC).timestamp())
        o, h, l, c, volume = (float(row[key]) for key in (
            "opening_price", "high_price", "low_price", "trade_price", "candle_acc_trade_volume"))
        if (row["market"] != MARKET or ts > now or (candles and ts <= candles[-1][0])
                or not all(map(math.isfinite, (o, h, l, c, volume)))
                or not 0 < l <= min(o, c) <= max(o, c) <= h or volume < 0):
            raise ValueError("Invalid candle")
        candles.append([ts, o, h, l, c, volume])
    return candles


class CandleCache:
    def __init__(self, root: Path, base_url: str, transport=None):
        self.root = root
        self.client = httpx.Client(base_url=base_url, timeout=5, transport=transport)
        self.lock = threading.Lock()
        self.memo = {}
        self.last_try = {}

    def close(self):
        self.client.close()

    def get(self, interval):
        route = INTERVALS[interval]
        with self.lock:
            now = time.time()
            dest = self.root / f"chart-{interval}.json"
            if interval not in self.memo:
                try:
                    cached = json.loads(dest.read_text())
                    if cached["interval"] == interval and cached["bars"] and 0 < cached["at"] <= now:
                        self.memo[interval] = cached
                except (OSError, KeyError, TypeError, ValueError):
                    pass
            cached = self.memo.get(interval)
            if cached and now - cached["at"] < 15:
                return dict(**cached, stale=False)
            if now - self.last_try.get(interval, 0) > 10:
                self.last_try[interval] = now
                try:
                    res = self.client.get("/v1/candles/" + route, params={"market": MARKET, "count": 100})
                    res.raise_for_status()
                    at = time.time()
                    bars = parse_bars(res.json(), at)
                    cached = self.memo[interval] = dict(interval=interval, bars=bars, at=at)
                    tmp = dest.with_suffix(".tmp")
                    tmp.write_text(json.dumps(cached, allow_nan=False))
                    tmp.replace(dest)
                    return dict(**cached, stale=False)
                except (httpx.HTTPError, ValueError, TypeError, KeyError, OSError):
                    pass
            return dict(**(cached or dict(interval=interval, bars=[], at=0)), stale=True)
