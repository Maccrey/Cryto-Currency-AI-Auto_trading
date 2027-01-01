"""Loss review must follow committed demo outcomes, never fabricated fills."""
from contextlib import closing
from dataclasses import asdict, replace
import json

import numpy as np
import pytest

from app.ai import decisions, reflection
from app.ai.data import DAY, HORIZON, MARKET, STEP, connect, windows
from app.ai.forecasts import issue, settle
from app.ai.model import DIRECT_VERSION, REFLECTION_VERSION, VERSION, Network, fit, outcomes, settled_returns, train
from app.ai.policy import Account, Decision, Limits
from app.ai.portable import dump_model, load_model
from app.ai.runtime import Engine
from app.core.settings import load_settings

T = 1_790_100_000 // DAY * DAY
L = Limits()


def ticks(stop):
    ts = np.arange(stop-3*DAY, stop, 60.)
    return np.column_stack([ts, 1000. + 2*np.sin(ts/300.), 10 + ts % 37])


def network():
    head = np.zeros((3, 28))
    head[1] = 1.
    return Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16),
                   np.zeros(16), -1., neutral=L.factor-1, price_head=head)


def test_partial_sales_make_one_early_label_and_price_is_scored_only_at_one_hour(tmp_path):
    a = Account(L.initial, L.initial)
    decision, buy = a.decide(T+1, 1000., .012, T-STEP, 0., L)
    _, partial = a.decide(T+STEP, 1001., -.007, T-STEP, 0., L)
    _, last = a.protect(T+2*STEP, 980., L, T-STEP)
    with closing(connect(tmp_path)) as db:
        sql = "INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)"
        decisions.record(db, T, decision, 1000., L, False)
        issue(db, T+1, 1000., .012, T-STEP, L.factor)
        db.executemany(sql, [buy, partial, last])
        assert not settled_returns(db, last[0])  # exclusive cutoff
        assert not reflection.review(db, T+STEP)["closed"]
        now = T+3*STEP
        before = reflection.review(db, now)
        loss = before["last"]
        assert before["losses"] == before["closed"] == 1 and loss["parts"] == 2
        assert loss["pnl"] == pytest.approx(a.cash-L.initial)
        assert loss["error"] == pytest.approx(.012-loss["net"])
        assert loss["pending"] and loss["hour"] is None
        history = ticks(now)
        w = windows(history, now)
        assert np.isnan(outcomes(w, L, {})[0][-4])
        y, n = outcomes(w, L, settled_returns(db, now))
        assert n == 1 and y[-4] == pytest.approx(loss["net"])
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", history)
        model, report = train(db, now, L, save=False)
        assert report["feedback"] == report["reflection"]["losses"] == 1
        assert np.isfinite(model.predict(w.features[-1]))
        assert db.execute("SELECT count(*) FROM trades").fetchone()[0] == 3
        db.execute("INSERT INTO ticks VALUES(?,?,?)", (T+HORIZON+1, 1020., 1.))
        settle(db, T+HORIZON+1)
        after = reflection.review(db, T+HORIZON+1)["last"]
        assert not after["pending"] and after["hour"] == pytest.approx(1.02*L.factor-1)
        assert after["net"] == loss["net"] < 0


def test_loss_advances_refit_once_and_survives_restart(tmp_path, monkeypatch):
    cfg = replace(load_settings(), storage_dir=tmp_path, auto_promote_to_live=False, trading_mode="demo",
                  trade_market=MARKET, trade_coin="XRP", auto_trading_enabled=True)
    engine = Engine(cfg)
    model = replace(network(), intercept=1.5, price_head=None)
    monkeypatch.setattr("app.ai.runtime.time.time", lambda: T+10)
    with closing(connect(engine.root)) as db:
        history = ticks(T)
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", history[-300:])
        report = dict(cutoff=T-STEP, version=VERSION, limits=asdict(engine.limits))
        db.execute("INSERT INTO models VALUES(?,?,?,?)", (T-STEP, T-STEP, json.dumps(report), model.dumps()))
        engine.restore(db)
        engine.on_tick(db, T+1, 1000., 300., 0.)
        assert engine.account.qty and engine.loss_cutoff() is None
        engine.on_tick(db, T+7, 970., 400., 0.)
        assert engine.state()["loss_review"]["last"]["reason"] == "stop"
        assert engine.loss_cutoff() == T+STEP
        again = Engine(cfg)
        again.restore(db)
        assert again.loss_cutoff() == T+STEP
        assert again.state()["next_fit"] == T+STEP
        again.cutoff = T+STEP
        assert again.loss_cutoff() is None


def test_recursive_weight_is_deterministic_and_boosts_only_realized_losses():
    x = np.zeros((400, 14))
    y = np.zeros(len(x))
    y[-1] = -.02
    ts = np.arange(len(x))*STEP
    base = fit(x, y, ts)
    assert base.dumps() == fit(x, y, ts, losses=None).dumps()
    real = y < 0
    learned = fit(x, y, ts, losses=real)
    assert learned.predict(x[-1]) < base.predict(x[-1])
    assert learned.dumps() == fit(x, y, ts, losses=real).dumps()
    assert fit(x, -y, ts, losses=real).dumps() == fit(x, -y, ts).dumps()


def test_rolling_review_never_uses_future_or_adjusts_a_positive_or_breakout():
    times = np.arange(361)*STEP
    x = np.zeros((len(times), 14))
    pred = np.full(len(times), -.015)
    target = np.full(len(times), -.005)
    signals = np.zeros(len(x), bool)
    pred[-30], signals[-31] = .015, True
    kwargs = dict(neutral=L.factor-1, signals=signals)
    corrected, trust, stats = reflection.learn(times, x, pred, target, **kwargs)
    assert stats["active"] == [True, False, False, False]
    assert stats["after"] < stats["before"] and .5 <= trust[0] < 1
    np.testing.assert_array_equal(corrected[:72], pred[:72])
    assert corrected[-30] == pred[-30] and corrected[-31] == pred[-31]
    target[times+HORIZON >= times[240]-STEP] = -.09
    changed, _, _ = reflection.learn(times, x, pred, target, **kwargs)
    np.testing.assert_array_equal(changed[:252], corrected[:252])


def test_portable_trust_covers_four_contexts_and_rejects_bad_shapes_and_bounds():
    original = network()
    old = dump_model(original, MARKET, L, T, T+1)
    assert load_model(old, MARKET, L)[1]["version"] == DIRECT_VERSION
    model = replace(original, trust=np.array([.5, .6, .8, 1.]))
    x = np.zeros((4, 14))
    x[:, 1] = [0, 1, 0, 1]
    x[:, 10] = [0, 0, 1, 1]
    expected = model.neutral + (-.01-model.neutral) * model.trust
    payload = dump_model(model, MARKET, L, T, T+1)
    loaded, info, _ = load_model(payload, MARKET, L)
    assert info["version"] == REFLECTION_VERSION
    np.testing.assert_allclose(loaded.predict(x), expected)
    for bad in (None, [1.], [1., 1., 1., 1.1], [1., .49, 1., 1.]):
        obj = json.loads(payload)
        obj["network"]["trust"] = bad
        with pytest.raises(ValueError):
            load_model(json.dumps(obj).encode(), MARKET, L)


def test_skipped_opportunities_exclude_paused_pending_and_fees(tmp_path):
    with closing(connect(tmp_path)) as db:
        for i, reason in enumerate(("paused", "uncertainty", "edge", "edge")):
            ts = T+i*STEP
            decisions.record(db, ts, Decision("hold", 0., reason, ts, -.001, T-STEP), 1000., L, False)
            issue(db, ts, 1000., -.001, T-STEP, L.factor)
            db.execute("INSERT INTO ticks VALUES(?,?,1.)", (ts+HORIZON, 1001. if i == 2 else 1020.))
        now = T+HORIZON+2*STEP
        settle(db, now)
        assert decisions.review(db, now)["skipped"] == dict(evaluated=2, positive=1)
        assert not reflection.review(db, now)["losses"]
