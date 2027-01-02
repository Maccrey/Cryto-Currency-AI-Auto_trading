"""Causality, shared inference, live comparisons and persistent delivery."""
from contextlib import closing
from dataclasses import asdict, replace
from io import BytesIO
import json
from zipfile import ZipFile

import numpy as np
import pytest

from app.ai import adaptive, competition, context, direction, forecasts, quality, target_windows
from app.ai.alerts import Notifications, model_message
from app.ai.data import DAY, HORIZON, LOOKBACK, MARKET, STEP, connect, market_root, windows
from app.ai.model import Network, QUOTED_VERSION, VERSION
from app.ai.policy import Limits
from app.ai.portable import dump_model, load_model, package
from app.ai.price import PriceStudy, inputs, readout
from app.ai.readouts import BALANCE_WIDTH, TOUCH_WIDTH, adaptive_forecast
from app.ai.retention import KEEP_MODELS, maintain
from app.ai.runtime import Engine
from app.cli.seed_ai_touches import seed
from app.core.settings import load_settings

T = 1_790_100_000 // DAY * DAY
L = Limits()


def network(adapt=True):
    head = np.zeros((3, 28))
    head[1] = 1
    head[2, -1] = .0001
    net = Network(np.zeros(14), np.ones(14), np.zeros((14, 16)), np.zeros(16),
                  np.zeros(16), -1., neutral=L.factor-1, price_head=head, trust=np.ones(4),
                  quote_rule=1, direction_head=np.linspace(-.2, .2, 28))
    if adapt:
        net.touch_head = np.linspace(-.02, .02, TOUCH_WIDTH)
        net.balance_head = np.linspace(-.04, .04, BALANCE_WIDTH)
    return net


def report(t, v=VERSION):
    return dict(cutoff=t, version=v, limits=asdict(L), samples=1000, feedback=1, reflection={"losses": 1},
                direction=dict(feedback=7, ready=True, scored=100, hits=61),
                price=dict(levels=dict(samples=200, selected=dict(hits=8, mae=2.))),
                validation=dict(net=.003), adaptation=dict(touch_ready=True), indicators={"entry":{"active": False}})


def cfg(tmp_path):
    return replace(load_settings(), storage_dir=tmp_path, trade_market=MARKET, trade_coin="XRP",
                   auto_trading_enabled=False, auto_promote_to_live=False, telegram_notify_in_demo=True,
                   trading_mode="demo")


def save(db, t, v=VERSION):
    db.execute("INSERT INTO models VALUES(?,?,?,?)", (t,t+5,json.dumps(report(t,v)),network(v==VERSION).dumps()))


def test_bid_ask_imbalance_filtered_by_time_and_sequence():
    book = dict(market=MARKET,timestamp=T*1000,orderbook_units=[dict(bid_size=3,ask_size=1)]*6)
    def trade(age,side,size):
        return dict(market=MARKET,timestamp=(T-age)*1000,ask_bid=side,trade_volume=size,sequential_id=age)
    trades = [trade(15,"BID",2),trade(16,"ASK",6),trade(15,"BID",2),trade(301,"BID",10),trade(-1,"ASK",100)]
    assert context.flow_values(book,trades,MARKET,T) == (T,.5,-.5)
    with pytest.raises(ValueError):
        context.flow_values(book,trades,MARKET,T+90)
    with pytest.raises(ValueError):
        context.flow_values(book,[trade(1,"BID",np.nan)],MARKET,T)


def test_market_context_never_uses_current_or_future_candle_or_self(tmp_path):
    ts = np.arange(T-DAY,T,60.)
    prices = 1000+np.sin(np.arange(len(ts))/15)
    w = windows(np.column_stack((ts,prices,np.ones(len(ts)))), T)
    with closing(connect(market_root(tmp_path,"KRW-BTC"))) as peer, peer:
        peer.executemany("INSERT INTO ticks VALUES(?,?,1)",zip(ts,prices*100))
        peer.execute("INSERT INTO ticks VALUES(?,1,1)",(T,))
    rows = [(T-(220-i)*3600, 1000+i/4) for i in range(221)]
    with closing(connect(market_root(tmp_path,MARKET))) as db, db:
        db.executemany("INSERT INTO market_hours VALUES(?,?)",rows)
        db.executemany("INSERT INTO market_flow VALUES(?,?,?)",[(T-STEP,.2,.4),(T-1,-.4,.2),(T,1,1)])
        before = context.market_inputs(db,w,MARKET)
        assert before[-1,0]>0 and before[-1,1]>0
        assert before[-1,2] == pytest.approx(before[-1,5]) and before[-1,2]!=0
        assert not before[-1,[3,4,6,7]].any()
        np.testing.assert_allclose(before[-1,-2:],[-.1,.3])
        db.execute("INSERT INTO market_hours VALUES(?,?)",(T+HORIZON,1))
        db.execute("INSERT INTO market_flow VALUES(?,1,1)",(T+1,))
        np.testing.assert_array_equal(before,context.market_inputs(db,w,MARKET))


def test_historical_trades_are_labels_only_and_do_not_replace_live_windows(tmp_path,monkeypatch):
    with closing(connect(tmp_path)) as db, db:
        ticks = np.array([(t,1000.,1.) for t in range(T-DAY,T,60)])
        db.executemany("INSERT INTO ticks VALUES(?,?,?)",ticks)
        monkeypatch.setattr("app.cli.seed_ai_touches.prints",lambda c,m,d:[(d,1005),(d+299,1007)])
        result=seed(db,None,MARKET,T,3)
        assert result["windows"] >= 30 and not seed(db,None,MARKET,T,3)["windows"]
        assert not forecasts.summary(db,"live",T,T)["points"]
        w=windows(ticks,T)
        p=PriceStudy(w,db,with_direction=True)
        assert p.actual[-15]==1006 and p.traded[-15]=={1005,1007} and p.exact[-15]
        forecasts.issue(db,int(w.boundaries[-15]),1000,0,T-DAY,1,windowed=True)
        p=PriceStudy(w,db,with_direction=True)
        assert np.isnan(p.actual[-15]) and not p.exact[-15] and not p.traded[-15]


def test_exported_context_and_live_readouts_match(tmp_path):
    net=network()
    data=package(dump_model(net,MARKET,L,T,T+10))
    restored,info,_=load_model(data,MARKET,L)
    assert info["version"]==VERSION
    with ZipFile(BytesIO(data)) as bundle:
        path=tmp_path/"model.json"
        path.write_bytes(bundle.read("model.json"))
        scope={}
        exec(bundle.read("PROMPT.md").decode().split("```python")[1].split("```")[0],scope)
        m,p=scope["read_model"](path,MARKET)
    bars=np.tile([1000.,1002.,999.,1001.,2000.,2.],(48,1))
    ctx=np.array([.0001,.2,.004,-.003,0.,.001,-.0001,0.,.45,-.3])
    x=scope["features"](bars)
    extra=inputs(bars,1000.)
    hidden=net.activations(x)[1]
    detail=forecasts.price_info(1000.,readout(net.price_head,hidden,extra),x,extra)
    detail["up4"]=direction.probability(net,hidden,extra)
    adaptive.infer(restored,detail,x,extra,ctx)
    assert detail["up4"]==pytest.approx(scope["predict_up4"](p,bars,1000.,ctx))
    assert detail["level"]==scope["estimate"](m,p,bars,1000.,ctx)[1]
    assert detail["candidates"][0] == (detail["level"],detail["touch"])
    net.touch_enabled = 0
    guarded,_,_=load_model(dump_model(net,MARKET,L,T,T+10),MARKET,L)
    original = forecasts.price_info(1000.,readout(net.price_head,hidden,extra),x,extra)
    level = original["level"]
    adaptive.infer(guarded,original,x,extra,ctx)
    assert "touch" not in original and original["candidates"] and original["level"] == level
    assert scope["estimate"](m,{**p,"touch_enabled":0},bars,1000.,ctx)[1] == level
    for key,value in (("touch_head",[0]*38),("balance_head",[1]*17),("touch_head",[np.inf]*39),("touch_enabled",2)):
        with pytest.raises(ValueError):
            load_model(json.dumps({**m,"network":{**m["network"],key:value}}).encode(),MARKET,L)
    with pytest.raises(ValueError):
        load_model(json.dumps({**m,"context_features":m["context_features"][::-1]}).encode(),MARKET,L)


def test_touch_fit_uses_individual_levels_not_a_contiguous_price_interval():
    rng=np.random.default_rng(46)
    z=rng.uniform(-1,1,(400,TOUCH_WIDTH))
    y=z[:,10]>0
    coef=adaptive.logistic(z,y,np.ones(len(y)),.012)
    assert coef[10]>0 and np.mean((z @ coef>0)==y)>.9
    ranked,_=adaptive_forecast(coef,None,np.zeros(14),np.zeros(11),69999123.,70000000.,70000000,None)
    assert len({v[0] for v in ranked})==len(ranked)
    assert all(level%1000==0 and 0<=score<=1 for level,score in ranked)
    assert [s for _,s in ranked]==sorted([s for _,s in ranked],reverse=True)


def test_a_short_lucky_streak_cannot_enable_a_correction():
    old = np.zeros(144, bool)
    new = np.ones(144, bool)
    assert adaptive.improves(old,new)
    assert not adaptive.improves(old[1:],new[1:])
    new[:72] = False
    assert not adaptive.improves(old,new)


def test_competition_requires_strict_improvement_and_both_market_directions():
    old=dict(price=20,direction=67,balanced=.5,mae=10,net=.01,drawdown=.01)
    results=dict(paired=144,up=72,down=72,current=old,challenger={**old,"price":21})
    assert competition.decide(results)=="promoted"
    assert competition.decide({**results,"paired":143})=="collecting"
    assert competition.decide({**results,"down":0})=="collecting"
    for key,value in (("price",20),("direction",66),("balanced",.48),("mae",11),("net",0.),("drawdown",.02)):
        assert competition.decide({**results,"challenger":{**results["challenger"],key:value}})=="retained"


def test_frozen_challenger_scored_against_exact_same_issued_points(tmp_path):
    with closing(connect(tmp_path)) as db,db:
        first,second=T-2*DAY,T-DAY
        save(db,first,QUOTED_VERSION)
        save(db,second)
        times=np.arange(T-2*DAY,T,60.)
        w=windows(np.column_stack([times,np.full(len(times),1000.),np.ones(len(times))]),T)
        initial=competition.compare(db,replace(w,boundaries=w.boundaries[:289]),L,report(second))
        assert initial["candidate"]==second and initial["active"]==first
        db.execute("INSERT INTO model_reviews VALUES(?,?,?,?)",(second,first,second,json.dumps(initial)))
        for i in range(competition.MIN_PAIRS):
            issued=second+STEP*(i+1)
            side=1 if i%2 else -1
            forecasts.issue(db,issued,1000,0,first,1,windowed=True)
            direction.issue(db,issued,1000,first,.4)
            competition.record(db,issued,first,second,dict(level=1001,up4=.5+.1*side),-.01,-.01,0,0)
            due=issued+HORIZON
            target_windows.complete(db,target_windows.ready(db,due+STEP),[(due,1001)],due+STEP)
            db.execute("INSERT INTO ticks VALUES(?,?,1)",(issued+4*HORIZON,1000+side))
        direction.settle(db,T-1)
        result=competition.compare(db,w,L,report(T))
        assert result["status"]=="promoted" and result["active"]==second and result["candidate"]==T
        assert result["paired"]==144 and result["challenger"]["price"]==144
        assert result["current"]["price"]==0 and result["current"]["direction"]==72
        assert not db.execute("SELECT 1 FROM trades").fetchone()
        db.execute("UPDATE direction_forecasts SET observed=? WHERE bucket=?",(T,second+STEP))
        assert competition.compare(db,w,L,report(T))["status"]=="collecting"


def test_restart_and_cleanup_keep_champion_and_challenger_instead_of_installing_latest(tmp_path):
    engine=Engine(cfg(tmp_path))
    engine.limits=L
    with closing(connect(engine.root)) as db:
        active,trial=T-2*DAY,T-DAY-STEP
        with db:
            for t in [active, trial, *(T-i*HORIZON for i in range(KEEP_MODELS))]:
                save(db,t)
            review=dict(status="retained",active=active,candidate=trial,validated=T)
            db.execute("INSERT INTO model_reviews VALUES(?,?,?,?)",(T,active,trial,json.dumps(review)))
        maintain(db)
        loaded=competition.load(db,T)[1]
        assert loaded["cutoff"]==active and loaded["reviewed"]==T
        assert db.execute("SELECT 1 FROM models WHERE cutoff=?",(trial,)).fetchone()


def test_daily_results_include_only_mature_live_windows_and_survive_pruning(tmp_path):
    with closing(connect(tmp_path)) as db,db:
        t=T-2*DAY
        forecasts.issue(db,t,1000,0,t-STEP,1,windowed=True)
        forecasts.issue(db,t+STEP,1000,0,t-STEP,1)
        due=t+HORIZON
        target_windows.complete(db,target_windows.ready(db,due+STEP),[(due,1000)],due+STEP)
        direction.issue(db,t,1000,t-STEP,.2)
        db.execute("INSERT INTO ticks VALUES(?,?,0)",(t+direction.DURATION,900))
        direction.settle(db,T)
        quality.archive(db,T)
        quality.archive(db,T)
        expected=[dict(day=quality.day_start(due),price=1,hits=1,flat=1,direction=1,correct=1)]
        assert quality.summary(db,T,None)["days"]==expected
        db.execute("DELETE FROM price_forecasts")
        db.execute("DELETE FROM direction_forecasts")
        assert quality.summary(db,T+10*DAY,None)["days"]==expected


def test_engine_recovers_grades_while_stale_without_trading_or_mixing_trial_predictions(tmp_path):
    engine = Engine(replace(cfg(tmp_path), auto_trading_enabled=True))
    active, trial = T-DAY, T-STEP
    engine.limits = L
    with closing(connect(engine.root)) as db:
        with db:
            save(db, active, QUOTED_VERSION)
            save(db, trial)
            review = dict(status="collecting", active=active, candidate=trial, validated=active)
            db.execute("INSERT INTO model_reviews VALUES(?,?,?,?)", (trial, active, trial, json.dumps(review)))
            db.executemany("INSERT INTO ticks VALUES(?,?,1)",
                           [(ts,1000+ts%7) for ts in range(T-LOOKBACK*STEP, T, 15)])
        engine.pending = competition.load(db, trial)
        engine.on_tick(db, T+1, 1000., 10000., 0.)
        engine.on_tick(db, T+4, 1001., 10100., 0.)
        assert engine.decision.reason == "stale" and not engine.fill_count
        assert db.execute("SELECT cutoff FROM price_forecasts").fetchall() == [(active,)]
        assert db.execute("SELECT cutoff FROM direction_forecasts").fetchall() == [(active,)]
        result = quality.summary(db, T+4, review)["trial"]
        assert result["version"] == VERSION and result["paired"] == 0 and result["issued"] == T+1
        assert len(result["candidates"]) == 5


def test_successful_telegram_is_not_repeated_on_restart_and_failures_retry(tmp_path):
    engine=Engine(cfg(tmp_path))
    messages=[]
    class Fake:
        def send_message(self,message):
            messages.append(message)
            if len(messages)==1:
                raise RuntimeError("offline")
    values=dict(price=40,direction=100,mae=2.,drawdown=.005,net=.004)
    comp=dict(status="promoted",paired=150,current=values,challenger={**values,"price":50})
    info={**report(T),"reviewed":T+DAY,"competition":comp}
    with closing(connect(engine.root)) as db:
        alerts=Notifications(engine,gateway=Fake())
        try:
            with db:
                alerts.queue_model(db,{**info,"competition":{**comp,"status":"collecting"}},T)
                alerts.queue_model(db,{**info,"competition":{**comp,"status":"retained"}},T)
                assert not db.execute("SELECT 1 FROM model_notifications").fetchone()
                alerts.queue_model(db,info,T)
                alerts.queue_model(db,info,T+1)
            alerts.deliver_models()
            assert alerts.gateway.status()["last_failed"]
            with db:
                db.execute("UPDATE model_notifications SET retry=0")
            alerts.deliver_models()
            assert alerts.gateway.status()["last_sent"]
        finally:
            alerts.close()
        again=Notifications(engine,gateway=Fake())
        try:
            with db:
                again.queue_model(db,info,T+3)
            again.deliver_models()
        finally:
            again.close()
    assert len(messages)==2
    assert all(word in messages[-1] for word in ("KRW-XRP","모델 업데이트","26.67% → 33.33%","4시간 방향","모의 수익률","평균 절대오차"))
    assert "과거 시세" in model_message(MARKET,report(T),T)
    assert "외부 모델" in model_message(MARKET,{**info,"imported":True},T)


def test_only_activated_models_trigger_an_update_for_this_pair(tmp_path):
    class Fake:
        def __init__(self):
            self.messages = []

        def send_message(self, body):
            self.messages.append(body)

    gateway = Fake()
    engine = Engine(replace(cfg(tmp_path), trade_market="KRW-ETH", trade_coin="ETH"))
    engine.limits = L
    engine.alerts = Notifications(engine, gateway=gateway)
    try:
        with closing(connect(engine.root)) as db:
            initial = dict(status="initial", active=T, candidate=None, validated=T)
            engine.pending = (network(), dict(report(T), competition=initial, reviewed=T), T+5)
            engine.on_tick(db, T+10, 1000., 5000., 0.)
            assert not db.execute("SELECT 1 FROM model_notifications").fetchone()
            engine.on_tick(db, T+STEP+1, 1000., 5100., 0.)
            engine.on_tick(db, T+2*STEP+1, 1000., 5200., 0.)
            engine.alerts.worker.submit(lambda: None).result(timeout=5)
            assert db.execute("SELECT count(*) FROM model_notifications WHERE sent IS NOT NULL").fetchone() == (1,)
            engine.settings = replace(engine.settings, telegram_notify_in_demo=False)
            with db:
                engine.alerts.queue_model(db, dict(report(T), imported=True), T+3*STEP)
            assert db.execute("SELECT count(*) FROM model_notifications").fetchone() == (1,)
    finally:
        engine.alerts.close()
    assert len(gateway.messages) == 1
    assert all(word in gateway.messages[0] for word in ("KRW-ETH","4.00% (8/200)","61.00% (61/100)"))


def test_live_comparison_grades_each_horizon_then_counts_complete_pairs(tmp_path):
    active, candidate = T-DAY, T-STEP
    with closing(connect(tmp_path)) as db, db:
        save(db, active, QUOTED_VERSION)
        save(db, candidate)
        for i in range(5):
            issued = T+i*STEP
            forecasts.issue(db, issued, 1000, 0, active, 1, windowed=True)
            direction.issue(db, issued, 1000, active, .4)
            competition.record(db, issued, active, candidate, dict(level=1001, up4=.6), 0, 0, 0, 0)
            due = issued+HORIZON
            # The incumbent lies between prints but never traded at its price.
            target_windows.complete(db, target_windows.ready(db, due+STEP),
                                    [(due, 999), (due+1, 1001)], due+STEP)
        db.execute("UPDATE direction_forecasts SET issued=issued+1 WHERE bucket=?", (T+2*STEP,))
        db.execute("UPDATE price_forecasts SET cutoff=? WHERE bucket=?", (candidate, T+3*STEP))
        db.execute("UPDATE price_forecasts SET actual=NULL WHERE bucket=?", (T+4*STEP,))
        args = (db, active, candidate)
        partial = competition.progress(*args, T+2*HORIZON)
        assert partial["price"] == dict(count=2, current=0, challenger=2)
        assert partial["paired"] == partial["direction"]["count"] == 0
        for i, value in enumerate([1002, 1000]):
            db.execute("INSERT INTO ticks VALUES(?,?,0)", (T+direction.DURATION+i*STEP, value))
        end = T+5*HORIZON
        direction.settle(db, end)
        assert competition.progress(*args, end)["direction"]["count"] == 0
        final = competition.progress(*args, end+1)
        assert final["direction"] == dict(count=2, current=0, challenger=1)
        assert (final["paired"], final["rises"], final["falls"]) == (2, 1, 0)
        trial = quality.summary(db, end+1, dict(active=active, candidate=candidate))["trial"]
        assert trial["up"] == .6 and trial["rises"] == 1 and trial["falls"] == 0
        assert competition.progress(db, active, T, end+1)["price"]["count"] == 0


def test_declined_candidate_names_and_reasons_survive_rotation_and_restart(tmp_path):
    engine = Engine(cfg(tmp_path))
    active, failed, next_model = T-2*DAY, T-DAY, T-STEP
    old = dict(price=14, direction=77, balanced=.5, mae=3., net=.004, drawdown=.01, closed=2)
    new = dict(price=17, direction=73, balanced=.49, mae=4., net=.002, drawdown=.02, closed=2)
    review = dict(status="retained", paired=150, up=60, down=90, current=old, challenger=new,
                  evaluated=failed, active=active, candidate=next_model, validated=next_model)
    assert competition.decide(review) == "retained"
    assert len(competition.reasons(review)) == 5
    assert len(competition.reasons({**review, "challenger":old})) == 1
    messages = []

    class Fake:
        def send_message(self, body):
            messages.append(body)

    with closing(connect(engine.root)) as db:
        with db:
            for t in (active, failed, next_model, T):
                save(db, t)
            competition.record(db, failed+STEP, active, failed, dict(level=1000, up4=.4), 0, 0, 0, 0)
            # Existing data may predate the snapshot field and already be collecting the next trial.
            db.execute("INSERT INTO model_reviews VALUES(?,?,?,?)",
                       (next_model, active, next_model, json.dumps(review)))
            collecting = dict(active=active, candidate=next_model, status="collecting", paired=1)
            db.execute("INSERT INTO model_reviews VALUES(?,?,?,?)", (T, active, next_model, json.dumps(collecting)))
        for _ in range(2):
            info = competition.load(db, T)[1]
            outcome = info["competition"]["last_decision"]
            assert outcome["proposed"] == competition.model_name(db, failed)
            assert outcome["incumbent"] == competition.model_name(db, active)
            alerts = Notifications(engine, gateway=Fake())
            try:
                with db:
                    alerts.queue_model(db, info, T+STEP)
                alerts.deliver_models()
            finally:
                alerts.close()
        assert len(messages) == 1
        assert competition.model_name(db, next_model) not in messages[0]
        for word in (outcome["proposed"], outcome["incumbent"], "KRW-XRP", "4시간 방향을 4건 덜",
                     "평균 오차", "최대 낙폭", "수익률", "51.33% → 48.67%"):
            assert word in messages[0]
        assert "1시간 가격을" not in messages[0]


def test_insufficient_data_names_missing_samples_and_does_not_claim_a_loss(tmp_path):
    from app.ai.alerts import retained_message
    with closing(connect(tmp_path)) as db:
        scores = dict(paired=29, up=28, down=1)
        info = competition.decision(db, T, T-3*DAY, T-2*DAY, "insufficient", scores)
        text = retained_message(MARKET, info)
        assert "48시간" in text and "부족" in text and "29건" in text and "하락 1건" in text
        assert "덜 맞혔습니다" not in text and "0.00%" not in text


def test_direction_weighting_must_help_in_both_periods_and_use_past_outcomes_only():
    up = np.tile([False, True], 320)
    original = np.full(len(up), .58)
    better = np.where(up, .6, .4)
    assert direction.use_equal_sides(original, better, up)
    assert not direction.use_equal_sides(original[:150], better[:150], up[:150])
    assert not direction.use_equal_sides(original, np.r_[original[:320], better[320:]], up)
    assert not direction.use_equal_sides(original, better, np.ones_like(up))
    study = object.__new__(direction.Study)
    study.plain, study.equal = original, better
    study.actual, study.base = np.where(up, 1001., 999.), np.full(len(up), 1000.)
    study.observed = np.where(np.arange(len(up)) < 120, T-1, T)
    assert not study.prefer_equal(T)
    assert study.prefer_equal(T+1)
    z = np.zeros((600, 27))
    labels = np.arange(600) < 400
    assert direction.fit(z, labels)[-1] > 0
    assert abs(direction.fit(z, labels, equal_sides=True)[-1]) < 1e-10
