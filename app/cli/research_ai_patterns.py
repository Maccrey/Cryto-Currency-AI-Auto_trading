"""Search a fixed rule grid, lock finalists, then evaluate them on later XRP candles."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path

import numpy as np

from app.ai.data import DAY, HORIZON, LOOKBACK, STEP
from app.ai.model import entry_estimate, fit
from app.ai.patterns import Pattern, trial_entry
from app.ai.policy import Account
from app.cli.validate_ai_profit import (
    END, KST, LIMITS, START, STRESS, candle_outcomes, load_bars, metrics, replay, training_data,
)

BEGIN = int(datetime(2018, 12, 27, tzinfo=KST).timestamp())
SPLIT = int(datetime(2024, 12, 27, tzinfo=KST).timestamp())
TARGET = .10
HOURS = (1, 4, 24, 72, 168)
SHORTLIST = 6
MIN_TRADES = 12


def features(bars):
    """Use the deployed feature builder, with lookback carried across chunk boundaries."""
    x = np.full((len(bars), 14), np.nan)
    for a in range(0, len(bars), 5000):
        batch = bars[max(0, a-LOOKBACK):a+5000]
        w, _ = training_data(batch)
        take = w.valid & (w.boundaries >= bars[a, 0]) & (w.boundaries <= batch[-1, 0])
        i = (w.boundaries[take] - int(bars[0, 0])) // STEP
        x[i] = w.features[take]
    return x


def grid():
    levels = {"5m": (30, 70, 150), "15m": (50, 100, 200),
              "1h": (100, 200, 400), "4h": (200, 400, 800)}
    rules = {f"{direction}_{frame}": values for frame, values in levels.items()
             for direction in ("up", "down")}
    rules.update(breakout=(0, 30, 100), rebound=levels["1h"], pullback=levels["4h"])
    for name, thresholds in rules.items():
        trends = (0,) if name.endswith("_4h") or name == "pullback" else (0, 1, -1)
        for bps in thresholds:
            for flow in (0, 2, 4):
                for trend in trends:
                    yield Pattern(name, bps, flow, trend)


@dataclass
class Period:
    bars: np.ndarray
    x: np.ndarray
    years: int

    def __post_init__(self):
        self.t, self.op, _, self.low, self.close, _ = self.bars.T
        n = len(self.t)
        if n != len(self.x) or n == 0 or not np.all(np.diff(self.t) == STEP) or self.years < 1:
            raise ValueError("Aligned candles, signal inputs and a positive term required")
        self.available = np.isfinite(self.op)
        self.next_open = np.minimum.accumulate(np.where(self.available, np.arange(n), n)[::-1])[::-1]
        self.move = np.r_[np.nan, self.op[1:] / self.op[:-1] - 1]

    def events(self, rule, *, delay=0):
        hits = np.flatnonzero(rule.matches(self.x)) + delay
        hits = hits[hits < len(self.op)]
        return hits[np.isfinite(self.move[hits])]

    def evaluate(self, hits, hours, *, limits=LIMITS, adverse=False, detailed=False):
        """Trade one position at a time. Use the demo's capped size, costs and loss budget.

        The screening signal is binary. Request the size ceiling via the existing
        sizing formula, never using the observed outcome as a prediction.
        """
        account = Account(limits.initial, limits.initial)
        n = len(self.op)
        deadline = hours * HORIZON // STEP
        step = last = 0
        best = 0.
        curve = np.full(n, account.cash, dtype=float) if detailed else None
        t, op, low = self.t, self.op, self.low
        while step < len(hits):
            i = int(hits[step])
            step += 1
            before = account.cash
            _, buy = trial_entry(account, float(t[i]), float(op[i]), float(self.move[i]), limits)
            if buy is None:
                continue
            if detailed:
                curve[last:i] = before
            threshold = account.entry * (1 - limits.stop)
            end = self.next_open[i+deadline] if i+deadline < n else n
            crosses = np.flatnonzero(low[i:end] <= threshold)
            j = int(i + crosses[0]) if len(crosses) else int(end)
            if detailed:
                curve[i:j] = account.cash + account.qty * self.close[i:j] * (1 - limits.drag) * (1 - limits.fee)
            if j == n:
                # An unfinished position is marked at the final observed close after exit costs.
                last = n
                break
            when = float(t[j])
            price = float(op[j])
            if len(crosses) and price > threshold:
                when += STEP - 1
                price = float(low[j]) if adverse else threshold
            # Longer terms are research scenarios. Only check the time exit at
            # the selected deadline, but honor a prior stop at any horizon.
            result = account.protect(when, price, limits, 0)
            if not result or not result[1] or account.qty:
                raise ValueError("Expected a closed position")
            best = max(best, account.cash - before)
            last = j
            if step < len(hits) and hits[step] <= j:
                step = int(np.searchsorted(hits, j, side="right"))

        value = account.cash
        if account.qty:
            value = float(account.equity(self.close[np.flatnonzero(self.available)[-1]], limits))
        ratio = value / limits.initial
        stats = dict(net=ratio-1, cagr=ratio**(1/self.years)-1, closed=account.closed, wins=account.wins,
                     open=bool(account.qty), best_krw=best, pnl=value-limits.initial,
                     trimmed_cagr=((value-best)/limits.initial)**(1/self.years)-1)
        if detailed:
            curve[last:] = account.cash
            valid = np.flatnonzero(np.isfinite(curve))
            # Observe equity at available five-minute closes only.
            stats["drawdown"] = metrics(curve[valid], limits.initial)["drawdown"]
            if not np.isclose(curve[valid[-1]], value, atol=.001, rtol=0):
                raise ValueError("Incorrect final valuation")
            if self.years == 5:
                bounds = [int(datetime(y, 12, 27, tzinfo=KST).timestamp()) for y in range(2022, 2027)]
                levels = np.r_[limits.initial, curve[valid[np.searchsorted(t[valid], bounds)-1]]]
                stats["annual"] = (levels[1:] / levels[:-1] - 1).tolist()
        return stats


def select(learning, validation):
    """One finalist per duration. Never inspect the final test to choose a rule."""
    scores = {h: [] for h in HOURS}
    for rule in grid():
        hits = learning.events(rule)
        if len(hits) < MIN_TRADES:
            continue
        for h in HOURS:
            result = learning.evaluate(hits, h)
            if result["closed"] >= MIN_TRADES:
                scores[h].append((rule, result))

    finalists = {}
    for h, group in scores.items():
        ranked = sorted(group, key=lambda pair: pair[1]["trimmed_cagr"], reverse=True)
        finalists[h] = dict(eligible=len(group), train_target=sum(r["cagr"] >= TARGET for _, r in ranked),
                            max_train_cagr=max((r["cagr"] for _, r in ranked), default=None))
        ranked_validation = []
        for rule, train in ranked[:SHORTLIST]:
            test = validation.evaluate(validation.events(rule), h)
            if test["closed"] < MIN_TRADES:
                continue
            score = min(train["trimmed_cagr"], test["trimmed_cagr"])
            ranked_validation.append((score, rule, train, test))
        finalists[h]["compared"] = len(ranked_validation)
        if ranked_validation:
            score, rule, train, test = max(ranked_validation, key=lambda row: row[0])
            finalists[h].update(rule=asdict(rule), label=rule.label(), score=score, train=train, validation=test)
    return finalists


def evaluate_finalists(finalists, last_two, last_five):
    """No ranking here. Repeat identical dates with one assumption changed at a time."""
    results = {}
    for hours, row in finalists.items():
        if "rule" not in row:
            results[hours] = dict(**row, qualified=False)
            continue
        rule = Pattern(**row["rule"])
        holdout = last_two.events(rule)
        recent = last_two.evaluate(holdout, hours, detailed=True)
        stress = last_two.evaluate(holdout, hours, limits=STRESS, detailed=True)
        worst = last_two.evaluate(holdout, hours, adverse=True, detailed=True)
        lag = last_two.evaluate(last_two.events(rule, delay=1), hours, detailed=True)
        five = last_five.evaluate(last_five.events(rule), hours, detailed=True)
        stages = (row["train"], row["validation"], recent, five)
        checks = dict(target=all(r["cagr"] >= TARGET for r in stages),
                      trades=recent["closed"] >= MIN_TRADES,
                      without_best=all(r["trimmed_cagr"] > 0 for r in stages),
                      stress=all(r["net"] > 0 for r in (stress, worst, lag)))
        results[hours] = dict(**row, holdout=recent, doubled_slippage=stress, adverse_stop=worst,
                              delayed=lag, five_years=five, checks=checks, qualified=all(checks.values()))
    return results


def year_predictions(times, x, y, start, end, history):
    """Three years of hourly labels, reserving the last 90 days to estimate error."""
    cutoff = start - 90 * DAY
    valid = np.isfinite(x).all(axis=1)
    settled = valid & np.isfinite(y) & (times % HORIZON == 0)
    train = settled & (times >= history) & (times + HORIZON < cutoff - STEP)
    check = settled & (times >= cutoff) & (times + HORIZON < start - STEP)
    if not check.any():
        raise ValueError("No prior calibration interval")
    model = fit(x[train], y[train], times[train], half_life=365*DAY)
    validation = model.predict(x[check])
    review = entry_estimate(validation - y[check], validation > LIMITS.edge)
    test = valid & (times >= start) & (times < end)
    return test, model.predict(x[test]), dict(review, training=int(train.sum()))


def long_history(bars, x):
    """Offline control using the same 14→16→1 network. No production weights are loaded or saved."""
    t = bars[:, 0]
    y = candle_outcomes(bars)
    pred, margins = (np.full(len(t), np.nan) for _ in range(2))
    reviews = {}
    for year in range(2021, 2026):
        history, start, end = [int(datetime(k, 12, 27, tzinfo=KST).timestamp())
                               for k in (year-3, year, year+1)]
        test, prediction, review = year_predictions(t, x, y, start, end, history)
        pred[test], margins[test] = prediction, review["buffer"]
        reviews[year+1] = review
    result = dict(annual_fits=reviews)
    for name, start, years in (("five_years", START, 5), ("holdout", SPLIT, 2)):
        use = t >= start
        curve, info, _ = replay(bars[use], pred[use], margins=margins[use])
        stats = metrics(curve, LIMITS.initial)
        result[name] = dict(stats, cagr=(1+stats["net"])**(1/years)-1,
                            closed=info["closed"], wins=info["wins"], open=info["open"])
    return result


def research(bars, x):
    if not np.array_equal(bars[:, 0], np.arange(BEGIN, END, STEP)) or len(x) != len(bars):
        raise ValueError("Expected the complete eight-year grid")
    i, j = np.searchsorted(bars[:, 0], [START, SPLIT])
    finalists = select(Period(bars[:i], x[:i], 3), Period(bars[i:j], x[i:j], 3))
    eligible = [h for h in HOURS if "score" in finalists[h]]
    selected = max(eligible, key=lambda h: finalists[h]["score"]) if eligible else None
    results = evaluate_finalists(finalists, Period(bars[j:], x[j:], 2), Period(bars[i:], x[i:], 5))
    return dict(market="KRW-XRP", start=BEGIN, validation=START, holdout=SPLIT, end=END,
                target=TARGET, patterns=sum(1 for _ in grid()), hours=HOURS, limits=asdict(LIMITS),
                candles=int(np.isfinite(bars[:, 1]).sum()), valid_inputs=int(np.isfinite(x[:, 0]).sum()),
                grid_sha256=hashlib.sha256(bars.tobytes()).hexdigest(),
                selected_hours=selected, candidates=results, qualified=sum(r["qualified"] for r in results.values()),
                neural_control=long_history(bars, x))


def main():
    bars = load_bars(Path("storage/backtests"), BEGIN, END)
    print(json.dumps(research(bars, features(bars)), ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
