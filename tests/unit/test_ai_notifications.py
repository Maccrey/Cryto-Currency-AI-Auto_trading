"""Exercise selected-market delivery without calling Telegram or exchange APIs."""
import asyncio
from dataclasses import replace
from io import BytesIO
import json
import time
from urllib.error import HTTPError

import pytest

from app.ai.alerts import Notifications, Pacing
from app.ai.markets import Markets, Selection
from app.ai.runtime import Engine
from app.core.settings import load_settings
from app.integrations.telegram.gateway import TelegramHttpGateway


@pytest.fixture
def settings(tmp_path):
    return replace(load_settings(), storage_dir=tmp_path, learning_log_dir=tmp_path / "logs",
                   trade_market="KRW-XRP", trade_coin="XRP", trading_mode="demo",
                   auto_promote_to_live=False, telegram_bot_token="stub", telegram_chat_id="stub",
                   telegram_notify_in_demo=True, restart_notify=True)


def test_selected_pairs_have_independent_boot_receipts_and_worker_thread_changes(settings, monkeypatch):
    sent = []
    monkeypatch.setattr(TelegramHttpGateway, "send_message", lambda self, text: sent.append(text))
    monkeypatch.setattr(Engine, "run", lambda self: self.stop.wait())
    monkeypatch.setattr(Pacing, "send", lambda self, gateway, text: gateway.send_message(text))

    async def exercise():
        markets = Markets(settings)
        try:
            markets.start()
            await asyncio.sleep(0)
            for market in ("KRW-XRP", "KRW-BTC", "KRW-ETH"):
                engine = markets.get(market).engine
                assert engine.alerts.report._task.get_loop() is asyncio.get_running_loop()
                engine.alerts.boot()  # same pair, still within deduplication interval
                engine.alerts.worker.submit(lambda: None).result(timeout=3)
                assert engine.state()["telegram"]["last_sent"]
                assert not engine.state()["telegram"]["last_failed"]
                assert sum("?market=" + market in text for text in sent) == 1
                assert (engine.root / "boot-notification-state.json").exists()
            assert len(sent) == 3
            retired = markets.get("KRW-BTC").engine.alerts.report
            selection = Selection(markets=["KRW-SOL", "KRW-ETH"])
            await asyncio.to_thread(markets.configure, selection, "0")
            await asyncio.sleep(0)
            alert = markets.get("KRW-SOL").engine.alerts
            assert retired._task.done()
            assert alert.report._task.get_loop() is asyncio.get_running_loop()
            now = time.time()
            alert.after_tick(now, 100., .3, (now, "buy", 100., 100., 5., "model", 10000.), None)
            await alert.report._send_report()
            await asyncio.to_thread(markets.configure, selection, "1")
        finally:
            markets.close()
        additions = [msg for msg in sent if "거래쌍 추가" in msg]
        assert len(additions) == 1 and "KRW-SOL" in additions[0]
        for label in ("매수 체결", "시장 변동성 알림", "일일 리포트"):
            assert sum(label in msg and "KRW-SOL" in msg for msg in sent) == 1

    asyncio.run(exercise())


def test_failed_boot_is_not_deduplicated_and_never_exposes_request_url(settings, caplog):
    class FailOnce:
        calls = 0

        def send_message(self, text):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("sensitive-request-url")

    channel = FailOnce()
    engine = Engine(settings)
    alerts = Notifications(engine, gateway=channel)
    try:
        alerts.boot()
        alerts.worker.submit(lambda: None).result(timeout=3)
        assert not (engine.root / "boot-notification-state.json").exists()
        assert alerts.gateway.status()["last_failed"]
        alerts.boot()
        alerts.boot()
    finally:
        alerts.close()
    assert alerts.gateway.status()["last_sent"]
    assert channel.calls == 2 and "sensitive-request-url" not in caplog.text


def test_gateway_retries_only_confirmed_rate_rejection(monkeypatch):
    waits = []
    monkeypatch.setattr("app.integrations.telegram.gateway.time.sleep", waits.append)
    payload = json.dumps(dict(ok=False, error_code=429, parameters=dict(retry_after=2))).encode()
    replies = [HTTPError("secret", 429, "slow down", {}, BytesIO(payload)),
               BytesIO(b'{"ok":true}'), BytesIO(b'{"ok":false}'), BytesIO(b'{}')]

    def send(*args, **kwargs):
        item = replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    gateway = TelegramHttpGateway(bot_token="stub", chat_id="stub", urlopen=send)
    gateway.send_message("first")
    assert waits == [2]
    for _ in range(2):
        with pytest.raises(RuntimeError, match="confirm"):
            gateway.send_message("rejected")
    assert not replies


def test_single_destination_is_paced(monkeypatch):
    waits, messages = [], []
    monkeypatch.setattr("app.ai.alerts.time.monotonic", lambda: 100.)
    monkeypatch.setattr("app.ai.alerts.time.sleep", waits.append)
    pacing = Pacing()
    channel = type("Channel", (), {"send_message": staticmethod(messages.append)})()
    pacing.send(channel, "first")
    pacing.send(channel, "second")
    assert waits == pytest.approx([1.05])
    assert messages == ["first", "second"]
