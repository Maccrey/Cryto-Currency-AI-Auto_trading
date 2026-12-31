"""Causal feedback on one position at a time and on settled, out-of-sample forecasts."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from app.ai.data import HORIZON, STEP, WEEK

# Four contexts from the sign of 15-minute momentum and relative turnover.
CONTEXTS = 4
MIN_GAIN = .5
MIN_CASES = 72


@dataclass(frozen=True)
class Position:
    entry: float
    closed: float
    cost: float
    pnl: float
    prediction: float | None
    reason: str
    parts: int

    @property
    def bucket(self):
        return int(self.entry // STEP) * STEP

    @property
    def net(self):
        return self.pnl / self.cost


def positions(db, cutoff):
    """Read the committed ledger once. A partial exit alone isn't a training label."""
    rows = db.execute("""SELECT ts,side,price,qty,fee,reason,equity,pnl,cutoff,prediction FROM trades
                         WHERE ts>=? AND ts<? ORDER BY ts""", (cutoff-WEEK, cutoff))
    yield from completed(rows)


def completed(rows):
    """Use the same accounting for the local ledger and the offline replay."""
    entry = None
    for ts, side, price, qty, fee, reason, _, pnl, _, prediction in rows:
        if side == "buy":
            entry, cost, remaining, predicted = ts, price*qty + fee, qty, prediction
            total, parts = 0., 0
        elif side == "sell" and entry is not None:
            remaining -= qty
            total += pnl
            parts += 1
            if remaining > 1e-9:
                continue
            if abs(remaining) <= 1e-9 and cost > 0:
                yield Position(entry, ts, cost, total, predicted, reason, parts)
            entry = None


def review(db, now):
    """Loss attribution for the dashboard, never counted as an extra fill."""
    closed = list(positions(db, now + .000001))
    losses = [p for p in closed if p.pnl < 0]
    info = dict(closed=len(closed), losses=len(losses), last=None)
    if losses:
        p = losses[-1]
        row = db.execute("""SELECT f.actual/f.base*d.factor-1, d.factor, f.settled
                            FROM decision_log d JOIN price_forecasts f USING(bucket)
                            WHERE d.ts=? AND f.issued=d.ts""", (p.entry,)).fetchone()
        hour, factor, settled = row or (None, None, None)
        info["last"] = dict(entry=p.entry, closed=p.closed, net=p.net, pnl=p.pnl,
                            predicted=p.prediction, reason=p.reason, parts=p.parts,
                            error=p.prediction-p.net if p.prediction is not None else None,
                            hour=hour, pending=settled == 0,
                            costs_only=factor is not None and 1+p.net >= factor)
    return info


def context(x):
    x = np.asarray(x)
    return (x[..., 1] > 0).astype(int) + 2 * (x[..., 10] > 0).astype(int)


def apply(predictions, signals, neutral, strength):
    # Preserve positive forecasts and the dedicated rare-breakout calibration.
    return np.where(signals | (predictions > 0), predictions,
                    predictions + (strength-1.) * (predictions-neutral))


def learn(times, x, predictions, targets, *, neutral, signals, realized=None):
    """Replay each mature error once, in settlement order, rebuilding from zero per fit.

    The candidate learns the residual left by its previous correction. A fold can
    select it only on earlier, already scored predictions in that same context.
    """
    observed = times + HORIZON
    key = context(x)
    end = int(times[-1])
    corrected, candidate = predictions.copy(), predictions.copy()
    strength = np.ones(CONTEXTS)
    precision = np.full(CONTEXTS, (HORIZON // STEP) * .003**2)
    samples = np.zeros(CONTEXTS, dtype=int)
    real = np.zeros(len(times), bool) if realized is None else realized
    eligible = np.isfinite(targets) & np.isfinite(predictions) & (observed < end)
    ordinary = ~signals & (predictions <= 0)
    ordered = np.flatnonzero(eligible & (ordinary | real))
    cursor = 0
    # Unknown forecasts must not score as a candidate before their first test fold.
    issued = np.zeros(len(times), bool)
    used = np.zeros(len(times), bool)
    first = end - ((end-int(times[0]))//HORIZON)*HORIZON
    for start in range(first, end+1, HORIZON):
        cutoff = start-STEP if start < end else end
        while cursor < len(ordered) and observed[ordered[cursor]] < cutoff:
            i = ordered[cursor]
            cursor += 1
            k = key[i]
            samples[k] += 1
            signal = predictions[i] - neutral
            residual = targets[i] - (neutral + strength[k]*signal)
            weight = 4. if real[i] else 1.
            precision[k] = .99 * precision[k] + weight * signal**2
            change = weight * signal * min(.01, max(-.01, residual)) / precision[k]
            strength[k] = min(1., max(MIN_GAIN, strength[k]+change))
        past = eligible & ordinary & issued & (observed < cutoff)
        enabled = np.zeros(CONTEXTS, bool)
        for k in range(CONTEXTS):
            idx = np.flatnonzero(past & (key == k))
            if len(idx) < MIN_CASES:
                continue
            target, old, new = targets[idx], predictions[idx], candidate[idx]
            baseline = abs(target-old)
            gain = baseline - abs(target-new)
            half = len(idx)//2
            enabled[k] = (gain.mean() > .005*baseline.mean() and gain[:half].mean() > 0
                          and gain[half:].mean() > 0)
        if start == end:
            break
        test = (times >= start) & (times < start+HORIZON) & np.isfinite(predictions)
        issued[test] = True
        candidate[test] = apply(predictions[test], signals[test], neutral, strength[key[test]])
        selected = test & ordinary & enabled[key] & (strength[key] < 1.)
        corrected[selected] = candidate[selected]
        used[selected] = True
    chosen = np.where(enabled, strength, 1.)
    take = eligible & issued
    stats = dict(samples=int(take.sum()), realized=int((take & real).sum()),
                 negative=int((take & (targets < 0)).sum()), applied=int((take & used).sum()),
                 counts=samples.tolist(), learned=strength.tolist(), active=(chosen < 1.).tolist())
    if take.any():
        target, old, new = targets[take], predictions[take], corrected[take]
        stats.update(before=float(abs(target-old).mean()), after=float(abs(target-new).mean()))
    return corrected, chosen, stats
