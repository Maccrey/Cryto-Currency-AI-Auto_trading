"""One-hour price forecasts. Never grade a replay as an issued forecast."""
from __future__ import annotations

import json
import math

import numpy as np

from app.ai.data import HORIZON, STEP, WEEK, Window

GRACE = 15  # seconds allowed for the first quote at or after the target


def won(price):
    return math.floor(price + .5)


def implied_won(price, prediction, factor):
    """Undo the same round-trip costs as the trade policy, without another model."""
    if prediction is None or not math.isfinite(prediction) or prediction <= -1:
        return None
    price = price * (1 + prediction) / factor
    return won(price) if math.isfinite(price) and price >= .5 else None


def price_info(base, move, features, extra, error80=None):
    value = base * math.exp(float(move))
    if not math.isfinite(value) or value < .5:
        return None
    return dict(raw=value, base=float(base), change=math.expm1(float(move)),
                momentum=math.expm1(float(features[1])), volume_ratio=math.exp(float(extra[5])),
                vwap_gap=math.expm1(float(extra[-1])), error80=error80)


def replay_points(w: Window, predicted, factor, *, price=None):
    """Only previously unseen test-fold outputs. Never use the fitted full-week model."""
    rows = []
    ts = w.ticks[:, 0]
    for i in np.flatnonzero(np.isfinite(price.forecasts if price is not None else predicted)):
        a = w.starts[i]
        if a == len(ts) or ts[a] - w.boundaries[i] > GRACE:
            continue
        due = ts[a] + HORIZON
        b = np.searchsorted(ts, due)
        if b == len(ts) or ts[b] > due + GRACE:
            continue
        if price is not None:
            detail = price_info(price.base[i], price.forecasts[i], w.features[i], price.extra[i])
            if detail:
                rows.append([int(ts[a]), won(detail["raw"]), float(w.ticks[b, 1]), detail])
        else:
            estimate = implied_won(w.ticks[a, 1], predicted[i], factor)
            if estimate is not None:
                rows.append([int(ts[a]), estimate, float(w.ticks[b, 1])])
    return rows


def issue(db, now, price, prediction, cutoff, factor, *, detail=None):
    estimate = won(detail["raw"]) if detail else implied_won(price, prediction, factor)
    if estimate is None:
        return False
    bucket = int(now // STEP) * STEP
    # A restart or a refit in this bucket must not move the existing dot.
    created = db.execute("""INSERT INTO price_forecasts(bucket,issued,due,cutoff,base,estimate)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(bucket) DO NOTHING""",
                      (bucket, now, now + HORIZON, cutoff, price, estimate)).rowcount > 0
    if created and detail:
        db.execute("INSERT INTO price_details VALUES(?,?)", (bucket, json.dumps(detail, allow_nan=False)))
    return created


def settle(db, now):
    """Use the earliest eligible quote, even when catching up after a restart."""
    pending = db.execute("SELECT bucket,due FROM price_forecasts WHERE settled=0 AND due<=?", (now,)).fetchall()
    for bucket, due in pending:
        row = db.execute("SELECT ts,price FROM ticks WHERE ts>=? AND ts<=? ORDER BY ts LIMIT 1",
                         (due, min(now, due + GRACE))).fetchone()
        if row or now > due + GRACE:
            db.execute("UPDATE price_forecasts SET settled=1,observed=?,actual=? WHERE bucket=?",
                       (*(row or (None, None)), bucket))
    return bool(pending)


def summary(db, source, now, cutoff):
    if source == "live":
        rows = db.execute("""SELECT f.issued,f.estimate,f.actual,d.details FROM price_forecasts f
                             LEFT JOIN price_details d ON f.bucket=d.bucket
                             WHERE f.due>=? AND f.issued<=? ORDER BY f.bucket""", (now-WEEK, now))
    elif source == "replay":
        saved = db.execute("SELECT replay FROM price_replays WHERE cutoff=?", (cutoff,)).fetchone()
        rows = json.loads(saved[0]) if saved else []
    else:
        raise ValueError("Unknown forecast source")
    points = []
    hits = misses = missing = pending = absolute = 0
    direct = repeated = 0
    intervals = inside = inside_fixed = 0
    model_error = base_error = 0.
    for issued, estimate, actual, *rest in rows:
        detail = rest[0] if rest else None
        if detail and source == "live":
            detail = json.loads(detail)
        due = issued + HORIZON
        if actual is None:
            if now > due + GRACE:
                missing += 1
                continue
            status = "pending"
            pending += 1
        else:
            if detail:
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
            actual = won(actual)
            error = abs(estimate - actual)
            absolute += error
            status = "hit" if error == 0 else "miss"
            hits += int(error == 0)
            misses += int(error != 0)
        points.append(dict(issued=int(issued), due=int(due), estimate=estimate, actual=actual,
                           status=status, **(detail or {})))
    scored = hits + misses
    comparison = dict(count=direct, same=repeated, mae=model_error/direct if direct else None,
                      baseline_mae=base_error/direct if direct else None)
    return dict(source=source, cutoff=cutoff, hits=hits, misses=misses, pending=pending, missing=missing,
                accuracy=hits / scored if scored else None, mae=absolute / scored if scored else None,
                comparison=comparison, points=points,
                intervals=dict(count=intervals, inside=inside, fixed=inside_fixed))
