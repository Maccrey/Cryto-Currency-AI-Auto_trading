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
import sqlite3
import threading
import time

import httpx

from app.ai import adaptive, competition, context, decisions, direction, reflection, target_windows
from app.ai.data import DAY, LOOKBACK, MARKET, STEP, WEEK, connect, import_week, market_root, observations, windows
from app.ai.forecasts import issue, price_info, settle
from app.ai.indicators import adjust, indicators
from app.ai.market import seed_history
from app.ai.model import REFIT, SUPPORTED, Network, breakout, train
from app.ai.patterns import PatternTrial, study_for
from app.ai.portable import dump_model, load_model
from app.ai.policy import TAPER_FROM, Account, Decision, Limits
from app.ai.preferences import Conflict, DemoSettings, demo_config
from app.ai.price import candles, inputs, readout, record_volume, volume_share
from app.ai.retention import maintain

LOG = logging.getLogger(__name__)


def scheduled_cutoff(now, *, startup=False):
    # Catch up to the last closed bar once on boot. Normal refits stay hourly.
    if startup:
        return int(now // STEP) * STEP
    return int((now + STEP) // REFIT) * REFIT - STEP


def ticker(client, clock=time.time, *, market=MARKET):
    response = client.get("/v1/ticker", params={"markets": market})
    response.raise_for_status()
    row = response.json()[0]
    now = clock()
    price, total, change, stamp = (float(row[k]) for k in (
        "trade_price", "acc_trade_price", "signed_change_rate", "timestamp"))
    if (row["market"] != market or not all(map(math.isfinite, (price, total, change, stamp)))
            or price <= 0 or total < 0 or not -5 <= now - stamp / 1000 <= 30):
        raise ValueError("Invalid or delayed public ticker")
    try:
        quantity = float(row.get("acc_trade_volume"))
        if not math.isfinite(quantity) or quantity < 0:
            quantity = None
    except (TypeError, ValueError):
        quantity = None
    return now, price, total, change, quantity


def forecast(db, model, boundary, study, spot, error80, *, reviews=None, market=None):
    if model is None:
        return None, [], False, None, None
    ticks = observations(db, boundary - LOOKBACK * STEP, boundary)
    try:
        w = windows(ticks, boundary)
    except ValueError:
        return None, [], False, None, None
    if not w.valid[-1]:
        return None, [], False, None, None
    x = w.features[-1]
    signals = model.activations(x)
    prediction = float(model.predict(x))
    if not math.isfinite(prediction):
        return None, [], False, None, None
    match = bool(study.rule.matches(x)) if study and boundary >= study.end else None
    detail = None
    if model.price_head is not None:
        bars = candles(w, db)
        extra = inputs(bars, spot)
        values = indicators(bars)
        move = readout(model.price_head, signals[1], extra)
        detail = price_info(spot, move, x, extra, error80,
                            rule=model.quote_rule if model.quote_rule is not None else 1)
        if detail:
            if model.direction_head is not None:
                detail["up4"] = direction.probability(model, signals[1], extra)
            if model.touch_head is not None:
                adaptive.infer(model, detail, x, extra, context.market_inputs(db, w, market)[-1])
            detail["volume_share"] = volume_share(w, db)
            detail["indicators"] = values.tolist()
            if reviews and error80 is not None:
                detail["base_error80"] = error80
                detail["error80"] = adjust(values, reviews["band"], error80, band=True)
    return prediction, [layer.round(4).tolist() for layer in signals], bool(breakout(x)), match, detail


class Engine:
    def __init__(self, settings):
        if (settings.trading_mode != "demo" or settings.trade_market != "KRW-" + settings.trade_coin
                or settings.auto_promote_to_live):
            raise ValueError("AI trader requires a matching KRW demo pair without live promotion")
        self.market = settings.trade_market
        self.study = study_for(self.market, time.time())
        self.trial = None
        self.settings = settings
        self.allow_demo = settings.auto_trading_enabled
        self.limits = Limits.from_settings(settings)
        self.config_lock = threading.RLock()
        self.revision = 0
        self.refit_requested = False
        self.root = market_root(settings.storage_dir, self.market)
        self.generation = 0
        self.imported_at = 0
        self.seeding = False
        self.stop = threading.Event()
        self.thread = None
        self.alerts = None
        self.recent = deque(maxlen=20)
        self.account = Account(self.limits.initial, self.limits.initial)
        self.previous = self.total = self.volume = self.price = self.change = None
        self.at = self.cutoff = self.created = self.checked = 0
        self.model = self.report = self.progress = None
        self.entry_buffer = 0.
        self.indicator_values = None
        self.pending = None
        self.activations = []
        self.forecast_revision = 0
        self.decision = Decision("hold", 0., "history", 0, None, 0)
        self.decision_review = None
        self.loss_review = None
        self.training_error = None
        self.feed_error = False
        self.flow_at = self.flow_error = None
        self.cleanup_error = False
        self.snapshot = {}
        self.curve = []
        self.marks = []
        self.fill_count = 0

    def restore(self, db):
        self.revision, self.limits, enabled = demo_config(db, self.settings)
        if self.market != MARKET and not self.revision:
            enabled = False
        self.settings = replace(self.settings, auto_trading_enabled=enabled)
        self.account = Account(self.limits.initial, self.limits.initial)
        state = {}
        row = db.execute("SELECT state FROM portfolio WHERE id=1").fetchone()
        if row:
            state = json.loads(row[0])
            self.account = Account(**state["account"])
            self.decision = Decision(**state["decision"])
            self.trial = PatternTrial.restore(self.study, state.get("pattern_trial"))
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
                self.volume = state.get("volume")
        now = time.time()
        self.decision_review = decisions.review(db, now)
        self.loss_review = reflection.review(db, now)
        for cutoff, created, report, model in db.execute(
                "SELECT cutoff,created,report,weights FROM models ORDER BY cutoff DESC"):
            report = json.loads(report)
            if (cutoff <= now and report.get("version") in SUPPORTED
                    and report["limits"] == asdict(self.limits)):
                if cutoff + STEP > now:
                    self.pending = competition.load(db, cutoff)
                    continue
                self.model, self.report, self.created = competition.load(db, cutoff)
                self.cutoff = self.report["cutoff"]
                self.entry_buffer = self._local_buffer(self.report)
                break
        selected = db.execute("SELECT applied,payload FROM imported_model WHERE id=1").fetchone()
        if selected:
            try:
                self.model, self.report, self.created = load_model(selected[1], self.market, self.limits)
            except ValueError:
                # A software upgrade or new cost settings can invalidate a previous import.
                LOG.warning("Ignoring incompatible imported model for %s", self.market)
            else:
                self.cutoff, self.imported_at, self.pending = self.report["cutoff"], selected[0], None
                if self.decision.ts < self.imported_at:
                    self.decision = Decision("hold", 0., "wait", self.imported_at, None, self.cutoff)
        self.publish()

    @staticmethod
    def _local_buffer(report):
        # Older local reports only have MAE. A downloaded model may replace
        # the weights, but never override this market's local risk allowance.
        return float(report.get("entry", {}).get("buffer", report.get("mae") or 0.))

    def reviewed(self):
        return (self.report or {}).get("reviewed", self.cutoff)

    def validated(self):
        return (self.report or {}).get("competition", {}).get("validated", self.cutoff)

    def model_info(self):
        with self.config_lock:
            return dict(available=self.model is not None, cutoff=self.cutoff, created=self.created,
                        imported=bool(self.imported_at), seeding=self.seeding, training=bool(self.progress),
                        stale=bool(self.model and time.time() - self.validated() > 2 * REFIT),
                        ready_at=competition.review_time(self.pending[1]) + STEP if self.pending else None)

    def export_model(self):
        with self.config_lock:
            return dump_model(self.model, self.market, self.limits, self.cutoff, self.created)

    def import_model(self, data):
        with self.config_lock:
            if self.account.qty:
                raise Conflict("보유 중에는 모델을 교체할 수 없습니다.")
            model, report, created = load_model(data, self.market, self.limits)
            now = time.time()
            # Only persist validated model data. Ignore any file metadata or attached markdown.
            payload = dump_model(model, self.market, self.limits, report["cutoff"], created)
            with closing(connect(self.root)) as db, db:
                db.execute("INSERT OR REPLACE INTO imported_model VALUES(1,?,?)", (now, payload))
                if self.alerts:
                    self.alerts.queue_model(db, report, now)
            self.generation += 1
            if self.report and not self.imported_at:
                self.entry_buffer = self._local_buffer(self.report)
            self.model, self.report, self.created = model, report, created
            self.cutoff, self.imported_at, self.pending = report["cutoff"], now, None
            self.training_error = None
            self.refit_requested = False
            self.indicator_values = None
            self.activations = []
            self.decision = Decision("hold", 0., "wait", now, None, self.cutoff)
            self.publish()
            return self.model_info()

    def demo_settings(self):
        with self.config_lock:
            account = self.account
            locked = bool(account.qty or account.closed or self.marks or account.cash != account.initial)
            profile = DemoSettings.display(self.limits, self.settings.auto_trading_enabled)
            return dict(revision=str(self.revision), capital_locked=locked, position_open=bool(account.qty),
                        server_enabled=self.allow_demo,
                        equity=account.equity(self.price or account.entry, self.limits), **profile)

    def configure_demo(self, profile: DemoSettings, revision: str):
        # Serialize settings and ticks. A fill cannot race a change to the initial balance.
        with self.config_lock, closing(connect(self.root)) as db:
            if revision != str(self.revision):
                raise Conflict("데모 설정이 변경되었습니다. 새로고침 후 다시 시도하세요.")
            if profile.enabled and not self.allow_demo:
                raise Conflict("서버의 AUTO_TRADING_ENABLED 설정이 꺼져 있습니다.")
            limits = profile.limits(self.limits)
            capital_changed = limits.initial != self.account.initial
            if capital_changed and (self.demo_settings()["capital_locked"] or
                                    db.execute("SELECT 1 FROM trades LIMIT 1").fetchone()):
                raise Conflict("체결 기록이 있는 계좌의 시작 자금은 변경할 수 없습니다.")
            if self.account.qty and (limits.stop, limits.fee) != (self.limits.stop, self.limits.fee):
                raise Conflict("보유 중에는 손절 기준과 수수료를 변경할 수 없습니다.")
            changed = limits != self.limits
            account = self.account
            if capital_changed:
                account = replace(account, initial=limits.initial, cash=limits.initial, peak=limits.initial)
            decision = self.decision
            if changed or profile.enabled != self.settings.auto_trading_enabled:
                reason = "paused" if not profile.enabled else "history" if changed else "wait"
                decision = Decision("hold", 0., reason, time.time(), None, 0 if changed else self.cutoff)
            with db:
                db.execute("INSERT OR REPLACE INTO demo_settings VALUES(1,?,?)",
                           (self.revision + 1, profile.model_dump_json()))
                if changed:
                    db.execute("DELETE FROM imported_model")
                if capital_changed:
                    # There have been no fills. The entire flat curve must still show 0%.
                    db.execute("UPDATE equity SET value=?", (limits.initial,))
                row = db.execute("SELECT state FROM portfolio WHERE id=1").fetchone()
                if row:
                    state = json.loads(row[0])
                    state.update(account=asdict(account), decision=asdict(decision))
                    db.execute("UPDATE portfolio SET state=? WHERE id=1", (json.dumps(state, allow_nan=False),))
            self.account, self.decision, self.limits = account, decision, limits
            self.settings = replace(self.settings, auto_trading_enabled=profile.enabled)
            self.revision += 1
            if changed:
                self.imported_at = 0
                self.generation += 1
                self.model = self.report = self.pending = None
                self.entry_buffer = 0.
                self.indicator_values = None
                self.cutoff = self.created = 0
                self.activations = []
                self.refit_requested = True
            self.publish()
            return self.demo_settings()

    def start(self):
        self.root.mkdir(exist_ok=True, parents=True)
        self.lock = (self.root / "engine.lock").open("a")
        try:
            fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with closing(connect(self.root)) as db:
                if self.market == MARKET:
                    import_week(db, self.settings.learning_log_dir, time.time())
                self.restore(db)
            self.thread = threading.Thread(target=self.run, name=self.market + "-demo", daemon=True)
            self.thread.start()
        except Exception:
            self.lock.close()
            raise

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
            self.lock.close()

    def refit(self, cutoff, limits):
        def update(done, total):
            self.progress = [done, total]
        with closing(connect(self.root)) as db:
            if not db.execute("SELECT 1 FROM models WHERE cutoff>=? LIMIT 1", (cutoff-WEEK,)).fetchone():
                self.seeding = True
                try:
                    with httpx.Client(base_url=self.settings.upbit_base_url, timeout=5) as client:
                        seed_history(db, client, self.market, int(time.time()), self.stop)
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    LOG.warning("Incomplete minute history for %s", self.market)
                finally:
                    self.seeding = False
                if self.stop.is_set():
                    raise ValueError("Market removed")
            try:
                with httpx.Client(base_url=self.settings.upbit_base_url, timeout=5) as client:
                    context.history(db, client, self.market, cutoff, self.stop)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
                LOG.warning("Incomplete hourly context for %s", self.market)
            if self.stop.is_set():
                raise ValueError("Market removed")
            train(db, cutoff, limits, progress=update, market=self.market)
            selected = competition.load(db, cutoff)
            try:
                maintain(db)
                self.cleanup_error = False
            except Exception:
                self.cleanup_error = True
                LOG.exception("Post-training maintenance failed")
        return selected

    def loss_cutoff(self):
        # The next closed bar contains the committed exit. Once fitted, a
        # restart or later settlement of the price target must not replay it.
        loss = (self.loss_review or {}).get("last")
        if loss and loss["closed"] >= max(self.reviewed(), self.imported_at):
            return (int(loss["closed"] // STEP) + 1) * STEP
        return None

    def finish_price_window(self, db, job, prints, now):
        """Publish reviews only after the complete grade is durable."""
        with db:
            changed = target_windows.complete(db, job, prints, now)
        if changed:
            self.forecast_revision = now
            self.decision_review = decisions.review(db, now)
            self.loss_review = reflection.review(db, now)
            self.publish()

    def run(self):
        with (closing(connect(self.root)) as db, ThreadPoolExecutor(max_workers=2) as pool,
              httpx.Client(base_url=self.settings.upbit_base_url, timeout=4) as client):
            future, retry = None, 0
            grading = None
            flow, next_flow = None, 0
            startup = True
            while not self.stop.is_set():
                start = time.time()
                with self.config_lock:
                    if flow is not None and flow.done():
                        try:
                            snapshot = flow.result()
                            with db:
                                db.execute("INSERT OR IGNORE INTO market_flow VALUES(?,?,?)", snapshot)
                            self.flow_at, self.flow_error = snapshot[0], None
                        except Exception:
                            if not self.flow_error:
                                LOG.warning("Missing public order flow for %s", self.market)
                            self.flow_error = start
                        flow = None
                    if self.thread and flow is None and start >= next_flow:
                        flow = pool.submit(context.collect_flow, self.settings.upbit_base_url, self.market)
                        next_flow = start+45
                    if grading is not None and grading.done():
                        try:
                            prints = grading.result()
                        except Exception:
                            LOG.warning("Incomplete public trade history for %s", self.market)
                            prints = None
                        try:
                            self.finish_price_window(db, job, prints, start)
                        except sqlite3.Error:
                            LOG.exception("Could not store price grade for %s", self.market)
                        grading = None
                    if grading is None:
                        try:
                            job = target_windows.ready(db, start)
                        except sqlite3.Error:
                            LOG.exception("Could not read pending forecasts for %s", self.market)
                            job = None
                        if job:
                            grading = pool.submit(target_windows.fetch, self.settings.upbit_base_url,
                                                  self.market, job, self.stop)
                    if future is not None and future.done():
                        try:
                            result = future.result()
                            # A settings edit during fitting invalidates the in-flight result.
                            if not self.refit_requested and generation == self.generation:
                                self.pending = result
                            self.training_error = None
                        except ValueError:
                            self.training_error = "history"
                            retry = start + STEP
                        except Exception:
                            LOG.exception("Training failed, keeping previous model")
                            self.training_error = "error"
                            retry = start + STEP
                        future = self.progress = None
                    if self.refit_requested and not future:
                        self.refit_requested, startup, retry = False, True, 0
                    scheduled = scheduled_cutoff(start, startup=startup or bool(retry and start >= retry))
                    due = self.loss_cutoff()
                    if due and start >= due:
                        scheduled = max(scheduled, due)
                    startup = False
                    if (not future and not self.pending and start >= retry
                            and max(self.reviewed(), self.imported_at) < scheduled):
                        retry = 0
                        self.progress = [0, 0]
                        generation = self.generation
                        future = pool.submit(self.refit, scheduled, self.limits)
                try:
                    self.on_tick(db, *ticker(client, market=self.market))
                    self.feed_error = False
                except Exception:
                    if not self.feed_error:
                        LOG.exception("Demo quote loop failed")
                    self.feed_error = True
                self.stop.wait(max(.5, 3 - (time.time() - start)))

    def on_tick(self, db, now, price, total, change, volume=None):
        """Persist a quote, its decision, account and fill together or none of them."""
        with self.config_lock:
            if not self.stop.is_set():
                self._on_tick(db, now, price, total, change, volume)

    def _on_tick(self, db, now, price, total, change, volume):
        if (not all(map(math.isfinite, (now, price, total, change))) or price <= 0 or total < 0
                or (self.previous is not None and now <= self.previous)):
            raise ValueError("Invalid quote")
        if self.pending and now >= competition.review_time(self.pending[1]) + STEP:
            if self.imported_at:
                with db:
                    db.execute("DELETE FROM imported_model")
                self.imported_at = 0
            self.model, self.report, self.created = self.pending
            self.cutoff = self.report["cutoff"]
            self.entry_buffer = self._local_buffer(self.report)
            self.pending = None
        delta = 0.
        units = None
        if (self.total is not None and now - self.previous <= 60
                and int(now // DAY) == int(self.previous // DAY)):
            delta = max(0., total - self.total)
            if volume is not None and self.volume is not None:
                units = volume - self.volume
        account = replace(self.account)
        previous_basis = account.cost / account.qty if account.qty else None
        move = price / self.recent[0] - 1 if self.recent else 0.
        bucket = int(now // STEP) * STEP
        first = bucket != self.checked
        decision, trade = self.decision, None
        protection = account.protect(now, price, self.limits, self.cutoff)
        signals = self.activations
        prediction = None
        detected = False
        match = None
        detail = None
        margin = self.entry_buffer
        trial_call = None
        values = self.indicator_values
        if first:
            # After a feed outage collect fresh grades before allowing any new entries.
            reviewed = STEP <= now - self.reviewed() <= 2 * REFIT
            fresh = reviewed and STEP <= now - self.validated() <= 2 * REFIT
            error80 = (self.report or {}).get("price", {}).get("error80")
            reviews = (self.report or {}).get("indicators")
            prediction, signals, detected, match, detail = forecast(
                db, self.model if reviewed else None, bucket, self.study, price, error80, reviews=reviews,
                market=self.market)
            values = detail["indicators"] if detail else None
            if reviews:
                # Start each decision from the saved allowance, never the last bar's adjustment.
                margin = self._local_buffer(self.report)
                if values is not None:
                    margin = adjust(values, reviews["entry"], margin)
            candidate = (self.report or {}).get("competition", {}).get("candidate")
            if candidate and detail and "up4" in detail and now >= candidate+STEP:
                try:
                    saved = db.execute("SELECT weights,report FROM models WHERE cutoff=?", (candidate,)).fetchone()
                    challenger = Network.loads(saved[0])
                    meta = json.loads(saved[1])
                    other, _, _, _, quote = forecast(db, challenger, bucket, None, price, None, market=self.market)
                    if quote and "up4" in quote:
                        buffer = adjust(values, meta["indicators"]["entry"], self._local_buffer(meta))
                        trial_call = (candidate, quote, prediction, other, margin, buffer)
                except Exception:
                    LOG.exception("Candidate forecast skipped for %s", self.market)
        trial = self.trial
        if self.study and now >= self.study.end:
            effect = (self.report or {}).get("pattern_effect", {})
            correction = effect.get("correction", 0.) if effect.get("key") == self.study.key else 0.
            trial = trial or PatternTrial(self.study.key, int(now))
            trial = trial.advance(self.study, now, price, move, match, prediction, correction)
        if protection:
            decision, trade = protection
        elif first:
            if not self.settings.auto_trading_enabled or not fresh or prediction is None:
                reason = "paused" if not self.settings.auto_trading_enabled else "history"
                if self.model and not fresh:
                    reason = "stale"
                decision = Decision("hold", 0., reason, now, prediction, self.cutoff)
            elif account.last_decision < bucket:
                decision, trade = account.decide(now, price, prediction, self.cutoff, move, self.limits,
                                                 entry_buffer=margin)
        value = account.mark(price, self.limits)
        with db:
            db.execute("INSERT INTO ticks VALUES(?,?,?)", (now, price, delta))
            record_volume(db, now, units, delta, price)
            settled = settle(db, now)
            direction_settled = direction.settle(db, now)
            # Only old model files are allowed to derive a price from trading returns.
            legacy = prediction if self.model is not None and self.model.price_head is None else None
            issued = issue(db, now, price, legacy, self.cutoff, self.limits.factor,
                           detail=detail, windowed=True)
            if detail and "up4" in detail:
                direction_issued = direction.issue(db, now, price, self.cutoff, detail["up4"])
                if trial_call and issued and direction_issued:
                    competition.record(db, now, self.cutoff, *trial_call)
                issued = direction_issued or issued
            if first and decision.ts == now:
                decisions.record(db, bucket, decision, price, self.limits, detected, margin)
            if first and self.alerts and not self.imported_at:
                self.alerts.queue_model(db, self.report, now)
            db.execute("INSERT OR REPLACE INTO portfolio VALUES(1,?)", (
                json.dumps(dict(account=asdict(account), decision=asdict(decision),
                                pattern_trial=asdict(trial) if trial else None,
                                at=now, total=total, volume=volume), allow_nan=False),))
            if trade:
                db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)", trade)
            if first or trade:
                db.execute("INSERT OR REPLACE INTO equity VALUES(?,?)", (int(now), value))
        if issued or settled or direction_settled:
            self.forecast_revision = now
        if first or settled:
            self.decision_review = decisions.review(db, now)
        if first or settled or (trade and not account.qty):
            self.loss_review = reflection.review(db, now)
        self.account, self.decision, self.activations, self.trial = account, decision, signals, trial
        self.entry_buffer, self.indicator_values = margin, values
        self.recent.append(price)
        self.previous = self.at = now
        self.price, self.total, self.change, self.checked = price, total, change, bucket
        self.volume = volume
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
        # Chart markers are capped, but the account totals cover the full ledger.
        self.fill_count = db.execute("SELECT count(*) FROM trades").fetchone()[0]
        self.marks = list(reversed(db.execute(
            "SELECT ts,side,price,pnl FROM trades ORDER BY ts DESC LIMIT 200").fetchall()))

    def publish(self):
        account = self.account
        price = self.price or account.entry
        value = account.equity(price, self.limits)
        proceeds = account.qty * price * (1 - self.limits.drag) * (1 - self.limits.fee)
        unrealized = proceeds - account.cost
        net = value / account.initial - 1
        curve = self.curve
        if self.at and curve and self.at > curve[-1][0] + 1:
            curve = [*curve, [self.at, net]]
        self.snapshot = dict(
            market=self.market, mode="demo", enabled=self.settings.auto_trading_enabled, price=self.price,
            imported=bool(self.imported_at),
            forecast_revision=self.forecast_revision,
            at=self.at, change=self.change, decision=asdict(self.decision), signals=self.activations,
            indicators=self.indicator_values,
            decision_review=self.decision_review, loss_review=self.loss_review,
            entry_buffer=self.entry_buffer, taper_from=TAPER_FROM,
            pattern_trial=self.trial.summary(self.study, price) if self.trial else None,
            required_move=(1 + self.limits.edge + self.entry_buffer) / self.limits.factor - 1,
            cutoff=self.cutoff, created=self.created, report=self.report, edge=self.limits.edge,
            demo=dict(net=net, drawdown=account.drawdown, wins=account.wins, closed=account.closed,
                      initial=account.initial, pnl=value - account.initial, fill_count=self.fill_count,
                      open=bool(account.qty), quantity=account.qty, equity=value,
                      cash=account.cash, cost=account.cost, entered=account.entered or None,
                      average=account.cost / account.qty / (1 + self.limits.fee) if account.qty else None,
                      market_value=account.qty * price, liquidation=proceeds,
                      unrealized=unrealized, unrealized_rate=unrealized/account.cost if account.cost else None,
                      realized=account.cash + account.cost - account.initial,
                      curve=curve, fills=self.marks))

    def state(self):
        now = time.time()
        data = self.snapshot
        pending = self.pending
        hourly = scheduled_cutoff(now) + REFIT
        return dict(**data, now=now, telegram=self.alerts.gateway.status() if self.alerts else None,
                    online=bool(data.get("at") and now - data["at"] <= 20
                                                and not self.feed_error),
                    ready_at=competition.review_time(pending[1]) + STEP if pending else None,
                    flow_at=self.flow_at, flow_error=bool(self.flow_error),
                    progress=self.progress, seeding=self.seeding, training_error=self.training_error,
                    cleanup_error=self.cleanup_error, next_fit=min(hourly, self.loss_cutoff() or hourly))
