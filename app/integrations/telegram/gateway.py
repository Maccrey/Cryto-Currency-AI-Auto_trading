from __future__ import annotations

import json
import ssl
import time
from typing import Any, Callable
from urllib import request
from urllib.error import HTTPError

import certifi


class TelegramHttpGateway:
    """Send Telegram messages through the Bot API."""

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        server_name: str = "",
        server_name_provider: Callable[[], str] | None = None,
        timeout_sec: float = 10.0,
        urlopen: Callable[..., Any] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = self._normalize_chat_id(chat_id)
        self._server_name = server_name.strip()
        self._server_name_provider = server_name_provider
        self._timeout_sec = timeout_sec
        self._urlopen = urlopen or request.urlopen
        self._ssl_context = ssl_context or ssl.create_default_context(cafile=certifi.where())

    def send_message(self, message: str) -> None:
        payload = json.dumps(
            {
                "chat_id": self._chat_id,
                "text": self._format_message(message),
                "disable_web_page_preview": True,
            },
        ).encode("utf-8")
        req = request.Request(
            f"https://api.telegram.org/bot{self._bot_token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        for attempt in range(2):
            try:
                with self._urlopen(req, timeout=self._timeout_sec, context=self._ssl_context) as response:
                    data = json.loads(response.read())
            except HTTPError as exc:
                # Retry only an explicit rate rejection. A timeout could follow an accepted send.
                with exc:
                    if exc.code != 429:
                        raise RuntimeError(f"Telegram rejected the request ({exc.code})") from None
                    data = json.loads(exc.read())
            if isinstance(data, dict) and data.get("ok") is True:
                return
            if isinstance(data, dict) and data.get("error_code") == 429 and not attempt:
                wait = (data.get("parameters") or {}).get("retry_after")
                if type(wait) is int and 0 < wait <= 15:
                    time.sleep(wait)
                    continue
            raise RuntimeError("Telegram did not confirm delivery")

    def _format_message(self, message: str) -> str:
        server_name = self._current_server_name()
        if not server_name:
            return message
        if message.startswith(f"[{server_name}]\n"):
            return message
        return f"[{server_name}]\n{message}"

    def _current_server_name(self) -> str:
        if self._server_name_provider is None:
            return self._server_name
        try:
            server_name = self._server_name_provider().strip()
        except Exception:
            return self._server_name
        return server_name or self._server_name

    @staticmethod
    def _normalize_chat_id(chat_id: str) -> str:
        normalized = chat_id.strip()
        if normalized.startswith("telegram:group:"):
            return normalized.removeprefix("telegram:group:").strip()
        if normalized.startswith("telegram:user:"):
            return normalized.removeprefix("telegram:user:").strip()
        return normalized
