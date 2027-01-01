from contextlib import closing
from dataclasses import replace
from stat import S_IMODE
import time

from fastapi.testclient import TestClient
import pytest

from app.ai.data import STEP, connect
from app.ai.preferences import demo_config
from app.ai.runtime import Engine
from app.ai.server import create_ai_app
from app.ai.settings_auth import AUTH_FILE, SettingsAccess, initialize
from app.core.settings import load_settings
from app.services.config.env_file import EnvFileService

URL = "http://127.0.0.1:8080"
REMOTE = "https://trading.example"
TEST_PASSWORD = "test-admin-password"
HEADERS = {"Origin": URL, "X-Orbit-Settings": "1"}
RISK = dict(reserve=100_000, daily_loss=150_000, min_order=5_000, risk_pct=1.8, edge_pct=.08, fee_pct=.05)
DEMO = dict(RISK, enabled=True, initial=10_000_000, weight_pct=10., stop_pct=1., cooldown=180)
LIVE = dict(RISK, exchange="upbit", access="example-access-key", secret="example-secret-key")


@pytest.fixture
def api(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("# Keep this comment\nTRADING_MODE=demo\nAI_TRADER_ENABLED=true\n"
                   "AUTO_TRADING_ENABLED=true\nAUTO_TRADING_LIVE_ENABLED=false\n"
                   "DEMO_INITIAL_CAPITAL=10000000\nTELEGRAM_BOT_TOKEN=local-token-only\n"
                   "COINONE_ACCESS_TOKEN=first-token\nCOINONE_SECRET_KEY=first-secret\n")
    for key in ("TRADING_MODE", "LIVE_EXCHANGE", "AUTO_TRADING_LIVE_ENABLED", "AI_TRADER_ENABLED",
                "UPBIT_ACCESS_KEY", "UPBIT_SECRET_KEY", "COINONE_ACCESS_TOKEN", "COINONE_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)
    cfg = replace(load_settings(env_file=env), storage_dir=tmp_path)
    initialize(tmp_path / "ai-xrp", TEST_PASSWORD, REMOTE)
    app = create_ai_app(cfg)
    engine = app.state.engine
    with closing(connect(engine.root)) as db:
        engine.restore(db)
    # No lifespan, external quotes, Telegram or private exchange calls.
    client = TestClient(app, base_url=URL, client=("127.0.0.1", 8333))
    assert client.post("/settings/login", headers=HEADERS, json={"password": TEST_PASSWORD}).status_code == 200
    yield client, engine, cfg
    client.close()
    app.state.markets.close()


def put(client, name, payload, revision=None):
    if revision is None:
        revision = client.get("/settings/current").json()[name]["revision"]
    return client.put("/settings/" + name, json=payload, headers={**HEADERS, "If-Match": revision})


def test_settings_page_only_allows_trusted_origins_and_hides_credentials(api):
    client, engine, cfg = api
    assert 'href="/settings"' in client.get("/dashboard").text
    page = client.get("/settings", follow_redirects=False)
    assert page.status_code == 200 and "데모 모드" in page.text and "실거래" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    current = client.get("/settings/current")
    assert current.headers["cache-control"] == "no-store"
    assert current.json()["live"]["credentials"] == {"upbit": False, "coinone": True}
    for key in ["first-token", "first-secret", "local-token-only"]:
        assert key not in page.text + current.text + client.get("/api/state").text
    assert not EnvFileService(cfg.env_file_path).secret_value("COINONE_SECRET_KEY")["found"]
    for headers in ({}, {**HEADERS, "Origin": "https://outside.example"},
                    {**HEADERS, "host": "outside.example"}, {**HEADERS, "X-Forwarded-For": "127.0.0.1"}):
        assert client.put("/settings/demo", json=DEMO, headers=headers).status_code == 403
    remote = TestClient(client.app, base_url=URL, client=("192.0.2.15", 3333))
    assert remote.get("/settings/current").status_code == 403
    assert remote.put("/settings/live", json=LIVE, headers=HEADERS).status_code == 403
    remote.close()
    assert client.get("/settings/secret/upbit-access-key").status_code == 404
    assert client.post("/settings/trading/start").status_code == 404
    assert engine.revision == 0


def test_demo_capital_risk_and_pause_survive_restart_without_touching_live(api):
    client, engine, cfg = api
    original = cfg.env_file_path.read_bytes()
    with closing(connect(engine.root)) as db:
        now = int(time.time() // STEP) * STEP
        engine.on_tick(db, now, 1000, 1200, .02)
        engine.pending = object(), {"cutoff": now}, now+1
        edited = dict(DEMO, initial=2_000_000, weight_pct=7.5, reserve=50_000, enabled=False,
                      fee_pct=.1, stop_pct=.8, edge_pct=.02, risk_pct=1., cooldown=900)
        response = put(client, "demo", edited)
        assert response.status_code == 200 and response.json()["equity"] == 2_000_000
        assert not client.get("/settings/trading/status").json()["trading_enabled"]
        assert engine.refit_requested and engine.pending is None
        assert engine.limits.max_weight == .075 and engine.limits.stop == .008
        assert engine.limits.edge == .0002 and engine.limits.fee == .001
        assert engine.limits.cooldown == 900 and engine.limits.risk == .01
        assert demo_config(db, cfg) == (1, engine.limits, False)
        restored = Engine(cfg)
        restored.restore(db)
        assert restored.limits == engine.limits
        assert restored.account.cash == restored.account.initial == 2_000_000
        assert restored.curve and all(v == 0 for _, v in restored.curve)
        assert restored.state()["decision"]["reason"] == "paused"
        assert not restored.settings.auto_trading_enabled
        assert put(client, "demo", DEMO, "0").status_code == 409
        assert restored.account == engine.account
    assert cfg.env_file_path.read_bytes() == original


def test_capital_locked_after_fill_and_protection_survives_pause(api):
    client, engine, cfg = api
    now = int(time.time() // STEP) * STEP
    with closing(connect(engine.root)) as db:
        _, buy = engine.account.decide(now, 1000., .01, now-STEP, 0., engine.limits)
        db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)", buy)
        engine.on_tick(db, now+2, 1000., 2000., 0.)
        assert client.get("/settings/current").json()["demo"]["capital_locked"]
        for changes in (dict(initial=2_000_000), dict(stop_pct=.5), dict(fee_pct=.2)):
            assert put(client, "demo", dict(DEMO, **changes)).status_code == 409
        assert engine.revision == 0
        assert put(client, "demo", dict(DEMO, enabled=False)).status_code == 200
        assert not engine.refit_requested
        engine.on_tick(db, now+5, 950., 2100., 0.)
        assert engine.account.closed == 1 and engine.decision.reason == "stop"
        assert put(client, "demo", dict(DEMO, initial=2_000_000)).status_code == 409
        assert db.execute("SELECT count(*) FROM trades").fetchone()[0] == 2


def test_live_profile_is_read_by_live_engine_only_and_never_switches_modes(api, monkeypatch):
    client, engine, cfg = api
    before = engine.demo_settings()
    live = dict(LIVE, reserve=370_000, daily_loss=90_000, min_order=12_000,
                risk_pct=.5, edge_pct=.25, fee_pct=.08)
    previous = client.get("/settings/current").json()["live"]["revision"]
    response = put(client, "live", live, previous)
    assert response.status_code == 200 and response.json()["credentials"]["upbit"]
    assert response.json()["fees"]["upbit"] == .08
    assert "example-secret" not in response.text and "example-access" not in response.text
    assert put(client, "live", dict(RISK, exchange="upbit"), previous).status_code == 409
    assert put(client, "live", dict(live, access="", secret="")).status_code == 200
    assert engine.demo_settings() == before and engine.revision == 0
    path = cfg.env_file_path
    assert S_IMODE(path.stat().st_mode) == 0o600 and path.read_text().startswith("# Keep this comment")
    demo = load_settings(env_file=path)
    assert demo.trading_mode == "demo" and demo.ai_trader_enabled and not demo.auto_trading_live_enabled
    assert demo.min_cash_reserve == cfg.min_cash_reserve and demo.trading_fee_rate == cfg.trading_fee_rate
    assert demo.telegram_bot_token == cfg.telegram_bot_token
    assert demo.upbit_access_key == LIVE["access"] and demo.upbit_secret_key == LIVE["secret"]
    assert not client.get("/settings/trading/status").json()["live_orders"]
    # Inspect the settings loader only. Never initialize a live client.
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("AI_TRADER_ENABLED", "false")
    actual = load_settings(env_file=path)
    assert actual.min_cash_reserve == 370_000 and actual.max_daily_loss == 90_000
    assert actual.capital_risk_pct == .005 and actual.profile_min_net_edge_pct == .0025
    assert actual.min_order_amount_krw == 12_000 and actual.trading_fee_rate == .0008
    assert actual.live_exchange == "upbit" and not actual.auto_trading_live_enabled
    assert put(client, "live", dict(RISK, exchange="coinone", fee_pct=.15)).status_code == 200
    coinone = load_settings(env_file=path)
    assert coinone.live_exchange == "coinone" and coinone.coinone_fee_rate == .0015
    assert coinone.coinone_secret_key == "first-secret" and coinone.upbit_access_key == LIVE["access"]


def test_invalid_settings_do_not_mutate_or_echo_input(api):
    client, engine, cfg = api
    before = cfg.env_file_path.read_bytes()
    for changes in (dict(initial=90_000), dict(enabled="false"), dict(weight_pct=110), dict(risk_pct=-1),
                    dict(min_order=0), dict(stop_pct=2), dict(trading_mode="live"), dict(daily_loss=0)):
        assert put(client, "demo", dict(DEMO, **changes)).status_code == 422
    for changes in (dict(access=""), dict(secret="***"), dict(secret="abc\nINVALID=value"),
                    dict(secret="forbidden$input"), dict(exchange="unknown"), dict(fee_pct=5),
                    dict(auto_trading_live_enabled=True), dict(trading_mode="live")):
        response = put(client, "live", dict(LIVE, **changes))
        assert response.status_code == 422
        assert "example-" not in response.text and "forbidden" not in response.text
    assert cfg.env_file_path.read_bytes() == before
    assert engine.revision == 0


def test_server_pause_wins_over_saved_demo_switch(api):
    client, engine, cfg = api
    assert put(client, "demo", DEMO).status_code == 200
    paused = Engine(replace(cfg, auto_trading_enabled=False))
    with closing(connect(paused.root)) as db:
        paused.restore(db)
    assert not paused.demo_settings()["enabled"] and not paused.demo_settings()["server_enabled"]
    assert not paused.state()["enabled"]


def test_reconfigure_during_fit_discards_stale_result(api, monkeypatch):
    from concurrent.futures import Future
    from app.ai.preferences import DemoSettings

    _, engine, cfg = api
    calls = []

    class Pool:
        def __init__(self, max_workers):
            assert max_workers == 2  # One fit and one public trade lookup can run concurrently.

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def submit(self, job, scheduled, limits):
            calls.append(limits)
            future = Future()
            future.set_result((object(), {"cutoff": scheduled}, time.time()))
            return future

    def change_while_training(client, *, market):
        if len(calls) == 1 and engine.revision == 0:
            engine.configure_demo(DemoSettings(**dict(DEMO, weight_pct=4.)), "0")
        else:
            engine.stop.set()
        return time.time(), 1000., 100., 0.

    monkeypatch.setattr("app.ai.runtime.ThreadPoolExecutor", Pool)
    monkeypatch.setattr("app.ai.runtime.ticker", change_while_training)
    monkeypatch.setattr(engine.stop, "wait", lambda _: None)
    engine.run()
    assert [limits.max_weight for limits in calls] == [.10, .04]
    assert engine.pending is None and engine.model is None


def remote_client(app, url=REMOTE):
    client = TestClient(app, base_url=url, client=("192.0.2.8", 22331))
    client.headers.update({**HEADERS, "Origin": url})
    return client


def test_remote_login_and_save_logout_and_expiry(api, monkeypatch):
    local, engine, cfg = api
    for wrong in ("https://outside.example", "http://trading.example"):
        client = remote_client(local.app, wrong)
        assert client.get("/settings").status_code == 403
        assert client.post("/settings/login", json={"password": TEST_PASSWORD}).status_code == 403
        client.close()
    client = remote_client(local.app)
    assert client.get("/settings").status_code == 200
    assert client.get("/settings/current").status_code == 401
    assert client.put("/settings/demo", json=DEMO).status_code == 401
    assert client.put("/settings/live", json=LIVE).status_code == 401
    res = client.post("/settings/login", json={"password": TEST_PASSWORD})
    assert res.status_code == 200 and TEST_PASSWORD not in res.text
    cookie = res.headers["set-cookie"].lower()
    assert "__host-orbit-settings" in cookie and "secure" in cookie and "httponly" in cookie
    assert "samesite=strict" in cookie and "max-age=1800" in cookie
    assert client.get("/settings/current").json()["session"]["initial"]
    assert client.put("/settings/demo", json=DEMO, headers={"Origin": URL, "If-Match":"0"}).status_code == 403
    assert client.put("/settings/demo", json=dict(DEMO, enabled=False), headers={"If-Match":"0"}).status_code == 200
    assert not engine.state()["enabled"]
    rev = client.get("/settings/current").json()["live"]["revision"]
    assert client.put("/settings/live", json=LIVE, headers={"If-Match":rev}).status_code == 200
    assert not client.get("/settings/current").json()["live_orders"]
    assert client.post("/settings/logout", json={}).status_code == 200
    assert client.get("/settings/current").status_code == 401
    assert local.get("/settings/current").status_code == 200
    assert client.post("/settings/login", json={"password": TEST_PASSWORD}).status_code == 200
    from types import SimpleNamespace
    after_expiry = time.monotonic() + 1801
    monkeypatch.setattr("app.ai.settings_auth.time", SimpleNamespace(monotonic=lambda: after_expiry))
    assert client.get("/settings/current").status_code == 401
    client.close()


def test_password_change_revokes_every_session_and_survives_restart(api):
    local, engine, cfg = api
    client = remote_client(local.app)
    assert client.post("/settings/login", json={"password": TEST_PASSWORD}).status_code == 200
    new = "different-test-passphrase"
    change = dict(password=TEST_PASSWORD, new_password=new, confirmation=new)
    for bad in (dict(password="bad-password"), dict(confirmation="mismatched-phrase"),
                dict(new_password="short"), dict(new_password=TEST_PASSWORD, confirmation=TEST_PASSWORD)):
        result = client.put("/settings/password", json=dict(change, **bad))
        assert result.status_code in (403, 422)
        assert new not in result.text and TEST_PASSWORD not in result.text
    assert client.put("/settings/password", json=change).status_code == 200
    assert client.get("/settings/current").status_code == 401
    assert local.get("/settings/current").status_code == 401
    auth_file = engine.root / AUTH_FILE
    assert S_IMODE(auth_file.stat().st_mode) == 0o600
    assert new not in auth_file.read_text() and TEST_PASSWORD not in auth_file.read_text()
    with pytest.raises(FileExistsError):
        initialize(engine.root, TEST_PASSWORD, REMOTE)
    again = create_ai_app(cfg)
    second = remote_client(again)
    assert second.post("/settings/login", json={"password": TEST_PASSWORD}).status_code == 401
    assert second.post("/settings/login", json={"password": new}).status_code == 200
    assert not second.get("/settings/current").json()["session"]["initial"]
    second.close()
    again.state.candles.close()
    client.close()


def test_settings_rate_limit_and_no_default_credentials(api):
    local, engine, cfg = api
    client = remote_client(local.app)
    for _ in range(5):
        response = client.post("/settings/login", json={"password": "wrong-test-input"})
        assert response.status_code == 401 and "wrong-test-input" not in response.text
    assert client.post("/settings/login", json={"password": TEST_PASSWORD}).status_code == 429
    assert client.get("/settings/current").status_code == 401
    assert SettingsAccess(engine.root / "uninitialized").record is None
    assert local.get("/settings/current").status_code == 200
    client.close()


def test_existing_tls_tunnel_keeps_host_and_requires_trusted_proxy(api):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    local, engine, cfg = api
    app = ProxyHeadersMiddleware(local.app, trusted_hosts="127.0.0.1")
    origin = "http://trading.example"
    headers = {**HEADERS, "Origin": REMOTE, "X-Forwarded-Proto": "https",
               "X-Forwarded-For": "192.0.2.12", "CF-Connecting-IP": "192.0.2.12"}
    tunnel = TestClient(app, base_url=origin, client=("127.0.0.1", 44444), headers=headers)
    assert tunnel.get("/settings").status_code == 200
    assert tunnel.get("/settings/current").status_code == 401
    response = tunnel.post("/settings/login", json={"password": TEST_PASSWORD})
    assert response.status_code == 200 and "Secure" in response.headers["set-cookie"]
    # HTTPS terminates before the ASGI hop, which receives the browser's cookie.
    cookie = response.headers["set-cookie"].partition(";")[0]
    assert tunnel.get("/settings/current", headers={"cookie":cookie}).status_code == 200
    assert tunnel.get("/settings", headers={"X-Forwarded-Proto":"http"}).status_code == 403
    external = TestClient(app, base_url=origin, client=("192.0.2.13", 1234), headers=headers)
    assert external.get("/settings").status_code == 403
    tunnel.close()
    external.close()


def test_market_list_is_scoped_persistent_and_keeps_each_demo_separate(api):
    client, xrp, cfg = api
    registry = client.app.state.markets
    pairs = ["KRW-XRP", "KRW-BTC", "KRW-ETH"]
    for invalid in ([], ["KRW-FIAT"], ["KRW-XRP", "KRW-XRP"], ["../ai-btc"]):
        assert put(client, "markets", {"markets": invalid}, "0").status_code == 422
    assert put(client, "markets", {"markets": pairs}, "0").json()["markets"] == pairs
    assert put(client, "markets", {"markets": pairs[:1]}, "0").status_code == 409
    assert client.get("/api/markets").json()["markets"] == pairs
    assert client.get("/api/state?market=KRW-SOL").status_code == 409
    btc = registry.get("KRW-BTC").engine
    assert btc.root != xrp.root and btc.account is not xrp.account
    assert registry.get("KRW-BTC").candles.market == "KRW-BTC"
    assert not client.get("/settings/current?market=KRW-BTC").json()["demo"]["enabled"]
    assert client.get("/settings/current?market=KRW-XRP").json()["demo"]["enabled"]
    new = dict(DEMO, initial=3_000_000, enabled=True)
    assert put(client, "demo?market=KRW-BTC", new, "0").json()["initial"] == 3_000_000
    with closing(connect(btc.root)) as db:
        btc.on_tick(db, time.time(), 100_000_000, 100, .002)
    assert client.get("/api/state?market=KRW-BTC").json()["price"] == 100_000_000
    assert client.get("/api/state").json()["price"] is None
    assert btc.account.cash == 3_000_000 and xrp.account.cash == 10_000_000
    btc.account.qty = .0001
    assert put(client, "markets", {"markets": pairs[:1]}, "1").status_code == 409
    assert not btc.stop.is_set()
    btc.account.qty = 0
    assert put(client, "markets", {"markets": pairs[:1]}, "1").status_code == 200
    assert btc.stop.is_set() and btc.root.is_dir()
    assert put(client, "markets", {"markets": pairs[1:]}, "2").status_code == 200
    assert client.get("/api/state").json()["market"] == "KRW-BTC"
    assert client.get("/settings/current").json()["demo"]["initial"] == 3_000_000
    assert client.get("/api/state?market=KRW-XRP").status_code == 409
    again = create_ai_app(cfg).state.markets
    try:
        assert again.requested == pairs[1:] and again.revision == 3
    finally:
        again.close()


def test_active_model_download_and_import_integrity(api, tmp_path):
    from base64 import b64encode
    from io import BytesIO
    import json
    from zipfile import ZipFile
    import numpy as np
    from app.ai.model import Network
    from app.ai.portable import MAX_FILE

    client, engine, cfg = api
    path = "/settings/model?market=KRW-XRP"
    assert client.get(path).status_code == 409
    cutoff = int(time.time() // STEP) * STEP - STEP
    engine.cutoff, engine.created = cutoff, cutoff + 5
    engine.model = Network(np.zeros(14), np.ones(14), np.ones((14, 16)) / 10,
                           np.ones(16), np.ones(16) / 100, .4)
    engine.pending = (None, dict(cutoff=cutoff+STEP), cutoff+STEP+1)
    engine.publish()
    response = client.get(path)
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == "no-store"
    with ZipFile(BytesIO(response.content)) as z:
        assert set(z.namelist()) == {"model.json", "PROMPT.md"}
        model = z.read("model.json")
        assert b"zero_prediction" in z.read("PROMPT.md")
    assert model == client.get(path+"&format=json").content
    assert not any(s in model for s in (b"token", b"secret", b"password", b"account", b"cash", b"portfolio"))
    obj = json.loads(model)
    assert obj["cutoff"] == cutoff and obj["market"] == "KRW-XRP"
    test_x = np.arange(14) * .001
    expected = engine.model.predict(test_x)

    def upload(data):
        return client.put(path, headers=HEADERS, json={"data": b64encode(data).decode()})

    for invalid in (b"PK", b"[]", b"x"*(MAX_FILE+1), b'{"bad":"secret"}',
                    json.dumps(dict(obj, market="KRW-BTC")).encode(),
                    json.dumps(dict(obj, version="v999")).encode(),
                    json.dumps(dict(obj, assumptions={})).encode(),
                    json.dumps(dict(obj, cutoff=cutoff+2*STEP)).encode(),
                    json.dumps(dict(obj, zero_prediction=.2)).encode(),
                    json.dumps(dict(obj, network=dict(obj["network"], bias=[0.]))).encode(),
                    json.dumps(dict(obj, network=dict(obj["network"], intercept=float("nan")))).encode()):
        result = upload(invalid)
        assert result.status_code == 422 and "secret" not in result.text
        assert engine.export_model() == model
    malformed = BytesIO()
    with ZipFile(malformed, "w") as z:
        z.writestr("model.json", model)
        z.writestr("../outside", "bad")
    assert upload(malformed.getvalue()).status_code == 422
    assert not (tmp_path / "outside").exists()
    engine.account.qty = 1
    assert upload(model).status_code == 409
    engine.account.qty = 0
    for raw in [model, response.content]:
        assert upload(raw).json()["imported"]
        assert engine.pending is None and engine.model.predict(test_x) == pytest.approx(expected)
        assert engine.state()["report"].get("validation") is None
        assert client.get("/api/forecasts?source=replay").json()["points"] == []
        assert client.get(path+"&format=json").content == model
        restored = Engine(cfg)
        with closing(connect(restored.root)) as db:
            restored.restore(db)
            assert restored.imported_at and restored.export_model() == model
    assert client.post("/settings/logout", headers=HEADERS, json={}).status_code == 200
    assert client.get(path).status_code == 401
    assert upload(model).status_code == 401
    assert put(client, "markets", {"markets": ["KRW-ETH"]}, "0").status_code == 401
