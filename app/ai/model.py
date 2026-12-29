"""Fit one small neural regressor on mature, cost-adjusted trade outcomes."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import time

import numpy as np

from app.ai.data import DAY, WEEK, HORIZON, STEP, Window, observations, windows
from app.ai.forecasts import replay_points
from app.ai.policy import Account, Limits

MIN_SAMPLES = 360
VERSION = "net-1h-v3"
REFIT = 3600
WARMUP = 2 * DAY


@dataclass
class Network:
    mean: np.ndarray
    scale: np.ndarray
    weights: np.ndarray
    bias: np.ndarray
    output: np.ndarray
    intercept: float

    def activations(self, x):
        inputs = np.clip((x - self.mean) / self.scale, -4, 4)
        hidden = np.tanh(inputs @ self.weights + self.bias)
        return inputs, hidden

    def predict(self, x):
        return (self.activations(x)[1] @ self.output + self.intercept) / 100

    def dumps(self):
        return json.dumps({k: np.asarray(v).tolist() for k, v in asdict(self).items()}, allow_nan=False)

    @classmethod
    def loads(cls, s):
        net = cls(**{k: np.asarray(v, dtype=float) for k, v in json.loads(s).items()})
        expected = ((14,), (14,), (14, 16), (16,), (16,), ())
        for value, shape in zip(vars(net).values(), expected, strict=True):
            if value.shape != shape or not np.isfinite(value).all():
                raise ValueError("Invalid weights in saved network")
        if np.any(net.scale <= 0):
            raise ValueError("Invalid input scale")
        return net


def fit(x, y, ts):
    """14 inputs, 16 tanh units, one return in percentage points. No random split."""
    if len(y) < MIN_SAMPLES or not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError("Not enough valid, settled trades")
    mean = x.mean(0)
    scale = np.maximum(x.std(0), 1e-6)
    a = np.clip((x - mean) / scale, -4, 4)
    target = y * 100
    rng = np.random.default_rng(17)
    w = rng.normal(0, .18, (a.shape[1], 16))
    b = np.zeros(16)
    v = rng.normal(0, .05, 16)
    c = float(target.mean())
    # Halve the influence of older regimes every 24 hours.
    weight = np.exp2((ts - ts[-1]) / DAY)
    weight /= weight.sum()
    # Full-batch backpropagation with weight decay; deterministic hourly retraining.
    for _ in range(48):
        h = np.tanh(a @ w + b)
        delta = (h @ v + c - target) * weight
        hidden = (delta[:, None] * v) * (1 - h * h)
        w -= .23 * (a.T @ hidden + .01 * w)
        b -= .23 * hidden.sum(0)
        v -= .23 * (h.T @ delta + .01 * v)
        c -= .23 * float(delta.sum())
    return Network(mean, scale, w, b, v, c)


def outcomes(w: Window, limits: Limits, feedback: dict) -> tuple[np.ndarray, int]:
    """Buy on first quote after t, exit at first stop or at t+1h. Purge incomplete labels."""
    y = np.full(len(w.boundaries), np.nan)
    count = 0
    ts, prices = w.ticks[:, 0], w.ticks[:, 1]
    distance = HORIZON // STEP
    for i in np.flatnonzero(w.valid):
        if i + distance >= len(w.starts) - 1:
            continue
        start, end = w.starts[i], w.starts[i + distance]
        if end >= len(ts) or ts[start] - w.boundaries[i] > 15 or ts[end] - w.boundaries[i+distance] > 15:
            continue
        if np.diff(ts[start:end+1]).max(initial=0.) > 60:
            continue
        # Completed demo returns replace their matching simulated label, never add extra rows.
        observed = feedback.get(int(w.boundaries[i]))
        if observed is not None:
            y[i] = observed
            count += 1
            continue
        stop = np.flatnonzero(prices[start:end+1] <= prices[start] * (1 - limits.stop))
        exit_price = prices[start + stop[0]] if len(stop) else prices[end]
        y[i] = exit_price / prices[start] * limits.factor - 1
    return y, count


def settled_returns(db, cutoff):
    rows = db.execute("""SELECT ts,side,price,qty,fee,pnl FROM trades
                        WHERE ts>=? AND ts<? ORDER BY ts""", (cutoff-WEEK, cutoff))
    entry = None
    result = {}
    for ts, side, price, qty, fee, pnl in rows:
        if side == "buy":
            entry = int(ts // STEP) * STEP, price * qty + fee
            remaining, total = qty, 0.
        elif entry:
            bucket, cost = entry
            remaining -= qty
            total += pnl
            if remaining > 1e-9:
                continue
            if ts <= bucket + HORIZON + 15:
                result[bucket] = total / cost
            entry = None
    return result


def walk_forward(w, y, progress=None):
    """Retrain on each past hour boundary. A label ending on the boundary is still unknown."""
    pred = np.full(len(y), np.nan)
    start = int(w.boundaries[-1]) - WEEK + WARMUP
    folds = 0
    for index, cut in enumerate(range(start, int(w.boundaries[-1]), REFIT)):
        if progress:
            progress(index, (int(w.boundaries[-1]) - start) // REFIT)
        # Leave one full bar for fitting before the first forecast of each hour.
        train = (w.boundaries + HORIZON < cut - STEP) & np.isfinite(y)
        test = (w.boundaries >= cut) & (w.boundaries < cut + REFIT) & w.valid
        if train.sum() < MIN_SAMPLES or not test.any():
            continue
        model = fit(w.features[train], y[train], w.boundaries[train])
        pred[test] = model.predict(w.features[test])
        folds += 1
    return pred, folds


def simulate(w: Window, pred, limits: Limits):
    """Replay every observed quote while holding, using the demo decision function."""
    account = Account(limits.initial, limits.initial)
    points, fills = [], []
    start = w.boundaries[-1] - WEEK + WARMUP
    previous = limits.initial
    benchmark = None
    for i in np.flatnonzero((w.boundaries >= start) & (w.boundaries < w.boundaries[-1])):
        left, right = w.starts[i:i+2]
        if left >= right:
            continue
        t, price = w.ticks[left, :2]
        if benchmark is None:
            benchmark = price
            points.append([int(t), 0., 0.])
        result = account.protect(t, price, limits, 0)
        if not result and np.isfinite(pred[i]):
            change = price / w.ticks[max(left-20, 0), 1] - 1
            result = account.decide(t, price, float(pred[i]), 0, change, limits)
        if result and result[1]:
            fills.append(result[1])
        account.mark(price, limits)
        if account.qty:
            for now, quote in w.ticks[left+1:right, :2]:
                result = account.protect(now, quote, limits, 0)
                account.mark(quote, limits)
                if result:
                    fills.append(result[1])
                    break
        last = w.ticks[right-1, 1]
        value = account.equity(last, limits)
        if value != previous or i % 3 == 0 or i == len(w.boundaries) - 2:
            buy_hold = (last / benchmark * limits.factor - 1) * limits.max_weight
            points.append([int(w.boundaries[i+1]), value / account.initial - 1, buy_hold])
        previous = value
    return dict(net=previous / account.initial - 1, drawdown=account.drawdown, wins=account.wins,
                closed=account.closed, open=bool(account.qty), curve=points,
                fills=[[int(t[0]), t[1], t[2], t[7]] for t in fills])


def train(db, cutoff: int, limits: Limits, *, save=True, progress=None):
    """Only the final deployable model uses all settled labels in the trailing week."""
    ticks = observations(db, cutoff - WEEK, cutoff)
    w = windows(ticks, cutoff)
    if cutoff - ticks[-1, 0] > 60:
        raise ValueError("No fresh observations at the training cutoff")
    y, feedback = outcomes(w, limits, settled_returns(db, cutoff))
    known = np.isfinite(y)
    if known.sum() < MIN_SAMPLES:
        raise ValueError("Insufficient settled returns")
    predictions, folds = walk_forward(w, y, progress)
    if not folds:
        raise ValueError("Insufficient validation history")
    validation = simulate(w, predictions, limits)
    stress = simulate(w, predictions, replace(limits, slippage=limits.slippage*2))
    network = fit(w.features[known], y[known], w.boundaries[known])
    tested = np.isfinite(predictions) & known
    report = dict(version=VERSION, cutoff=cutoff, ticks=len(ticks), first=float(ticks[0,0]),
                  last=float(ticks[-1,0]), samples=int(known.sum()), feedback=feedback,
                  tests=int(tested.sum()), folds=folds, validation=validation, stress_net=stress["net"],
                  mae=float(np.abs(predictions[tested]-y[tested]).mean()) if tested.any() else None,
                  limits=asdict(limits), cost=1/limits.factor - 1)
    if save:
        weights = network.dumps()
        if not np.allclose(Network.loads(weights).predict(w.features[known]), network.predict(w.features[known])):
            raise ValueError("Model serialization failed")
        replay = replay_points(w, predictions, limits.factor)
        with db:
            db.execute("INSERT OR REPLACE INTO models VALUES(?,?,?,?)",
                       (cutoff, time.time(), json.dumps(report, allow_nan=False), weights))
            db.execute("INSERT OR REPLACE INTO price_replays VALUES(?,?)",
                       (cutoff, json.dumps(replay, allow_nan=False, separators=(",", ":"))))
    return network, report
