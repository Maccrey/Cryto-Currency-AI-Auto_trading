"""Dashboard and authenticated trading settings for the isolated AI demo runtime."""
from base64 import b64decode
from contextlib import asynccontextmanager, closing
import json
from pathlib import Path
import sqlite3
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.ai import direction, quality
from app.ai.competition import MIN_PAIRS
from app.ai.data import MARKET, market_root
from app.ai.forecasts import summary
from app.ai.markets import Markets, Selection
from app.ai.preferences import Conflict, DemoSettings, LiveSettings, live_config, save_live
from app.ai.portable import MAX_FILE, package
from app.ai.settings_auth import Login, PasswordChange, SettingsAccess

ASSETS = Path(__file__).with_name("static")


class ModelUpload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    data: str = Field(min_length=1, max_length=4 * ((MAX_FILE + 2) // 3))


def create_ai_app(settings):
    markets = Markets(settings)
    access = SettingsAccess(market_root(settings.storage_dir, MARKET))

    @asynccontextmanager
    async def lifespan(app):
        try:
            markets.start()
            yield
        finally:
            markets.close()

    app = FastAPI(title="Orbit AI", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.markets = markets
    app.state.engine = markets.get().engine
    app.state.candles = markets.get().candles
    app.mount("/assets", StaticFiles(directory=ASSETS), name="ai-dashboard")

    @app.get("/")
    @app.get("/dashboard")
    def dashboard():
        return FileResponse(ASSETS / "index.html", headers={"Cache-Control": "no-store"})

    @app.middleware("http")
    async def protect_settings(request: Request, call_next):
        path = request.url.path
        if path not in {"/settings", "/assets/settings.html", "/settings/current", "/settings/login",
                        "/settings/logout", "/settings/password", "/settings/demo", "/settings/live",
                        "/settings/model", "/settings/markets"}:
            return await call_next(request)
        if not access.allowed(request):
            response = JSONResponse({"detail": "등록된 HTTPS 주소 또는 서버의 로컬 주소로 접속하세요."}, 403)
        elif request.method != "GET" and (
                request.headers.get("origin") != str(request.base_url).rstrip("/")
                or request.headers.get("x-orbit-settings") != "1"
                or request.headers.get("content-type", "").split(";")[0].lower() != "application/json"):
            response = JSONResponse({"detail": "설정 화면에서 다시 시도하세요."}, 403)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error):
        # FastAPI's default validation responses can echo submitted input, including credentials.
        if request.url.path in {"/settings/model", "/settings/markets"}:
            return JSONResponse({"detail": "거래쌍 또는 업로드 파일을 확인하세요."}, 422)
        if request.url.path in {"/settings/login", "/settings/password"}:
            return JSONResponse({"detail": "비밀번호를 확인하세요. 새 비밀번호는 12~128자입니다."}, 422)
        if request.url.path in {"/settings/live", "/settings/demo"}:
            message = ("숫자 범위와 API 키 두 개를 확인하세요. 등록된 키를 유지하려면 두 칸을 모두 비우세요."
                       if request.url.path.endswith("live") else
                       "입력 범위와 시작 자금, 현금 예비금, 최소 주문 금액을 확인하세요.")
            return JSONResponse({"detail": message}, 422)
        return await request_validation_exception_handler(request, error)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, error: Conflict):
        return JSONResponse({"detail": str(error)}, 409)

    @app.get("/settings")
    def settings_page():
        return FileResponse(ASSETS / "settings.html")

    @app.post("/settings/login")
    def login(data: Login, request: Request, response: Response):
        return access.login(request, response, data)

    @app.post("/settings/logout")
    def logout(request: Request, response: Response):
        return access.logout(request, response)

    @app.put("/settings/password")
    def change_password(data: PasswordChange, request: Request, response: Response):
        return access.change(request, response, data)

    @app.get("/settings/current")
    def current_settings(request: Request, market: str | None = None):
        with access.session(request) as session:
            engine = markets.get(market).engine
            return dict(mode="demo", market=engine.market, live_orders=False, pairs=markets.listing(),
                        model=engine.model_info(), demo=engine.demo_settings(), live=live_config(settings),
                        session=session)

    @app.put("/settings/markets")
    def change_markets(selection: Selection, request: Request):
        with access.session(request):
            result = markets.configure(selection, request.headers.get("if-match", ""))
            app.state.engine, app.state.candles = markets.get().engine, markets.get().candles
            return result

    @app.get("/settings/model")
    def download(request: Request, market: str, format: Literal["zip", "json"] = "zip"):
        with access.session(request):
            engine = markets.get(market).engine
            try:
                raw = engine.export_model()
            except ValueError as exc:
                raise Conflict(str(exc)) from None
            stamp = json.loads(raw)["cutoff"]
            return Response(package(raw) if format == "zip" else raw,
                            media_type="application/" + format,
                            headers={"Content-Disposition": f'attachment; filename="orbit-{market}-{stamp}.{format}"'})

    @app.put("/settings/model")
    def upload(request: Request, market: str, payload: ModelUpload):
        with access.session(request):
            engine = markets.get(market).engine
            try:
                raw = b64decode(payload.data, validate=True)
            except ValueError:
                raise HTTPException(422, "잘못된 모델 파일입니다.") from None
            try:
                return engine.import_model(raw)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @app.put("/settings/demo")
    def change_demo(profile: DemoSettings, request: Request, market: str | None = None):
        with access.session(request):
            engine = markets.get(market).engine
            return engine.configure_demo(profile, request.headers.get("if-match", ""))

    @app.put("/settings/live")
    def change_live(profile: LiveSettings, request: Request):
        with access.session(request):
            save_live(settings, profile, request.headers.get("if-match", ""))
            return live_config(settings)

    @app.get("/health")
    def health():
        pairs = markets.listing()["markets"]
        return dict(status="ok" if markets.get().engine.state()["online"] else "waiting", mode="demo",
                    markets=pairs, learning_enabled=True, engine="ai", live_orders=False)

    @app.get("/settings/trading/status")
    def status(market: str | None = None):
        engine = markets.get(market).engine
        data = engine.state()
        return dict(trading_mode="demo", trading_enabled=engine.settings.auto_trading_enabled, engine="ai",
                    market=engine.market, running=data["online"], live_orders=False,
                    position=data.get("demo", {}).get("quantity"), decision=data.get("decision"))

    @app.get("/api/markets")
    def pairs():
        return markets.listing()

    @app.get("/api/state")
    @app.get("/dashboard/summary")
    def state(market: str | None = None):
        return dict(**markets.get(market).engine.state(), markets=markets.listing()["markets"])

    @app.get("/api/candles")
    def chart(interval: Literal["15m", "30m", "1h", "4h", "1d"] = "15m", market: str | None = None):
        return markets.get(market).candles.get(interval)

    @app.get("/api/forecasts")
    def forecasts(source: Literal["live", "replay"] = "live", market: str | None = None):
        engine = markets.get(market).engine
        uri = (engine.root / "trader.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            cutoff = 0 if engine.imported_at and source == "replay" else engine.cutoff
            return summary(db, source, time.time(), cutoff)

    @app.get("/api/directions")
    def directions(source: Literal["live", "replay"] = "live", market: str | None = None):
        engine = markets.get(market).engine
        uri = (engine.root / "trader.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            cutoff = 0 if engine.imported_at and source == "replay" else engine.cutoff
            return direction.summary(db, source, time.time(), cutoff)

    @app.get("/api/quality")
    def quality_history(market: str | None = None):
        engine = markets.get(market).engine
        uri = (engine.root / "trader.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("BEGIN")
            review = (engine.report or {}).get("competition")
            return dict(**quality.summary(db, time.time(), review), minimum=MIN_PAIRS, market=engine.market)

    return app
