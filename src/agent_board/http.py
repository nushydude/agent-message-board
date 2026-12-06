"""Loopback API: authenticated tools and owner monitor, public inert UI assets."""

import hmac
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from .browser_sessions import BrowserSessions, fingerprint, session_cookie
from .store import BoardError

MAX_BODY = 131072


class BoardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = False

    def __init__(self, server_address, RequestHandlerClass):
        self._sse_stop = threading.Event()
        self._board = None
        super().__init__(server_address, RequestHandlerClass)

    def shutdown(self):
        self._sse_stop.set()
        if self._board is not None:
            self._board.bump_revision()
        super().shutdown()

    def server_close(self):
        self._sse_stop.set()
        if self._board is not None:
            self._board.bump_revision()
        super().server_close()

    def server_bind(self):
        # Windows SO_REUSEADDR can permit a second listener on the same port.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def bind_server(host="127.0.0.1", port=8765):
    """Reserve the listener before opening or changing durable board state."""
    if host != "127.0.0.1":
        raise ValueError("only IPv4 loopback 127.0.0.1 is supported")
    # Non-daemon handlers are joined by server_close before ownership ends.
    server = BoardHTTPServer((host, port), None)
    return server


def make_server(board, host="127.0.0.1", port=8765, *, bound_server=None):
    if host != "127.0.0.1":
        raise ValueError("only IPv4 loopback 127.0.0.1 is supported")
    sessions = BrowserSessions(board)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_):
            pass  # No message text, URLs or bearer tokens in access logs.

        def send_json(self, status, payload, cookie=None):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body)

        def bearer_actor(self):
            authorization = self.headers.get("Authorization", "")
            actor = None
            for name, identity in board.config["actors"].items():
                if hmac.compare_digest(
                    authorization.encode(), ("Bearer " + identity["token"]).encode()
                ):
                    actor = name
            if actor is None:
                raise BoardError("unauthorized", 401)
            return actor

        def browser_check(self, mutation=False):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if self.headers.get_all("Host") != [origin[7:]]:
                raise BoardError("invalid host", 403)
            origins = self.headers.get_all("Origin")
            if origins != [origin] and (mutation or origins is not None):
                raise BoardError("invalid origin", 403)
            if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
                raise BoardError("cross-site access denied", 403)
            # Non-simple header is a CSRF control in addition to exact Origin.
            # No preflight/CORS support is provided.
            if self.headers.get_all("X-Board-CSRF") != ["1"]:
                raise BoardError("CSRF header required", 403)

        def do_GET(self):
            try:
                origin = f"http://127.0.0.1:{self.server.server_port}"
                if self.headers.get("Host") != origin[7:]:
                    raise BoardError("invalid host", 403)
                if self.headers.get("Origin") not in (None, origin):
                    raise BoardError("invalid origin", 403)
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    raise BoardError("cross-site access denied", 403)
                if self.path == "/browser/monitor":
                    self.browser_check()
                    try:
                        actor = sessions.actor(self.headers.get("Cookie"))
                    except BoardError as error:
                        self.send_json(error.status, {"error": str(error)}, session_cookie())
                        return
                    self.send_json(200, board.monitor_snapshot(actor))
                    return
                if self.path == "/browser/extras":
                    self.browser_check()
                    try:
                        actor = sessions.actor(self.headers.get("Cookie"))
                    except BoardError as error:
                        self.send_json(error.status, {"error": str(error)}, session_cookie())
                        return
                    self.send_json(200, board.monitor_extras(actor))
                    return
                if self.path == "/browser/events":
                    if self.headers.get_all("Host") != [origin[7:]]:
                        raise BoardError("invalid host", 403)
                    origins = self.headers.get_all("Origin")
                    if origins is not None and origins != [origin]:
                        raise BoardError("invalid origin", 403)
                    if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
                        raise BoardError("cross-site access denied", 403)
                    cookie_header = self.headers.get("Cookie")
                    try:
                        sessions.actor(cookie_header)
                    except BoardError as error:
                        self.send_json(error.status, {"error": str(error)}, session_cookie())
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    last_rev = board.revision
                    self.wfile.write(f"event: board\ndata: {json.dumps({'revision': last_rev})}\n\n".encode())
                    self.wfile.flush()
                    last_ping = time.monotonic()
                    while not self.server._sse_stop.is_set():
                        current = board.wait_revision(last_rev, timeout=1.0)
                        if self.server._sse_stop.is_set():
                            break
                        try:
                            sessions.actor(cookie_header)
                        except BoardError:
                            break
                        if current != last_rev:
                            last_rev = current
                            self.wfile.write(
                                f"event: board\ndata: {json.dumps({'revision': last_rev})}\n\n".encode()
                            )
                            self.wfile.flush()
                            last_ping = time.monotonic()
                        elif time.monotonic() - last_ping >= 15.0:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            last_ping = time.monotonic()
                    return
                if self.path == "/api/monitor":
                    if self.headers.get("Cookie"):
                        raise BoardError("cookies are not supported by this API", 403)
                    actor = self.bearer_actor()
                    self.send_json(200, board.monitor_snapshot(actor))
                    return
                if self.path == "/api/monitor/extras":
                    if self.headers.get("Cookie"):
                        raise BoardError("cookies are not supported by this API", 403)
                    actor = self.bearer_actor()
                    self.send_json(200, board.monitor_extras(actor))
                    return
                # Only the inert login shell and bundled assets are public. No directory
                # serving, URL decoding, config files, or arbitrary package resources.
                assets = {
                    "/": ("index.html", "text/html"),
                    "/monitor/": ("index.html", "text/html"),
                    "/monitor.css": ("monitor.css", "text/css"),
                    "/monitor.js": ("monitor.js", "text/javascript"),
                    "/monitor/monitor.css": ("monitor.css", "text/css"),
                    "/monitor/monitor.js": ("monitor.js", "text/javascript"),
                    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
                    "/monitor/favicon.svg": ("favicon.svg", "image/svg+xml"),
                }
                if self.path not in assets:
                    raise BoardError("not found", 404)
                asset, mime = assets[self.path]
                body = files("agent_board").joinpath("static", asset).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", mime + "; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    (
                        "default-src 'none'; script-src 'self'; style-src 'self'; "
                        "connect-src 'self'; img-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                        "form-action 'none'; object-src 'none'"
                    ),
                )
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except BoardError as error:
                self.send_json(error.status, {"error": str(error)})
            except TimeoutError, ConnectionError:
                self.close_connection = True
            except Exception:  # noqa: BLE001 - never expose config or exception details
                logging.getLogger(__name__).error("monitor request failed (details suppressed)")
                self.send_json(500, {"error": "internal error"})

        def do_POST(self):
            try:
                if self.path in ("/browser/session", "/browser/logout"):
                    self.browser_check(mutation=True)
                    if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                        raise BoardError("application/json required", 415)
                    if self.headers.get("Transfer-Encoding"):
                        raise BoardError("transfer encoding is not supported")
                    if self.headers.get_all("Content-Length") != ["2"]:
                        raise BoardError("empty JSON object required", 400)
                    if self.rfile.read(2) != b"{}":
                        raise BoardError("empty JSON object required", 400)
                    cookie = self.headers.get("Cookie")
                    if self.path == "/browser/logout":
                        sessions.revoke(cookie)
                        self.send_json(200, {"signed_out": True}, session_cookie())
                    else:
                        sessions.throttle()
                        actor = self.bearer_actor()
                        board.monitor_snapshot(actor)  # Verify current owner authorization.
                        digest = fingerprint(self.headers.get("Authorization")[7:])
                        value = sessions.create(actor, cookie, digest)
                        self.send_json(200, {"signed_in": True}, session_cookie(value))
                    return
                if self.headers.get("Origin") is not None:
                    raise BoardError("browser origins are not supported", 403)
                if self.headers.get("Cookie"):
                    raise BoardError("cookies are not supported by this API", 403)
                if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                    raise BoardError("invalid host", 403)
                actor = self.bearer_actor()
                if not self.path.startswith("/tools/") or self.path.count("/") != 2:
                    raise BoardError("not found", 404)
                if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                    raise BoardError("application/json required", 415)
                if self.headers.get("Transfer-Encoding"):
                    raise BoardError("transfer encoding is not supported")
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    raise BoardError("invalid content length") from None
                if not 0 < size <= MAX_BODY:
                    raise BoardError("invalid body size", 413)
                args = json.loads(self.rfile.read(size))
                self.send_json(200, {"result": board.call(actor, self.path[7:], args)})
            except BoardError as error:
                self.send_json(error.status, {"error": str(error)})
            except ValueError, UnicodeError:
                self.send_json(400, {"error": "invalid JSON"})
            except TimeoutError, ConnectionError:
                self.close_connection = True
            except Exception:  # noqa: BLE001 - do not expose tracebacks or secrets to clients
                logging.getLogger(__name__).error("board request failed (details suppressed)")
                self.send_json(500, {"error": "internal error"})

    server = bound_server if bound_server is not None else bind_server(host, port)
    server._board = board
    server.RequestHandlerClass = Handler
    server.browser_sessions = sessions
    return server
