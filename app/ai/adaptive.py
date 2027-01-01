"""Fit the conditional touch and direction outputs on past, held-out neural predictions."""
from __future__ import annotations

import numpy as np

from app.ai import context, price_levels
from app.ai.data import DAY, HORIZON, STEP
from app.ai.readouts import balance_design, bounded_sigmoid, factors, regime, touch_design

MIN_WINDOWS = 120


def improves(before, after):
    """Require agreement across two successive time periods, not just one move."""
    if len(before) < 144:
        return False
    split = len(before)//2
    return (after[:split].sum() > before[:split].sum()
            and after[split:].sum() > before[split:].sum())


def logistic(x, y, importance, penalty):
    """Ridge logistic fit. Recompute residual emphasis without accumulating multipliers."""
    w = np.zeros(x.shape[1])
    ridge = importance.sum()*np.full(len(w), penalty)
    ridge[0] *= .005
    for _ in range(6):
        p = bounded_sigmoid(x @ w)
        gradient = x.T @ (importance*(p-y)) + ridge*w
        hessian = (x.T*(importance*p*(1-p))) @ x
        hessian.flat[::len(w)+1] += ridge + 1e-9
        w -= np.linalg.solve(hessian, gradient)
    return w


def infer(model, detail, x, extra, ctx):
    from app.ai.readouts import adaptive_forecast
    if model.touch_head is None:
        return
    ranked, up = adaptive_forecast(model.touch_head, model.balance_head, x, extra, detail["raw"],
                                   detail["base"], detail["level"], detail.get("up4"), ctx)
    if model.touch_enabled != 0:
        level, chance = ranked[0]
        detail.update(level=level, unit=int(price_levels.unit(level)), touch=chance)
    detail.update(candidates=ranked[:5], regime=int(regime(np.asarray(x[3]))))
    if up is not None:
        detail["up4"] = up


def fit(price, model, db, market, price_stats):
    """At each origin use labels whose actual observation time precedes training.

    Four-hour blocks use corrections only if they helped on earlier unseen blocks.
    The live competition consumes only genuinely paired, prospective calls.
    """
    w, d = price.window, price.direction
    end = int(w.boundaries[-1])
    ctx = context.market_inputs(db, w, market)
    idx = np.flatnonzero(np.isfinite(price.forecasts) & np.isfinite(price.base))
    times, base = w.boundaries[idx], price.base[idx]
    raw = base*np.exp(price.forecasts[idx])
    initial = np.empty(len(idx))
    for rule in np.unique(price.rules[idx]):
        take = price.rules[idx] == rule
        initial[take] = price_levels.submit(raw[take], price.extra[idx[take]], int(rule))
    z, scale = factors(w.features[idx], price.extra[idx], raw, base, ctx[idx])
    which, levels, x = touch_design(base, raw, initial, z, scale)
    y = np.array([level in price.traded[i] for i, level in zip(idx[which], levels, strict=True)])
    # Real prints carry more information than sparse historical ticker samples.
    actual_level = price.issued_level[idx]
    exact = price.exact[idx]
    live = np.isfinite(actual_level)
    missed = np.array([value not in price.traded[i] for i, value in zip(idx, actual_level, strict=True)], dtype=bool)
    ready = np.isfinite(price.actual[idx])
    up = d.predicted[idx].copy()
    predicted_up = np.where(d.live[idx], d.issued_up[idx], up)
    correct_up = d.actual[idx] > base
    moving = np.isfinite(up) & np.isfinite(d.actual[idx]) & (d.actual[idx] != base)
    wrong_side = (predicted_up >= .5) != correct_up
    dx = balance_design(z, up)
    price.chosen = np.full(len(w.valid), np.nan)
    price.chance = np.full(len(w.valid), np.nan)
    sizes = np.bincount(which, minlength=len(idx))
    # Evaluate the raw adjustments even when they are not selected. The first
    # distinct price in each group is the unadjusted network's own quoted level.
    reference_hit = y[np.flatnonzero(np.r_[True, np.diff(which)!=0])] if len(which) else np.zeros(0, bool)
    proposed, adjusted = np.full(len(idx), np.nan), np.full(len(idx), np.nan)
    proposed_hit = np.zeros(len(idx), bool)

    def validate(cut):
        p = exact & ready & np.isfinite(proposed) & (price.observed[idx] < cut)
        target = price.actual[idx[p]]
        use_touch = (improves(reference_hit[p], proposed_hit[p])
                     and abs(proposed[p]-target).sum() <= abs(initial[p]-target).sum())
        side = moving & np.isfinite(adjusted) & (d.observed[idx] < cut)
        before = ((up >= .5) == correct_up)[side]
        after = ((adjusted >= .5) == correct_up)[side]
        rise = correct_up[side]
        # Adjacent calls share most of their four-hour horizon. Require at least
        # twelve horizons in addition to the two-period and class checks.
        use_balance = (side.sum() >= 12*(4*HORIZON//STEP) and min(rise.sum(), (~rise).sum()) >= 12
                       and improves(before, after) and after[rise].mean()+after[~rise].mean()
                       >= before[rise].mean()+before[~rise].mean())
        return bool(use_touch), bool(use_balance)

    def learn(cut):
        eligible = ready & (price.observed[idx] < cut)
        directional = moving & (d.observed[idx] < cut)
        touch = balance = None
        weight = np.exp2((times-cut)/(3*DAY))
        if eligible.sum() >= MIN_WINDOWS:
            weight_p = weight * np.where(exact, 1., .2) * (1.+.5*missed*live)
            # Once a full day of exact labels is available, remove proxies entirely.
            if (eligible & exact).sum() >= 288:
                eligible &= exact
            mask = eligible[which]
            if y[mask].any() and not y[mask].all():
                touch = logistic(x[mask], y[mask], (weight_p/sizes)[which[mask]], .012)
        if directional.sum() >= MIN_WINDOWS:
            observed = correct_up[directional]
            if observed.any() and not observed.all():
                # Bound inverse class frequencies and emphasize confirmed false calls.
                rate = np.clip(observed.mean(), .25, .75)
                weights = weight[directional]/np.where(observed, 2*rate, 2*(1-rate))
                weights *= 1.+.5*(d.live[idx] & wrong_side)[directional]
                balance = logistic(dx[directional], observed, weights, .35)
        return touch, balance

    for start in range(end-5*DAY, end, 4*HORIZON):
        test = (times >= start) & (times < start+4*HORIZON)
        if not test.any():
            continue
        touch, balance = learn(start-STEP)
        use_touch, use_balance = validate(start-STEP)
        if touch is not None:
            rows = np.flatnonzero(test[which])
            predictions = bounded_sigmoid(x[rows] @ touch)
            groups = which[rows]
            best = np.zeros(len(idx))
            np.maximum.at(best, groups, predictions)
            chosen = np.full(len(idx), len(rows), int)
            np.minimum.at(chosen, groups, np.where(predictions == best[groups], np.arange(len(rows)), len(rows)))
            winner = rows[chosen[test]]
            proposed[test], proposed_hit[test] = levels[winner], y[winner]
            if use_touch:
                price.chosen[idx[test]] = proposed[test]
                price.chance[idx[test]] = best[test]
        if balance is not None:
            adjusted[test] = bounded_sigmoid(dx[test] @ balance)
            if use_balance:
                d.predicted[idx[test]] = adjusted[test]

    model.touch_head, model.balance_head = learn(end)
    use_touch, use_balance = validate(end)
    model.touch_enabled = int(use_touch) if model.touch_head is not None else None
    if model.touch_head is None or not use_balance:
        model.balance_head = None
    eligible = ready & (price.observed[idx] < end)
    paired = eligible & live
    selected = np.where(np.isfinite(price.chosen[idx]), price.chosen[idx], initial)
    hist = price_stats["levels"]
    hits = np.array([level in price.traded[i] for i, level in zip(idx, selected, strict=True)])
    hist["before_touch"] = hist["selected"]
    hist["selected"] = dict(hits=int(hits[eligible].sum()), same=int((selected[eligible] == base[eligible]).sum()),
                            mae=float(abs(selected[eligible]-price.actual[idx[eligible]]).mean()) if eligible.any() else None)
    low = high = gap = 0
    for j in np.flatnonzero(paired & missed):
        prices = price.traded[idx[j]]
        if actual_level[j] < min(prices):
            low += 1
        elif actual_level[j] > max(prices):
            high += 1
        else:
            gap += 1
    reviewed = moving & (d.observed[idx] < end) & d.live[idx]
    states = regime(w.features[idx, 3])
    before = moving & (d.observed[idx] < end) & ((up >= .5) == correct_up)
    return dict(touch_ready=model.touch_head is not None, balance_ready=model.balance_head is not None,
                direction_before=int(before.sum()), touch_enabled=bool(model.touch_enabled),
                exact=int((eligible & exact).sum()), live=int(paired.sum()), low=low, high=high, gap=gap,
                missed_up=int((reviewed & correct_up & wrong_side).sum()),
                missed_down=int((reviewed & ~correct_up & wrong_side).sum()),
                regimes=[int((eligible & (states == k)).sum()) for k in (-1, 0, 1)],
                peers=[int((ctx[idx, n] != 0).sum()) for n in range(2, 5)],
                hourly=int(db.execute("SELECT count(*) FROM market_hours WHERE ended<=?", (end,)).fetchone()[0]),
                flow=int(db.execute("SELECT count(*) FROM market_flow WHERE ts>=? AND ts<?",
                                    (int(w.boundaries[0]), end)).fetchone()[0]))
