"""One position, no leverage. Identical cost and risk arithmetic in replay and demo."""
from __future__ import annotations

from dataclasses import dataclass
from math import floor, isfinite

from app.ai.data import DAY, HORIZON, STEP
from app.core.trading_profile import get_trading_profile
from app.services.execution.costs import estimated_execution_drag

# Above twice the demo's maximum stop distance, very large point forecasts
# should not, on their own, justify the largest possible order.
TAPER_FROM = .02


@dataclass(frozen=True)
class Limits:
    initial: float = 10_000_000
    fee: float = .0005
    spread: float = 8.
    slippage: float = 12.
    reserve: float = 100_000
    daily_loss: float = 150_000
    risk: float = .018
    min_order: float = 5000
    cooldown: int = 180
    stop: float = .01
    edge: float = .0008
    max_weight: float = .10
    crash: float = -.015
    surge: float = .020

    def __post_init__(self):
        if (not all(isfinite(v) for v in vars(self).values()) or self.initial <= 0
                or not 0 < self.stop < 1 or not 0 < self.max_weight <= 1
                or min(self.reserve, self.cooldown, self.min_order, self.edge, self.daily_loss, self.risk,
                       self.fee, self.spread, self.slippage) < 0 or self.drag >= 1 or self.fee >= 1):
            raise ValueError("Invalid demo trading limits")

    @classmethod
    def from_settings(cls, settings):
        spec = get_trading_profile(settings.trading_profile)
        if spec.spread_bps > settings.max_spread_bps or spec.slippage_bps > settings.max_slippage_bps:
            raise ValueError("Configured trading costs exceed their limits")
        return cls(initial=float(settings.demo_initial_capital), fee=settings.trading_fee_rate,
                   spread=spec.spread_bps, slippage=spec.slippage_bps, reserve=settings.min_cash_reserve,
                   daily_loss=settings.max_daily_loss, risk=settings.capital_risk_pct,
                   min_order=settings.min_order_amount_krw,
                   cooldown=max(settings.cooldown_seconds, settings.reentry_block_seconds),
                   stop=min(.01, settings.fixed_stop_loss_pct), edge=settings.profile_min_net_edge_pct,
                   crash=settings.market_crash_change_pct, surge=settings.market_surge_change_pct)

    @property
    def drag(self):
        return estimated_execution_drag(spread_bps=self.spread, slippage_bps=self.slippage)

    @property
    def factor(self):
        return (1 - self.drag) * (1 - self.fee) / ((1 + self.drag) * (1 + self.fee))



@dataclass(frozen=True)
class Decision:
    side: str
    percent: float
    reason: str
    ts: float
    prediction: float | None
    model_at: int


@dataclass
class Account:
    initial: float
    cash: float
    qty: float = 0.
    cost: float = 0.
    entry: float = 0.
    entered: int = 0
    last_decision: int = 0
    ready: float = 0.
    day: int = -1
    today: float = 0.
    closed: int = 0
    wins: int = 0
    realized: float = 0.
    peak: float = 0.
    drawdown: float = 0.

    def equity(self, price, limits):
        return self.cash + self.qty * price * (1 - limits.drag) * (1 - limits.fee)

    def mark(self, price, limits):
        value = self.equity(price, limits)
        self.peak = max(self.peak, self.initial, value)
        self.drawdown = max(self.drawdown, 1 - value / self.peak)
        return value

    def _roll(self, now):
        day = int((now + 32400) // DAY)
        if self.day != day:
            self.day, self.today = day, 0.

    def _sell(self, now, price, ratio, reason, prediction, model_at, limits):
        self._roll(now)
        fill = price * (1 - limits.drag)
        quantity = floor(self.qty * ratio * 1e8) / 1e8
        if (self.qty - quantity) * fill * (1 - limits.stop) < limits.min_order:
            ratio = 1.
        if ratio >= 1:
            quantity = self.qty
        elif quantity * fill < limits.min_order:
            return Decision("hold", 0, "minimum", now, prediction, model_at), None
        fraction = quantity / self.qty
        gross = fill * quantity
        fee = gross * limits.fee
        basis = self.cost * fraction
        pnl = gross - fee - basis
        self.cash += gross - fee
        self.today += pnl
        self.realized += pnl
        self.qty -= quantity
        self.cost -= basis
        if self.qty == 0:
            self.closed += 1
            self.wins += int(self.realized > 0)
            self.ready = now + limits.cooldown
            self.entry = self.realized = self.cost = 0.
            self.entered = 0
        decision = Decision("sell", round(100 * fraction, 4), reason, now, prediction, model_at)
        return decision, (now, "sell", fill, quantity, fee, reason,
                          self.equity(price, limits), pnl, model_at, prediction)

    def protect(self, now, price, limits, model_at):
        """Runs on every tick, even while fitting or if forecasts are missing."""
        if not self.qty:
            return None
        stop = price <= self.entry * (1 - limits.stop)
        if stop or now >= self.entered + HORIZON:
            self.last_decision = int(now // STEP) * STEP
            return self._sell(now, price, 1., "stop" if stop else "time", None, model_at, limits)
        return None

    def decide(self, now, price, prediction, model_at, change, limits, *, entry_buffer=0.):
        """One actionable decision per closed bar, as a fraction of cash or held coins."""
        def hold(reason):
            return Decision("hold", 0., reason, now, prediction, model_at), None

        bucket = int(now // STEP) * STEP
        if self.last_decision >= bucket or now - bucket > 15:
            return hold("wait")
        self.last_decision = bucket
        self._roll(now)
        if prediction is None or not isfinite(prediction):
            prediction = None
            return hold("history")
        edge = max(0., limits.edge)
        if self.qty:
            # A held position has already paid its entry costs. Compare holding vs selling now.
            drift = (1 + prediction) / limits.factor - 1
            if drift >= -edge:
                return hold("position")
            fraction = min(1., .25 + (-drift - edge) / limits.stop)
            return self._sell(now, price, fraction, "model", prediction, model_at, limits)
        if prediction <= edge:
            return hold("edge")
        # Only historical comparisons pass None to reproduce the prior rule.
        # Keep the forecast itself unchanged for the chart and the trade ledger.
        if entry_buffer is not None:
            if not isfinite(entry_buffer) or entry_buffer < 0:
                return hold("history")
            edge += entry_buffer
            if prediction <= edge:
                return hold("uncertainty")
        if now < self.ready:
            return hold("cooldown")
        if not limits.crash < change < limits.surge:
            return hold("shock")
        available = self.cash - limits.reserve
        budget = min(max(0., limits.daily_loss + min(0., self.today)), self.cash * limits.risk)
        loss = 1 - (1 - limits.stop) * limits.factor
        weight = limits.max_weight * min(1., (prediction - edge) / loss)
        if entry_buffer is not None and prediction > TAPER_FROM:
            weight *= (TAPER_FROM / prediction) ** 2
        amount = min(available * weight, budget / loss)
        fill = price * (1 + limits.drag)
        qty = floor(amount / ((1 + limits.fee) * fill) * 1e8) / 1e8
        if qty <= 0 or qty * price * (1 - limits.stop) * (1 - limits.drag) < limits.min_order:
            return hold("risk")
        fee = qty * fill * limits.fee
        self.cost = qty * fill + fee
        self.cash -= self.cost
        self.qty, self.entry, self.entered = qty, price, bucket
        decision = Decision("buy", round(100 * self.cost / available, 4), "model", now, prediction, model_at)
        return decision, (now, "buy", fill, qty, fee, "model", self.equity(price, limits), None, model_at, prediction)
