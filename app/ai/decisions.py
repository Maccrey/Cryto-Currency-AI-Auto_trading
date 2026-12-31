"""A bounded audit of actual five-minute demo decisions, separate from fills."""
from __future__ import annotations

from collections import Counter

from app.ai.data import STEP

REVIEW_HOURS = 14


def record(db, bucket, decision, price, limits, is_breakout, entry_buffer=0.):
    # A restart in the same bucket must not replace the first observation.
    db.execute("""INSERT INTO decision_log
                  (bucket, ts, cutoff, price, side, reason, prediction, edge, factor, breakout)
                  VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(bucket) DO NOTHING""",
               (bucket, decision.ts, decision.model_at, price, decision.side, decision.reason,
                decision.prediction, limits.edge + entry_buffer, limits.factor, int(is_breakout)))


def review(db, now):
    """Do not reconstruct missing decisions or count a simulation as an order."""
    end = int(now // STEP) * STEP
    rows = db.execute("""
        SELECT d.ts,d.side,d.reason,d.prediction,d.edge,d.price,d.factor,d.breakout,f.actual,f.settled
        FROM decision_log d LEFT JOIN price_forecasts f
          ON f.bucket=d.bucket AND f.issued=d.ts
        WHERE d.bucket>? AND d.bucket<=? ORDER BY d.bucket DESC
    """, (end - REVIEW_HOURS * 3600, end))
    counts, holds = Counter(), Counter()
    evaluated = positive = 0
    signals = []
    best = None
    first = latest = None
    for ts, side, reason, prediction, edge, price, factor, detected, actual, settled in rows:
        first = ts
        latest = latest or ts
        counts[side] += 1
        if side == "hold":
            holds[reason] += 1
            if reason in ("edge", "uncertainty") and settled and actual is not None:
                evaluated += 1
                positive += int(actual / price * factor > 1.)
        if (reason in ("edge", "uncertainty") and prediction is not None
                and (best is None or prediction > best["net"])):
            best = dict(ts=ts, net=prediction, edge=edge)
        if detected:
            # Same horizon as the chart. This simple close-to-close comparison
            # excludes stops and partial exits. It never enters the trade ledger.
            result = actual / price * factor - 1 if actual is not None else None
            signals.append(dict(ts=ts, side=side, reason=reason, prediction=prediction,
                                net=result, pending=settled == 0))
    return dict(hours=REVIEW_HOURS, first=first, latest=latest, count=counts.total(),
                buys=counts["buy"], sells=counts["sell"], holds=dict(holds.most_common()),
                best=best, breakouts=len(signals), recent=signals[:3],
                skipped=dict(evaluated=evaluated, positive=positive))
