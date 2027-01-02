"""Per-market Telegram events. Only committed demo fills can trigger a trade alert."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import os
import sqlite3
import threading
import time

from app.ai.data import DAY, MARKET, connect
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


def comparison_lines(scores):
    n = scores["paired"]
    lines = [f"같은 시각의 예측 {n:,}건 비교 · 운영 → 후보"]
    if not n:
        return lines
    old, new = scores["current"], scores["challenger"]
    for name, key in (("1시간 가격 적중률", "price"), ("4시간 방향 적중률", "direction")):
        lines.append(f"{name} {old[key]/n:.2%} → {new[key]/n:.2%} ({old[key]}건 → {new[key]}건)")
    if "balanced" in old and "balanced" in new:
        lines.append(f"상승·하락을 반씩 본 적중률 {old['balanced']:.2%} → {new['balanced']:.2%}")
    lines.extend([f"평균 절대오차 {old['mae']:,.4f}원 → {new['mae']:,.4f}원",
                  f"비용 차감 모의 수익률 {old['net']:+.3%} → {new['net']:+.3%}",
                  f"모의 최대 낙폭 {old['drawdown']:.3%} → {new['drawdown']:.3%}"])
    return lines


def retained_message(market, outcome):
    when = datetime.fromtimestamp(outcome["at"], KST).strftime("%Y-%m-%d %H:%M KST")
    insufficient = outcome["status"] == "insufficient"
    lines = [f"📊 {market} · 기존 AI 모델 유지 · 데모", f"평가 기준 {when}",
             f"계속 사용 · {outcome['incumbent']}", f"미적용 후보 · {outcome['proposed']}",
             "48시간 동안 평가에 필요한 사례가 부족했습니다." if insufficient else "모델을 바꾸지 않은 이유"]
    lines.extend(f"• {reason}" for reason in outcome["reasons"])
    if not insufficient:
        lines.extend(comparison_lines(outcome))
    return "\n".join(lines)


def model_message(market, report, applied):
    """Describe only the actual deployed weights. Never call a simulated return account P&L."""
    review = report.get("competition", {})
    when = datetime.fromtimestamp(applied, KST).strftime("%m/%d %H:%M KST")
    trained = datetime.fromtimestamp(report["cutoff"], KST).strftime("%m/%d %H:%M")
    lines = [f"🧠 AI 모델 업데이트 · {market} · 데모", f"{report['version']} · {when} 적용",
             f"모델 학습 기준 {trained} KST"]
    if report.get("imported"):
        lines.append("외부 모델 적용 · 이 서버에서의 평가 결과는 채점 후 표시됩니다.")
    elif review.get("status") == "promoted":
        outcome = review.get("last_decision")
        if outcome:
            lines.extend([f"이전 모델 · {outcome['incumbent']}", f"새 모델 · {outcome['proposed']}"])
        lines.extend(comparison_lines(review))
    else:
        price = report["price"]["levels"]
        direction = report["direction"]
        lines.append("첫 모델 적용 · 과거 시세 표본으로 시간순 검증")
        for label, hits, total in (("1시간 가격", price["selected"]["hits"], price["samples"]),
                                   ("4시간 방향", direction["hits"], direction["scored"])):
            lines.append(f"{label} {hits/total:.2%} ({hits}/{total})" if total else f"{label} 평가 대기")
        if price["selected"]["mae"] is not None:
            lines.append(f"평균 절대오차 {price['selected']['mae']:,.2f}원")
        lines.append(f"비용 차감 모의 수익률 {report['validation']['net']:+.3%}")
    return "\n".join(lines)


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
        self.next_model_check = 0.

    def queue_model(self, db, report, now):
        if not self.engine.settings.telegram_notify_in_demo or not report:
            return
        review = report.get("competition", {})
        outcome = review.get("last_decision")
        if report.get("imported"):
            key = f"file-{now}"
        elif review.get("status") in ("promoted", "initial"):
            key = f"model-{report['reviewed']}"
        elif (outcome and outcome["status"] in ("retained", "insufficient")
              and 0 <= now-outcome["at"] <= DAY):
            # A restart can recover the last unsent decision, not each hourly
            # progress update. The next candidate must never appear in this alert.
            key = f"review-{outcome['at']}"
            if db.execute("SELECT 1 FROM model_notifications WHERE event=?", (key,)).fetchone():
                return
            self._queue(db, key, retained_message(self.engine.market, outcome))
            return
        else:
            return
        self._queue(db, key, model_message(self.engine.market, report, now))

    def _queue(self, db, key, message):
        if db.execute("INSERT OR IGNORE INTO model_notifications(event,body) VALUES(?,?)",
                      (key, message)).rowcount:
            self.next_model_check = 0.

    def deliver_models(self):
        # A single worker per market. Do not hold a write lock during Telegram I/O.
        with closing(sqlite3.connect(self.engine.root/"trader.sqlite3", timeout=5)) as db:
            rows = db.execute("""SELECT event,body,attempts FROM model_notifications
                                 WHERE sent IS NULL AND retry<=? ORDER BY rowid LIMIT 5""", (time.time(),)).fetchall()
            for event, body, attempts in rows:
                try:
                    self.gateway.send_message(body)
                except RuntimeError:
                    with db:
                        db.execute("UPDATE model_notifications SET attempts=attempts+1,retry=? WHERE event=?",
                                   (time.time()+min(3600, 60*2**min(attempts, 6)), event))
                else:
                    with db:
                        db.execute("UPDATE model_notifications SET sent=? WHERE event=?", (time.time(), event))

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
        if now >= self.next_model_check:
            self.next_model_check = now+60
            self.worker.submit(self.deliver_models)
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
