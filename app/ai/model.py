"""Fit one small neural regressor on mature, cost-adjusted trade outcomes."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import time

import numpy as np

from app.ai import adaptive, price_levels, reflection
from app.ai.readouts import BALANCE_WIDTH, TOUCH_WIDTH
from app.ai.data import DAY, WEEK, HORIZON, STEP, Window, observations, windows
from app.ai.forecasts import replay_points
from app.ai.indicators import calibrate_errors
from app.ai.patterns import learn_effect, study_for
from app.ai.policy import Account, Limits
from app.ai.price import HEAD_SHAPE, PriceStudy, volume_share

MIN_SAMPLES = 360
LEGACY_VERSION = "net-1h-v3"
PREVIOUS_VERSION = "net-1h-v4"
DIRECT_VERSION = "net-1h-v5"
REFLECTION_VERSION = "net-1h-v6"
QUOTED_VERSION = "net-1h-v7"
VERSION = "net-1h-v8"
SUPPORTED = (VERSION, QUOTED_VERSION, REFLECTION_VERSION, DIRECT_VERSION, PREVIOUS_VERSION, LEGACY_VERSION)
REFIT = 3600
WARMUP = 2 * DAY
MIN_BREAKOUTS = 5


def breakout(x):
    """Closed five-minute bar above the previous hour's high on increased turnover.

    The body must span half the preceding hour's range. Divide all prices by
    the close to recover the comparison from the same 14 causal features.
    """
    x = np.asarray(x)
    high, low = x[..., 8], x[..., 9]
    body = -np.expm1(-x[..., 0])
    width = (low - high) / ((1 + high) * (1 + low))
    return ((high > 0) & (low >= high) & (x[..., 10] > 0)
            & (body > 0) & (body + 1e-12 >= .5 * width))


def calibrated_return(raw, signal, neutral, scale, adjustment):
    # Never extrapolate the ordinary-market slope into a rare breakout.
    return np.where(signal, raw + adjustment, neutral + scale * (raw - neutral))


@dataclass
class Network:
    mean: np.ndarray
    scale: np.ndarray
    weights: np.ndarray
    bias: np.ndarray
    output: np.ndarray
    intercept: float
    breakout_adjustment: float = 0.
    forecast_scale: float = 1.
    neutral: float = 0.
    price_head: np.ndarray | None = None
    trust: np.ndarray | None = None
    quote_rule: int | None = None
    direction_head: np.ndarray | None = None
    touch_head: np.ndarray | None = None
    balance_head: np.ndarray | None = None
    touch_enabled: int | None = None

    def activations(self, x):
        inputs = np.clip((x - self.mean) / self.scale, -4, 4)
        hidden = np.tanh(inputs @ self.weights + self.bias)
        return inputs, hidden

    def predict(self, x):
        net = (self.activations(x)[1] @ self.output + self.intercept) / 100
        signal = breakout(x)
        predicted = calibrated_return(net, signal, self.neutral, self.forecast_scale, self.breakout_adjustment)
        if self.trust is None:
            return predicted
        return reflection.apply(predicted, signal, self.neutral, self.trust[reflection.context(x)])

    def dumps(self):
        return json.dumps({k: np.asarray(v).tolist() for k, v in asdict(self).items() if v is not None},
                          allow_nan=False)

    @classmethod
    def loads(cls, s):
        net = cls(**{k: np.asarray(v, dtype=float) for k, v in json.loads(s).items()})
        expected = ((14,), (14,), (14, 16), (16,), (16,), (), (), (), ())
        shapes = (*expected, HEAD_SHAPE, (reflection.CONTEXTS,), (), (HEAD_SHAPE[1],),
                  (TOUCH_WIDTH,), (BALANCE_WIDTH,), ())
        for value, shape in zip(vars(net).values(), shapes, strict=True):
            if value is None:
                continue
            if np.shape(value) != shape or not np.isfinite(value).all():
                raise ValueError("Invalid weights in saved network")
        if net.price_head is not None:
            if (np.any(net.price_head[1] < 1e-6) or net.price_head[0, -1] != 0
                    or net.price_head[1, -1] != 1 or np.abs(net.price_head[2]).sum() > 1):
                raise ValueError("Invalid price readout")
        if net.trust is not None and (net.price_head is None or np.any(net.trust < reflection.MIN_GAIN)
                                     or np.any(net.trust > 1)):
            raise ValueError("Invalid return calibration")
        if net.quote_rule is not None:
            if net.trust is None or net.quote_rule not in price_levels.RULES:
                raise ValueError("Invalid forecast quote rule")
            net.quote_rule = int(net.quote_rule)
        if net.direction_head is not None and (net.quote_rule is None or np.abs(net.direction_head).sum() > 16):
            raise ValueError("Invalid four-hour direction output")
        if net.touch_head is not None and (net.quote_rule is None or np.abs(net.touch_head).sum() > 100):
            raise ValueError("Invalid touch probabilities")
        if net.touch_enabled is not None:
            if net.touch_head is None or net.touch_enabled not in (0, 1):
                raise ValueError("Invalid touch decision")
            net.touch_enabled = int(net.touch_enabled)
        if net.balance_head is not None and (net.direction_head is None or net.touch_head is None
                                              or np.abs(net.balance_head).sum() > 16):
            raise ValueError("Invalid direction correction")
        if (np.any(net.scale <= 0) or not 0 <= net.breakout_adjustment <= .01
                or not .5 <= net.forecast_scale <= 1.5 or not -1 < net.neutral <= 0):
            raise ValueError("Invalid input scale or breakout adjustment")
        net.breakout_adjustment = float(net.breakout_adjustment)
        net.forecast_scale = float(net.forecast_scale)
        net.neutral = float(net.neutral)
        return net


def fit(x, y, ts, *, half_life=DAY, losses=None):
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
    # Default online recency is 24 hours. Historical experiments can use a longer scale.
    if not np.isfinite(half_life) or half_life <= 0:
        raise ValueError("Invalid recency half-life")
    weight = np.exp2((ts - ts[-1]) / half_life)
    weight /= weight.sum()
    # Full-batch backpropagation with weight decay; deterministic hourly retraining.
    recency = weight
    losing = np.flatnonzero(losses & (target < 0)) if losses is not None else ()
    for epoch in range(48):
        h = np.tanh(a @ w + b)
        error = h @ v + c - target
        if len(losing) and epoch % 16 == 0:
            # Re-evaluate the remaining overestimate, never multiply a previous
            # boost. Only closed, losing demo positions qualify (at most 3x).
            weight = recency.copy()
            weight[losing] *= 1. + 2. * np.clip(error[losing], 0., 1.)
            weight /= weight.sum()
        delta = error * weight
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
        # A fully closed demo position already has a known net outcome,
        # even if the independent one-hour price observation is not due yet.
        observed = feedback.get(int(w.boundaries[i]))
        if observed is not None:
            y[i] = observed
            count += 1
            continue
        if i + distance >= len(w.starts) - 1:
            continue
        start, end = w.starts[i], w.starts[i + distance]
        if end >= len(ts) or ts[start] - w.boundaries[i] > 15 or ts[end] - w.boundaries[i+distance] > 15:
            continue
        if np.diff(ts[start:end+1]).max(initial=0.) > 60:
            continue
        stop = np.flatnonzero(prices[start:end+1] <= prices[start] * (1 - limits.stop))
        exit_price = prices[start + stop[0]] if len(stop) else prices[end]
        y[i] = exit_price / prices[start] * limits.factor - 1
    return y, count


def settled_returns(db, cutoff):
    return {p.bucket: p.net for p in reflection.positions(db, cutoff)
            if p.closed <= p.bucket + HORIZON + 15}


def walk_forward(w, y, progress=None, *, price=None, losses=None):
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
        model = fit(w.features[train], y[train], w.boundaries[train],
                    losses=losses[train] if losses is not None else None)
        pred[test] = model.predict(w.features[test])
        if price is not None:
            price.fold(model, cut - STEP, test)
        folds += 1
    return pred, folds


def calibrate(w, y, raw, limits, stressed):
    """Calibrate the single return output on settled out-of-sample errors.

    Use the first signal of each non-overlapping holding period, including
    missed and losing opportunities. A new fold only sees earlier raw forecasts
    with complete labels at its training cutoff, never its own errors.
    """
    times = w.boundaries
    known = w.valid & np.isfinite(raw) & np.isfinite(y)
    signals = breakout(w.features) & w.valid & np.isfinite(raw)
    neutral = limits.factor - 1  # Net return when the price stays flat.
    selected = []
    for i in np.flatnonzero(signals & np.isfinite(y)):
        if not selected or times[i] >= times[selected[-1]] + HORIZON:
            selected.append(i)
    settled = times[selected] + HORIZON

    def review(cutoff):
        past = known & ~signals & (times + HORIZON < cutoff)
        scale = 1.
        if past.sum() >= DAY // STEP:
            # Regress observed price moves on forecast moves with a ridge
            # prior of one holding period at unit slope. Never flip direction.
            target, forecast = y[past] - neutral, raw[past] - neutral
            prior = (HORIZON // STEP) * np.mean(target ** 2)
            denominator = forecast @ forecast + prior
            if denominator:
                scale = float(np.clip((forecast @ target + prior) / denominator, .5, 1.5))
        idx = selected[:np.searchsorted(settled, cutoff)]
        count = len(idx)
        result = dict(samples=count, wins=int((y[idx] > 0).sum()),
                      mean=float(y[idx].mean()) if count else None,
                      stress_trimmed=None, adjustment=0.)
        if count < MIN_BREAKOUTS:
            return scale, result

        # Drop the single best event and reprice the remaining exits with
        # twice the slippage. A lone spike cannot create an upside adjustment.
        kept = np.delete(idx, np.argmax(y[idx]))
        net = y[kept]
        stressed_mean = float(((1 + net) * (stressed.factor / limits.factor) - 1).mean())
        result["stress_trimmed"] = stressed_mean
        if stressed_mean > limits.edge:
            errors = net - raw[kept]
            uplift = float(errors.mean() - errors.std(ddof=1) / np.sqrt(len(errors)))
            result["adjustment"] = min(.01, limits.stop, stressed_mean, max(0., uplift))
        return scale, result

    calibrated = raw.copy()
    for cut in range(int(times[-1]) - WEEK + WARMUP, int(times[-1]), REFIT):
        test = (times >= cut) & (times < cut + REFIT) & np.isfinite(raw)
        if test.any():
            scale, stats = review(cut - STEP)
            calibrated[test] = calibrated_return(raw[test], signals[test], neutral, scale, stats["adjustment"])
    scale, stats = review(times[-1])
    return calibrated, scale, stats


def entry_estimate(errors, candidates):
    """Summarize already-settled finite errors in the caller's time window."""
    prior = HORIZON // STEP
    subset = errors[candidates]
    mae = float(np.abs(errors).mean()) if len(errors) else 0.
    bias = float((subset.sum() + prior * mae) / (len(subset) + prior))
    return dict(samples=len(errors), candidates=len(subset), mae=mae,
                bias=bias, buffer=max(mae, bias))


def entry_margins(times, outcomes, predictions, limits, end):
    """Price the uncertainty of a new entry using only earlier, settled tests.

    Both arrays are already net of trading costs. Shrink the estimated bias of
    the smaller buy-candidate group towards one holding period of typical errors.
    """
    settled = times + HORIZON
    errors = predictions - outcomes
    valid = np.isfinite(errors)
    candidates = predictions > limits.edge

    def estimate(cutoff):
        past = valid & (settled < cutoff)
        return entry_estimate(errors[past], candidates[past])

    margins = np.zeros(len(times))
    for cut in range(int(end) - WEEK + WARMUP, int(end), REFIT):
        test = (times >= cut) & (times < cut + REFIT)
        margins[test] = estimate(cut - STEP)["buffer"]
    return margins, estimate(end)


def simulate(w: Window, pred, limits: Limits, *, margins=None):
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
            margin = float(margins[i]) if margins is not None else None
            result = account.decide(t, price, float(pred[i]), 0, change, limits, entry_buffer=margin)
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


def fit_policy(w, y, limits, progress=None, *, price=None, losses=None):
    """Fit the deployed network and derive its order rules from earlier hourly tests."""
    known = np.isfinite(y)
    if known.sum() < MIN_SAMPLES:
        raise ValueError("Insufficient settled returns")
    options = dict(losses=losses) if losses is not None else {}
    raw, folds = walk_forward(w, y, progress, price=price, **options)
    if not folds:
        raise ValueError("Insufficient validation history")
    stressed = replace(limits, slippage=limits.slippage*2)
    predictions, scale, review = calibrate(w, y, raw, limits, stressed)
    margins, entry = entry_margins(w.boundaries, y, predictions, limits, w.boundaries[-1])
    network = fit(w.features[known], y[known], w.boundaries[known],
                  losses=losses[known] if losses is not None else None)
    network.breakout_adjustment = review["adjustment"]
    network.forecast_scale = scale
    network.neutral = limits.factor - 1
    return network, entry, predictions, margins, folds, review


def train(db, cutoff: int, limits: Limits, *, save=True, progress=None, market=None):
    """Only the final deployable model uses all settled labels in the trailing week."""
    ticks = observations(db, cutoff - WEEK, cutoff)
    w = windows(ticks, cutoff)
    if cutoff - ticks[-1, 0] > 60:
        raise ValueError("No fresh observations at the training cutoff")
    settled = settled_returns(db, cutoff)
    y, feedback = outcomes(w, limits, settled)
    realized = np.isin(w.boundaries, list(settled)) & np.isfinite(y)
    losses = realized & (y < 0)
    price = PriceStudy(w, db, with_direction=True)
    network, _, original, _, folds, review = fit_policy(w, y, limits, progress, price=price,
                                                       losses=losses if losses.any() else None)
    predictions, network.trust, learned = reflection.learn(
        w.boundaries, w.features, original, y, neutral=network.neutral,
        signals=breakout(w.features), realized=realized)
    learned["losses"] = int(losses.sum())
    margins, entry = entry_margins(w.boundaries, y, predictions, limits, cutoff)
    price_stats = price.finish(network, cutoff, predictions, limits.factor)
    if price_stats is None:
        raise ValueError("Insufficient settled price observations")
    price_stats["volume_share"] = volume_share(w, db)
    adaptation = adaptive.fit(price, network, db, market, price_stats)
    direction_stats = price.direction.finish(network, cutoff)
    if network.direction_head is None:
        network.balance_head = None
        adaptation["balance_ready"] = False
    margins, reviews = calibrate_errors(price, predictions, y, margins)
    validation = simulate(w, predictions, limits, margins=margins)
    stress = simulate(w, predictions, replace(limits, slippage=limits.slippage*2), margins=margins)
    # Same forecasts, cash, quotes and costs. Do not persist a second curve or
    # let the comparison select an order rule using the just-evaluated period.
    previous = simulate(w, predictions, limits)
    unadjusted = sum(margins[np.searchsorted(w.boundaries, ts, side="right") - 1] == 0
                     for ts, side, *_ in validation["fills"] if side == "buy")
    comparison = dict(days=(WEEK-WARMUP)//DAY, previous_net=previous["net"],
                      previous_buys=previous["closed"] + int(previous["open"]),
                      zero_margin_buys=int(unadjusted),
                      net=validation["net"], buys=validation["closed"] + int(validation["open"]))
    known = np.isfinite(y)
    tested = np.isfinite(predictions) & known
    report = dict(version=VERSION, price=price_stats, direction=direction_stats, adaptation=adaptation,
                  indicators=reviews, reflection=learned,
                  cutoff=cutoff, ticks=len(ticks), first=float(ticks[0,0]),
                  last=float(ticks[-1,0]), samples=int(known.sum()), feedback=feedback,
                  tests=int(tested.sum()), folds=folds, validation=validation, stress_net=stress["net"],
                  mae=float(np.abs(predictions[tested]-y[tested]).mean()) if tested.any() else None,
                  limits=asdict(limits), cost=1/limits.factor - 1, breakout=review,
                  forecast_scale=network.forecast_scale, entry=entry, entry_comparison=comparison)
    study = study_for(market, cutoff)
    if study:
        report["pattern_effect"] = learn_effect(study, w, y, predictions, cutoff, limits)
    if save:
        weights = network.dumps()
        checked = Network.loads(weights)
        if (not np.allclose(checked.predict(w.features[known]), network.predict(w.features[known]))
                or not np.array_equal(checked.price_head, network.price_head)
                or checked.quote_rule != network.quote_rule
                or not np.array_equal(checked.direction_head, network.direction_head)
                or not np.array_equal(checked.touch_head, network.touch_head)
                or checked.touch_enabled != network.touch_enabled
                or not np.array_equal(checked.balance_head, network.balance_head)):
            raise ValueError("Model serialization failed")
        replay = replay_points(w, predictions, limits.factor, price=price)
        # CLI training and the service must use the same deployment decision.
        from app.ai.competition import compare
        result = compare(db, w, limits, report)
        with db:
            db.execute("INSERT OR REPLACE INTO models VALUES(?,?,?,?)",
                       (cutoff, time.time(), json.dumps(report, allow_nan=False), weights))
            db.execute("INSERT OR REPLACE INTO price_replays VALUES(?,?)",
                       (cutoff, json.dumps(replay, allow_nan=False, separators=(",", ":"))))
            db.execute("INSERT OR REPLACE INTO direction_replays VALUES(?,?)",
                       (cutoff, json.dumps(price.direction.replay(cutoff), allow_nan=False, separators=(",", ":"))))
            db.execute("INSERT OR REPLACE INTO model_reviews VALUES(?,?,?,?)",
                       (cutoff, result["active"], result["candidate"], json.dumps(result, allow_nan=False)))
    return network, report
