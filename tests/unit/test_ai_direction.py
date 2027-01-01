"""New issues use the entire five-minute interval. Older results stay frozen."""
from contextlib import closing
import json

import numpy as np
import pytest

from app.ai import direction, forecasts, target_windows
from app.ai.data import DAY, HORIZON, LOOKBACK, STEP, connect, windows
from app.ai.model import Network
from app.ai.price import PriceStudy
from app.ai.target_windows import WINDOW

T = 1_790_100_000 // DAY * DAY
DUE = T + HORIZON
DUE4 = T + direction.DURATION


def test_independent_four_hour_grades_and_immutable_first_issue(tmp_path):
    with closing(connect(tmp_path)) as db, db:
        for up in (np.nan, 1.1, None):
            assert not direction.issue(db, T, 1000, T-STEP, up)
        for i, up in enumerate((.5, .1, .8, .22, .52, .1)):
            assert direction.issue(db, T+STEP*i, 1000, T-STEP, up)
        assert not direction.issue(db, T+10, 1010, T, .2)
        rows = [(DUE4-1, 1), (DUE4, 990), (DUE4+100, 1010), (DUE4+299.99, 1009),
                (DUE4+300, 950), (DUE4+610, 999), (DUE4+901, 999), (DUE4+1199, 1001)]
        db.executemany("INSERT INTO ticks VALUES(?,?,1)", rows)
        assert not direction.settle(db, DUE4+WINDOW-.01)
        assert direction.summary(db, "live", DUE4+299, T)["accuracy"] is None
    with closing(connect(tmp_path)) as db, db:
        assert direction.settle(db, DUE4+WINDOW)
        first = direction.summary(db, "live", DUE4+WINDOW, T)["points"][0]
        assert first == dict(issued=T, due=DUE4, base=1000, side="up", up=.5,
                             samples=3, actual=1003, status="hit")
        assert direction.settle(db, DUE4+5*STEP)
        assert not direction.settle(db, DUE4+5*STEP)
        summary = direction.summary(db, "live", DUE4+5*STEP, T)
        assert [p["status"] for p in summary["points"]] == ["hit", "hit", "miss", "flat", "missing", "pending"]
        assert summary["accuracy"] == .5 and summary["scored"] == 4
        assert not forecasts.summary(db, "live", DUE4+5*STEP, T)["points"]
        db.execute("INSERT INTO direction_replays VALUES(?,?)", (T, json.dumps([[T, 1000, .1, 1001, 81]])))
        assert direction.summary(db, "replay", DUE4+5*STEP, T)["miss"] == 1
        assert not direction.summary(db, "replay", DUE4+5*STEP, T-STEP)["points"]
        with pytest.raises(ValueError):
            direction.summary(db, "invalid", T, T)


def test_one_hour_exact_trade_not_range_or_mean_and_separate_previous_grades(tmp_path):
    with closing(connect(tmp_path)) as db, db:
        assert forecasts.issue(db, T-STEP, 1000, 0, T-2*STEP, 1)
        db.execute("INSERT INTO ticks VALUES(?,?,1)", (DUE-STEP, 1000))
        for i in range(2):
            assert forecasts.issue(db, T+i*STEP, 1000, .002, T-STEP, 1, windowed=True)
        assert forecasts.settle(db, DUE+2*STEP)
        assert not forecasts.settle(db, DUE+2*STEP)
        before = forecasts.summary(db, "live", DUE+299, T)
        assert before["windowed"] and before["accuracy"] is None and before["pending"] == 2
        assert before["previous"]["hits"] == before["previous"]["count"] == 1
        assert target_windows.ready(db, DUE+299) is None
        job = target_windows.ready(db, DUE+300)
        with pytest.raises(ValueError):
            target_windows.complete(db, job, [], DUE+299)
        prints = [(DUE-1, 1002), (DUE, 1000), (DUE+299, 1004), (DUE+300, 1002)]
        assert target_windows.complete(db, job, prints, DUE+300)
        assert not target_windows.complete(db, job, [(DUE+10, 1002)], DUE+301)
        job = target_windows.ready(db, DUE+600)
        assert target_windows.complete(db, job, [(DUE+300, 990), (DUE+599.1, 1002)], DUE+600)
        result = forecasts.summary(db, "live", DUE+601, T)
        old, skipped, touched = result["points"]
        assert old["status"] == "hit" and "window" not in old
        assert skipped["actual"] == skipped["estimate"] and skipped["status"] == "miss"
        assert touched["actual"] != touched["estimate"] and touched["status"] == "hit"
        assert touched["window"]["first_hit"] == DUE+599.1 and "levels" not in touched["window"]
        assert result["accuracy"] == .5 and result["mae"] == 3
        assert result["benchmark"]["flat_hits"] == result["benchmark"]["hits"] == 1


def test_unavailable_public_data_is_retried_then_excluded(tmp_path):
    with closing(connect(tmp_path)) as db, db:
        forecasts.issue(db, T, 1000, .002, T-STEP, 1, windowed=True)
        now = DUE+WINDOW
        for delay in (15, 30, 60):
            assert not target_windows.complete(db, target_windows.ready(db, now), None, now)
            assert not target_windows.ready(db, now+delay-1)
            now += delay
        assert target_windows.complete(db, target_windows.ready(db, now), None, now)
        result = forecasts.summary(db, "live", now, T)
        assert result["missing"] == 1 and result["accuracy"] is None and not result["points"]


def test_public_trades_page_across_utc_midnight_and_deduplicate_cursor(monkeypatch):
    market = "KRW-BTC"
    def row(second):
        return dict(market=market, timestamp=int(1000*(T+second)), trade_price=1000,
                    sequential_id=int(second*1000)+1700000000)
    pages = iter([[row(-1), row(-5), row(-60)], [row(-60), row(-101), row(-102)],
                  [row(200), row(199.999), row(1)], [row(1), row(0)]])
    calls = []
    def page(client, params):
        calls.append(params.copy())
        return next(pages)
    monkeypatch.setattr(target_windows, "PAGE", 3)
    monkeypatch.setattr(target_windows, "_page", page)
    with pytest.raises(ValueError):
        target_windows.prints(None, market, T-100, now=T+199)
    rows = target_windows.prints(None, market, T-100, now=T+202)
    assert [ts-T for ts, _ in rows] == pytest.approx([-60, -5, -1, 0, 1, 199.999])
    assert [p.get("days_ago") for p in calls] == [1, 1, None, None]
    assert "to" not in calls[0] and calls[2]["to"] == "000320"
    assert calls[1]["cursor"] == str(row(-60)["sequential_id"]) and "cursor" not in calls[2]
    monkeypatch.setattr(target_windows, "_page", lambda client, params: [row(2), row(1), row(0)])
    with pytest.raises(ValueError, match="stalled"):
        target_windows.prints(None, market, T, now=T+WINDOW)


def test_labels_available_only_after_window_and_live_feedback_replaces_sampled_prices(tmp_path):
    times = np.arange(T, T+DAY, 30.)
    prices = 1000 + (np.arange(len(times))//10 % 2)
    i = LOOKBACK
    issued = T+i*STEP
    w = windows(np.column_stack([times, prices, np.ones(len(times))]), T+DAY)
    with closing(connect(tmp_path)) as db, db:
        direction.issue(db, issued, 1000, T, .55)
        direction.issue(db, issued+STEP, 1001, T, .45)
        db.execute("INSERT INTO ticks VALUES(?,?,1)", (issued+direction.DURATION+270, 1007))
        settled = issued+direction.DURATION+STEP+5
        direction.settle(db, settled)
        forecasts.issue(db, issued, 1000, 0, T, 1, windowed=True)
        end = issued+HORIZON+STEP
        target_windows.complete(db, target_windows.ready(db, end), [(end-1, 1006)], end+11)
        forecasts.issue(db, issued+STEP, 1001, 0, T, 1, windowed=True)
        target_windows.complete(db, target_windows.ready(db, end+STEP), [], end+STEP)
        study = PriceStudy(w, db, with_direction=True)
        assert study.observed[i] == end+11 and study.actual[i] == 1006 and study.traded[i] == {1006}
        assert np.isnan(study.observed[i+1]) and np.isnan(study.returns[i+1])
        assert np.isnan(study.actual[-13]) and np.isfinite(study.actual[-14])
        direction_study = study.direction
        assert direction_study.observed[i] == settled and direction_study.actual[i] == 1007
        assert np.isnan(direction_study.actual[i+1])  # A pending issue must not be reconstructed.
        assert np.isnan(direction_study.actual[-49]) and np.isfinite(direction_study.actual[-50])
        direction_study.predicted[i] = .6
        assert direction_study.replay(settled) == []
        assert direction_study.replay(settled+1) == [[issued, 1000., .6, 1007., 1.]]
        model = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16), np.zeros(16), 0.,
                        price_head=np.stack([np.zeros(28), np.ones(28), np.zeros(28)]))
        assert direction_study.finish(model, T+DAY)["feedback"] == 1
        assert np.isfinite(study.fit(model, T+DAY)).all()


def test_regularized_direction_output_needs_both_labels_and_honors_cutoff():
    z = np.zeros((direction.MIN_TRAIN, 27))
    z[:, 0] = np.tile([-1., 1.], len(z)//2)
    assert direction.fit(z, np.ones(len(z), bool)) is None
    assert direction.fit(z[:-1], z[:-1, 0] > 0) is None
    head = direction.fit(z, z[:, 0] > 0)
    assert head[0] > 0 and abs(head[-1]) < 1e-12
    times = np.arange(T, T+2*DAY, 60.)
    prices = 1000 + 10*np.sin(np.arange(len(times))/70)
    w = windows(np.column_stack([times, prices, np.ones(len(times))]), T+2*DAY)
    study = PriceStudy(w, with_direction=True).direction
    model = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16), np.zeros(16), 0.)
    price_head = np.stack([np.zeros(28), np.ones(28), np.zeros(28)])
    before = study.train(model, price_head, T+DAY)
    assert before is not None
    study.actual[study.observed >= T+DAY] = 500.
    np.testing.assert_array_equal(before, study.train(model, price_head, T+DAY))
