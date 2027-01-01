"""Causal, public market features. No credentials, account access or order routes."""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import math
from pathlib import Path
import sqlite3
import time

import httpx
import numpy as np

from app.ai.data import DAY, HORIZON, STEP, market_root, observations
from app.ai.target_windows import _page
from app.ai.readouts import regime

PEERS = ("KRW-BTC", "KRW-ETH", "KRW-XRP")
HISTORY = 180 * DAY
COLUMNS = ("hour_return", "four_hour_bias", "btc_move", "eth_move", "xrp_move",
           "btc_correlated", "eth_correlated", "xrp_correlated", "book", "flow")
SIZE = len(COLUMNS)


def collect_flow(base_url, market):
    """Five levels on each side and signed volume of up to 100 recent prints."""
    with httpx.Client(base_url=base_url, timeout=4.) as client:
        response = client.get("/v1/orderbook", params={"markets": market, "count": 5})
        response.raise_for_status()
        book = response.json()[0]
        trades = _page(client, dict(market=market, count=100))
    return flow_values(book, trades, market, time.time())


def flow_values(book, trades, market, now):
    if book["market"] != market or not -5 <= now-float(book["timestamp"])/1000 <= 60:
        raise ValueError("Stale order book")
    bid = ask = buys = sells = 0.
    for unit in book["orderbook_units"][:5]:
        b, a = float(unit["bid_size"]), float(unit["ask_size"])
        if not (0 <= b < math.inf and 0 <= a < math.inf):
            raise ValueError("Invalid order sizes")
        bid += b
        ask += a
    seen = set()
    for trade in trades:
        if trade["market"] != market or trade["ask_bid"] not in ("BID", "ASK"):
            raise ValueError("Invalid trade")
        if not now-STEP <= float(trade["timestamp"])/1000 <= now or trade["sequential_id"] in seen:
            continue
        seen.add(trade["sequential_id"])
        size = float(trade["trade_volume"])
        if not 0 < size < math.inf:
            raise ValueError("Invalid trade volume")
        if trade["ask_bid"] == "BID":
            buys += size
        else:
            sells += size
    if not (0 < bid+ask < math.inf and 0 < buys+sells < math.inf):
        raise ValueError("Incomplete order flow")
    return now, (bid-ask)/(bid+ask), (buys-sells)/(buys+sells)


def history(db, client, market, cutoff, stop):
    """Cache only closed hourly prices. Resume both catch-up and partial backfills."""
    from app.ai.market import candle_slot

    end = int(cutoff//HORIZON)*HORIZON
    start = end-HISTORY
    oldest, latest = db.execute("SELECT min(ended),max(ended) FROM market_hours").fetchone()
    ranges = [(max(start, latest or start), end)]
    if oldest and oldest > start+HORIZON:
        ranges.append((start, oldest-HORIZON))
    for lower, top in ranges:
        while top > lower and not stop.is_set():
            candle_slot()
            response = client.get("/v1/candles/minutes/60", params=dict(
                market=market, count=min(200, (top-lower)//HORIZON),
                to=datetime.fromtimestamp(top, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")))
            response.raise_for_status()
            rows = response.json()
            if not rows:
                break
            batch = []
            for row in rows:
                ended = int(datetime.fromisoformat(row["candle_date_time_utc"]).replace(tzinfo=UTC).timestamp())+HORIZON
                price = float(row["trade_price"])
                if row["market"] != market or not 0 < price < math.inf or ended > top or ended % HORIZON:
                    raise ValueError("Invalid historical candle")
                if ended > lower:
                    batch.append((ended, price))
            if not batch:
                break
            with db:
                db.executemany("INSERT OR IGNORE INTO market_hours VALUES(?,?)", batch)
            top = min(v[0] for v in batch)-HORIZON


def priors(rows, times, states):
    """Match older 4h regimes. Include an outcome only once its endpoint has closed."""
    out = np.zeros((len(times), 2))
    if len(rows) < 100:
        return out
    ts, prices = np.asarray(rows, float).T
    origin = np.arange(4, len(ts)-4)
    past = regime(np.log(prices[origin]/prices[origin-4]))
    for state in (-1, 0, 1):
        idx = origin[(past == state) & (ts[origin+4]-ts[origin-4] == 8*HORIZON)]
        take = states == state
        right = np.searchsorted(ts[idx+4], times[take], side="right")
        left = np.searchsorted(ts[idx+4], times[take]-HISTORY)
        for k, target in enumerate((np.log(prices[idx+1]/prices[idx]), np.sign(prices[idx+4]-prices[idx]))):
            sums = np.r_[0., target.cumsum()]
            out[take, k] = (sums[right]-sums[left])/(right-left+48)
    return out


def _closes(ticks, boundaries):
    idx = np.searchsorted(ticks[:, 0], boundaries)-1
    out = np.full(len(boundaries), np.nan)
    if len(ticks):
        valid = (idx >= 0) & (ticks[idx, 0] >= boundaries-60)
        out[valid] = ticks[idx[valid], 1]
    return out


def market_inputs(db, w, market=None):
    """Align earlier closes by timestamp. Missing markets and stale flow contribute zero."""
    times = w.boundaries
    ctx = np.zeros((len(times), SIZE))
    if db is None:
        return ctx
    tables = {v[0] for v in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "market_hours" in tables:
        rows = db.execute("SELECT ended,price FROM market_hours WHERE ended<=? ORDER BY ended",
                          (int(times[-1]),)).fetchall()
        ctx[:, :2] = priors(rows, times, regime(w.features[:, 3]))
    if "market_flow" in tables:
        flow = db.execute("SELECT ts,book,flow FROM market_flow WHERE ts>=? AND ts<? ORDER BY ts",
                          (int(times[0])-STEP, int(times[-1]))).fetchall()
        if flow:
            arr = np.asarray(flow)
            # Mean of all available snapshots during the last closed five-minute bar.
            left, right = np.searchsorted(arr[:, 0], times-STEP), np.searchsorted(arr[:, 0], times)
            sums = np.vstack((np.zeros(2), np.cumsum(arr[:, 1:], axis=0)))
            ctx[:, -2:] = (sums[right]-sums[left])/np.maximum(1, right-left)[:, None]
    if not market:
        return ctx
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if not path or len(times) < 13:
        return ctx
    root = Path(path).parent.parent
    own = _closes(w.ticks, times)
    for j, other in enumerate(PEERS):
        peer = market_root(root, other)/"trader.sqlite3"
        if other == market or not peer.is_file():
            continue
        try:
            with closing(sqlite3.connect(peer.resolve().as_uri()+"?mode=ro", uri=True, timeout=.3)) as source:
                prior = observations(source, int(times[0])-60, int(times[-1]))
        except sqlite3.Error:
            continue
        prices = _closes(prior, times)
        a, b = (np.lib.stride_tricks.sliding_window_view(np.diff(np.log(v)), 12)
                for v in (own, prices))
        valid = np.isfinite(a).all(axis=1) & np.isfinite(b).all(axis=1)
        a, b = a[valid], b[valid]
        moves = b.sum(axis=1)
        a, b = a-a.mean(axis=1, keepdims=True), b-b.mean(axis=1, keepdims=True)
        corr = (a*b).sum(axis=1)/np.maximum(1e-12, np.linalg.norm(a, axis=1)*np.linalg.norm(b, axis=1))
        idx = np.flatnonzero(valid)+12
        ctx[idx, 2+j], ctx[idx, 5+j] = moves, moves*corr
    return ctx
