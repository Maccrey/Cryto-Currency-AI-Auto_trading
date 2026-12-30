from contextlib import closing
from dataclasses import asdict, replace
import json
import sqlite3

import numpy as np
import pytest

from app.ai.data import DAY, HORIZON, LOOKBACK, MARKET, STEP, Window, connect, windows
from app.ai.model import Network
from app.ai.patterns import PatternTrial, learn_effect, study_for
from app.ai.policy import Limits
from app.ai.runtime import Engine
from app.cli.research_ai_patterns import HOURS, Period, features, grid, year_predictions
from app.cli.validate_ai_profit import END, LIMITS, N, candle_outcomes, metrics, replay
from app.core.settings import load_settings


def candles(n):
    b = np.full((n, 6), 1000.)
    b[:, 0] = END + STEP * np.arange(n)
    return b


def pullback():
    ts = np.arange(END-LOOKBACK*STEP, END, 15.)
    p = np.full(len(ts), 1000.)
    p[-120:-20] = 1020
    p[-20:] = 1010
    v = np.ones_like(p)
    v[-20:] = 10
    return np.column_stack([ts, p, v])


def test_frozen_selection_is_market_and_time_specific():
    assert study_for("KRW-BTC", END) is None
    assert study_for(MARKET, END-STEP) is None
    s = study_for(MARKET, END)
    assert s.hours == 168 and s.summary["qualified"] == 0
    assert len(set(grid())) * len(HOURS) == s.summary["tested"] == 1215
    assert s.summary["recent"] < s.summary["target"] and s.summary["trimmed"] < 0
    x = windows(pullback(), END).features[-1]
    assert s.rule.matches(x)
    for index in (1, 3, 10):
        changed = x.copy()
        changed[index] = 0
        assert not s.rule.matches(changed)
    for rule in grid():
        assert bool(rule.matches(x)) == rule.matches(x[None])[0]
        assert rule.label()


def test_signal_inputs_never_include_entry_candle_or_missing_lookback():
    bars = candles(LOOKBACK + 16)
    original = features(bars)
    bars[LOOKBACK, 1:5] *= .95
    bars[LOOKBACK, 5] *= 10
    np.testing.assert_array_equal(features(bars)[LOOKBACK], original[LOOKBACK])
    bars[LOOKBACK, 1:] = np.nan
    assert np.isnan(features(bars)[LOOKBACK+1]).all()
    y = candle_outcomes(bars)
    assert np.isnan(y[LOOKBACK-N:LOOKBACK+1]).all()
    assert np.isfinite(y[LOOKBACK+1]) and np.isnan(y[-N:]).all()


def test_one_hour_screen_matches_demo_ledger_including_gap_stop_and_cooldown():
    bars = candles(70)
    bars[5, 3] = 980.
    bars[10, 1:] = np.nan
    bars[11, 1:5] = 970.
    bars[32:, 1:5] = 1015.
    hits = np.array([2, 3, 6, 7, 15, 25, 33, 52, 67])
    term = Period(bars, np.zeros((len(bars), 14)), 1)
    forecasts = np.full(len(bars), np.nan)
    forecasts[hits] = .02
    for adverse in (True, False):
        out = term.evaluate(hits, 1, detailed=True, adverse=adverse)
        curve, reference, _ = replay(bars, forecasts, margins=np.zeros(len(bars)), worst_stop=adverse)
        assert out["net"] == pytest.approx(curve[-1] / LIMITS.initial - 1)
        assert out["drawdown"] == pytest.approx(metrics(curve, LIMITS.initial)["drawdown"])
        assert out["open"] and out["closed"] == reference["closed"]
        assert out["wins"] == reference["wins"]


def test_fees_cagr_and_horizon_are_applied_to_account_equity():
    bars = candles(4*N+2)
    bars[-1, 1:5] = 1100.
    term = Period(bars, np.zeros((len(bars), 14)), 2)
    hit = np.array([1])
    result = term.evaluate(hit, 4, detailed=True)
    spend = (LIMITS.initial - LIMITS.reserve) * LIMITS.max_weight
    assert result["pnl"] == pytest.approx(spend * (1.1*LIMITS.factor - 1))
    assert result["cagr"] == pytest.approx((1 + result["net"])**.5 - 1)
    assert result["trimmed_cagr"] == pytest.approx(0)
    assert term.evaluate(hit, 1)["net"] < 0
    assert term.evaluate(hit, 4, limits=replace(LIMITS, slippage=24.))["net"] < result["net"]
    bars[2, 3] = 985.
    assert term.evaluate(hit, 4, adverse=True)["pnl"] < term.evaluate(hit, 4)["pnl"] < 0


def test_neural_control_never_trains_or_calibrates_on_unsettled_labels():
    t = np.arange(END-130*DAY, END+DAY, HORIZON)
    x = np.zeros((len(t), 14))
    y = np.full(len(t), -.004)
    a, base, review = year_predictions(t, x, y, END, END+DAY, t[0])
    y[t + HORIZON >= END - STEP] = .09
    b, later, updated = year_predictions(t, x, y, END, END+DAY, t[0])
    np.testing.assert_array_equal(a, b)
    np.testing.assert_array_equal(base, later)
    assert review == updated and len(base) == 24


def test_matching_model_errors_are_settled_and_nonoverlapping():
    study = study_for(MARKET, END)
    times = np.arange(END, END+3*HORIZON, STEP)
    x = np.tile(windows(pullback(), END).features[-1], (len(times), 1))
    w = Window(np.empty((0, 3)), times, np.arange(len(times)), x, np.ones(len(times), bool))
    pred, y = np.full(len(times), -.004), np.full(len(times), .003)
    y[2*N:] = .5
    review = learn_effect(study, w, y, pred, END+3*HORIZON, Limits())
    assert review["samples"] == 2 and review["mae"] == pytest.approx(.007)
    assert review["correction"] == pytest.approx(.014 / (N+2))
    assert np.all(pred == -.004)


def test_trial_prevents_repeated_entries_and_protects_at_stop_or_seven_days():
    s = study_for(MARKET, END)
    first = PatternTrial(s.key, END)
    entered = first.advance(s, END+1, 1000., 0., True, -.005, .001)
    assert not first.account.qty and entered.account.qty and entered.last_net == pytest.approx(-.004)
    duplicate = entered.advance(s, END+4, 1000., 0., True, -.005, 0.)
    assert duplicate.matches == 1
    held = duplicate.advance(s, END+HORIZON, 1002., 0., True, -.006, 0.)
    assert held.account.qty == entered.account.qty and held.account.closed == 0
    stopped = held.advance(s, END+HORIZON+1, 989., 0., None, None, 0.)
    assert not stopped.account.qty and stopped.account.cash < stopped.account.initial
    closed = held.advance(s, END+s.hours*HORIZON, 1200., 0., True, .005, 0.)
    assert closed.account.closed == closed.account.wins == 1 and not closed.account.qty
    assert not first.advance(s, END+16, 1000., 0., True, .02, 0.).account.qty
    assert not first.advance(s, END+1, 1000., LIMITS.surge, True, .02, 0.).account.qty
    assert PatternTrial.restore(s, dict(asdict(closed), key="changed")) is None


def test_trial_survives_restart_without_creating_fills_or_changing_prediction(tmp_path):
    cfg = replace(load_settings(), storage_dir=tmp_path, auto_trading_enabled=True, trade_coin="XRP",
                  trade_market=MARKET, trading_mode="demo", auto_promote_to_live=False)
    engine = Engine(cfg)
    with closing(connect(engine.root)) as db:
        with db:
            db.executemany("INSERT INTO ticks VALUES(?,?,?)", pullback())
        engine.restore(db)
        engine.model = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16), np.zeros(16), -.5)
        engine.cutoff = END-STEP
        engine.report = {"pattern_effect": {"key": engine.study.key, "correction": .003}}
        db.execute("CREATE TRIGGER rollback_trial BEFORE INSERT ON portfolio "
                   "BEGIN SELECT RAISE(ABORT, 'rejected'); END")
        with pytest.raises(sqlite3.IntegrityError):
            engine.on_tick(db, END+1, 1010., 200., 0.)
        assert engine.trial is None
        db.execute("DROP TRIGGER rollback_trial")
        engine.on_tick(db, END+1, 1010., 200., 0.)
        assert engine.decision.prediction == pytest.approx(-.005)
        assert engine.state()["pattern_trial"]["last_net"] == pytest.approx(-.002)
        saved = json.loads(db.execute("SELECT state FROM portfolio").fetchone()[0])
        assert saved["pattern_trial"]["account"]["qty"] and not saved["account"]["qty"]
        restored = Engine(cfg)
        restored.restore(db)
        assert restored.trial.account.qty and not restored.account.qty
        restored.on_tick(db, END+STEP, 995., 300., 0.)
        assert restored.state()["pattern_trial"]["forward_closed"] == 1
        assert restored.state()["demo"]["net"] == 0 and restored.fill_count == 0
        assert not db.execute("SELECT 1 FROM trades").fetchone()
