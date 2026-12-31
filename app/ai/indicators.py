"""Estimate error size from completed candles, without changing the direction signal."""
from __future__ import annotations

import numpy as np

from app.ai.data import DAY, HORIZON, STEP

PERIOD = 14
MIN_FIT = DAY // STEP
MIN_REVIEW = DAY // STEP


def _wilder(values):
    """Seed the first 14 observations with their mean, then smooth recursively."""
    result = [values[..., :PERIOD].mean(-1)]
    for i in range(PERIOD, values.shape[-1]):
        result.append((result[-1] * (PERIOD-1) + values[..., i]) / PERIOD)
    return np.stack(result, axis=-1)


def indicators(history):
    """RSI, ATR / close and ADX, initialized on the same 48 bars in training and at issue."""
    _, h, l, c = np.moveaxis(history[..., :4], -1, 0)
    delta = np.diff(c)
    strength = _wilder(delta)[..., -1] / np.maximum(_wilder(abs(delta))[..., -1], 1e-12)
    tr = np.maximum(h[..., 1:], c[..., :-1]) - np.minimum(l[..., 1:], c[..., :-1])
    atr = _wilder(tr)[..., -1] / c[..., -1]
    up, down = np.diff(h), -np.diff(l)
    pos = _wilder(np.where((up > down) & (up > 0), up, 0.))
    neg = _wilder(np.where((down > up) & (down > 0), down, 0.))
    dx = abs(pos-neg) / np.maximum(pos+neg, 1e-12)
    return np.stack((50 * (1 + strength), atr, 100 * _wilder(dx)[..., -1]), axis=-1)


def _features(values):
    rsi, atr, adx = np.moveaxis(values, -1, 0)
    return np.stack(((rsi-50)/50, abs(rsi-50)/50, np.log1p(atr*10000), adx/100), axis=-1)


def _scale(fit, x):
    z = np.clip((x-fit["center"])/fit["spread"], -3, 3)
    return np.clip(1 + z @ fit["weights"], .5, 2.)


def _fit(x, errors, band):
    # Shrink the response to recent outliers and overlapping 1h forecast errors.
    center, spread = x.mean(0), np.maximum(x.std(0), .01)
    z = np.clip((x-center)/spread, -3, 3)
    mean = errors.mean()
    y = np.minimum(errors / max(mean, 1e-12), 4.)
    weights = np.linalg.solve(z.T @ z + len(x)*np.eye(z.shape[1]), z.T @ (y-y.mean()))
    fit = dict(center=center.tolist(), spread=spread.tolist(), weights=weights.tolist())
    if band:
        # Scale the whole distribution back to its empirical 80th percentile.
        base = np.quantile(errors, .8)
        level = np.quantile(errors/_scale(fit, x), .8)
    else:
        base = level = mean
    return dict(**fit, base=float(base), level=float(level))


def _loss(error, estimate, band):
    residual = error - estimate
    if band:
        # Quantile loss penalizes a missed 80% interval four times as much as excess width.
        return np.maximum(.8*residual, -.2*residual)
    return residual**2


def _review(error, fixed, variable, band):
    n = len(error)
    if not n:
        return dict(samples=0, active=False, improvement=None)
    old = _loss(error, fixed, band)
    new = _loss(error, variable, band)
    improvement = 1 - new.mean()/old.mean() if old.mean() > 0 else 0.
    half = n//2
    use = (n >= MIN_REVIEW and improvement >= .01 and new[:half].mean() < old[:half].mean()
           and new[half:].mean() < old[half:].mean())
    return dict(samples=n, active=bool(use), improvement=float(improvement),
                fixed_loss=float(old.mean()), candidate_loss=float(new.mean()))


def evaluate(times, values, observed, errors, *, band=False):
    """Walk forward twice. Fit on mature errors and select only on earlier test scores."""
    x = _features(values)
    fixed, candidate, applied = [np.full(len(times), np.nan) for _ in range(3)]
    valid = np.isfinite(errors) & np.isfinite(x).all(axis=1)
    end = int(times[-1])
    first = end - ((end - int(times[0])) // HORIZON) * HORIZON
    for start in range(first, end + 1, HORIZON):
        cutoff = start-STEP if start < end else end
        past = valid & (observed < cutoff)
        if past.sum() < MIN_FIT:
            continue
        fit = _fit(x[past], errors[past], band)
        scored = past & np.isfinite(candidate)
        review = _review(errors[scored], fixed[scored], candidate[scored], band)
        if start == end:
            if scored.any():
                loss = _loss(errors[scored], applied[scored], band)
                review["applied_loss"] = float(loss.mean())
                if band:
                    review["coverage"] = float((errors[scored] <= applied[scored]).mean())
                    review["fixed_coverage"] = float((errors[scored] <= fixed[scored]).mean())
            return applied, dict(**review, fit=fit)
        test = (times >= start) & (times < start+HORIZON) & np.isfinite(x).all(axis=1)
        fixed[test] = fit["base"]
        candidate[test] = fit["level"] * _scale(fit, x[test])
        applied[test] = candidate[test] if review["active"] else fixed[test]
    return applied, dict(samples=0, active=False, improvement=None)


def calibrate_errors(price, predicted, returns, margins):
    """Replay local uncertainty on the two targets using their own settlement times."""
    times = price.window.boundaries
    estimates, risk = evaluate(times, price.indicators, times + HORIZON, np.abs(predicted - returns))
    _, band = evaluate(times, price.indicators, price.observed, np.abs(price.returns - price.forecasts),
                       band=True)
    return np.fmax(margins, estimates), dict(entry=risk, band=band)


def adjust(values, review, original, *, band=False):
    """Use the exact same scale at issue. Never lower the existing entry margin."""
    if not review.get("active") or original is None:
        return original
    fit = review["fit"]
    estimate = float(fit["level"] * _scale(fit, _features(values)))
    return estimate if band else max(original, estimate)
