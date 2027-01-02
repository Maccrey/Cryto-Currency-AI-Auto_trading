"""Independent four-hour direction target on the existing network's features."""
from __future__ import annotations

import json
import math

import numpy as np

from app.ai.data import HORIZON, STEP, WEEK
from app.ai.target_windows import WINDOW, sample_windows

DURATION = 4 * HORIZON
MIN_TRAIN = 120


def design(head, hidden, extra):
    """Use exactly the same normalized hidden states and market inputs as the price output."""
    features = np.concatenate((hidden, extra), axis=-1)
    return np.clip((features-head[0, :-1]) / head[1, :-1], -4, 4)


def sigmoid(logit):
    return 1. / (1. + np.exp(-np.clip(logit, -20, 20)))


def probability(model, hidden, extra):
    z = design(model.price_head, hidden, extra)
    return float(sigmoid(z @ model.direction_head[:-1] + model.direction_head[-1]))


def fit(z, up, *, equal_sides=False):
    """Regularized logistic output. Consecutive 5m examples overlap for four hours."""
    if len(up) < MIN_TRAIN or not up.any() or up.all():
        return None
    x = np.column_stack((z, np.ones(len(z))))
    # Bound the influence of a rare side even during a sustained trend.
    rate = np.clip(up.mean(), .25, .75)
    importance = .5/np.where(up, rate, 1-rate) if equal_sides else np.ones(len(up))
    ridge = np.eye(x.shape[1]) * importance.sum()
    ridge[-1, -1] *= .5
    weights = np.zeros(x.shape[1])
    for _ in range(4):
        p = sigmoid(x @ weights)
        gradient = x.T @ (importance*(p-up)) + ridge @ weights
        curvature = (x.T * (importance*p*(1-p))) @ x + ridge
        weights -= np.linalg.solve(curvature, gradient)
    return weights


def use_equal_sides(plain, equal, up):
    """Do not trade one-sided bias for worse accuracy or less reliable probabilities."""
    if len(up) < 12*(DURATION//STEP) or min(up.sum(), (~up).sum()) < 12:
        return False
    before, after = (p >= .5 for p in (plain, equal))
    gain = (after == up).astype(int) - (before == up).astype(int)
    half = len(up)//2
    return bool(gain[:half].sum() > 0 and gain[half:].sum() > 0
                and gain[up].mean()+gain[~up].mean() >= 0
                and ((equal-up)**2).mean() <= ((plain-up)**2).mean())


class Study:
    def __init__(self, window, base, extra, db=None):
        self.window, self.base, self.extra = window, base, extra
        self.issued, self.predicted = [np.full(len(base), np.nan) for _ in range(2)]
        self.plain, self.equal = [np.full(len(base), np.nan) for _ in range(2)]
        ts, prices = window.ticks[:, :2].T
        idx = np.flatnonzero(np.isfinite(base))
        self.issued[idx] = ts[window.starts[idx]]
        self.actual, self.observed, left, right = sample_windows(
            ts, prices, self.issued+DURATION, window.boundaries[-1])
        self.count = right-left
        self.live = np.zeros(len(base), bool)
        self.issued_up = np.full(len(base), np.nan)
        if db is not None and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='direction_forecasts'").fetchone():
            rows = db.execute("""SELECT bucket,issued,observed,actual,samples,probability FROM direction_forecasts
                                 WHERE bucket>=? AND bucket<?""",
                              (int(window.boundaries[0]), int(window.boundaries[-1])))
            for bucket, issued, observed, actual, samples, score in rows:
                i = (bucket-int(window.boundaries[0])) // STEP
                if self.issued[i] == issued:
                    # Never backfill a missing live result or consume a later settlement.
                    self.observed[i], self.actual[i] = observed, actual
                    self.count[i] = samples or 0
                    self.live[i] = True
                    self.issued_up[i] = score

    def prefer_equal(self, cutoff):
        known = ((self.observed < cutoff) & np.isfinite(self.actual) & (self.actual != self.base)
                 & np.isfinite(self.plain) & np.isfinite(self.equal))
        return use_equal_sides(self.plain[known], self.equal[known], self.actual[known] > self.base[known])

    def training_rows(self, model, head, cutoff):
        mature = (self.observed < cutoff) & np.isfinite(self.actual) & (self.actual != self.base)
        hidden = model.activations(self.window.features[mature])[1]
        z = design(head, hidden, self.extra[mature])
        return z, self.actual[mature] > self.base[mature]

    def train(self, model, head, cutoff):
        return fit(*self.training_rows(model, head, cutoff), equal_sides=self.prefer_equal(cutoff))

    def fold(self, model, head, cutoff, take, hidden):
        # Both fits see the same hidden layer. Select using earlier, settled
        # out-of-fold calls only, then record both scores for later reviews.
        x, up = self.training_rows(model, head, cutoff)
        plain = fit(x, up)
        if plain is None:
            return
        equal = fit(x, up, equal_sides=True)
        selected = self.equal if self.prefer_equal(cutoff) else self.plain
        z = design(head, hidden, self.extra[take])
        self.plain[take] = sigmoid(z @ plain[:-1] + plain[-1])
        self.equal[take] = sigmoid(z @ equal[:-1] + equal[-1])
        self.predicted[take] = selected[take]

    def finish(self, model, cutoff):
        use_equal = self.prefer_equal(cutoff)
        model.direction_head = self.train(model, model.price_head, cutoff)
        mature = (self.observed < cutoff) & np.isfinite(self.actual)
        moving = mature & (self.actual != self.base)
        tested = mature & np.isfinite(self.predicted)
        correct = ((self.predicted >= .5) == (self.actual > self.base)) & moving
        return dict(ready=model.direction_head is not None, samples=int(moving.sum()), equal_sides=use_equal,
                    feedback=int((moving & self.live).sum()), scored=int(tested.sum()),
                    hits=int((tested & correct).sum()), flat=int((tested & ~moving).sum()),
                    up=int((tested & (self.actual > self.base)).sum()),
                    calls_up=int((tested & (self.predicted >= .5)).sum()))

    def replay(self, cutoff):
        tested = (self.observed < cutoff) & np.isfinite(self.predicted) & np.isfinite(self.actual)
        return np.column_stack((self.issued, self.base, self.predicted, self.actual, self.count))[tested].tolist()


def issue(db, now, price, cutoff, up):
    if up is None or not math.isfinite(up) or not 0 <= up <= 1:
        return False
    return db.execute("""INSERT INTO direction_forecasts(bucket,issued,due,cutoff,base,probability)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(bucket) DO NOTHING""",
                      (int(now//STEP)*STEP, now, now+DURATION, cutoff, price, up)).rowcount > 0


def settle(db, now):
    pending = db.execute("SELECT bucket,due FROM direction_forecasts WHERE settled=0 AND due<=?",
                         (now-WINDOW,)).fetchall()
    updated = False
    for bucket, due in pending:
        actual, count = db.execute("SELECT avg(price),count(*) FROM ticks WHERE ts>=? AND ts<?",
                                   (due, due+WINDOW)).fetchone()
        db.execute("UPDATE direction_forecasts SET observed=?,actual=?,samples=?,settled=1 WHERE bucket=?",
                   (now, actual, count, bucket))
        updated = True
    return updated


def summary(db, source, now, cutoff):
    if source == "live":
        rows = db.execute("""SELECT issued,base,probability,actual,samples FROM direction_forecasts
                             WHERE due>=? AND issued<=? ORDER BY bucket""", (now-WEEK, now))
    elif source == "replay":
        saved = db.execute("SELECT replay FROM direction_replays WHERE cutoff=?", (cutoff,)).fetchone()
        rows = json.loads(saved[0]) if saved else []
    else:
        raise ValueError("Unknown direction source")
    counts = dict(hit=0, miss=0, flat=0, missing=0, pending=0)
    points = []
    for issued, base, up, actual, count in rows:
        due = issued+DURATION
        side = "up" if up >= .5 else "down"
        if actual is None:
            status = "missing" if count == 0 else "pending"
        elif actual == base:
            status = "flat"
        else:
            status = "hit" if (side == "up") == (actual > base) else "miss"
        counts[status] += 1
        points.append(dict(issued=int(issued), due=int(due), base=base, actual=actual,
                           side=side, up=up, status=status, samples=int(count or 0)))
    scored = counts["hit"] + counts["miss"] + counts["flat"]
    return dict(source=source, cutoff=cutoff, horizon=DURATION, window=WINDOW, scored=scored, **counts,
                accuracy=counts["hit"]/scored if scored else None, points=points)
