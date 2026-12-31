from contextlib import closing
from dataclasses import asdict, replace
import json

import numpy as np
import pytest

from app.ai.data import DAY, HORIZON, LOOKBACK, MARKET, STEP, connect, windows
from app.ai.forecasts import issue, price_info, settle, summary
from app.ai.indicators import adjust, evaluate, indicators, _review
from app.ai.model import Network, VERSION
from app.ai.price import HEAD_SHAPE, PriceStudy, candles
from app.ai.runtime import Engine
from app.cli.check_ai_indicators import summarize
from app.core.settings import load_settings

T = 1_790_100_000 // DAY * DAY


def test_wilder_handles_flat_and_trending_candles_and_gaps():
    prices = np.arange(1000., 1000 + LOOKBACK)
    paths = np.stack([np.full(LOOKBACK, 1000.), prices, prices[::-1]])
    bars = np.repeat(paths[..., None], 4, axis=-1)
    expected = [[50., 0., 0.], [100., 1/prices[-1], 100.], [0., 1/prices[0], 100.]]
    np.testing.assert_allclose(indicators(bars), expected)
    # High minus low is zero. The previous close still contributes to true range.
    np.testing.assert_allclose(indicators(bars[1]), expected[1])


def test_indicators_exclude_unfinished_bars_and_match_live():
    ts = np.arange(T-DAY, T, 60.)
    ticks = np.column_stack([ts, 1000+np.cos(ts/87), np.ones(len(ts))])
    w = windows(ticks, T)
    study = PriceStudy(w)
    i = len(w.boundaries) - 20
    expected = indicators(candles(w)[i-LOOKBACK:i])
    np.testing.assert_allclose(study.indicators[i], expected)
    later = ticks.copy()
    later[w.starts[i]:, 1] *= .5
    changed = PriceStudy(windows(later, T))
    np.testing.assert_allclose(changed.indicators[i], expected)
    assert not np.allclose(changed.indicators[i+1], study.indicators[i+1])


def test_gate_rejects_small_samples_one_sided_and_negligible_improvements():
    def active(error):
        z = np.zeros(len(error))
        return _review(z, z+1, np.asarray(error), False)["active"]

    assert not active([.1] * 287)
    assert not active([.1]*144 + [1.01]*144)
    assert not active([.999]*288)
    assert active([.8]*288)
    assert adjust([60, .01, 30], {"active": False}, .003) == .003


@pytest.mark.parametrize("band", [False, True])
def test_rolling_fit_and_gate_never_see_unsettled_errors(band):
    times = np.arange(T - 5*DAY, T+STEP, STEP)
    observed = times + HORIZON + 2
    hot = np.arange(len(times)) % 2
    x = np.column_stack([45+hot*30, .002+.008*hot, 20+20*hot])
    errors = .001+.006*hot
    estimated, review = evaluate(times, x, observed, errors, band=band)
    assert review["active"] and review["applied_loss"] < review["fixed_loss"]
    assert np.isnan(estimated[:DAY//STEP]).all()
    assert estimated[-2] > estimated[-3]
    if band:
        assert 0 <= review["coverage"] <= 1
    # Even scores exactly on the fitted hour's cutoff are unavailable.
    start = T-HORIZON
    observed[(times == start-STEP-HORIZON)] = start-STEP
    errors[observed >= start-STEP] = .8
    after, _ = evaluate(times, x, observed, errors, band=band)
    np.testing.assert_allclose(estimated, after, equal_nan=True)
    errors[observed >= T] = .55
    _, final = evaluate(times, x, observed, errors, band=band)
    errors[observed >= T] = np.nan
    assert evaluate(times, x, observed, errors, band=band)[1] == final
    _, sparse = evaluate(times, x, observed, np.full(len(x), np.nan), band=band)
    assert not sparse["active"]


def test_engine_recomputes_entry_margin_and_width_without_rewriting_forecast(tmp_path):
    cfg = replace(load_settings(), storage_dir=tmp_path, auto_trading_enabled=True,
                  auto_promote_to_live=False, trading_mode="demo", trade_market=MARKET, trade_coin="XRP")
    engine = Engine(cfg)
    head = np.zeros(HEAD_SHAPE)
    head[1] = 1.
    model = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16),
                    np.zeros(16), .4, price_head=head)
    fit = dict(center=[0.]*4, spread=[.5]*4, weights=[.5, 0., 0., 0.], level=.002)
    review = dict(active=True, fit=fit)
    report = dict(version=VERSION, cutoff=T-STEP, limits=asdict(engine.limits),
                  entry=dict(buffer=.002), price=dict(error80=.002), indicators=dict(entry=review, band=review))
    with closing(connect(engine.root)) as db, db:
        ts = np.arange(T-LOOKBACK*STEP, T, 60.)
        db.executemany("INSERT INTO ticks VALUES(?,?,1)", zip(ts, np.linspace(1000., 1001., len(ts))))
        db.execute("INSERT INTO models VALUES(?,?,?,?)", (T-STEP, T, json.dumps(report), model.dumps()))
        engine.restore(db)
        engine.on_tick(db, T, 1001., 100., 0.)
        state = engine.state()
        assert state["decision"]["prediction"] == pytest.approx(.004)
        assert state["decision"]["reason"] == "uncertainty"
        assert state["indicators"][0] == pytest.approx(100.)
        assert state["entry_buffer"] == pytest.approx(.004)
        assert db.execute("SELECT edge FROM decision_log").fetchone()[0] == pytest.approx(engine.limits.edge+.004)
        first = summary(db, "live", T, T)["points"][0]
        assert first["error80"] == .004 and first["base_error80"] == .002
        assert first["estimate"] == 1001
        assert first["indicators"] == state["indicators"]
        for i in range(1,6):
            engine.on_tick(db, T+60*i, 990., 100.+i, 0.)
        assert engine.state()["entry_buffer"] == .002
        latest = summary(db, "live", T+STEP, T)["points"]
        assert latest[0] == first and latest[1]["error80"] < .002
        assert engine.state()["indicators"][0] < 50


def test_range_pairing_uses_unrounded_prices_and_original_widths(tmp_path):
    detail = dict(**price_info(1000, 0., np.zeros(14), np.zeros(11), .0004), base_error80=.0002)
    with closing(connect(tmp_path)) as db, db:
        issue(db, T-STEP, 1000., 0., T, 1.)
        issue(db, T, 1000., None, T, 1., detail=detail)
        assert not issue(db, T+1, 1000., None, T, 1., detail={**detail, "error80": .0001})
        issue(db, T+STEP, 1000., None, T, 1., detail=detail)
        assert not summary(db, "live", T+STEP, T)["intervals"]["count"]
        db.executemany("INSERT INTO ticks VALUES(?,?,0)", [(T+HORIZON-STEP, 1001.), (T+HORIZON, 1000.3)])
        settle(db, T+HORIZON)
        live = summary(db, "live", T+HORIZON, T)
        assert live["intervals"] == dict(count=1, inside=1, fixed=0)
        assert live["hits"] == live["misses"] == live["pending"] == 1
        settle(db, T+HORIZON+STEP+16)
        assert summary(db, "live", T+HORIZON+STEP+16, T)["intervals"] == live["intervals"]


def test_aggregate_weights_by_number_of_matched_forecasts():
    rows = {"a": {"entry": dict(samples=30, fixed_loss=1., applied_loss=.5)},
            "b": {"entry": dict(samples=10, fixed_loss=1., applied_loss=1.5)}}
    total = summarize(rows, "entry")
    assert total["samples"] == 40 and total["weeks_better"] == 1
    assert total["improvement"] == .25
