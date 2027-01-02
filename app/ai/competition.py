"""Prospective, paired trials of frozen models. Candidate forecasts never place orders."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json

import numpy as np

from app.ai.data import DAY, HORIZON, STEP
from app.ai.model import Network, SUPPORTED, simulate

MIN_PAIRS = 144
MIN_SIDE = 12
MAX_TRIAL = 2*DAY
KST = timezone(timedelta(hours=9))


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
        review = json.loads(comparison)
        if "last_decision" not in review:
            review["last_decision"] = previous_decision(db, reviewed)
        report.update(competition=review, reviewed=reviewed, learned=learned)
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


def shortfalls(scores):
    return [f"{name} {scores[key]}건 / 최소 {minimum}건" for key, name, minimum in (
        ("paired", "두 예측의 채점 완료", MIN_PAIRS), ("up", "실제 상승", MIN_SIDE),
        ("down", "실제 하락", MIN_SIDE)) if scores[key] < minimum]


def reasons(scores):
    """One source of truth for the gate, the dashboard and Telegram."""
    missing = shortfalls(scores)
    if missing:
        return missing
    old, new = scores["current"], scores["challenger"]
    issues = []
    for key, label in (("price", "1시간 가격"), ("direction", "4시간 방향")):
        if new[key] < old[key]:
            issues.append(f"{label}을 {old[key]-new[key]}건 덜 맞혔습니다.")
    if all(old[k] == new[k] for k in ("price", "direction")):
        issues.append("가격과 방향 모두 맞힌 건수가 같아 개선이 없었습니다.")
    if new["balanced"] < old["balanced"]:
        issues.append("상승과 하락을 반씩 반영한 적중률이 낮아졌습니다.")
    if new["mae"] > old["mae"]:
        issues.append("예상 가격의 평균 오차가 커졌습니다.")
    if new["net"] < old["net"]:
        issues.append("비용을 뺀 모의 수익률이 낮아졌습니다.")
    if new["drawdown"] > old["drawdown"]:
        issues.append("모의 계좌의 최대 낙폭이 커졌습니다.")
    return issues


def decide(scores):
    if shortfalls(scores):
        return "collecting"
    return "retained" if reasons(scores) else "promoted"


def model_name(db, cutoff):
    row = db.execute("SELECT json_extract(report,'$.version') FROM models WHERE cutoff=?", (cutoff,)).fetchone()
    stamp = datetime.fromtimestamp(cutoff, KST).strftime("%Y-%m-%d %H:%M KST")
    return f"{row[0] if row else '버전 기록 없음'} · {stamp}"


def decision(db, when, active, evaluated, status, scores):
    # Freeze the names before the next candidate replaces the evaluated one.
    return dict(at=when, status=status, incumbent=model_name(db, active), proposed=model_name(db, evaluated),
                reasons=reasons(scores), **{k: scores[k] for k in
                    ("paired", "up", "down", "current", "challenger") if k in scores})


def previous_decision(db, reviewed):
    """Recover the last completed trial on upgrade, never a partial hourly review."""
    row = db.execute("""SELECT reviewed,comparison FROM model_reviews WHERE reviewed<=?
                         AND json_extract(comparison,'$.status') IN ('promoted','retained','insufficient')
                         ORDER BY reviewed DESC LIMIT 1""", (reviewed,)).fetchone()
    if not row:
        return None
    info = json.loads(row[1])
    if info.get("last_decision"):
        return info["last_decision"]
    if not info.get("evaluated"):
        return None
    old = db.execute("SELECT active FROM model_trials WHERE candidate=? LIMIT 1", (info["evaluated"],)).fetchone()
    if not old:
        return None
    return decision(db, row[0], old[0], info["evaluated"], info["status"], info)


def calls(db, active, candidate, cutoff):
    """Match issuance, model and price exactly. Each target has its own settlement clock."""
    return db.execute("""SELECT t.bucket,f.estimate,
                                CASE WHEN f.settled=1 AND f.observed<? AND p.result IS NOT NULL
                                     THEN f.actual END,p.result,d.base,d.probability,
                                CASE WHEN d.settled=1 AND d.observed<? THEN d.actual END,
                                t.level,t.up,t.active_net,t.candidate_net,t.active_margin,t.candidate_margin
                         FROM model_trials t JOIN price_forecasts f USING(bucket)
                         JOIN price_windows p USING(bucket) JOIN direction_forecasts d USING(bucket)
                         WHERE t.active=? AND t.candidate=? AND t.issued>=? AND t.issued=f.issued
                           AND t.issued=d.issued AND f.cutoff=t.active AND d.cutoff=t.active
                           AND d.base=f.base AND t.issued<? ORDER BY t.bucket""",
                      (cutoff, cutoff, active, candidate, max(active, candidate)+STEP, cutoff))


def progress(db, active, candidate, now):
    """Show early price scores without counting them as completed four-hour pairs."""
    price = dict(count=0, current=0, challenger=0)
    direction = dict(count=0, current=0, challenger=0)
    paired = up = down = 0
    for _, old, mean, result, base, prob, final, new, other, *_ in calls(db, active, candidate, now):
        if mean is not None:
            levels = json.loads(result)["levels"]
            price["count"] += 1
            price["current"] += old in levels
            price["challenger"] += new in levels
        if final is not None:
            direction["count"] += 1
            direction["current"] += final != base and (prob >= .5) == (final > base)
            direction["challenger"] += final != base and (other >= .5) == (final > base)
            if mean is not None:
                paired += 1
                up += final > base
                down += final < base
    return dict(paired=paired, rises=up, falls=down, price=price, direction=direction)


def paired(db, w, limits, active, candidate):
    rows = [r for r in calls(db, active, candidate, int(w.boundaries[-1]))
            if r[2] is not None and r[6] is not None]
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
                 equal_sides=report["direction"].get("equal_sides", False),
                 samples=report["samples"], losses=report["reflection"]["losses"])
    if previous is None:
        return dict(**stats, active=cutoff, candidate=None, status="initial", paired=0, validated=cutoff)
    active = previous["cutoff"]
    prior = previous.get("competition", {})
    stats["last_decision"] = prior.get("last_decision")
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
        stats["last_decision"] = decision(db, cutoff, active, candidate, status, scores)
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
