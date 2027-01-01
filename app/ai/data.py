"""Idempotent import of demo observations and a compact streaming price store."""
from __future__ import annotations

import gzip
import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

DAY = 86400
WEEK = 7 * DAY
STEP = 300
HORIZON = 3600
LOOKBACK = 48
MARKET = "KRW-XRP"
MARKETS = ("KRW-XRP", "KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-BCH", "KRW-ETC", "KRW-LINK", "KRW-AVAX")


def market_root(storage: Path, market: str) -> Path:
    if market not in MARKETS:
        raise ValueError("Unsupported KRW market")
    return storage / ("ai-" + market[4:].lower())


def connect(root: Path) -> sqlite3.Connection:
    root.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(root / "trader.sqlite3", timeout=10)
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS ticks(
          ts REAL PRIMARY KEY, price REAL NOT NULL, turnover REAL NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS imported(path TEXT PRIMARY KEY, size INTEGER, modified INTEGER);
        CREATE TABLE IF NOT EXISTS minute_history(
          ts INTEGER PRIMARY KEY, price REAL NOT NULL, turnover REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS imported_model(
          id INTEGER PRIMARY KEY CHECK(id=1), applied REAL NOT NULL, payload BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS models(
          cutoff INTEGER PRIMARY KEY, created REAL, report TEXT NOT NULL, weights TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS market_hours(
          ended INTEGER PRIMARY KEY, price REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS market_flow(
          ts REAL PRIMARY KEY, book REAL NOT NULL, flow REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS historical_touches(
          bucket INTEGER PRIMARY KEY, due REAL NOT NULL, mean REAL NOT NULL, count INTEGER NOT NULL, levels TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS model_reviews(
          reviewed INTEGER PRIMARY KEY, active INTEGER NOT NULL, candidate INTEGER,
          comparison TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS model_notifications(
          event TEXT PRIMARY KEY, body TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          retry REAL NOT NULL DEFAULT 0, sent REAL
        );
        CREATE TABLE IF NOT EXISTS model_trials(
          bucket INTEGER PRIMARY KEY, issued REAL NOT NULL, active INTEGER NOT NULL,
          candidate INTEGER NOT NULL, level INTEGER NOT NULL, up REAL NOT NULL,
          active_net REAL NOT NULL, candidate_net REAL NOT NULL,
          active_margin REAL NOT NULL, candidate_margin REAL NOT NULL, details TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS accuracy_days(
          day INTEGER PRIMARY KEY, price_n INTEGER, price_hits INTEGER, flat_hits INTEGER,
          direction_n INTEGER, direction_hits INTEGER
        );
        CREATE TABLE IF NOT EXISTS price_replays(
          cutoff INTEGER PRIMARY KEY, replay TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS direction_replays(
          cutoff INTEGER PRIMARY KEY, replay TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS direction_forecasts(
          bucket INTEGER PRIMARY KEY, issued REAL NOT NULL, due REAL NOT NULL,
          cutoff INTEGER NOT NULL, base REAL NOT NULL, probability REAL NOT NULL,
          observed REAL, actual REAL, settled INTEGER NOT NULL DEFAULT 0, samples INTEGER
        );
        CREATE INDEX IF NOT EXISTS direction_due ON direction_forecasts(due) WHERE settled=0;
        CREATE TABLE IF NOT EXISTS price_forecasts(
          bucket INTEGER PRIMARY KEY, issued REAL NOT NULL, due REAL NOT NULL,
          cutoff INTEGER NOT NULL, base REAL NOT NULL, estimate INTEGER NOT NULL,
          observed REAL, actual REAL, settled INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS forecast_due ON price_forecasts(due) WHERE settled=0;
        CREATE TABLE IF NOT EXISTS price_windows(
          bucket INTEGER PRIMARY KEY, result TEXT, attempts INTEGER NOT NULL DEFAULT 0,
          retry REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS price_details(
          bucket INTEGER PRIMARY KEY, details TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS price_volumes(
          bucket INTEGER PRIMARY KEY, correction REAL NOT NULL, covered REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS decision_log(
          bucket INTEGER PRIMARY KEY, ts REAL NOT NULL, cutoff INTEGER NOT NULL,
          price REAL NOT NULL, side TEXT NOT NULL, reason TEXT NOT NULL, prediction REAL,
          edge REAL NOT NULL, factor REAL NOT NULL, breakout INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS portfolio(id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS demo_settings(
          id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, config TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS trades(
          ts REAL PRIMARY KEY, side TEXT, price REAL, qty REAL, fee REAL, reason TEXT,
          equity REAL, pnl REAL, cutoff INTEGER, prediction REAL
        );
        CREATE TABLE IF NOT EXISTS equity(ts INTEGER PRIMARY KEY, value REAL NOT NULL);
    """)
    return db


def import_week(db, logs: Path, now: float) -> dict:
    archive = logs / "reset_archive" / "scalping"
    sources = sorted(archive.glob("market-observations.jsonl-*"))
    sources.append(logs / "scalping" / "market-observations.jsonl")
    result = {}
    for path in sources:
        if not path.is_file():
            continue
        stat = path.stat()
        key = str(path.resolve())
        if db.execute("SELECT size,modified FROM imported WHERE path=?", (key,)).fetchone() == (
            stat.st_size, stat.st_mtime_ns
        ):
            continue
        rows = []
        invalid = 0
        before = db.total_changes
        with db, (gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb")) as f:
            for line in f:
                try:
                    item = json.loads(line)
                    if (not isinstance(item, dict) or item.get("market") != MARKET or item.get("mode") != "demo"
                            or item.get("source") == "upbit_3d_bootstrap"):
                        continue
                    when = datetime.fromisoformat(item["recorded_at"])
                    if when.tzinfo is None:
                        raise ValueError("Missing timezone")
                    t = when.timestamp()
                    if not now - WEEK <= t <= now:
                        continue
                    price, value = float(item["trade_price"]), float(item["traded_value"])
                    if not (math.isfinite(price) and math.isfinite(value) and price > 0 and value >= 0):
                        raise ValueError("Invalid observation")
                except (TypeError, KeyError, ValueError, OverflowError):
                    invalid += 1
                    continue
                rows.append((t, price, value))
                if len(rows) >= 5000:
                    db.executemany("INSERT OR IGNORE INTO ticks VALUES(?,?,?)", rows)
                    rows.clear()
            db.executemany("INSERT OR IGNORE INTO ticks VALUES(?,?,?)", rows)
            result[path.name] = {"added": db.total_changes - before, "bad_rows": invalid}
            db.execute("INSERT OR REPLACE INTO imported VALUES(?,?,?)", (key, stat.st_size, stat.st_mtime_ns))
    return result


def observations(db, start: float, end: float) -> np.ndarray:
    # Historical closes inform training/features. Only live quotes can settle an issued prediction.
    cursor = db.execute("""SELECT ts,price,turnover FROM ticks WHERE ts>=? AND ts<?
                           UNION ALL SELECT ts,price,turnover FROM minute_history
                           WHERE ts>=? AND ts<? ORDER BY ts""", (start, end, start, end))
    return np.asarray(cursor.fetchall(), dtype=np.float64).reshape(-1, 3)


@dataclass(frozen=True)
class Window:
    ticks: np.ndarray
    boundaries: np.ndarray
    starts: np.ndarray
    features: np.ndarray
    valid: np.ndarray


def windows(ticks: np.ndarray, cutoff: int) -> Window:
    """A feature row at t uses only observations strictly before t."""
    if cutoff % STEP or not len(ticks):
        raise ValueError("No aligned input")
    ts = ticks[:, 0]
    if np.any(np.diff(ts) <= 0) or ts[-1] >= cutoff or not np.isfinite(ticks).all():
        raise ValueError("Unordered, future or invalid input")
    # Include only complete buckets, never fill empty ones with a prior close.
    boundaries = np.arange(int(ts[0] // STEP) * STEP, cutoff + 1, STEP)
    starts = np.searchsorted(ts, boundaries)
    n = len(boundaries)
    if n <= LOOKBACK:
        raise ValueError("Insufficient price history")
    bars = np.zeros((n - 1, 5))
    complete = np.zeros(n - 1, bool)
    for i, (left, right) in enumerate(zip(starts, starts[1:])):
        if right <= left:
            continue
        prices = ticks[left:right, 1]
        bars[i] = (prices[0], prices.max(), prices.min(), prices[-1], ticks[left:right, 2].sum())
        complete[i] = (ts[left] - boundaries[i] <= 60 and boundaries[i+1] - ts[right-1] <= 60
                       and np.max(np.diff(ts[left:right]), initial=0.) <= 60)
    features = np.zeros((n, 14))
    valid = np.zeros(n, bool)
    for i in range(LOOKBACK, n):
        if not complete[i-LOOKBACK:i].all():
            continue
        o, h, l, c, v = bars[i-LOOKBACK:i].T
        last = c[-1]
        ret = np.diff(np.log(c))
        r = np.log(last / o[[-1, -3, -12, -48]])
        lo, hi = l[-12:].min(), h[-12:].max()
        vol = ret[-12:].std()
        features[i] = [
            *r, vol, ret.std(), (hi-lo) / last, (last - lo) / max(hi-lo, 1e-8),
            last / h[-13:-1].max() - 1, last / l[-13:-1].min() - 1,
            np.log1p(v[-1]) - np.log1p(v[-12:].mean()),
            np.log1p(v[-3:].mean()) - np.log1p(v.mean()),
            r[1] / max(vol, .001), float((ret[-12:] > 0).mean()),
        ]
        valid[i] = True
    return Window(ticks, boundaries, starts, features, valid)
