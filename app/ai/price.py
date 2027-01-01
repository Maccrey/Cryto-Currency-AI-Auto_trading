"""Direct one-hour price readout on the trading network's shared hidden layer."""
from __future__ import annotations

import json
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from app.ai import direction, price_levels
from app.ai.data import HORIZON, LOOKBACK, STEP
from app.ai.forecasts import GRACE, ISSUE_GRACE
from app.ai.indicators import indicators
from app.ai.target_windows import sample_windows


PRICE_FEATURES = ("gap", "upper_wick", "lower_wick", "return_30m", "acceleration_15m",
                  "relative_volume_5m", "relative_volume_15m", "volume_pressure_1h",
                  "volume_return_15m", "vwap_1h", "vwap_5m")
HEAD_SHAPE = (3, 16 + len(PRICE_FEATURES) + 1)


def volume_share(w, db):
    """Fraction of observed turnover with an exchange-provided quantity."""
    amount = w.ticks[:, 2].sum()
    if not amount:
        return None
    covered, = db.execute("SELECT total(covered) FROM price_volumes WHERE bucket>=? AND bucket<?",
                          (int(w.boundaries[0]), int(w.boundaries[-1]))).fetchone()
    return min(1., float(covered / amount))


def record_volume(db, ts, quantity, amount, price):
    if quantity is None or not np.isfinite(quantity) or quantity <= 0 or amount <= 0:
        return
    db.execute("""INSERT INTO price_volumes VALUES(?,?,?)
                  ON CONFLICT(bucket) DO UPDATE SET correction=correction+excluded.correction,
                  covered=covered+excluded.covered""",
               (int(ts//STEP)*STEP, quantity - amount / price, amount))


def candles(w, db=None):
    """OHLC, turnover and base quantity on exactly the same grid as the network."""
    _, p, amount = w.ticks.T
    bars = np.zeros((len(w.starts)-1, 6))
    occupied = np.diff(w.starts) > 0
    starts = w.starts[:-1][occupied]
    bars[occupied] = np.column_stack((
        p[starts], np.maximum.reduceat(p, starts), np.minimum.reduceat(p, starts),
        p[w.starts[1:][occupied] - 1], np.add.reduceat(amount, starts),
        np.add.reduceat(amount / p, starts)))
    # Historical observations contain only KRW turnover. For newly recorded
    # volume replace the corresponding approximation, including partial bars.
    if db is not None:
        corrections = db.execute("SELECT bucket,correction FROM price_volumes WHERE bucket>=? AND bucket<?",
                                 (int(w.boundaries[0]), int(w.boundaries[-1])))
        for bucket, correction in corrections:
            i = (bucket - w.boundaries[0]) // STEP
            bars[i, 5] = max(0., bars[i, 5] + correction)
    return bars


def inputs(history, spot):
    """History ends before the decision. The only contemporaneous input is the issuing quote."""
    o, h, l, c, v, q = np.moveaxis(history, -1, 0)
    close = c[..., -1]
    r3 = np.log(close / o[..., -3])
    r6 = np.log(close / o[..., -6])
    total = q[..., -12:].sum(-1)
    last = q[..., -1]

    def vwap(amount, quantity):
        return np.divide(amount, quantity, out=np.array(close, dtype=float), where=(quantity > 0) & (amount > 0))

    vw12 = vwap(v[..., -12:].sum(-1), total)
    vw1 = vwap(v[..., -1], last)
    rel = np.log((q[..., -3:].mean(-1) + 1e-9) / (q.mean(-1) + 1e-9))
    signed = q[..., -12:] * np.sign(c[..., -12:] - o[..., -12:])
    return np.stack((
        np.log(spot / close), (h[..., -1] - np.maximum(o[..., -1], close)) / close,
        (np.minimum(o[..., -1], close) - l[..., -1]) / close, r6, 2*r3-r6,
        np.log((last + 1e-9) / (total/12 + 1e-9)), rel, signed.sum(-1) / (total + 1e-9),
        r3 * rel, np.log(vw12 / spot), np.log(vw1 / spot)), axis=-1)


def anchor(extra):
    # Shrink the effect of the first quote's bid/ask bounce using the last
    # complete candle's close and volume-weighted average transaction price.
    return price_levels.reference(extra)


def readout(head, hidden, extra):
    """Predict log price change, before rounding and independent of order costs."""
    features = np.concatenate((hidden, extra), axis=-1)
    z = np.clip((features - head[0, :-1]) / head[1, :-1], -4, 4)
    return head[2, -1] + z @ head[2, :-1] + anchor(extra)


def fit_head(hidden, extra, returns):
    """Robust ridge regression. Penalize extrapolation from overlapping labels."""
    features = np.column_stack((hidden, extra))
    center = features.mean(0)
    scale = np.maximum(features.std(0), 1e-6)
    z = np.clip((features-center) / scale, -4, 4)
    a = np.column_stack((z, np.ones(len(z))))
    y = returns - anchor(extra)
    penalty = np.eye(a.shape[1]) * len(y) * 3
    penalty[-1, -1] = len(y)
    cutoff = max(1.5 * float(np.median(np.abs(y))), 1e-5)
    weights = np.ones(len(y))
    for _ in range(3):
        aw = a.T * weights
        coef = np.linalg.solve(aw @ a + penalty, aw @ y)
        weights = np.minimum(1., cutoff / np.maximum(np.abs(y - a @ coef), 1e-12))
    return np.stack((np.r_[center, 0.], np.r_[scale, 1.], coef))


class PriceStudy:
    def __init__(self, w, db=None, *, with_direction=False):
        self.window = w
        ts, prices = w.ticks[:, :2].T
        self.base, self.actual, self.observed, self.forecasts, self.raw = [
            np.full(len(w.valid), np.nan) for _ in range(5)]
        self.extra = np.zeros((len(w.valid), len(PRICE_FEATURES)))
        self.rules = np.ones(len(w.valid), dtype=int)
        idx = np.flatnonzero(w.valid & (w.starts < len(ts)))
        idx = idx[ts[w.starts[idx]] - w.boundaries[idx] <= ISSUE_GRACE]
        self.base[idx] = prices[w.starts[idx]]
        # Each input slice ends at t, not at the end of the entry candle.
        bars = candles(w, db)
        history = sliding_window_view(bars, LOOKBACK, axis=0).swapaxes(1, 2)
        self.indicators = np.full((len(w.valid), 3), np.nan)
        self.indicators[idx] = indicators(history[idx-LOOKBACK])
        self.extra[idx] = inputs(history[idx-LOOKBACK], self.base[idx])
        self.traded = None
        self.chosen = None
        self.issued_level = np.full(len(self.base), np.nan)
        self.exact = np.zeros(len(self.base), bool)
        self.count = np.zeros(len(self.base), int)
        if with_direction:
            due = np.full(len(self.base), np.nan)
            due[idx] = ts[w.starts[idx]] + HORIZON
            self.actual, self.observed, left, right = sample_windows(ts, prices, due, w.boundaries[-1])
            self.traded = [set(prices[l:r]) for l, r in zip(left, right)]
            self.count = right-left
            if db is not None and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='historical_touches'").fetchone():
                for bucket, target, mean, count, levels in db.execute(
                        "SELECT * FROM historical_touches WHERE bucket>=? AND due+?<=?",
                        (int(w.boundaries[0]), STEP, int(w.boundaries[-1]))):
                    i = (bucket-int(w.boundaries[0]))//STEP
                    if 0 <= i < len(due) and due[i] == target:
                        self.actual[i], self.observed[i] = mean, target+STEP
                        self.traded[i], self.count[i], self.exact[i] = set(json.loads(levels)), count, True
            if db is not None and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_windows'").fetchone():
                rows = db.execute("""SELECT bucket,f.due,f.observed,f.actual,w.result,f.estimate FROM price_forecasts f
                                     JOIN price_windows w USING(bucket) WHERE bucket>=? AND bucket<?""",
                                  (int(w.boundaries[0]), int(w.boundaries[-1])))
                for bucket, target, observed, actual, result, level in rows:
                    i = (bucket-int(w.boundaries[0]))//STEP
                    if due[i] == target:
                        saved = json.loads(result) if result else {}
                        # An unavailable window is final for display but never a training target.
                        self.actual[i] = actual
                        self.observed[i] = observed if actual is not None else np.nan
                        self.traded[i] = set(saved.get("levels", []))
                        self.issued_level[i] = level
                        self.exact[i] = actual is not None
                        self.count[i] = saved.get("trades", 0)
        else:
            # Older one-hour studies and their reproducible benchmarks.
            due = ts[w.starts[idx]] + HORIZON
            future = np.searchsorted(ts, due)
            valid = (future < len(ts)) & (ts[np.minimum(future, len(ts)-1)] <= due + GRACE)
            self.observed[idx[valid]] = ts[future[valid]]
            self.actual[idx[valid]] = prices[future[valid]]
        self.returns = np.log(self.actual / self.base)
        self.direction = direction.Study(w, self.base, self.extra, db) if with_direction else None

    def fit(self, model, cutoff):
        # Public trade retrieval can finish later than the end of the target window.
        take = self.observed < cutoff
        if take.sum() < 120:
            return None
        hidden = model.activations(self.window.features[take])[1]
        return fit_head(hidden, self.extra[take], self.returns[take])

    def gain(self, cutoff):
        # Estimate the signed slope of held-out residuals. Nearby 5m predictions
        # share most of the same hour. Regularize with one horizon of residuals.
        past = (self.observed < cutoff) & np.isfinite(self.raw)
        if not past.any():
            return 0.
        x = self.raw[past]
        y = self.returns[past] - anchor(self.extra[past])
        penalty = (HORIZON // STEP) * np.mean(y**2)
        return float(np.clip((x @ y) / (x @ x + penalty + 1e-12), -1, 1))

    def fold(self, model, cutoff, test):
        head = self.fit(model, cutoff)
        if head is not None:
            take = test & np.isfinite(self.base)
            hidden = model.activations(self.window.features[take])[1]
            ref = anchor(self.extra[take])
            self.raw[take] = readout(head, hidden, self.extra[take]) - ref
            self.forecasts[take] = ref + self.gain(cutoff) * self.raw[take]
            if self.direction is not None:
                self.direction.fold(model, head, cutoff, take, hidden)

    def finish(self, model, cutoff, legacy, factor):
        head = self.fit(model, cutoff)
        if head is None:
            return None
        gain = self.gain(cutoff)
        head[2] *= gain
        model.price_head = head
        self.rules, levels = price_levels.evaluate(self.window.boundaries, self.base, self.actual,
                                                   self.observed, self.forecasts, self.extra, traded=self.traded)
        model.quote_rule = levels["rule"]
        test = (self.observed < cutoff) & np.isfinite(self.forecasts) & np.isfinite(legacy)
        stats = dict(samples=int((self.observed < cutoff).sum()), evaluated=int(test.sum()), gain=gain,
                     levels=levels)
        if test.any():
            base, actual = self.base[test], self.actual[test]
            predicted = base * np.exp(self.forecasts[test])
            implied = base * (1 + legacy[test]) / factor
            stats.update(mae=float(np.abs(predicted-actual).mean()),
                         baseline_mae=float(np.abs(base-actual).mean()),
                         previous_mae=float(np.abs(implied-actual).mean()),
                         error80=float(np.quantile(abs(self.returns[test]-self.forecasts[test]), .8)))
        return stats
