"""Price and turnover patterns on the existing neural network's closed-bar inputs."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
import json
from pathlib import Path

import numpy as np

from app.ai.data import HORIZON, MARKET, STEP
from app.ai.policy import Account, Limits


@dataclass(frozen=True)
class Pattern:
    kind: str
    # Thresholds are in basis points. A turnover multiple of zero skips the filter.
    bps: int
    turnover: int
    trend: int

    def matches(self, x):
        """The 14 inputs at a decision boundary contain no current-bar prices."""
        x = np.asarray(x)
        if self.kind == "breakout":
            # A positive close above the prior hour's high.
            match = (x[..., 8] > self.bps / 10000) & (x[..., 0] > 0)
        elif self.kind == "rebound":
            match = (x[..., 2] <= np.log1p(-self.bps / 10000)) & (x[..., 0] > 0)
        elif self.kind == "pullback":
            match = (x[..., 3] >= np.log1p(self.bps / 10000)) & (x[..., 1] < 0)
        else:
            direction, interval = self.kind.split("_")
            sign = {"up": 1, "down": -1}[direction]
            index = ("5m", "15m", "1h", "4h").index(interval)
            match = sign * x[..., index] >= sign * np.log1p(sign * self.bps / 10000)
        if self.turnover:
            match &= x[..., 10] >= np.log(self.turnover)
        if self.trend:
            match &= x[..., 3] * self.trend > 0
        return match

    def label(self):
        size = f"{self.bps / 100:g}%"
        if self.kind == "breakout":
            name = f"직전 1시간 고점 {size} 초과 돌파"
        elif self.kind == "rebound":
            name = f"1시간 {size} 이상 하락 후 5분봉 양봉"
        elif self.kind == "pullback":
            name = f"4시간 {size} 이상 상승 중 15분 하락"
        else:
            direction, interval = self.kind.split("_")
            frame = {"5m": "5분", "15m": "15분", "1h": "1시간", "4h": "4시간"}[interval]
            name = f"{frame} {size} 이상 " + ("상승" if direction == "up" else "하락")
        if self.turnover:
            name += f" · 거래대금 {self.turnover}배 이상"
        if self.trend:
            name += " · 4시간 " + ("상승" if self.trend > 0 else "하락")
        return name


@dataclass(frozen=True)
class Study:
    rule: Pattern
    hours: int
    end: int
    summary: dict

    @property
    def key(self):
        return f"{self.end}:{self.hours}:{self.rule}"


@lru_cache(maxsize=1)
def _study():
    # This artifact is packaged with the code, never taken from an uploaded network.
    data = json.loads(Path(__file__).with_name("xrp_patterns.json").read_text(encoding="utf-8"))
    hours = data["selected_hours"]
    if not hours or data["market"] != MARKET or data["limits"] != asdict(Limits()):
        return None
    row = data["candidates"][str(hours)]
    rule = Pattern(**row["rule"])
    recent = row["holdout"]
    summary = dict(label=rule.label(), hours=hours, tested=data["patterns"] * len(data["hours"]),
                   target=data["target"], qualified=data["qualified"], cagr=row["five_years"]["cagr"],
                   recent=recent["cagr"], closed=recent["closed"], wins=recent["wins"],
                   trimmed=recent["trimmed_cagr"])
    return Study(rule, hours, data["end"], summary)


def study_for(market, cutoff):
    if market != MARKET:
        return None
    study = _study()
    return study if study and cutoff >= study.end else None


def learn_effect(study, window, outcomes, predictions, cutoff, limits):
    """Learn the one-hour residual on settled, disjoint occurrences for monitoring.

    The 7-day trade experiment and 1-hour forecast calibration have distinct targets.
    Neither is allowed to override a trade or change an issued forecast.
    """
    times = window.boundaries
    use = (window.valid & study.rule.matches(window.features) & np.isfinite(predictions)
           & np.isfinite(outcomes) & (times + HORIZON < cutoff))
    errors = []
    next_time = 0
    for i in np.flatnonzero(use):
        if times[i] >= next_time:
            errors.append(float(outcomes[i] - predictions[i]))
            next_time = times[i] + HORIZON
    # Shrink the mean residual toward zero with one horizon of prior samples.
    correction = sum(errors) / (len(errors) + HORIZON // STEP)
    return dict(key=study.key, samples=len(errors), mae=float(np.mean(np.abs(errors))) if errors else None,
                correction=float(np.clip(correction, -limits.stop, limits.stop)))


def trial_entry(account, now, price, change, limits):
    """A binary signal requests the demo sizing ceiling inside a research account only."""
    sizing = limits.edge + 1 - (1 - limits.stop) * limits.factor
    return account.decide(now, price, sizing, 0, change, limits)


@dataclass
class PatternTrial:
    """One bounded paper ledger, separate from demo orders, fills, chart and notifications."""
    key: str
    started: int
    account: Account = field(default_factory=lambda: Account(Limits().initial, Limits().initial))
    checked: int = 0
    matches: int = 0
    last_match: int = 0
    last_net: float | None = None

    @classmethod
    def restore(cls, study, saved):
        if not study or not saved or saved.get("key") != study.key:
            return None
        return cls(**{**saved, "account": Account(**saved["account"])})

    def advance(self, study, now, price, change, signal, prediction, effect):
        # Copy before mutating so a failed database write leaves the previous state intact.
        account = replace(self.account)
        trial = replace(self, account=account)
        limits = Limits()
        bucket = int(now // STEP) * STEP
        exit_due = account.qty and (price <= account.entry * (1 - limits.stop)
                                    or now >= account.entered + study.hours * HORIZON)
        if exit_due:
            account.protect(now, price, limits, 0)
        if signal is not None and bucket > trial.checked:
            trial.checked = bucket
            if signal and prediction is not None and now - bucket <= 15:
                trial.matches += 1
                trial.last_match = bucket
                trial.last_net = prediction + effect
                if not exit_due and not account.qty:
                    trial_entry(account, now, price, change, limits)
        account.mark(price, limits)
        return trial

    def summary(self, study, price):
        account = self.account
        return dict(**study.summary, started=self.started, matches=self.matches, last_match=self.last_match,
                    last_net=self.last_net, holding=bool(account.qty), forward_closed=account.closed,
                    forward_net=account.equity(price, Limits()) / account.initial - 1)
