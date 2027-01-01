"""Daily realized results by target date in Korea. Never include a replay or a pending call."""
from __future__ import annotations

import json
from app.ai.data import DAY, WEEK

KST = 9*3600


def day_start(t):
    return int((t+KST)//DAY)*DAY-KST


def grouped(db, start, stop):
    rows = db.execute("""
        SELECT stamp, SUM(price_n), SUM(price_hits), SUM(flat_hits), SUM(dir_n), SUM(dir_hits) FROM (
            SELECT CAST((f.due+32400)/86400 AS INTEGER)*86400-32400 AS stamp,
                   1 AS price_n, json_extract(p.result,'$.hit') AS price_hits,
                   json_extract(p.result,'$.flat_hit') AS flat_hits, 0 AS dir_n, 0 AS dir_hits
            FROM price_forecasts f JOIN price_windows p USING(bucket)
            WHERE f.due>=? AND f.due<? AND f.settled=1 AND f.actual IS NOT NULL AND p.result IS NOT NULL
            UNION ALL
            SELECT CAST((due+32400)/86400 AS INTEGER)*86400-32400, 0, 0, 0, 1,
                   (probability>=.5 AND actual>base) OR (probability<.5 AND actual<base)
            FROM direction_forecasts
            WHERE due>=? AND due<? AND settled=1 AND actual IS NOT NULL
        ) GROUP BY stamp ORDER BY stamp""", (start, stop, start, stop))
    return rows.fetchall()


def archive(db, cutoff):
    # Refresh whole days before tick cleanup, even if the API was never opened.
    rows = grouped(db, day_start(cutoff-WEEK), day_start(cutoff))
    db.executemany("INSERT OR REPLACE INTO accuracy_days VALUES(?,?,?,?,?,?)", rows)
    db.execute("DELETE FROM accuracy_days WHERE day<?", (day_start(cutoff)-365*DAY,))


def summary(db, now, review):
    first = day_start(now)-29*DAY
    days = {row[0]: row for row in db.execute("SELECT * FROM accuracy_days WHERE day>=?", (first,))}
    for row in grouped(db, day_start(now-WEEK)+DAY, now):
        days[row[0]] = row
    series = [dict(day=t, price=n, hits=h, flat=f, direction=d, correct=c)
              for t,n,h,f,d,c in sorted(days.values())]
    trial = None
    if review and review.get("candidate"):
        args = (review["active"], review["candidate"])
        row = db.execute("""SELECT issued,level,up,details,json_extract(m.report,'$.version')
                            FROM model_trials t JOIN models m ON m.cutoff=t.candidate
                            WHERE t.active=? AND t.candidate=?
                            ORDER BY bucket DESC LIMIT 1""", args).fetchone()
        if row:
            trial = dict(issued=row[0], level=row[1], up=row[2], version=row[4], **json.loads(row[3]))
            trial["paired"] = db.execute("""SELECT count(*) FROM model_trials t JOIN price_forecasts p USING(bucket)
                    JOIN direction_forecasts d USING(bucket) WHERE t.active=? AND t.candidate=?
                    AND t.issued=d.issued AND t.issued=p.issued AND p.actual IS NOT NULL AND d.actual IS NOT NULL
                    AND d.cutoff=t.active AND p.cutoff=t.active""", args).fetchone()[0]
    return dict(days=series, trial=trial)
