"""Per-market Telegram events. Only committed demo fills can trigger a trade alert."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import os
import threading
import time

from app.ai.data import MARKET, connect
from app.core.network import build_browser_urls
from app.integrations.telegram.boot_notification_dispatcher import BootNotificationDispatcher
from app.integrations.telegram.gateway import TelegramHttpGateway
from app.integrations.telegram.hard_stop_notifier import HardStopNotifier
from app.integrations.telegram.notifier import TelegramNotifier
from app.integrations.telegram.restart_notifier import RestartMessageBuilder, RestartNotifier
from app.services.config.env_file import EnvFileService
from app.services.execution.demo import FillResult
from app.services.execution.ledger import ExecutionLedgerRecord
from app.services.portfolio.sync import PortfolioState
from app.services.recovery.orchestrator import BootState
from app.services.reporting.daily_goal import KST, calculate_daily_goal_progress
from app.services.reporting.daily_report import DailyReportService


class Pacing:
    """All markets in one registry share the same destination."""
    def __init__(self):
        self.lock = threading.Lock()
        self.next_send = 0.

    def send(self, gateway, text):
        with self.lock:
            delay = self.next_send - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            try:
                gateway.send_message(text)
            finally:
                self.next_send = time.monotonic() + 1.05


class Delivery:
    def __init__(self, gateway, pacing):
        self.gateway, self.pacing = gateway, pacing
        self.last_sent = self.last_failed = None

    def send_message(self, message):
        try:
            if self.pacing:
                self.pacing.send(self.gateway, message)
            else:
                self.gateway.send_message(message)
        except Exception:
            self.last_failed = time.time()
            # HTTP exceptions may include a request URL with the bot token.
            raise RuntimeError("Telegram delivery failed") from None
        self.last_sent = time.time()

    def status(self):
        return dict(last_sent=self.last_sent, last_failed=self.last_failed)


def record(trade, market=MARKET):
    ts, side, price, quantity, fee, reason = trade[:6]
    fill = FillResult(market, side, price, quantity, fee, "filled", "demo", True, reason == "stop")
    return ExecutionLedgerRecord(fill, "STOP_LOSS_HIT" if fill.is_stop_loss else reason,
                                 datetime.fromtimestamp(ts, KST).isoformat())


class Notifications:
    def __init__(self, engine, *, gateway=None, pacing=None):
        self.engine = engine
        cfg = engine.settings
        env = EnvFileService(cfg.env_file_path)
        channel = gateway or TelegramHttpGateway(
            bot_token=cfg.telegram_bot_token, chat_id=cfg.telegram_chat_id, server_name=cfg.server_name,
            server_name_provider=lambda: env.server_name(fallback=cfg.server_name))
        self.gateway = Delivery(channel, pacing)
        self.loop = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram")
        self.notifier = TelegramNotifier(
            gateway=self.gateway, daily_goal_progress_provider=lambda: calculate_daily_goal_progress(
                self.list_records(), initial_capital=engine.account.initial))
        self.report = DailyReportService(
            execution_ledger=self, telegram_gateway=self.gateway, market=engine.market, trading_mode="demo",
            report_hour_kst=8, portfolio_state_provider=self.portfolio,
            initial_capital_provider=lambda: engine.account.initial)
        self.last_alert = {}

    def portfolio(self):
        a = self.engine.account
        return PortfolioState(a.cash, self.engine.settings.trade_coin, a.qty, a.entry * (1 + self.engine.limits.drag))

    def list_records(self):
        with closing(connect(self.engine.root)) as db:
            return [record(row, self.engine.market) for row in db.execute("SELECT * FROM trades ORDER BY ts")]

    def boot(self, failed=False):
        cfg = self.engine.settings
        if not cfg.restart_notify:
            return
        url = build_browser_urls(host=os.getenv("TRADING_HOST", cfg.dashboard_host),
                                 port=int(os.getenv("TRADING_PORT", str(cfg.dashboard_port))))
        dispatcher = BootNotificationDispatcher(
            restart_notifier=RestartNotifier(
                gateway=self.gateway, message_builder=RestartMessageBuilder(automatic=cfg.auto_trading_enabled)),
            hard_stop_notifier=HardStopNotifier(gateway=self.gateway),
            dashboard_url=url["dashboard_url"] + "?market=" + self.engine.market,
            dedupe_store_path=self.engine.root / "boot-notification-state.json")
        state = BootState(failed, failed, not failed and cfg.auto_trading_enabled and bool(self.engine.model),
                          "AI demo recovery" if failed else None, None if failed else self.portfolio(), None)
        self.worker.submit(dispatcher.dispatch_boot_event, app_name=cfg.app_name, market=self.engine.market,
                           triggered_at=datetime.now(KST).isoformat(timespec="seconds"), cause="process_restart",
                           boot_state=state, trading_mode="demo", learning_enabled=True)

    def activate(self, loop, *, added=False):
        # FastAPI runs settings changes on a worker thread. Bind scheduled reports
        # to the server loop, only after the selection was successfully saved.
        self.loop = loop
        if loop is not None:
            loop.call_soon_threadsafe(self.report.start)
        if not added:
            self.boot()
        elif self.engine.settings.telegram_notify_in_demo:
            mode = "데모 자동매매" if self.engine.settings.auto_trading_enabled else "데모 관찰"
            self.worker.submit(self.gateway.send_message,
                               f"거래쌍 추가 · {self.engine.market}\n{mode} · AI 학습 및 시세 알림 시작")

    def after_tick(self, now, price, move, trade, entry_basis):
        cfg = self.engine.settings
        if not cfg.telegram_notify_in_demo:
            return
        if trade:
            item = record(trade, self.engine.market)
            self.worker.submit(self.notifier.notify_fill, item.fill, reason_code=item.reason_code,
                               entry_price=entry_basis, total_asset_value=trade[6])
        kind = ("crash" if move <= cfg.market_crash_change_pct else
                "surge" if move >= cfg.market_surge_change_pct else None)
        if kind and now - self.last_alert.get(kind, 0) >= cfg.market_shock_alert_cooldown_sec:
            self.last_alert[kind] = now
            self.worker.submit(self.notifier.notify_market_shock, market=self.engine.market, shock_type=kind,
                               recent_change_pct=move, current_price=price, mode="demo")

    def close(self):
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.report.stop)
        self.worker.shutdown(wait=True)
