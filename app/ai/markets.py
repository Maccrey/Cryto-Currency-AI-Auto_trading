"""Run an isolated demo engine and candle cache for each configured KRW pair."""
import asyncio
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.ai.alerts import Notifications, Pacing
from app.ai.data import MARKET, MARKETS, connect, market_root
from app.ai.market import CandleCache
from app.ai.preferences import Conflict
from app.ai.runtime import Engine


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    markets: list[str] = Field(min_length=1, max_length=len(MARKETS))

    @field_validator("markets")
    @classmethod
    def validate_pairs(cls, markets):
        if len(set(markets)) != len(markets) or not set(markets).issubset(MARKETS):
            raise ValueError("Select distinct supported KRW pairs")
        return markets


@dataclass
class Pair:
    engine: Engine
    candles: CandleCache

    def start(self, pacing):
        cfg = self.engine.settings
        if cfg.telegram_bot_token and cfg.telegram_chat_id:
            self.engine.alerts = Notifications(self.engine, pacing=pacing)
        try:
            self.engine.start()
        except Exception:
            if self.engine.alerts:
                self.engine.alerts.boot(failed=True)
            raise

    def close(self):
        self.engine.close()
        if self.engine.alerts:
            self.engine.alerts.close()
        self.candles.close()


class Markets:
    def __init__(self, settings):
        self.settings = settings
        self.path = market_root(settings.storage_dir, MARKET) / "markets.json"
        self.lock = RLock()
        self.running = False
        self.pacing = Pacing()
        self.loop = None
        self.revision = 0
        self.requested = list(dict.fromkeys([settings.trade_market, "KRW-BTC", "KRW-ETH"]))
        if self.path.is_file():
            config = json.loads(self.path.read_text(encoding="utf-8"))
            self.requested = Selection(markets=config["markets"]).markets
            self.revision = int(config["revision"])
        first = self.requested[0]
        self.pairs = {first: self.create(first)}

    def create(self, market):
        cfg = replace(self.settings, trade_market=market, trade_coin=market[4:])
        engine = Engine(cfg)
        return Pair(engine, CandleCache(engine.root, cfg.upbit_base_url, market=market))

    def start(self):
        with self.lock:
            try:
                self.loop = asyncio.get_running_loop()
            except RuntimeError:
                self.loop = None
            for market in self.requested:
                if market not in self.pairs:
                    self.pairs[market] = self.create(market)
                self.pairs[market].start(self.pacing)
            self.running = True
            for pair in self.pairs.values():
                if pair.engine.alerts:
                    pair.engine.alerts.activate(self.loop)

    def close(self):
        with self.lock:
            self.running = False
            for pair in self.pairs.values():
                pair.engine.stop.set()
            for pair in self.pairs.values():
                pair.close()

    def get(self, market=None):
        with self.lock:
            if market is None:
                return next(iter(self.pairs.values()))
            if market not in self.pairs:
                raise Conflict("사용 중인 거래쌍이 아닙니다. 거래쌍 목록을 새로고침하세요.")
            return self.pairs[market]

    def listing(self):
        with self.lock:
            return dict(markets=list(self.pairs), available=list(MARKETS), revision=str(self.revision))

    def _save(self, markets):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=self.path.parent, delete=False) as file:
            temp = Path(file.name)
            try:
                json.dump(dict(markets=markets, revision=self.revision+1), file)
                file.flush()
                os.fsync(file.fileno())
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)

    def configure(self, selection, revision):
        with self.lock:
            if revision != str(self.revision):
                raise Conflict("거래쌍 목록이 변경되었습니다. 새로고침하세요.")
            new = selection.markets
            additions = {}
            removed = [v for k, v in self.pairs.items() if k not in new]
            try:
                with ExitStack() as locks:
                    # An order cannot race the position check or a failed change of selection.
                    for pair in removed:
                        locks.enter_context(pair.engine.config_lock)
                        if pair.engine.account.qty:
                            raise Conflict(f"{pair.engine.market} 보유 중에는 거래쌍을 해제할 수 없습니다.")
                    try:
                        for market in new:
                            if market not in self.pairs:
                                pair = additions[market] = self.create(market)
                                locks.enter_context(pair.engine.config_lock)
                                if self.running:
                                    pair.start(self.pacing)
                                else:
                                    with closing(connect(pair.engine.root)) as db:
                                        pair.engine.restore(db)
                        self._save(new)
                    except Exception:
                        for pair in additions.values():
                            pair.engine.stop.set()
                        raise
                    for pair in removed:
                        pair.engine.stop.set()
                    merged = self.pairs | additions
                    self.pairs = {key: merged[key] for key in new}
                    self.requested, self.revision = new, self.revision + 1
            except Exception:
                for pair in additions.values():
                    pair.close()
                raise
            for pair in additions.values():
                if pair.engine.alerts:
                    pair.engine.alerts.activate(self.loop, added=True)
            for pair in removed:
                pair.close()
            return self.listing()
