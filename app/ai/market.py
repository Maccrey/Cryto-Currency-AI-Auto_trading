"""Bounded chart cache. Trading volume is supplied by the exchange in base units."""
from __future__ import annotations

from datetime import UTC, datetime
import json
import math
from pathlib import Path
import threading
import time

import httpx

from app.ai.data import MARKET, WEEK
from app.ai.price import record_volume

INTERVALS = {"15m": "minutes/15", "30m": "minutes/30", "1h": "minutes/60",
             "4h": "minutes/240", "1d": "days"}


def parse_bars(rows, now, market=MARKET):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 120:
        raise ValueError("Empty or invalid candles")
    candles = []
    for row in reversed(rows):
        ts = int(datetime.fromisoformat(row["candle_date_time_utc"]).replace(tzinfo=UTC).timestamp())
        o, h, l, c, volume = (float(row[key]) for key in (
            "opening_price", "high_price", "low_price", "trade_price", "candle_acc_trade_volume"))
        if (row["market"] != market or ts > now or (candles and ts <= candles[-1][0])
                or not all(map(math.isfinite, (o, h, l, c, volume)))
                or not 0 < l <= min(o, c) <= max(o, c) <= h or volume < 0):
            raise ValueError("Invalid candle")
        candles.append([ts, o, h, l, c, volume])
    return candles


class CandleCache:
    def __init__(self, root: Path, base_url: str, transport=None, *, market=MARKET):
        self.market = market
        self.root = root
        self.client = httpx.Client(base_url=base_url, timeout=5, transport=transport)
        self.lock = threading.Lock()
        self.memo = {}
        self.last_try = {}

    def close(self):
        with self.lock:
            self.client.close()

    def get(self, interval):
        route = INTERVALS[interval]
        with self.lock:
            now = time.time()
            dest = self.root / f"chart-{interval}.json"
            if interval not in self.memo:
                try:
                    cached = json.loads(dest.read_text())
                    if (cached.get("market", MARKET) == self.market and cached["interval"] == interval
                            and cached["bars"] and 0 < cached["at"] <= now):
                        self.memo[interval] = cached
                except (OSError, KeyError, TypeError, ValueError):
                    pass
            cached = self.memo.get(interval)
            if cached and now - cached["at"] < 15:
                return dict(**cached, stale=False)
            if now - self.last_try.get(interval, 0) > 10:
                self.last_try[interval] = now
                try:
                    candle_slot()
                    res = self.client.get("/v1/candles/" + route, params={"market": self.market, "count": 100})
                    res.raise_for_status()
                    at = time.time()
                    bars = parse_bars(res.json(), at, self.market)
                    cached = self.memo[interval] = dict(market=self.market, interval=interval, bars=bars, at=at)
                    tmp = dest.with_suffix(".tmp")
                    tmp.write_text(json.dumps(cached, allow_nan=False))
                    tmp.replace(dest)
                    return dict(**cached, stale=False)
                except (httpx.HTTPError, ValueError, TypeError, KeyError, OSError):
                    pass
            return dict(**(cached or dict(interval=interval, bars=[], at=0)), stale=True)


_candles_lock = threading.Lock()
_next_candle = 0.


def candle_slot():
    """Share a request budget between chart refreshes and new-market downloads."""
    global _next_candle
    with _candles_lock:
        time.sleep(max(0., _next_candle - time.monotonic()))
        _next_candle = time.monotonic() + .15


def seed_history(db, client, market, cutoff, stop):
    """Backfill only before the first local tick. A minute close becomes knowable at its end."""
    start = cutoff - WEEK
    first = db.execute("SELECT min(ts) FROM ticks WHERE ts>=?", (start,)).fetchone()[0]
    end = int(min(cutoff, first if first is not None else cutoff) // 60) * 60
    if first is not None and first == end:
        end -= 60
    oldest = db.execute("SELECT min(ts) FROM minute_history WHERE ts>=?", (start,)).fetchone()[0]
    if oldest is not None:
        end = min(end, oldest - 60)
    while end >= start and not stop.is_set():
        candle_slot()
        response = client.get("/v1/candles/minutes/1", params={
            "market": market, "count": 200, "to": datetime.fromtimestamp(end, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
        response.raise_for_status()
        rows = response.json()
        if not rows:
            break
        batch = []
        for row in rows:
            ts = int(datetime.fromisoformat(row["candle_date_time_utc"]).replace(tzinfo=UTC).timestamp()) + 60
            price, turnover = float(row["trade_price"]), float(row["candle_acc_trade_price"])
            if (row["market"] != market or ts % 60 or ts > end or price <= 0 or turnover < 0
                    or not math.isfinite(price) or not math.isfinite(turnover)):
                raise ValueError("Invalid minute history")
            if ts >= start:
                volume = row.get("candle_acc_trade_volume")
                batch.append((ts, price, turnover, float(volume) if volume is not None else None))
        if not batch:
            break
        with db:
            for ts, price, amount, volume in batch:
                if db.execute("INSERT OR IGNORE INTO minute_history VALUES(?,?,?)", (ts, price, amount)).rowcount:
                    record_volume(db, ts, volume, amount, price)
        end = min(row[0] for row in batch) - 60
