from contextlib import closing
from dataclasses import asdict, replace
import json
import sqlite3

import numpy as np
import pytest

from app.ai import decisions
from app.ai.data import DAY, HORIZON, LOOKBACK, MARKET, STEP, WEEK, Window, connect, windows
from app.ai.model import LEGACY_VERSION, VERSION, Network, breakout, calibrate
from app.ai.policy import Account, Decision, Limits
from app.ai.portable import dump_model, load_model
from app.ai.retention import KEEP_QUOTES, maintain
from app.ai.runtime import Engine
from app.cli.review_ai_breakouts import evaluate
from app.core.settings import load_settings

T = 1_750_000_000 // HORIZON * HORIZON
L = Limits()
STRESS = replace(L, slippage=2 * L.slippage)


def network(adjustment=0.):
    return Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16),
                   np.zeros(16), -.5, adjustment)


def rally():
    times = np.arange(T - LOOKBACK * STEP, T, 15.)
    price = np.full(len(times), 1000.)
    turnover = np.ones(len(times))
    price[-30], price[-25] = 998, 1002
    price[-19:] = 1003
    turnover[-20:] = 2
    return np.column_stack([times, price, turnover])


def test_breakout_requires_range_high_and_turnover():
    x = windows(rally(), T).features[-1]
    assert breakout(x)
    for feature in (0, 8, 10):
        missing = x.copy()
        missing[feature] = 0
        assert not breakout(missing)
    wide = rally()
    wide[-30, 1] = 990
    assert not breakout(windows(wide, T).features[-1])


def test_cached_candles_match_detector_and_use_next_open_stop_and_gaps():
    def bar(batch):
        p = batch[:, 1]
        return [batch[0, 0], p[0], max(p), min(p), p[-1], batch[:, 2].sum()]

    inputs = [bar(batch) for batch in np.split(rally(), LOOKBACK)]
    future = [[T+i*STEP, 1005, 1005, 1005, 1005, 1] for i in range(13)]
    bars = np.asarray(inputs + future)
    bars[-1, 1:5] = 1010
    times, ratios = evaluate(bars, L)
    assert times.tolist() == [T] and ratios[0] == pytest.approx(1010 / 1005)
    bars[-5, 3] = 980
    assert evaluate(bars, L)[1][0] == pytest.approx(1 - L.stop)
    bars[-5, 1] = 985
    assert evaluate(bars, L)[1][0] == pytest.approx(985 / 1005)
    bars[-3:, 0] += STEP
    assert not len(evaluate(bars, L)[0])


def opportunities():
    times = np.arange(T - WEEK, T + STEP, STEP)
    n = len(times)
    x = np.zeros((n, 14))
    x[::12] = x[1::12] = windows(rally(), T).features[-1]
    w = Window(np.empty((0, 3)), times, np.arange(n), x, np.ones(n, bool))
    raw = np.where(times >= T - 5 * DAY, -.005, np.nan)
    y = np.full(n, .012)
    return w, raw, y


def test_calibration_purges_future_labels_and_counts_each_surge_once():
    w, raw, y = opportunities()
    adjusted, _, report = calibrate(w, y, raw, L, STRESS)
    assert report["samples"] == 119
    assert L.edge < report["adjustment"] <= L.stop
    # The fifth independent outcome has not yet settled at the sixth fold.
    i = np.searchsorted(w.boundaries, T - 5 * DAY + 5 * HORIZON)
    assert adjusted[i] == pytest.approx(raw[i])
    assert adjusted[i + 12] > L.edge
    assert adjusted[i + 14] == pytest.approx(raw[i + 14])
    cut = T - 2 * DAY
    y[w.boundaries + HORIZON >= cut - STEP] = -.03
    later, _, changed = calibrate(w, y, raw, L, STRESS)
    past = w.boundaries < cut + HORIZON
    np.testing.assert_array_equal(later[past], adjusted[past])
    assert changed["adjustment"] == 0


def test_one_winner_and_cost_sensitive_breakouts_cannot_raise_forecasts():
    w, raw, y = opportunities()
    for outcome in (-.001, .002):
        y[:] = outcome
        y[-25] = 1.
        _, scale, report = calibrate(w, y, raw, L, STRESS)
        assert .5 <= scale <= 1.5
        assert report["stress_trimmed"] < L.edge and report["adjustment"] == 0


def test_market_calibration_keeps_flat_costs_and_does_not_change_weak_breakouts():
    w, raw, y = opportunities()
    y[:] = L.factor - 1
    adjusted, scale, report = calibrate(w, y, raw, L, STRESS)
    assert scale == .5 and report["adjustment"] == 0
    assert adjusted[-12] == raw[-12]
    model = replace(network(), forecast_scale=scale, neutral=L.factor - 1)
    restored = load_model(dump_model(model, MARKET, L, T-STEP, T), MARKET, L)[0]
    np.testing.assert_allclose(restored.predict(w.features[-12:-1]), adjusted[-12:-1])
    assert adjusted[-2] == pytest.approx((raw[-2] + L.factor - 1) / 2)


def test_breakout_adjustment_uses_one_portable_prediction_and_preserves_limits():
    x = windows(rally(), T).features[-1]
    model = network(.009)
    data = dump_model(model, MARKET, L, T - STEP, T)
    restored, _, _ = load_model(data, MARKET, L)
    assert restored.predict(x) == pytest.approx(.004)
    assert restored.predict(np.zeros(14)) == pytest.approx(-.005)
    account = Account(L.initial, L.initial)
    assert account.decide(T, 1000, restored.predict(x), T-STEP, L.surge, L)[0].reason == "shock"
    assert account.decide(T+STEP, 1000, restored.predict(x), T, 0., L)[0].side == "buy"
    with pytest.raises(ValueError):
        load_model(data, MARKET, replace(L, edge=.003))
    obj = json.loads(data)
    obj["network"]["breakout_adjustment"] = .1
    with pytest.raises(ValueError):
        load_model(json.dumps(obj).encode(), MARKET, L)
    obj["version"] = LEGACY_VERSION
    for key in ("breakout_adjustment", "forecast_scale", "neutral"):
        del obj["network"][key]
    del obj["assumptions"]["edge"]
    old, _, _ = load_model(json.dumps(obj).encode(), MARKET, L)
    assert old.predict(x) == pytest.approx(-.005)


def test_review_survives_restart_and_comparison_does_not_change_equity(tmp_path):
    cfg = replace(load_settings(), storage_dir=tmp_path, auto_trading_enabled=True,
                  auto_promote_to_live=False, trading_mode="demo", trade_market=MARKET, trade_coin="XRP")
    engine = Engine(cfg)
    with closing(connect(engine.root)) as db:
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", rally())
        engine.model, engine.cutoff = network(), T-STEP
        engine.on_tick(db, T+1, 1003., 1000., 0.)
        review = engine.state()["decision_review"]
        assert review["count"] == review["breakouts"] == 1
        assert review["holds"] == {"edge": 1} and review["best"]["net"] == -.005
        assert review["recent"][0]["pending"]
        again = Engine(cfg)
        again.restore(db)
        again.on_tick(db, T+5, 1004., 1020., 0.)
        assert again.state()["decision_review"] == review
        again.on_tick(db, T+HORIZON+2, 1015., 1120., 0.)
        state = again.state()
        assert state["decision_review"]["recent"][0]["net"] == pytest.approx(
            1015 / 1003 * engine.limits.factor - 1)
        assert state["demo"]["net"] == state["demo"]["fill_count"] == 0
        assert not db.execute("SELECT 1 FROM trades").fetchone()
        assert decisions.review(db, T+14*HORIZON)["breakouts"] == 0
        assert decisions.review(db, T+15*HORIZON)["count"] == 0


def test_decision_is_atomic_with_fill_and_expires_after_verified_training(tmp_path):
    cfg = replace(load_settings(), storage_dir=tmp_path, auto_trading_enabled=True,
                  auto_promote_to_live=False, trading_mode="demo", trade_market=MARKET, trade_coin="XRP")
    engine = Engine(cfg)
    with closing(connect(engine.root)) as db:
        with db:
            db.executemany("INSERT INTO ticks VALUES(?,?,?)", rally())
            db.execute("""CREATE TRIGGER reject_fill BEFORE INSERT ON trades
                          BEGIN SELECT RAISE(ABORT, 'rollback'); END""")
        engine.model, engine.cutoff = network(.01), T-STEP
        with pytest.raises(sqlite3.IntegrityError):
            engine.on_tick(db, T+1, 1003., 1000., 0.)
        assert not engine.account.qty and not decisions.review(db, T)["count"]
        db.execute("DROP TRIGGER reject_fill")
        engine.on_tick(db, T+1, 1003., 1000., 0.)
        assert decisions.review(db, T+1)["buys"] == 1
        old = T - KEEP_QUOTES - STEP
        decisions.record(db, old, Decision("hold", 0, "paused", old, None, 0), 1., L, False)
        assert not maintain(db)
        assert db.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 2
        with db:
            report = dict(version=VERSION, cutoff=T, samples=800, limits=asdict(L))
            db.execute("INSERT INTO models VALUES(?,?,?,?)", (T, T, json.dumps(report), network().dumps()))
        maintain(db)
        assert db.execute("SELECT bucket FROM decision_log").fetchall() == [(T,)]
