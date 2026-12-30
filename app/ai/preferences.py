"""Editable trading profiles. Percentages are in percentage points at the UI boundary."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.ai.policy import Limits
from app.core.settings import _read_env_file

MAX_KRW = 1_000_000_000_000
KEYS = {"upbit": ("UPBIT_ACCESS_KEY", "UPBIT_SECRET_KEY"),
        "coinone": ("COINONE_ACCESS_TOKEN", "COINONE_SECRET_KEY")}
FEE_KEYS = {"upbit": "LIVE_TRADING_FEE_RATE", "coinone": "COINONE_FEE_RATE"}


class Conflict(Exception):
    """Safe user-facing explanations only. Never put the submitted values in here."""


def fraction(pct):
    return float(Decimal(str(pct)) / 100)


def percent(rate):
    return float(Decimal(str(rate)) * 100)


class RiskSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, frozen=True)
    reserve: int = Field(ge=0, le=MAX_KRW)
    daily_loss: int = Field(gt=0, le=MAX_KRW)
    min_order: int = Field(ge=5000, le=MAX_KRW)
    risk_pct: float = Field(ge=.01, le=10)
    edge_pct: float = Field(ge=0, le=5)
    fee_pct: float = Field(ge=0, le=1)


class DemoSettings(RiskSettings):
    enabled: bool
    initial: int = Field(ge=5000, le=MAX_KRW)
    weight_pct: float = Field(ge=.01, le=100)
    stop_pct: float = Field(ge=.01, le=1)
    cooldown: int = Field(ge=0, le=86400)

    @staticmethod
    def display(limits, enabled):
        # A legacy budget outside the form ranges should still be visible and editable.
        return dict(enabled=enabled, initial=int(limits.initial), reserve=int(limits.reserve),
                    daily_loss=int(limits.daily_loss), min_order=int(limits.min_order),
                    risk_pct=percent(limits.risk), edge_pct=percent(limits.edge),
                    fee_pct=percent(limits.fee), weight_pct=percent(limits.max_weight),
                    stop_pct=percent(limits.stop), cooldown=limits.cooldown)

    @model_validator(mode="after")
    def check_budget(self):
        if self.daily_loss > self.initial or self.initial - self.reserve < self.min_order:
            raise ValueError("Invalid demo budget")
        return self

    def limits(self, base: Limits):
        return replace(base, initial=float(self.initial), reserve=self.reserve,
                       daily_loss=self.daily_loss, min_order=self.min_order,
                       risk=fraction(self.risk_pct), fee=fraction(self.fee_pct),
                       edge=fraction(self.edge_pct), max_weight=fraction(self.weight_pct),
                       stop=fraction(self.stop_pct), cooldown=self.cooldown)


def demo_config(db, settings):
    limits = Limits.from_settings(settings)
    row = db.execute("SELECT revision,config FROM demo_settings WHERE id=1").fetchone()
    if not row:
        return 0, limits, settings.auto_trading_enabled
    profile = DemoSettings.model_validate_json(row[1])
    return row[0], profile.limits(limits), settings.auto_trading_enabled and profile.enabled


class LiveSettings(RiskSettings):
    exchange: Literal["upbit", "coinone"]
    access: SecretStr = SecretStr("")
    secret: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def check_pair(self):
        keys = self.access.get_secret_value(), self.secret.get_secret_value()
        # The service manager sources .env with bash. Only emit literal, single-line tokens.
        if any(keys) and not all(re.fullmatch(r"[A-Za-z0-9_./+=-]{8,512}", key) for key in keys):
            raise ValueError("Invalid credential pair")
        return self


def env_version(path: Path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return "new"
    return f"{info.st_ino}-{info.st_mtime_ns}"


def live_config(settings):
    path = settings.env_file_path
    revision = env_version(path)
    values = _read_env_file(path)

    def has_pair(exchange):
        return all(value and value.strip("*") for value in
                   (values.get(key, getattr(settings, key.lower())).strip() for key in KEYS[exchange]))

    def value(name):
        return values.get("LIVE_" + name.upper(), getattr(settings, name))

    return dict(revision=revision, exchange=values.get("LIVE_EXCHANGE", settings.live_exchange),
                credentials={key: has_pair(key) for key in KEYS},
                fees={key: percent(values.get(name, default)) for key, name, default in (
                    ("upbit", FEE_KEYS["upbit"], settings.trading_fee_rate),
                    ("coinone", FEE_KEYS["coinone"], settings.coinone_fee_rate))},
                reserve=int(value("min_cash_reserve")), daily_loss=int(value("max_daily_loss")),
                min_order=int(float(value("min_order_amount_krw"))), risk_pct=percent(value("capital_risk_pct")),
                edge_pct=percent(value("profile_min_net_edge_pct")))


def save_live(settings, profile: LiveSettings, revision: str):
    """Only the selected venue's key pair and fee, the venue and live limits are writable."""
    path = settings.env_file_path
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise Conflict("일반 설정 파일에만 저장할 수 있습니다.")
    changes = {
        "LIVE_EXCHANGE": profile.exchange,
        "LIVE_MIN_CASH_RESERVE": profile.reserve,
        "LIVE_MAX_DAILY_LOSS": profile.daily_loss,
        "LIVE_MIN_ORDER_AMOUNT_KRW": profile.min_order,
        "LIVE_CAPITAL_RISK_PCT": fraction(profile.risk_pct),
        "LIVE_PROFILE_MIN_NET_EDGE_PCT": fraction(profile.edge_pct),
        FEE_KEYS[profile.exchange]: fraction(profile.fee_pct),
    }
    if profile.access.get_secret_value():
        access, secret = KEYS[profile.exchange]
        changes[access] = profile.access.get_secret_value()
        changes[secret] = profile.secret.get_secret_value()

    # Retain comments and unrelated variables, including Telegram, startup and order switches.
    original = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = []
    for line in original.splitlines():
        name = line.partition("=")[0].strip().removeprefix("export ").strip()
        if name not in changes:
            lines.append(line)
    lines.extend(f"{name}={value}" for name, value in changes.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write("\n".join(lines) + "\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            if env_version(path) != revision:
                raise Conflict("다른 곳에서 설정을 변경했습니다. 새로고침 후 다시 시도하세요.")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
