"""Ephemeral, monitor-only sessions. Service restart signs every browser out."""

import hashlib
import secrets
import threading
import time
from http.cookies import CookieError, SimpleCookie

from .store import BoardError

COOKIE = "board_monitor_session"
LIFETIME = 7 * 24 * 60 * 60


def fingerprint(token):
    return hashlib.sha256(token.encode()).digest()


class BrowserSessions:
    def __init__(self, board):
        self.board = board
        self.lock = threading.Lock()
        self.records = {}
        self.attempts = []

    def key(self, cookie):
        try:
            parsed = SimpleCookie(cookie or "")
            value = parsed.get(COOKIE)
            return fingerprint(value.value) if value else None
        except CookieError:
            return None

    def revoke(self, cookie):
        with self.lock:
            self.records.pop(self.key(cookie), None)

    def throttle(self):
        with self.lock:
            now = time.monotonic()
            self.attempts = [t for t in self.attempts if t > now - 60]
            if len(self.attempts) >= 10:
                raise BoardError("too many login attempts; retry in one minute", 429)
            self.attempts.append(now)

    def create(self, actor, cookie, authenticated_digest):
        with self.lock:
            identity = self.board.config["actors"].get(actor)
            if (not identity or not identity.get("owner")
                    or not secrets.compare_digest(authenticated_digest, fingerprint(identity["token"]))):
                raise BoardError("unauthorized", 401)
            self.records.pop(self.key(cookie), None)
            now = time.monotonic()
            self.records = {k: v for k, v in self.records.items() if v[2] > now}
            # Bounded RAM even when many isolated browser contexts log in.
            while len(self.records) >= 128:
                self.records.pop(next(iter(self.records)))
            value = secrets.token_urlsafe(32)
            self.records[fingerprint(value)] = (
                actor, authenticated_digest, now + LIFETIME
            )
            return value

    def actor(self, cookie):
        with self.lock:
            key = self.key(cookie)
            record = self.records.get(key)
            if record:
                actor, digest, expires = record
                identity = self.board.config["actors"].get(actor)
                if (expires > time.monotonic() and identity and identity.get("owner")
                        and secrets.compare_digest(digest, fingerprint(identity["token"]))):
                    return actor
                self.records.pop(key, None)
            raise BoardError("unauthorized", 401)


def session_cookie(value=""):
    # Secure intentionally omitted: supported service transport is HTTP 127.0.0.1.
    age = LIFETIME if value else 0
    return f"{COOKIE}={value}; Path=/browser; HttpOnly; SameSite=Strict; Max-Age={age}"
