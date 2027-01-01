"""One network, separate trading and one-hour market price targets."""
from contextlib import closing
from dataclasses import replace
from io import BytesIO
import json
from zipfile import ZipFile

import numpy as np
import pytest

from app.ai import direction
from app.ai.data import DAY, HORIZON, LOOKBACK, MARKET, STEP, connect, windows
from app.ai.forecasts import issue, price_info, settle, summary
from app.ai.model import Network, PREVIOUS_VERSION, VERSION, outcomes, train
from app.ai.policy import Limits
from app.ai.portable import dump_model, load_model, package
from app.ai.price import PriceStudy, candles, fit_head, inputs, readout, record_volume, volume_share
from app.ai.retention import KEEP_QUOTES, maintain
from app.ai.runtime import Engine, forecast
from app.core.settings import load_settings

T = 1_790_100_000 // DAY * DAY
L = Limits()


def quotes(span=DAY, stop=T):
    times = np.arange(stop-span, stop, 60.)
    i = np.arange(len(times))
    prices = 1000. + 10*np.sin(i/70) + 2*np.cos(i/4.)
    return np.column_stack((times, prices, prices*(10 + i % 17)))


def network(head=None):
    return Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16),
                   np.zeros(16), -1., price_head=head)


def test_price_target_uses_issue_time_plus_hour_even_after_stop_and_ignores_late_quotes():
    ticks = quotes()
    start = len(ticks) - 120
    idx = start // 5
    ticks[start:, 0] += 3
    ticks[start, 1], ticks[start+1, 1] = 1000, 920
    ticks[start+60, 1] = 1050
    # Keep a quote at the nominal hour before the real target.
    ticks = np.insert(ticks, start+60, [ticks[start, 0]+HORIZON-3, 900, 0], axis=0)
    w = windows(ticks, T)
    assert outcomes(w, L, {})[0][idx] < 0
    study = PriceStudy(w)
    assert study.observed[idx] == ticks[start, 0] + HORIZON
    assert study.returns[idx] == pytest.approx(np.log(1.05))
    ticks[start+61, 0] += 16
    assert np.isnan(PriceStudy(windows(ticks, T)).returns[idx])


def test_no_current_candle_or_unsettled_label_leakage():
    ticks = quotes(2*DAY)
    cutoff = T - 3*HORIZON
    other = ticks.copy()
    other[other[:, 0] > cutoff, 1:] *= [1.2, 100.]
    a, b = [PriceStudy(windows(x, T)) for x in (ticks, other)]
    i = np.searchsorted(a.window.boundaries, cutoff)
    assert a.actual[i] != b.actual[i]
    np.testing.assert_array_equal(a.extra[:i+1], b.extra[:i+1])
    for study in (a, b):
        for boundary in (cutoff-HORIZON, cutoff):
            test = (study.window.boundaries >= boundary) & (study.window.boundaries < boundary + HORIZON)
            study.fold(network(), boundary-STEP, test)
    assert a.forecasts[i] == b.forecasts[i]
    np.testing.assert_array_equal(a.fit(network(), cutoff), b.fit(network(), cutoff))
    # Even a quote exactly on the fit boundary is excluded.
    b.returns[b.observed >= cutoff] = .5
    assert a.gain(cutoff) == b.gain(cutoff)
    np.testing.assert_array_equal(a.fit(network(), cutoff), b.fit(network(), cutoff))


def test_volume_alone_can_change_fitted_price_in_either_direction():
    bars = np.tile([1000., 1000., 1000., 1000., 10000., 10.], (180, LOOKBACK, 1))
    bars[:, -1, 4:] *= np.geomspace(.2, 4, len(bars))[:, None]
    extra = inputs(bars, 1000.)
    hidden = np.zeros((len(bars), 16))
    head = fit_head(hidden, extra, np.linspace(-.01, .01, len(bars)))
    assert readout(head, hidden[0], inputs(bars[0], 1000.)) < 0
    assert readout(head, hidden[0], inputs(bars[-1], 1000.)) > 0
    assert network(head).predict(np.zeros(14)) == network().predict(np.zeros(14))
    assert np.isfinite(inputs(bars[0] * [1, 1, 1, 1, 0, 0], 1000.)).all()


def test_exchange_volume_replaces_only_covered_turnover_and_resets_daily(tmp_path):
    cfg = replace(load_settings(), storage_dir=tmp_path, trading_mode="demo", auto_trading_enabled=False,
                  auto_promote_to_live=False, trade_market=MARKET, trade_coin="XRP")
    with closing(connect(tmp_path)) as db:
        engine = Engine(cfg)
        engine.on_tick(db, T-4, 1000, 2000, 0, 2)
        engine.on_tick(db, T, 1000, 5000, 0, 5)
        engine.on_tick(db, T+3, 1000, 9000, 0, 9.01)
        restored = Engine(cfg)
        restored.restore(db)
        restored.on_tick(db, T+6, 1000, 11000, 0, 11.)
        restored.on_tick(db, T+9, 1000, 12000, 0)
        assert db.execute("SELECT bucket,covered FROM price_volumes").fetchall() == [(T, 6000.)]
        ticks = quotes()
        ticks[-1] = [T-60, 1000., 1000.]
        ticks[-5:, 2] = 1000.
        ticks[-5:, 1] = 1000.
        w = windows(ticks, T)
        record_volume(db, T-60, 1.03, 1000., 1000.)
        assert candles(w)[-1, 5] == 5.
        assert candles(w, db)[-1, 5] == pytest.approx(5.03)
        assert volume_share(w, db) == pytest.approx(1000. / ticks[:, 2].sum())


def test_price_details_persist_and_compare_only_same_issued_samples(tmp_path):
    detail = price_info(1000, np.log(1.0004), np.zeros(14), np.zeros(11), .01)
    with closing(connect(tmp_path)) as db, db:
        issue(db, T-STEP, 950., 0., T-2*STEP, 1.)
        assert issue(db, T, 1000., -.05, T-STEP, L.factor, detail=detail)
        assert not issue(db, T+2, 990., .05, T, L.factor, detail={**detail, "raw": 900.})
    with closing(connect(tmp_path)) as db, db:
        assert summary(db, "live", T+20, T)["comparison"]["count"] == 0
        db.executemany("INSERT INTO ticks VALUES(?,?,0)", [(T-STEP+HORIZON, 960.), (T+HORIZON, 1001.)])
        settle(db, T+HORIZON)
        live = summary(db, "live", T+HORIZON, T)
        assert live["misses"] == 2
        assert live["points"][-1]["raw"] == pytest.approx(1000.4)
        assert live["points"][-1]["estimate"] == 1000
        assert live["comparison"] == pytest.approx(dict(count=1, same=1, mae=.6, baseline_mae=1.))


def test_one_fitted_model_replay_runtime_and_download_agree(tmp_path):
    ticks = quotes(3*DAY)
    with closing(connect(tmp_path)) as db:
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", ticks)
        model, report = train(db, T, L)
        assert report["version"] == VERSION and report["price"]["samples"] > 360
        assert np.any(model.price_head[2, 16:-1])
        saved = summary(db, "replay", T, T)
        assert saved["windowed"] and saved["window_seconds"] == 300
        assert saved["hits"] == report["price"]["levels"]["selected"]["hits"]
        directions = direction.summary(db, "replay", T, T)
        assert directions["scored"] == report["direction"]["scored"] > 100
        assert report["direction"]["ready"] and directions["hit"] == report["direction"]["hits"]
        assert not direction.summary(db, "live", T, T)["points"]
        assert saved["comparison"]["count"] == report["price"]["evaluated"] > 100
        assert saved["comparison"]["mae"] == pytest.approx(report["price"]["mae"])
        assert saved["comparison"]["baseline_mae"] == pytest.approx(report["price"]["baseline_mae"])
        assert not summary(db, "live", T, T)["points"]
        x = windows(ticks, T)
        spot = 1001.5
        bars = candles(x)[-LOOKBACK:]
        predicted, _, _, _, detail = forecast(db, model, T, None, spot, report["price"]["error80"])
        assert predicted == model.predict(x.features[-1])
        hidden = model.activations(x.features[-1])[1]
        assert detail["raw"] == pytest.approx(spot*np.exp(readout(model.price_head, hidden, inputs(bars, spot))))
        assert detail["error80"] > 0
        assert detail["volume_share"] == 0
        assert forecast(db, replace(model, price_head=None), T, None, spot, None)[-1] is None

        bundle = package(dump_model(model, MARKET, L, T, T+1))
        restored = load_model(bundle, MARKET, L)[0]
        np.testing.assert_array_equal(restored.price_head, model.price_head)
        np.testing.assert_array_equal(restored.direction_head, model.direction_head)
        with ZipFile(BytesIO(bundle)) as archive:
            example = archive.read("PROMPT.md").decode().split("```python")[1].split("```")[0]
            code = {}
            exec(example, code)
            path = tmp_path / "model.json"
            path.write_bytes(archive.read("model.json"))
            m, p = code["read_model"](path, MARKET)
            assert code["estimate"](m, p, bars, spot) == pytest.approx((predicted, detail["level"]))
            assert code["predict_up4"](p, bars, spot) == pytest.approx(detail["up4"])
            np.testing.assert_allclose(code["price_inputs"](bars, spot), inputs(bars, spot))
        old = T - KEEP_QUOTES - HORIZON - STEP
        issue(db, old, spot, None, T, L.factor, detail=detail, windowed=True)
        direction.issue(db, old-direction.DURATION, spot, T, detail["up4"])
        db.execute("INSERT INTO direction_replays VALUES(?, '[]')", (T-DAY,))
        record_volume(db, old, 2., 2000., 1000.)
        maintain(db)
        assert db.execute("SELECT cutoff FROM direction_replays").fetchall() == [(T,)]
        for table in ("price_details", "price_volumes", "price_windows", "direction_forecasts"):
            assert not db.execute(f"SELECT 1 FROM {table}").fetchone()


def test_legacy_import_and_invalid_price_heads(tmp_path):
    payload = dump_model(network(), MARKET, L, T, T+1)
    assert json.loads(payload)["version"] == PREVIOUS_VERSION
    assert load_model(payload, MARKET, L)[0].price_head is None
    head = np.zeros((3, 28))
    head[1] = 1.
    payload = dump_model(network(head), MARKET, L, T, T+1)
    for invalid in ([], head[:2].tolist(), np.zeros_like(head).tolist(), np.full_like(head, np.nan).tolist()):
        obj = json.loads(payload)
        obj["network"]["price_head"] = invalid
        with pytest.raises(ValueError):
            load_model(json.dumps(obj).encode(), MARKET, L)
    for key, value in (("price_features", []), ("zero_price_move", 1.)):
        with pytest.raises(ValueError):
            load_model(json.dumps({**json.loads(payload), key:value}).encode(), MARKET, L)
