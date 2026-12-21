"""Optional login. With ACCESS_PASSWORD set in the environment, the API, the event stream and the recordings need a
session (cookie, from POST /api/login) or one of the API_TOKENS (Authorization: Bearer ...); the page itself, its
scripts and /health stay open so the login form can load. API_TOKENS alone protects the same paths for scripts, with
no sign-in from the browser. With neither set nothing changes."""
import hashlib
import hmac
import os
import secrets
import threading
import time

COOKIE = "drm_session"
SESSION_DAYS = 30
MAX_FAILURES = 5
FAILURE_WINDOW_S = 300


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).digest()


class Access:
    def __init__(self, password=None, tokens=None):
        self.password = password if password is not None else os.environ.get("ACCESS_PASSWORD", "")
        raw = tokens if tokens is not None else os.environ.get("API_TOKENS", "")
        self.tokens = [_digest(t.strip()) for t in raw.split(",") if t.strip()]
        self.sessions = {}                      # token digest -> expiry
        self.failures = {}                      # client address -> [failure times]
        self.lock = threading.Lock()

    @property
    def enabled(self):
        return bool(self.password or self.tokens)

    def login(self, password, client):
        """(session token or None, seconds to wait before trying again)."""
        now = time.time()
        with self.lock:
            recent = [t for t in self.failures.get(client, []) if now - t < FAILURE_WINDOW_S]
            if len(recent) >= MAX_FAILURES:
                return None, int(FAILURE_WINDOW_S - (now - recent[0])) + 1
            if self.password and hmac.compare_digest(_digest(str(password)), _digest(self.password)):
                self.failures.pop(client, None)
                token = secrets.token_urlsafe(32)
                self.sessions[_digest(token)] = now + SESSION_DAYS * 86400
                return token, 0
            self.failures[client] = recent + [now]
            return None, 0

    def logout(self, cookie_header):
        token = self._cookie(cookie_header)
        if token:
            with self.lock:
                self.sessions.pop(_digest(token), None)

    @staticmethod
    def _cookie(header):
        for part in (header or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and value:
                return value
        return None

    def allowed(self, cookie_header, auth_header):
        if not self.enabled:
            return True
        auth = (auth_header or "").strip()
        if auth.lower().startswith("bearer "):
            d = _digest(auth[7:].strip())
            if any(hmac.compare_digest(d, t) for t in self.tokens):
                return True
        token = self._cookie(cookie_header)
        if not token:
            return False
        now = time.time()
        with self.lock:
            expiry = self.sessions.get(_digest(token))
            if expiry is None:
                return False
            if expiry < now:
                del self.sessions[_digest(token)]
                return False
        return True


def needs_login(path):
    """Paths that need a session when login is on: the API (except login itself), the event stream, recordings,
    metrics. The page, its scripts, styles and icons, and /health stay open."""
    if path in ("/api/login", "/api/auth", "/health"):
        return False
    return path.startswith("/api/") or path == "/metrics" or path.lower().endswith((".mp3", ".wav"))
