"""Single-writer, restartable demo. The private exchange API is never loaded here."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
import fcntl
import json
import logging
import math
import threading
import time

import httpx

from app.ai.data import DAY, LOOKBACK, MARKET, STEP, connect, import_week, observations, windows
from app.ai.forecasts import issue, settle
from app.ai.model import REFIT, VERSION, Network, train
from app.ai.policy import Account, Decision, Limits
from app.ai.retention import maintain

LOG = logging.getLogger(__name__)


def scheduled_cutoff(now, *, startup=False):
    # Catch up to the last closed bar once on boot. Normal refits stay hourly.
    if startup:
        return int(now // STEP) * STEP
    return int((now + STEP) // REFIT) * REFIT - STEP


def ticker(client, clock=time.time):
    response = client.get("/v1/ticker", params={"markets": MARKET})
    response.raise_for_status()
    row = response.json()[0]
    now = clock()
    price, total, change, stamp = (float(row[k]) for k in (
        "trade_price", "acc_trade_price", "signed_change_rate", "timestamp"))
    if (row["market"] != MARKET or not all(map(math.isfinite, (price, total, change, stamp)))
            or price <= 0 or total < 0 or not -5 <= now - stamp / 1000 <= 30):
        raise ValueError("Invalid or delayed public ticker")
    return now, price, total, change


def forecast(db, model, boundary):
    if model is None:
        return None, []
    ticks = observations(db, boundary - LOOKBACK * STEP, boundary)
    try:
        w = windows(ticks, boundary)
    except ValueError:
        return None, []
    if not w.valid[-1]:
        return None, []
    x = w.features[-1]
    signals = model.activations(x)
    prediction = float(model.predict(x))
    if not math.isfinite(prediction):
        return None, []
    return prediction, [layer.round(4).tolist() for layer in signals]


class Engine:
    def __init__(self, settings):
        if settings.trading_mode != "demo" or settings.trade_market != MARKET or settings.auto_promote_to_live:
            raise ValueError("AI trader is restricted to KRW-XRP demo mode without live promotion")
        self.settings = settings
        self.limits = Limits.from_settings(settings)
        self.root = settings.storage_dir / "ai-xrp"
        self.stop = threading.Event()
        self.thread = None
        self.alerts = None
        self.recent = deque(maxlen=20)
        self.account = Account(self.limits.initial, self.limits.initial)
        self.previous = self.total = self.price = self.change = None
        self.at = self.cutoff = self.created = self.checked = 0
        self.model = self.report = self.progress = None
        self.pending = None
        self.activations = []
        self.forecast_revision = 0
        self.decision = Decision("hold", 0., "history", 0, None, 0)
        self.training_error = None
        self.feed_error = False
        self.cleanup_error = False
        self.snapshot = {}
        self.curve = []
        self.marks = []

    def restore(self, db):
        state = {}
        row = db.execute("SELECT state FROM portfolio WHERE id=1").fetchone()
        if row:
            state = json.loads(row[0])
            self.account = Account(**state["account"])
            self.decision = Decision(**state["decision"])
            if self.account.initial != self.limits.initial:
                raise ValueError("Initial capital differs from saved portfolio")
        elif db.execute("SELECT 1 FROM trades LIMIT 1").fetchone():
            raise ValueError("Missing portfolio for existing trades")
        self.refresh_curve(db)
        row = db.execute("SELECT ts,price FROM ticks ORDER BY ts DESC LIMIT 1").fetchone()
        if row:
            self.previous, self.price = row
            self.recent.extend(r[0] for r in reversed(db.execute(
                "SELECT price FROM ticks ORDER BY ts DESC LIMIT 20").fetchall()))
            if self.previous == state.get("at"):
                self.total = state.get("total")
        now = time.time()
        for cutoff, created, report, model in db.execute(
                "SELECT cutoff,created,report,weights FROM models ORDER BY cutoff DESC"):
            report = json.loads(report)
            if cutoff <= now and report.get("version") == VERSION and report["limits"] == asdict(self.limits):
                if cutoff + STEP > now:
                    self.pending = Network.loads(model), report, created
                    continue
                self.model = Network.loads(model)
                self.report, self.cutoff, self.created = report, cutoff, created
                break
        self.publish()

    def start(self):
        self.root.mkdir(exist_ok=True, parents=True)
        self.lock = (self.root / "engine.lock").open("a")
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with closing(connect(self.root)) as db:
                import_week(db, self.settings.learning_log_dir, time.time())
                self.restore(db)
            self.thread = threading.Thread(target=self.run, name="xrp-demo", daemon=True)
            self.thread.start()
        except Exception:
            self.lock.close()
            raise

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
            self.lock.close()

    def refit(self, cutoff):
        def update(done, total):
            self.progress = [done, total]
        with closing(connect(self.root)) as db:
            model, report = train(db, cutoff, self.limits, progress=update)
            try:
                maintain(db)
                self.cleanup_error = False
            except Exception:
                self.cleanup_error = True
                LOG.exception("Post-training maintenance failed")
        return model, report, time.time()

    def run(self):
        with (closing(connect(self.root)) as db, ThreadPoolExecutor(max_workers=1) as pool,
              httpx.Client(base_url=self.settings.upbit_base_url, timeout=4) as client):
            future, retry = None, 0
            startup = True
            while not self.stop.is_set():
                start = time.time()
                if future is not None and future.done():
                    try:
                        self.pending = future.result()
                        self.training_error = None
                    except ValueError:
                        self.training_error = "history"
                        retry = start + STEP
                    except Exception:
                        LOG.exception("Training failed, keeping previous model")
                        self.training_error = "error"
                        retry = start + STEP
                    future = self.progress = None
                scheduled = scheduled_cutoff(start, startup=startup or bool(retry and start >= retry))
                startup = False
                if not future and not self.pending and start >= retry and self.cutoff < scheduled:
                    retry = 0
                    self.progress = [0, 0]
                    future = pool.submit(self.refit, scheduled)
                try:
                    self.on_tick(db, *ticker(client))
                    self.feed_error = False
                except Exception:
                    if not self.feed_error:
                        LOG.exception("Demo quote loop failed")
                    self.feed_error = True
                self.stop.wait(max(.5, 3 - (time.time() - start)))

    def on_tick(self, db, now, price, total, change):
        """Persist a quote, its decision, account and fill together or none of them."""
        if (not all(map(math.isfinite, (now, price, total, change))) or price <= 0 or total < 0
                or (self.previous is not None and now <= self.previous)):
            raise ValueError("Invalid quote")
        if self.pending and now >= self.pending[1]["cutoff"] + STEP:
            self.model, self.report, self.created = self.pending
            self.cutoff = self.report["cutoff"]
            self.pending = None
        delta = 0.
        if (self.total is not None and now - self.previous <= 60
                and int(now // DAY) == int(self.previous // DAY)):
            delta = max(0., total - self.total)
        account = replace(self.account)
        previous_basis = account.cost / account.qty if account.qty else None
        move = price / self.recent[0] - 1 if self.recent else 0.
        bucket = int(now // STEP) * STEP
        first = bucket != self.checked
        decision, trade = self.decision, None
        protection = account.protect(now, price, self.limits, self.cutoff)
        signals = self.activations
        prediction = None
        if first:
            fresh = STEP <= now - self.cutoff <= 2 * REFIT
            prediction, signals = forecast(db, self.model if fresh else None, bucket)
        if protection:
            decision, trade = protection
        elif first:
            if not self.settings.auto_trading_enabled or not fresh or prediction is None:
                reason = "paused" if not self.settings.auto_trading_enabled else "history"
                if self.model and not fresh:
                    reason = "stale"
                decision = Decision("hold", 0., reason, now, prediction, self.cutoff)
            elif account.last_decision < bucket:
                decision, trade = account.decide(now, price, prediction, self.cutoff, move, self.limits)
        value = account.mark(price, self.limits)
        with db:
            db.execute("INSERT INTO ticks VALUES(?,?,?)", (now, price, delta))
            settled = settle(db, now)
            issued = issue(db, now, price, prediction, self.cutoff, self.limits.factor)
            db.execute("INSERT OR REPLACE INTO portfolio VALUES(1,?)", (
                json.dumps(dict(account=asdict(account), decision=asdict(decision),
                                at=now, total=total), allow_nan=False),))
            if trade:
                db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)", trade)
            if first or trade:
                db.execute("INSERT OR REPLACE INTO equity VALUES(?,?)", (int(now), value))
        if issued or settled:
            self.forecast_revision = now
        self.account, self.decision, self.activations = account, decision, signals
        self.recent.append(price)
        self.previous = self.at = now
        self.price, self.total, self.change, self.checked = price, total, change, bucket
        if first or trade:
            self.refresh_curve(db)
        self.publish()
        if self.alerts:
            self.alerts.after_tick(now, price, move, trade, previous_basis)

    def refresh_curve(self, db):
        # At most ~1,000 points over the retained interval plus the latest fills.
        first = db.execute("SELECT min(ts) FROM equity").fetchone()[0] or time.time()
        step = max(STEP, math.ceil((time.time() - first) / 1000 / STEP) * STEP)
        self.curve = [[ts, value / self.account.initial - 1] for ts, value in db.execute(
            "SELECT max(ts),value FROM equity GROUP BY cast(ts/? AS INTEGER) ORDER BY max(ts)", (step,))]
        self.marks = list(reversed(db.execute(
            "SELECT ts,side,price,pnl FROM trades ORDER BY ts DESC LIMIT 200").fetchall()))

    def publish(self):
        account = self.account
        value = account.equity(self.price or account.entry, self.limits)
        net = value / account.initial - 1
        curve = self.curve
        if self.at and curve and self.at > curve[-1][0] + 1:
            curve = [*curve, [self.at, net]]
        self.snapshot = dict(
            market=MARKET, mode="demo", enabled=self.settings.auto_trading_enabled, price=self.price,
            forecast_revision=self.forecast_revision,
            at=self.at, change=self.change, decision=asdict(self.decision), signals=self.activations,
            cutoff=self.cutoff, created=self.created, report=self.report, edge=self.limits.edge,
            demo=dict(net=net, drawdown=account.drawdown, wins=account.wins, closed=account.closed,
                      open=bool(account.qty), quantity=account.qty, equity=value,
                      curve=curve, fills=self.marks))

    def state(self):
        now = time.time()
        data = self.snapshot
        pending = self.pending
        return dict(**data, now=now, online=bool(data.get("at") and now - data["at"] <= 20
                                                and not self.feed_error),
                    ready_at=pending[1]["cutoff"] + STEP if pending else None,
                    progress=self.progress, training_error=self.training_error,
                    cleanup_error=self.cleanup_error, next_fit=scheduled_cutoff(now) + REFIT)
