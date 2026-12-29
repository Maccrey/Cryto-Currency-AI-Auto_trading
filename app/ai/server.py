"""Minimal read-only dashboard and isolated AI demo runtime."""
from contextlib import asynccontextmanager, closing
from pathlib import Path
import sqlite3
import time
from typing import Literal

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.ai.alerts import Notifications
from app.ai.forecasts import summary
from app.ai.market import CandleCache
from app.ai.runtime import Engine

ASSETS = Path(__file__).with_name("static")


def create_ai_app(settings):
    engine = Engine(settings)
    candles = CandleCache(engine.root, settings.upbit_base_url)

    @asynccontextmanager
    async def lifespan(app):
        if settings.telegram_bot_token and settings.telegram_chat_id:
            engine.alerts = Notifications(engine)
        try:
            try:
                engine.start()
            except Exception:
                if engine.alerts:
                    engine.alerts.boot(failed=True)
                raise
            if engine.alerts:
                engine.alerts.boot()
                engine.alerts.report.start()
            yield
        finally:
            engine.close()
            if engine.alerts:
                engine.alerts.close()
            candles.close()

    app = FastAPI(title="XRP AI", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.state.candles = candles
    app.mount("/assets", StaticFiles(directory=ASSETS), name="ai-dashboard")

    @app.get("/")
    @app.get("/dashboard")
    def dashboard():
        return FileResponse(ASSETS / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/settings")
    def settings_bookmark():
        return RedirectResponse("/dashboard")

    @app.get("/health")
    def health():
        return dict(status="ok" if engine.state()["online"] else "waiting", mode="demo",
                    learning_enabled=True, engine="ai", live_orders=False)

    @app.get("/settings/trading/status")
    def status():
        data = engine.state()
        return dict(trading_mode="demo", trading_enabled=settings.auto_trading_enabled, engine="ai",
                    market=settings.trade_market, running=data["online"], live_orders=False,
                    position=data.get("demo", {}).get("quantity"), decision=data.get("decision"))

    @app.get("/api/state")
    @app.get("/dashboard/summary")
    def state():
        return engine.state()

    @app.get("/api/candles")
    def chart(interval: Literal["15m", "30m", "1h", "4h", "1d"] = "15m"):
        return candles.get(interval)

    @app.get("/api/forecasts")
    def forecasts(source: Literal["live", "replay"] = "live"):
        uri = (engine.root / "trader.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            return summary(db, source, time.time(), engine.cutoff)

    return app
