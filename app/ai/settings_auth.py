"""One settings administrator, private password file and revocable in-memory sessions."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
from tempfile import NamedTemporaryFile
import threading
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

LOCAL = {"127.0.0.1", "::1", "localhost"}
SESSION_SECONDS = 30 * 60
MAX_SESSIONS = 16
AUTH_FILE = "settings-auth.json"


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    password: SecretStr = Field(min_length=1, max_length=128)


class PasswordChange(Login):
    new_password: SecretStr = Field(min_length=12, max_length=128)
    confirmation: SecretStr = Field(min_length=12, max_length=128)


def _derive(password: str, salt: bytes):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1,
                          dklen=32, maxmem=192 * 1024**2)


def _save(path, password, origin, *, initial):
    salt = secrets.token_bytes(16)
    record = dict(salt=salt.hex(), digest=_derive(password, salt).hex(),
                  initial=initial, origin=origin)
    path.parent.mkdir(exist_ok=True, parents=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
            if initial:
                os.link(temp, path)  # Never replace a password on initialization.
            else:
                temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return record


def initialize(root: Path, password: str, origin: str):
    parsed = urlsplit(origin)
    if (not parsed.hostname or parsed.username is not None or origin != f"https://{parsed.netloc}"
            or "*" in origin or not 7 <= len(password) <= 128 or not password.strip()):
        raise ValueError("HTTPS 주소 또는 초기 비밀번호를 확인하세요.")
    _save(root / AUTH_FILE, password, origin.lower(), initial=True)


class SettingsAccess:
    def __init__(self, root: Path):
        self.path = root / AUTH_FILE
        self.lock = threading.RLock()
        self.sessions = {}
        self.failures = deque()
        self.record = None
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
            if (len(bytes.fromhex(record["salt"])) == 16 and len(bytes.fromhex(record["digest"])) == 32
                    and record["origin"].startswith("https://") and isinstance(record["initial"], bool)):
                self.record = record
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # Misconfigured credentials disable access, never the trading safeguards.
            pass

    def allowed(self, request: Request):
        if not request.client:
            return False
        if (request.client.host in LOCAL and request.url.hostname in LOCAL
                and not any(k in request.headers for k in ("forwarded", "x-forwarded-for", "cf-connecting-ip"))):
            return True
        # Use the server's resolved scheme, not arbitrary forwarding headers.
        return bool(self.record and request.url.scheme == "https"
                    and self.record["origin"] == str(request.base_url).rstrip("/"))

    @staticmethod
    def cookie(request):
        if request.url.scheme == "https":
            return {"key": "__Host-orbit-settings", "secure": True, "path": "/"}
        return {"key": "orbit-settings", "secure": False, "path": "/settings"}

    def _verify(self, request, password, *, changing=False):
        if not self.record:
            raise HTTPException(503, "서버의 설정 비밀번호 초기화가 필요합니다.")
        now = time.monotonic()
        address = request.client.host
        while self.failures and self.failures[0][0] <= now - 60:
            self.failures.popleft()
        if len(self.failures) >= 30 or sum(ip == address for _, ip in self.failures) >= 5:
            raise HTTPException(429, "로그인 시도가 많습니다. 1분 후 다시 시도하세요.", headers={"Retry-After": "60"})
        derived = _derive(password, bytes.fromhex(self.record["salt"]))
        if not hmac.compare_digest(derived, bytes.fromhex(self.record["digest"])):
            self.failures.append((now, address))
            raise HTTPException(403 if changing else 401, "비밀번호가 일치하지 않습니다.")

    def login(self, request, response, data):
        with self.lock:
            self._verify(request, data.password.get_secret_value())
            now = time.monotonic()
            options = self.cookie(request)
            self.sessions.pop(request.cookies.get(options["key"]), None)
            while self.sessions:
                oldest = next(iter(self.sessions))
                if len(self.sessions) < MAX_SESSIONS and self.sessions[oldest][1] > now:
                    break
                del self.sessions[oldest]
            token = secrets.token_urlsafe(32)
            self.sessions[token] = (str(request.base_url), now + SESSION_SECONDS)
            response.set_cookie(**options, value=token, httponly=True, samesite="strict", max_age=SESSION_SECONDS)
            return {"authenticated": True}

    @contextmanager
    def session(self, request):
        # Serialize password changes/logout and writes so a revoked session cannot commit later.
        with self.lock:
            if not self.record:
                raise HTTPException(503, "서버의 설정 비밀번호 초기화가 필요합니다.")
            token = request.cookies.get(self.cookie(request)["key"])
            origin, expiry = self.sessions.get(token, (None, 0))
            seconds = int(expiry - time.monotonic())
            if seconds < 1 or origin != str(request.base_url):
                raise HTTPException(401, "설정 비밀번호로 로그인하세요.")
            yield {"initial": self.record["initial"], "expires_in": seconds}

    def logout(self, request, response):
        with self.lock:
            options = self.cookie(request)
            self.sessions.pop(request.cookies.get(options["key"]), None)
            response.delete_cookie(**options, httponly=True, samesite="strict")
            return {"authenticated": False}

    def change(self, request, response, data):
        with self.session(request):
            new = data.new_password.get_secret_value()
            old = data.password.get_secret_value()
            if new != data.confirmation.get_secret_value() or not new.strip() or new == old:
                raise HTTPException(422, "현재와 다른 새 비밀번호를 두 칸에 동일하게 입력하세요.")
            self._verify(request, old, changing=True)
            self.record = _save(self.path, new, self.record["origin"], initial=False)
            self.sessions.clear()
            self.failures.clear()
            return self.logout(request, response)
