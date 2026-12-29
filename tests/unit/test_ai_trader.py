from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime
import gzip
import json
import time

import httpx
import numpy as np
import pytest

from app.ai.alerts import Notifications
from app.ai.data import DAY, HORIZON, LOOKBACK, MARKET, STEP, WEEK, connect, import_week, windows
from app.ai.market import CandleCache, INTERVALS
from app.ai.model import Network, VERSION, fit, outcomes, settled_returns, simulate, walk_forward
from app.ai.policy import Account, Limits
from app.ai.retention import KEEP_MODELS, compress_archives, maintain
from app.ai.runtime import Engine, scheduled_cutoff, ticker
from app.ai.server import create_ai_app
from app.core.settings import load_settings
from app.services.learning.jsonl import iter_jsonl_objects, tail_jsonl_objects

BASE = 1_790_100_000 // STEP * STEP
LIMITS = Limits()


@pytest.fixture()
def cfg(tmp_path):
    return replace(load_settings(), demo_initial_capital=LIMITS.initial, trading_profile="scalping",
                   storage_dir=tmp_path, learning_log_dir=tmp_path / "logs", dashboard_host="127.0.0.1",
                   restart_state_path=tmp_path / "restart.json", auto_promote_to_live=False,
                   auto_trading_enabled=True, telegram_bot_token="", telegram_chat_id="")


def history(span=DAY, first=BASE):
    times = np.arange(first, first + span, 15.)
    return np.column_stack([times, 1000 + np.sin(times / 254) * 3, np.ones(len(times))])


def sample_network():
    return Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16), np.zeros(16), .8)


def save_model(db, cutoff=BASE):
    rep = dict(cutoff=cutoff, version=VERSION, limits=asdict(LIMITS), samples=700)
    with db:
        db.execute("INSERT INTO models VALUES(?,?,?,?)",
                   (cutoff, cutoff, json.dumps(rep), sample_network().dumps()))


def test_temporal_features_and_targets():
    ticks = history()
    c = BASE + DAY
    first = windows(ticks, c)
    ticks[ticks[:, 0] >= BASE+LOOKBACK*STEP, 1] += 80
    after = windows(ticks, c)
    np.testing.assert_array_equal(first.features[LOOKBACK], after.features[LOOKBACK])
    labels, count = outcomes(after, LIMITS, {})
    assert count == 0 and np.isfinite(labels[LOOKBACK]) and np.isnan(labels[-13:]).all()
    missing = windows(np.delete(ticks, slice(0, 20), axis=0), c)
    assert missing.boundaries[0] == BASE + STEP
    gap = windows(np.delete(ticks, slice(155, 161), axis=0), c)
    assert not gap.valid[LOOKBACK]
    with pytest.raises(ValueError):
        windows(ticks, c-STEP)


def test_no_validation_leak(monkeypatch):
    w = windows(history(3 * DAY), BASE+3*DAY)
    labels, _ = outcomes(w, LIMITS, {})
    cutoff = BASE+2*DAY
    changed = labels.copy()
    changed[w.boundaries + HORIZON >= cutoff - STEP] = 50.
    import app.ai.model as model
    monkeypatch.setattr(model, "WARMUP", WEEK-DAY)
    a, _ = walk_forward(w, labels)
    b, _ = walk_forward(w, changed)
    test = (w.boundaries >= cutoff) & (w.boundaries < cutoff+3600)
    assert np.isfinite(a[test]).all()
    np.testing.assert_allclose(a[test], b[test])


def test_percent_decisions_and_settled_feedback(tmp_path):
    a = Account(LIMITS.initial, LIMITS.initial)
    assert a.decide(BASE, 1000, -.0001, BASE-STEP, 0., LIMITS)[0].side == "hold"
    decision, buy = a.decide(BASE+STEP, 1000, .006, BASE, 0., LIMITS)
    assert decision.side == "buy" and 0 < decision.percent < 10
    assert (LIMITS.initial-a.cash)/(LIMITS.initial-LIMITS.reserve)*100 == pytest.approx(decision.percent, abs=.0001)
    assert a.decide(BASE+STEP+1, 1000, -.01, BASE, 0., LIMITS)[1] is None
    prev = a.qty
    partial, first = a.decide(BASE+2*STEP, 1010, -.007, BASE, 0., LIMITS)
    assert partial.side == "sell" and 0 < partial.percent < 100
    assert a.qty / prev == pytest.approx(1-partial.percent/100, abs=.00001)
    assert a.closed == 0
    with closing(connect(tmp_path)) as db:
        db.executemany("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)", [buy, first])
        assert not settled_returns(db, BASE+3*STEP)
        decision, last = a.protect(BASE+3*STEP, 985, LIMITS, BASE)
        assert decision.percent == 100 and not a.qty and a.closed == 1
        db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)", last)
        gain = a.cash - LIMITS.initial
        assert gain == pytest.approx(first[7]+last[7])
        assert settled_returns(db, BASE+4*STEP)[BASE+STEP] == pytest.approx(gain / (buy[2]*buy[3]+buy[4]))


@pytest.mark.parametrize("bad", [None, float("nan"), -.01, LIMITS.edge])
def test_no_entry_for_missing_or_poor_prediction(bad):
    a = Account(LIMITS.initial, LIMITS.initial)
    assert a.decide(BASE, 1000, bad, BASE-STEP, 0, LIMITS)[0].side == "hold"
    assert a.qty == 0


def test_ledger_restart_and_notification_once_per_fill(cfg):
    class Stub:
        def __init__(self):
            self.messages = []

        def send_message(self, message):
            self.messages.append(message)

    engine = Engine(cfg)
    gateway = Stub()
    engine.alerts = alerts = Notifications(engine, gateway=gateway)
    with closing(connect(engine.root)) as db:
        start = BASE-LOOKBACK*STEP
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", history(LOOKBACK*STEP, start))
        save_model(db, BASE-STEP)
        engine.restore(db)
        alerts.boot()
        engine.on_tick(db, BASE+1, 1000, 100, .03)
        assert engine.account.qty and engine.decision.side == "buy"
        assert len(engine.activations[0]) == 14 and len(engine.activations[1]) == 16
        again = Engine(cfg)
        again.restore(db)
        again.alerts = alerts
        again.on_tick(db, BASE+4, 1000, 150, .03)
        assert engine.account == again.account
        again.on_tick(db, BASE+7, 970, 180, .02)
        assert again.decision.side == "sell" and again.account.closed == 1
        assert db.execute("SELECT count(*) FROM trades").fetchone()[0] == 2
        assert db.execute("SELECT turnover FROM ticks WHERE ts=?", (BASE+4,)).fetchone()[0] == 50
        assert len(alerts.list_records()) == 2
        report = alerts.report._build_report_message()
        assert "총 매수 1회" in report and "손절 1회" in report
        json.dumps(again.state(), allow_nan=False)
    alerts.close()
    text = "\n".join(gateway.messages)
    assert text.count("매수 체결") == 1 and text.count("손절 매도 체결") == 1
    assert text.count("시장 변동성 알림") == 1 and text.count("재시작 완료") == 1
    assert "별도로 시작" not in text


def test_trade_loop_does_not_execute_when_disabled_or_delayed(cfg):
    with pytest.raises(ValueError):
        Engine(replace(cfg, trading_mode="live"))
    with pytest.raises(ValueError):
        Engine(replace(cfg, auto_promote_to_live=True))
    with pytest.raises(ValueError):
        Engine(replace(cfg, trade_market="KRW-BTC"))
    with closing(connect(cfg.storage_dir)) as db:
        engine = Engine(replace(cfg, auto_trading_enabled=False))
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", history(LOOKBACK*STEP, BASE-LOOKBACK*STEP))
        save_model(db, BASE-STEP)
        engine.restore(db)
        engine.on_tick(db, BASE+1, 1000, 500, .001)
        assert engine.decision.reason == "paused" and not engine.account.qty
        second = Engine(cfg)
        second.restore(db)
        second.on_tick(db, BASE+20, 1000, 600, .001)
        assert second.decision.reason == "wait" and not second.account.qty


def test_protection_independent_of_network():
    a = Account(LIMITS.initial, LIMITS.initial)
    _, buy = a.decide(BASE, 1000, .02, BASE-STEP, 0., LIMITS)
    assert a.qty and buy
    decision, trade = a.protect(BASE+HORIZON, 1000, LIMITS, BASE)
    assert decision.side == "sell" and decision.percent == 100
    assert trade[7] < 0 and trade[7] / (buy[2]*buy[3]+buy[4]) == pytest.approx(LIMITS.factor-1)


def test_retention_only_after_success_and_keeps_ledger(tmp_path):
    with closing(connect(tmp_path)) as db:
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", [(BASE-10*DAY, 1., 0.),(BASE-DAY, 2., 0.)])
        db.execute("INSERT INTO trades(ts) VALUES(?)", (BASE-200*DAY,))
        db.execute("INSERT INTO equity VALUES(?,?)", (BASE-200*DAY, 999))
        db.commit()
        assert maintain(db) == {}
        for j in range(KEEP_MODELS+2):
            save_model(db, BASE-j*3600)
        assert maintain(db) == dict(quotes=1, models=2, equity=1)
        assert db.execute("SELECT ts FROM ticks").fetchall() == [(BASE-DAY,)]
        assert db.execute("SELECT count(*) FROM trades").fetchone() == (1,)
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_gzip_import_and_verification(tmp_path):
    folder = tmp_path/"reset_archive"/"scalping"
    folder.mkdir(parents=True)
    path = folder/"market-observations.jsonl-20261229-110022"
    row = dict(recorded_at=datetime.fromtimestamp(BASE-30, UTC).isoformat(), market=MARKET,
               mode="demo", trade_price=1000, traded_value=100)
    raw = (json.dumps(row)+"\n")*30 + "invalid\n"
    path.write_text(raw)
    other = folder/"notes.jsonl"
    other.write_text("preserve")
    with closing(connect(tmp_path)) as db:
        with pytest.raises(ValueError):
            compress_archives(db, tmp_path)
        save_model(db)
        assert compress_archives(db, tmp_path)["files"] == 1
        assert not path.exists() and other.read_text() == "preserve"
        assert gzip.open(str(path)+".gz", "rt").read() == raw
        assert len(list(iter_jsonl_objects(path))) == 30
        assert tail_jsonl_objects(path, limit=1) == [row]
        result = import_week(db, tmp_path, BASE)
        assert next(iter(result.values())) == {"added": 1, "bad_rows": 1}
        assert not import_week(db, tmp_path, BASE)
        path.write_text("changed")
        with pytest.raises(ValueError):
            compress_archives(db, tmp_path)
        assert path.read_text() == "changed"


def test_candles_and_stale_cache(tmp_path):
    seen = []

    def request(req):
        seen.append(req.url.path)
        return httpx.Response(200, json=[dict(market=MARKET, candle_date_time_utc="2026-01-01T00:00:00",
                                              opening_price=10, high_price=13, low_price=8,
                                              trade_price=12, candle_acc_trade_volume=789)])
    feed = CandleCache(tmp_path, "https://test", transport=httpx.MockTransport(request))
    for interval, suffix in INTERVALS.items():
        assert feed.get(interval)["bars"][0][5] == 789
        assert seen[-1].endswith(suffix)
        assert not feed.get(interval)["stale"]
    assert len(seen)==5
    feed.close()
    data = json.loads((tmp_path/"chart-15m.json").read_text())
    data["at"] = time.time()-90
    (tmp_path/"chart-15m.json").write_text(json.dumps(data))
    transport = httpx.MockTransport(lambda r: httpx.Response(429))
    cached = CandleCache(tmp_path, "https://test", transport)
    assert cached.get("15m")["stale"] and len(cached.get("15m")["bars"]) == 1
    cached.close()


def test_delayed_public_quote_rejected():
    response = dict(market=MARKET, trade_price=1000, acc_trade_price=100, signed_change_rate=0, timestamp=BASE*1000)
    with httpx.Client(base_url="https://test", transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=[response]))) as client:
        assert ticker(client, clock=lambda: BASE+3)[1] == 1000
        with pytest.raises(ValueError):
            ticker(client, clock=lambda: BASE+45)


def test_dashboard_is_read_only_and_does_not_expose_private_settings(cfg):
    app = create_ai_app(replace(cfg, telegram_bot_token="never-visible"))
    assert all('POST' not in getattr(r, "methods", ()) for r in app.routes)
    assert "never-visible" not in json.dumps(app.state.engine.state())
    assert {"/", "/dashboard", "/api/candles", "/api/state"}.issubset({r.path for r in app.routes})
    app.state.candles.close()


def test_temporal_fit_serialization_and_replay():
    ticks = history(2*DAY)
    w = windows(ticks, BASE+2*DAY)
    labels, _ = outcomes(w, LIMITS, {})
    settled = np.isfinite(labels)
    model = fit(w.features[settled], labels[settled], w.boundaries[settled])
    restored = Network.loads(model.dumps())
    np.testing.assert_allclose(restored.predict(w.features), model.predict(w.features))
    corrupted = json.loads(model.dumps())
    corrupted["scale"][0] = 0
    with pytest.raises(ValueError):
        Network.loads(json.dumps(corrupted))
    predictions = np.full(len(labels), np.nan)
    predictions[LOOKBACK] = .01
    predictions[LOOKBACK+1] = -.006
    replay = simulate(w, predictions, LIMITS)
    assert replay["closed"] == 1 and [row[1] for row in replay["fills"]] == ["buy", "sell", "sell"]
    assert replay["drawdown"] >= 0
    assert replay["net"] == pytest.approx(sum(row[3] or 0 for row in replay["fills"]) / LIMITS.initial)


def test_finished_training_activates_only_after_one_full_bar(cfg):
    engine = Engine(cfg)
    with closing(connect(engine.root)) as db:
        db.executemany("INSERT INTO ticks VALUES(?,?,?)", history(LOOKBACK*STEP, BASE-LOOKBACK*STEP))
        engine.restore(db)
        engine.pending = sample_network(), dict(cutoff=BASE), BASE+7
        engine.on_tick(db, BASE+10, 1000, 10, 0)
        assert not engine.account.qty and engine.state()["ready_at"] == BASE+STEP
        for sec in range(25, STEP, 15):
            engine.on_tick(db, BASE+sec, 1000, sec, 0)
        engine.on_tick(db, BASE+STEP+1, 1000, 500, 0)
        assert engine.state()["ready_at"] is None
        assert engine.decision.model_at == BASE and engine.decision.side == "buy"


def test_restart_trains_latest_closed_bar_and_respects_activation_delay(cfg, monkeypatch):
    hour = BASE // HORIZON * HORIZON
    now = hour + 2 * STEP + 43
    previous = hour - STEP
    latest = hour + 2 * STEP
    assert scheduled_cutoff(now, startup=True) == latest
    assert scheduled_cutoff(now) == previous
    assert scheduled_cutoff(hour + HORIZON - STEP) == hour + HORIZON - STEP
    monkeypatch.setattr("app.ai.runtime.time.time", lambda: now)
    with closing(connect(cfg.storage_dir)) as db:
        save_model(db, previous)
        save_model(db, latest)
        engine = Engine(cfg)
        engine.restore(db)
        assert engine.cutoff == previous
        assert engine.state()["ready_at"] == latest + STEP
        engine.on_tick(db, latest + STEP + 1, 1000, 100, .001)
        assert engine.cutoff == latest and engine.pending is None
