"""Exact, prospective quotation and benchmark tests for one-hour prices."""
from contextlib import closing
from io import BytesIO
import json
from zipfile import ZipFile

import numpy as np
import pytest

from app.ai.data import HORIZON, STEP, connect
from app.ai.direction import probability
from app.ai.forecasts import issue, paired_scores, price_info, settle, summary
from app.ai.model import Network, QUOTED_VERSION
from app.ai.policy import Limits
from app.ai.portable import dump_model, load_model, package
from app.ai.price_levels import CLOSE, RULES, evaluate, quote, reference, submit

T = 1_790_100_000 // STEP * STEP


@pytest.mark.parametrize(("price", "expected"), [
    (999.55, 1000), (1020.86, 1021), (5002.6, 5005), (10004.5, 10000),
    (50026, 50050), (100050, 100100), (500251, 500500), (999980, 1000000),
    (2204457.555, 2204000), (68574018.398, 68574000), (68000500, 68001000),
])
def test_forecast_uses_krw_tiers_and_half_up_at_issue(price, expected):
    assert quote(price) == expected
    assert submit(price, np.zeros(11), 1) == expected


def test_changing_reference_keeps_learned_residual():
    extra = np.zeros(11)
    extra[0] = np.log(1000/1004)
    extra[-1] = np.log(.999)
    raw = 1000*np.exp(reference(extra)+np.log(1.003))
    assert submit(raw, extra, CLOSE) == 1007
    assert submit(raw, extra, 1) != 1007


def test_grid_prediction_is_frozen_before_scoring_and_historical_scores_are_unchanged(tmp_path):
    with closing(connect(tmp_path)) as db, db:
        db.execute("INSERT INTO price_forecasts VALUES(?,?,?,?,?,?,?,?,?)",
                   (T-STEP, T-STEP, T-STEP+HORIZON, T-2*STEP, 2204000, 2204458, T-STEP+HORIZON, 2204000, 1))
        detail = price_info(2204000, np.log(2205600/2204000), np.zeros(14), np.zeros(11))
        assert detail["level"] == 2206000 and detail["unit"] == 1000
        assert issue(db, T, 2204000, None, T-STEP, .995, detail=detail)
        assert not issue(db, T+2, 2204000, None, T-STEP, .995, detail={**detail, "level": 2204000})
        pending = summary(db, "live", T+HORIZON-1, T)
        assert pending["quoted"] == {"count": 0}
        assert pending["benchmark"]["flat_hits"] == 1 and pending["hits"] == 0
        db.execute("INSERT INTO ticks VALUES(?,?,0)", (T+HORIZON+1, 2206000))
        settle(db, T+HORIZON+1)
        result = summary(db, "live", T+HORIZON+1, T)
        assert result["accuracy"] == .5
        assert result["points"][0]["estimate"] == 2204458 and result["points"][0]["status"] == "miss"
        assert result["points"][1]["raw"] == pytest.approx(2205600)
        assert result["points"][1]["estimate"] == 2206000 and result["points"][1]["status"] == "hit"
        assert result["quoted"]["count"] == result["quoted"]["hits"] == 1
        assert result["quoted"]["flat_hits"] == 0
        assert result["benchmark"]["count"] == 2


def test_direction_requires_a_move_and_counts_an_unchanged_prediction_as_wrong():
    score = paired_scores([(100, 100, 100), (100, 100, 99), (100, 101, 102), (100, 99, 102)])
    assert score["count"] == 4 and score["moving"] == 3 and score["direction"] == 1
    assert score["same"] == 2 and score["flat_hits"] == score["hits"] == 1
    assert score["relative"] == pytest.approx((1/99 + 4/102)/4)


def test_rule_selection_separates_trial_from_scoring_and_never_sees_future_labels():
    times = T + np.arange(721)*STEP
    base = np.full(len(times), 1000.)
    extra = np.zeros((len(times), 11))
    extra[:, 0] = np.log(1000/1001)
    predicted = np.full(len(times), .0001)
    actual = np.full(len(times), 1001.)
    observed = times + HORIZON
    rules, report = evaluate(times, base, actual, observed, predicted, extra)
    assert np.all(rules[:(288+72+12)] == 1)
    assert rules[-2] == report["rule"] == CLOSE
    assert report["selected"]["hits"] < report["samples"]
    assert report["selected"]["hits"] > report["nearest"]["hits"]
    actual[observed >= times[480]-STEP] = 1000.
    other, _ = evaluate(times, base, actual, observed, predicted, extra)
    np.testing.assert_array_equal(other[:492], rules[:492])
    actual[:] = 1000.
    unadjusted, report = evaluate(times, base, actual, observed, predicted, extra)
    assert np.all(unadjusted == 1) and report["rule"] == 1


@pytest.mark.parametrize("rule", RULES)
def test_downloaded_model_and_reference_script_issue_identical_levels(tmp_path, rule):
    limits = Limits()
    head = np.zeros((3, 28))
    head[1] = 1.
    head[2, -1] = .0025
    model = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16), np.zeros(16), -.1,
                    neutral=limits.factor-1, price_head=head, trust=np.ones(4), quote_rule=rule,
                    direction_head=np.linspace(-.3, .3, 28))
    bundle = package(dump_model(model, "KRW-ETH", limits, T, T+1))
    restored, info, _ = load_model(bundle, "KRW-ETH", limits)
    assert info["version"] == QUOTED_VERSION and restored.quote_rule == rule
    with ZipFile(BytesIO(bundle)) as z:
        scope = {}
        exec(z.read("PROMPT.md").decode().split("```python")[1].split("```")[0], scope)
        path = tmp_path / "model.json"
        path.write_bytes(z.read("model.json"))
        m, p = scope["read_model"](path, "KRW-ETH")
        bars = np.tile([2200000., 2200000., 2200000., 2200000., 22000000., 10.], (48, 1))
        _, expected = scope["estimate"](m, p, bars, 2203000.)
        extra = scope["price_inputs"](bars, 2203000.)
        details = price_info(2203000., .0025 + reference(extra), np.zeros(14), extra, rule=rule)
        assert details["level"] == expected
        score = scope["predict_up4"](p, bars, 2203000.)
        assert score == pytest.approx(probability(restored, np.zeros(16), extra))
        assert scope["predict_up4"]({}, bars, 2203000.) is None
        for invalid in ([0]*27, [0]*29, [1]*28, None):
            bad = {**m, "network": {**m["network"], "direction_head": invalid}}
            with pytest.raises(ValueError):
                load_model(json.dumps(bad).encode(), "KRW-ETH", limits)
        for invalid in (-1, 2, 1.5, [1], None):
            m["network"]["quote_rule"] = invalid
            with pytest.raises(ValueError):
                load_model(json.dumps(m).encode(), "KRW-ETH", limits)
