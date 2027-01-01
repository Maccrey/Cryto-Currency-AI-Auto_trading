"""One-hour price forecasts. Never grade a replay as an issued forecast."""
from __future__ import annotations

import json
import math

import numpy as np

from app.ai import price_levels
from app.ai.data import HORIZON, STEP, WEEK, Window
from app.ai.target_windows import WINDOW

ISSUE_GRACE = 15
GRACE = 15  # Legacy single-quote records only. New records use the entire target window.


def won(price):
    return math.floor(price + .5)


def implied_won(price, prediction, factor):
    """Undo the same round-trip costs as the trade policy, without another model."""
    if prediction is None or not math.isfinite(prediction) or prediction <= -1:
        return None
    price = price * (1 + prediction) / factor
    return int(price_levels.quote(price)) if math.isfinite(price) and price >= .5 else None


def price_info(base, move, features, extra, error80=None, *, rule=1):
    value = base * math.exp(float(move))
    if not math.isfinite(value) or value < .5:
        return None
    level = int(price_levels.submit(value, extra, rule))
    if level <= 0:
        return None
    return dict(raw=value, base=float(base), change=math.expm1(float(move)),
                level=level, unit=int(price_levels.unit(level)), rule=rule,
                learned=math.expm1(float(move - price_levels.reference(extra))),
                momentum=math.expm1(float(features[1])), volume_ratio=math.exp(float(extra[5])),
                vwap_gap=math.expm1(float(extra[-1])), error80=error80)


def replay_points(w: Window, predicted, factor, *, price=None):
    """Only previously unseen test-fold outputs. Never use the fitted full-week model."""
    rows = []
    ts = w.ticks[:, 0]
    for i in np.flatnonzero(np.isfinite(price.forecasts if price is not None else predicted)):
        a = w.starts[i]
        if a == len(ts) or ts[a] - w.boundaries[i] > ISSUE_GRACE:
            continue
        due = ts[a] + HORIZON
        b = np.searchsorted(ts, due)
        windowed = price is not None and price.traded is not None
        if not windowed and (b == len(ts) or ts[b] > due + GRACE):
            continue
        if price is not None:
            if not np.isfinite(price.actual[i]) or not price.observed[i] < w.boundaries[-1]:
                continue
            detail = price_info(price.base[i], price.forecasts[i], w.features[i], price.extra[i],
                                rule=int(price.rules[i]))
            if detail:
                if price.chosen is not None and np.isfinite(price.chosen[i]):
                    detail.update(level=int(price.chosen[i]), unit=int(price_levels.unit(price.chosen[i])),
                                  touch=float(price.chance[i]))
                if windowed:
                    levels = price.traded[i]
                    if not levels:
                        continue
                    detail["window"] = dict(trades=int(price.count[i]), low=float(min(levels)),
                                            high=float(max(levels)), hit=detail["level"] in levels,
                                            flat_hit=detail["base"] in levels)
                rows.append([int(ts[a]), detail["level"], float(price.actual[i]), detail])
        else:
            estimate = implied_won(w.ticks[a, 1], predicted[i], factor)
            if estimate is not None:
                rows.append([int(ts[a]), estimate, float(w.ticks[b, 1])])
    return rows


def issue(db, now, price, prediction, cutoff, factor, *, detail=None, windowed=False):
    estimate = detail["level"] if detail else implied_won(price, prediction, factor)
    if estimate is None:
        return False
    bucket = int(now // STEP) * STEP
    # A restart or a refit in this bucket must not move the existing dot.
    created = db.execute("""INSERT INTO price_forecasts(bucket,issued,due,cutoff,base,estimate)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(bucket) DO NOTHING""",
                      (bucket, now, now + HORIZON, cutoff, price, estimate)).rowcount > 0
    if created and detail:
        db.execute("INSERT INTO price_details VALUES(?,?)", (bucket, json.dumps(detail, allow_nan=False)))
    if created and windowed:
        db.execute("INSERT INTO price_windows(bucket) VALUES(?)", (bucket,))
    return created


def settle(db, now):
    """Use the earliest eligible quote, even when catching up after a restart."""
    pending = db.execute("""SELECT bucket,due FROM price_forecasts WHERE settled=0 AND due<=?
                            AND bucket NOT IN (SELECT bucket FROM price_windows)""", (now,)).fetchall()
    updated = False
    for bucket, due in pending:
        row = target_quote(db, due, now)
        if row or now > due + GRACE:
            db.execute("UPDATE price_forecasts SET settled=1,observed=?,actual=? WHERE bucket=?",
                       (*(row or (None, None)), bucket))
            updated = True
    return updated


def target_quote(db, due, now):
    return db.execute("SELECT ts,price FROM ticks WHERE ts>=? AND ts<=? ORDER BY ts LIMIT 1",
                      (due, min(now, due + GRACE))).fetchone()


def paired_scores(rows):
    """All three prices belong to the same issued forecast. A flat call on a move is a miss."""
    if not rows:
        return dict(count=0)
    base, prediction, actual = np.asarray([row[:3] for row in rows], dtype=float).T
    change = actual - base
    error = np.abs(prediction - actual)
    moving = change != 0
    return dict(count=len(rows), hits=sum(int(v[3]) if len(v)>3 else int(v[1]==v[2]) for v in rows),
                flat_hits=sum(int(v[4]) if len(v)>3 else int(v[0]==v[2]) for v in rows),
                same=int((prediction == base).sum()), mae=float(error.mean()),
                flat_mae=float(abs(change).mean()), relative=float(np.mean(error/actual)),
                moving=int(moving.sum()),
                direction=int((np.sign(prediction[moving]-base[moving]) == np.sign(change[moving])).sum()))


def summary(db, source, now, cutoff):
    if source == "live":
        rows = db.execute("""SELECT f.issued,f.estimate,f.actual,d.details,f.base,f.settled,w.bucket,w.result
                             FROM price_forecasts f
                             LEFT JOIN price_details d ON f.bucket=d.bucket
                             LEFT JOIN price_windows w ON f.bucket=w.bucket
                             WHERE f.due>=? AND f.issued<=? ORDER BY f.bucket""", (now-WEEK, now))
    elif source == "replay":
        saved = db.execute("SELECT replay FROM price_replays WHERE cutoff=?", (cutoff,)).fetchone()
        rows = json.loads(saved[0]) if saved else []
    else:
        raise ValueError("Unknown forecast source")
    # Keep the old dots inspectable, but never pool the two scoring rules.
    rows = list(rows)
    windowed = any(row[6] is not None if source == "live" else
                   len(row) > 3 and "window" in row[3] for row in rows)
    points = []
    comparable, quoted = [], []
    previous = dict(hits=0, count=0, pending=0, missing=0)
    hits = misses = missing = pending = absolute = 0
    direct = repeated = 0
    intervals = inside = inside_fixed = 0
    model_error = base_error = 0.
    for issued, estimate, actual, *rest in rows:
        detail = rest[0] if rest else None
        if detail and source == "live":
            detail = json.loads(detail)
        due = issued + HORIZON
        if source == "live" and rest[3] is not None:
            window = json.loads(rest[4]) if rest[4] else {}
            window.pop("levels", None)
            detail = dict(detail or {"base": rest[1]}, window=window)
        window = (detail or {}).get("window")
        if windowed and window is None:
            if actual is None:
                if now > due + GRACE or (source == "live" and rest[2]):
                    previous["missing"] += 1
                    continue
                previous["pending"] += 1
                status = "pending"
            else:
                actual = won(actual)
                previous["count"] += 1
                previous["hits"] += int(actual == estimate)
                status = "hit" if actual == estimate else "miss"
            points.append(dict(issued=int(issued), due=int(due), estimate=estimate, actual=actual,
                               status=status, **(detail or {})))
            continue
        if actual is None:
            if (window is None and now > due + GRACE) or (source == "live" and rest[2]):
                missing += 1
                continue
            status = "pending"
            pending += 1
        else:
            if detail and "raw" in detail:
                direct += 1
                repeated += int(estimate == won(detail["base"]))
                model_error += abs(detail["raw"] - actual)
                base_error += abs(detail["base"] - actual)
                # Score only widths actually recorded at issue, before rounding.
                if detail.get("base_error80") is not None and detail.get("error80") is not None:
                    deviation = abs(math.log(actual / detail["raw"]))
                    intervals += 1
                    inside += int(deviation <= detail["error80"])
                    inside_fixed += int(deviation <= detail["base_error80"])
            if window is None:
                actual = won(actual)
            hit = window["hit"] if window is not None else estimate == actual
            base = rest[1] if source == "live" else detail.get("base") if detail else None
            if base is not None and actual > 0:
                sample = (won(base), estimate, actual, hit,
                          window["flat_hit"] if window is not None else won(base) == actual)
                comparable.append(sample)
                if detail and "rule" in detail:
                    quoted.append(sample)
            error = abs(estimate - actual)
            absolute += error
            status = "hit" if hit else "miss"
            hits += int(hit)
            misses += int(not hit)
        points.append(dict(issued=int(issued), due=int(due), estimate=estimate, actual=actual,
                           status=status, **(detail or {})))
    scored = hits + misses
    comparison = dict(count=direct, same=repeated, mae=model_error/direct if direct else None,
                      baseline_mae=base_error/direct if direct else None)
    benchmark = paired_scores(comparable)
    return dict(source=source, cutoff=cutoff, hits=hits, misses=misses, pending=pending, missing=missing,
                accuracy=hits / scored if scored else None, mae=absolute / scored if scored else None,
                benchmark=benchmark, quoted=paired_scores(quoted), previous=previous,
                windowed=windowed, window_seconds=WINDOW if windowed else 0,
                comparison=comparison, points=points,
                intervals=dict(count=intervals, inside=inside, fixed=inside_fixed))
