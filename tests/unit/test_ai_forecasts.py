from contextlib import closing
from dataclasses import asdict, replace
import json

import numpy as np
import pytest

from app.ai import target_windows
from app.ai.data import DAY, HORIZON, LOOKBACK, STEP, WEEK, connect, windows
from app.ai.forecasts import GRACE, implied_won, issue, replay_points, settle, summary
from app.ai.model import Network, VERSION
from app.ai.policy import Limits
from app.ai.retention import KEEP_QUOTES, maintain
from app.ai.runtime import Engine
from app.core.settings import load_settings


T = 1_790_100_000 // STEP * STEP
DUE = T + HORIZON


def test_single_model_round_trip_conversion_and_rounding():
    limits = Limits()
    predicted = (1027 / 1014) * limits.factor - 1
    assert implied_won(1014, predicted, limits.factor) == 1027
    assert implied_won(1000, limits.factor - 1, limits.factor) == 1000
    assert implied_won(1000.5, 0, 1) == 1001
    for invalid in (None, -1, np.nan, np.inf):
        assert implied_won(1000, invalid, limits.factor) is None


def test_issued_estimate_is_immutable_until_first_valid_target_quote(tmp_path):
    with closing(connect(tmp_path)) as db, db:
        assert issue(db, T, 1000, .002, T-STEP, 1)
        assert not issue(db, T+10, 800, .4, T, 1)
        db.execute("INSERT INTO ticks VALUES(?,?,?)", (DUE-1, 900, 0))
        assert not settle(db, DUE-1)
        stats = summary(db, "live", DUE-1, T)
        assert stats["accuracy"] is None and stats["mae"] is None and stats["pending"] == 1
        assert stats["points"][0] == dict(issued=T, due=DUE, estimate=1002, actual=None, status="pending")
    with closing(connect(tmp_path)) as db, db:
        db.executemany("INSERT INTO ticks VALUES(?,?,0)", [(DUE+2, 1001.7), (DUE+5, 980)])
        assert settle(db, DUE+90)
        assert not settle(db, DUE+200)
        stats = summary(db, "live", DUE+200, T)
        assert stats["accuracy"] == 1 and stats["mae"] == 0 and stats["pending"] == 0
        assert stats["points"][0]["status"] == "hit"
        assert db.execute("SELECT observed FROM price_forecasts").fetchone()[0] == DUE+2


def test_pending_and_missing_do_not_inflate_or_depress_hit_rate(tmp_path):
    with closing(connect(tmp_path)) as db, db:
        for i in range(3):
            assert issue(db, T+i*STEP, 1000, 0, T-STEP, 1)
        db.executemany("INSERT INTO ticks VALUES(?,?,0)", [(DUE, 1000), (DUE+STEP+GRACE, 996),
                                                        (DUE+2*STEP+GRACE+1, 1000)])
        now = DUE+2*STEP+40
        assert issue(db, now, 1020, .01, T, 1)
        settle(db, now)
        result = summary(db, "live", now, T)
        assert [p["status"] for p in result["points"]] == ["hit", "miss", "pending"]
        assert result["accuracy"] == .5 and result["mae"] == 2
        assert result["hits"] == result["misses"] == result["missing"] == result["pending"] == 1
        assert not summary(db, "live", now+WEEK+HORIZON+100, T)["points"]


def test_replay_uses_original_held_out_predictions_and_skips_unmatured(tmp_path):
    ts = np.arange(T, T+DAY, 15.)
    price = np.full(len(ts), 1000.)
    boundary = T+LOOKBACK*STEP
    price[ts == boundary+HORIZON] = 1003
    w = windows(np.column_stack((ts, price, np.zeros_like(ts))), T+DAY)
    signals = np.full(len(w.valid), np.nan)
    signals[LOOKBACK] = .003
    signals[-2:] = .01
    points = replay_points(w, signals, 1)
    assert points == [[boundary, 1003, 1003]]
    with closing(connect(tmp_path)) as db, db:
        db.execute("INSERT INTO price_replays VALUES(?,?)", (T+DAY, json.dumps(points)))
        assert not summary(db, "live", T+DAY, T+DAY)["points"]
        assert not summary(db, "replay", T+DAY, T)["points"]
        assert summary(db, "replay", T+DAY, T+DAY)["accuracy"] == 1
        with pytest.raises(ValueError):
            summary(db, "other", T+DAY, T)


def test_engine_records_the_trading_prediction_once_including_holds(tmp_path, monkeypatch):
    cfg = replace(load_settings(), storage_dir=tmp_path, auto_trading_enabled=True)
    engine = Engine(cfg)
    network = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16), np.zeros(16), -.8)
    engine.model, engine.cutoff = network, T-STEP
    calls = []
    predict = network.predict

    def count(x):
        calls.append(1)
        return predict(x)

    monkeypatch.setattr(network, "predict", count)
    with closing(connect(engine.root)) as db:
        db.executemany("INSERT INTO ticks VALUES(?,1000,1)", [(t,) for t in range(T-LOOKBACK*STEP, T, 15)])
        engine.on_tick(db, T+1, 1000, 100, 0)
        engine.on_tick(db, T+4, 900, 110, 0)
        decision = engine.decision
        assert decision.side == "hold" and calls == [1]
        row = summary(db, "live", T+4, engine.cutoff)["points"][0]
        assert row["estimate"] == implied_won(1000, decision.prediction, engine.limits.factor)
        assert row["due"] == DUE+1
        engine.on_tick(db, DUE+2, 1004, 200, 0)
        assert summary(db, "live", DUE+2, T)["points"][0]["status"] == "pending"
        assert target_windows.ready(db, DUE+STEP) is None
        end = DUE+1+STEP
        with db:
            job = target_windows.ready(db, end)
            assert target_windows.complete(db, job, [(DUE+2, 1004.)], end)
        assert summary(db, "live", end, T)["points"][0]["status"] == "miss"


def test_cleanup_tracks_forecasts_and_model_snapshots(tmp_path):
    with closing(connect(tmp_path)) as db:
        network = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16), np.zeros(16), 0.)
        report = dict(version=VERSION, cutoff=T, samples=1000, limits=asdict(Limits()))
        with db:
            db.execute("INSERT INTO models VALUES(?,?,?,?)", (T, T, json.dumps(report), network.dumps()))
            db.executemany("INSERT INTO price_replays VALUES(?, '[]')", [(T,), (T-DAY,)])
            issue(db, T-KEEP_QUOTES-HORIZON-1, 1000, 0., T, 1)
            issue(db, T, 1000, 0., T, 1)
        maintain(db)
        assert db.execute("SELECT cutoff FROM price_replays").fetchall() == [(T,)]
        assert db.execute("SELECT issued FROM price_forecasts").fetchall() == [(T,)]
