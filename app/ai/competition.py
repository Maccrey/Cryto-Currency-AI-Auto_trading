"""Prospective, paired trials of frozen models. Candidate forecasts never place orders."""
from __future__ import annotations

from dataclasses import asdict
import json

import numpy as np

from app.ai.data import DAY, HORIZON, STEP
from app.ai.model import Network, SUPPORTED, simulate

MIN_PAIRS = 144
MAX_TRIAL = 2*DAY


def review_time(report):
    return report.get("reviewed", report["cutoff"])


def load(db, reviewed):
    row = db.execute("""SELECT m.created, m.report, m.weights, r.comparison, latest.created
                        FROM models latest LEFT JOIN model_reviews r ON latest.cutoff=r.reviewed
                        JOIN models m ON m.cutoff=coalesce(r.active,latest.cutoff)
                        WHERE latest.cutoff=?""", (reviewed,)).fetchone()
    if row is None:
        raise ValueError("Missing active model")
    created, raw, weights, comparison, learned = row
    report = json.loads(raw)
    if comparison:
        report.update(competition=json.loads(comparison), reviewed=reviewed, learned=learned)
    return Network.loads(weights), report, created


def incumbent(db, cutoff, limits):
    # Never treat the latest rejected training snapshot as the incumbent.
    rows = db.execute("SELECT cutoff,report FROM models WHERE cutoff<=? ORDER BY cutoff DESC",
                      (cutoff-STEP,))
    for t, blob in rows:
        info = json.loads(blob)
        if info.get("version") in SUPPORTED and info.get("limits") == asdict(limits):
            return load(db, t)[1]
    return None


def decide(scores):
    """Require improvement on at least one target, no loss on the other or on the demo replay."""
    if scores["paired"] < MIN_PAIRS or min(scores["up"], scores["down"]) < 12:
        return "collecting"
    old, new = scores["current"], scores["challenger"]
    if (new["price"] >= old["price"] and new["direction"] >= old["direction"]
            and new["price"]+new["direction"] > old["price"]+old["direction"]
            and new["balanced"] >= old["balanced"] and new["mae"] <= old["mae"]
            and new["net"] >= old["net"] and new["drawdown"] <= old["drawdown"]):
        return "promoted"
    return "retained"


def paired(db, w, limits, active, candidate):
    cutoff = int(w.boundaries[-1])
    rows = db.execute("""SELECT t.bucket,f.estimate,f.actual,p.result,d.base,d.probability,d.actual,
                                t.level,t.up,t.active_net,t.candidate_net,t.active_margin,t.candidate_margin
                         FROM model_trials t JOIN price_forecasts f USING(bucket)
                         JOIN price_windows p USING(bucket) JOIN direction_forecasts d USING(bucket)
                         WHERE t.active=? AND t.candidate=? AND t.issued>=? AND t.issued=f.issued
                           AND t.issued=d.issued AND f.cutoff=t.active AND d.cutoff=t.active
                           AND f.observed<? AND d.observed<? AND f.actual IS NOT NULL AND d.actual IS NOT NULL
                           AND p.result IS NOT NULL ORDER BY t.bucket""",
                      (active, candidate, max(active, candidate)+STEP, cutoff, cutoff)).fetchall()
    if not rows:
        return dict(paired=0, up=0, down=0)
    bucket, old, actual, results, base, up, final, level, prob, net, other, margin, other_margin = zip(*rows)
    rise = np.asarray(final) > base
    fall = np.asarray(final) < base
    levels = [set(json.loads(v)["levels"]) for v in results]
    indices = np.searchsorted(w.boundaries, bucket)
    if np.any(indices >= len(w.valid)) or not np.array_equal(w.boundaries[indices], bucket):
        raise ValueError("Trial not covered by the simulation")
    def score(estimates, probabilities, returns, margins):
        calls = np.asarray(probabilities) >= .5
        right = (rise & calls) | (fall & ~calls)
        balanced = .5*(right[rise].sum()/max(1,rise.sum()) + right[fall].sum()/max(1,fall.sum()))
        signals, buffers = np.full(len(w.valid), np.nan), np.zeros(len(w.valid))
        signals[indices], buffers[indices] = returns, margins
        demo = simulate(w, signals, limits, margins=buffers)
        return dict(price=sum(v in prices for v, prices in zip(estimates, levels, strict=True)),
                    direction=int(right.sum()), balanced=float(balanced),
                    mae=float(abs(np.asarray(estimates)-actual).mean()),
                    net=float(demo["net"]), drawdown=float(demo["drawdown"]), closed=int(demo["closed"]))
    return dict(paired=len(rows), up=int(rise.sum()), down=int(fall.sum()),
                current=score(old, up, net, margin), challenger=score(level, prob, other, other_margin))


def compare(db, w, limits, report):
    cutoff = int(report["cutoff"])
    previous = incumbent(db, cutoff, limits)
    stats = dict(latest=report["adaptation"], feedback=report["direction"]["feedback"],
                 samples=report["samples"], losses=report["reflection"]["losses"])
    if previous is None:
        return dict(**stats, active=cutoff, candidate=None, status="initial", paired=0, validated=cutoff)
    active = previous["cutoff"]
    prior = previous.get("competition", {})
    candidate = prior.get("candidate")
    eligible = report["adaptation"]["touch_ready"] and report["direction"]["ready"]
    # Only a completed fit with new, measured data can renew the review clock.
    observed = db.execute("""SELECT max(f.observed) FROM price_forecasts f JOIN price_windows p USING(bucket)
                         WHERE f.cutoff=? AND f.actual IS NOT NULL AND f.observed<? AND p.result IS NOT NULL""",
                          (active, cutoff)).fetchone()[0]
    validated = prior.get("validated", active)
    if observed and observed >= cutoff-HORIZON:
        validated = cutoff
    if candidate is None:
        return dict(**stats, active=active, candidate=cutoff if eligible else None,
                    paired=0, status="collecting" if eligible else "waiting", validated=validated)
    scores = paired(db, w, limits, active, candidate)
    status = decide(scores)
    if status == "collecting" and cutoff-candidate >= MAX_TRIAL:
        status = "insufficient"
    if status != "collecting":
        if status == "promoted":
            active = candidate
        candidate = cutoff if eligible else None
    return dict(**stats, **scores, status=status, active=active, candidate=candidate,
                evaluated=prior["candidate"], validated=validated)


def record(db, now, active, candidate, detail, net, other, margin, other_margin):
    if "up4" not in detail:
        return
    compact = {k: detail[k] for k in ("candidates", "regime", "touch") if k in detail}
    compact["touch_enabled"] = "touch" in detail
    db.execute("""INSERT OR IGNORE INTO model_trials VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
               (int(now//STEP)*STEP, now, active, candidate, detail["level"], detail["up4"],
                net, other, margin, other_margin, json.dumps(compact, allow_nan=False)))
