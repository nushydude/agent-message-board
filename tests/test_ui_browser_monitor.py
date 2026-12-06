"""Actual-browser UI tests; /api/monitor is a FIXTURE, not the service API.
Run: uv run --with playwright pytest tests/test_ui_browser_monitor.py -q
Uses installed Microsoft Edge; never downloads a browser or touches real board data.
"""
import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
STATIC = Path(__file__).resolve().parents[1] / "src/agent_board/static"
SNAPSHOT = {
    "projects": [{"slug": "fixture-project", "name": "Fixture project", "default_agent": "reviewer"}],
    "sessions": [{"project": "fixture-project", "actor": "reviewer", "provider": "hermes",
                  "label": "Review desk", "native_session_id": "NATIVE-SECRET",
                  "resumability": "unverified", "registered_at": "2026-12-05T10:00:00Z"}],
    "threads": [{"id": "thread-one", "project": "fixture-project", "assigned_agent": "reviewer",
                 "messages": [{"id": "m1", "sender": "owner", "recipient": "reviewer",
                               "body": "<img src=x onerror=alert(1)> Check the release",
                               "created_at": "2026-12-05T10:00:00Z", "status": "acknowledged",
                               "acknowledged_at": "2026-12-05T10:01:00Z", "reply_to": None},
                              {"id": "m2", "sender": "reviewer", "recipient": "owner",
                               "body": "Release checked. Fixture response.",
                               "created_at": "2026-12-05T10:02:00Z", "status": "queued",
                               "reply_to": "m1"}]}],
}


@pytest.fixture
def monitor_server():
    requests = []
    state = {"status": 200}

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(STATIC), **kwargs)

        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append((self.command, self.path, self.headers.get("Authorization")))
            if self.path == "/browser/monitor":
                self.send_response(401)
                self.end_headers()
            elif self.path == "/api/monitor":
                self.send_response(state["status"])
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(state.get("payload", SNAPSHOT)).encode())
            else:
                super().do_GET()

        def do_POST(self):
            requests.append((self.command, self.path, self.headers.get("Authorization")))
            assert self.path == "/browser/logout"
            assert self.headers.get("X-Board-CSRF") == "1"
            assert self.headers.get("Origin") == f"http://127.0.0.1:{self.server.server_port}"
            assert self.rfile.read(int(self.headers["Content-Length"])) == b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{server.server_port}", requests, state
    server.shutdown()
    server.server_close()
    worker.join()


@pytest.fixture
def browser():
    with playwright.sync_playwright() as engine:
        instance = engine.chromium.launch(channel="msedge", headless=True)
        yield instance
        instance.close()


def test_monitor_reads_snapshot_keyboard_mobile(browser, monitor_server):
    origin, requests, _ = monitor_server
    page = browser.new_page(viewport={"width": 1440, "height": 950})
    page.goto(origin)
    page.get_by_label("Owner access token").fill("fixture-token")
    page.get_by_label("Owner access token").press("Enter")
    page.get_by_role("button", name="Fixture project").wait_for()
    page.get_by_role("button", name="Fixture project").focus()
    page.keyboard.press("Enter")
    page.get_by_role("button", name="<img src=x onerror=alert(1)> Check the release", exact=False).click()
    assert page.get_by_text("Release checked. Fixture response.", exact=True).is_visible()
    assert page.get_by_text("Review desk", exact=True).is_visible()
    assert page.get_by_text("Replied", exact=True).is_visible()
    assert page.get_by_text("Acknowledged", exact=True).is_visible()
    assert "NATIVE-SECRET" not in page.locator("body").inner_text()
    assert page.locator("img").count() == 0
    assert page.get_by_label("Owner access token").input_value() == ""
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0
    page.screenshot(path=str(STATIC.parent.parent.parent / "tests/test_ui_browser_monitor_desktop.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.get_by_text("Release checked. Fixture response.", exact=True).is_visible()
    page.screenshot(path=str(STATIC.parent.parent.parent / "tests/test_ui_browser_monitor_mobile.png"), full_page=True)
    assert all(url.startswith("/") and (method == "GET" or (
        method == "POST" and url == "/browser/logout"
    )) for method, url, _ in requests)
    assert ("GET", "/api/monitor", "Bearer fixture-token") in requests
    page.get_by_role("button", name="Disconnect", exact=True).click()
    assert "Fixture response" not in page.locator("body").inner_text()
    page.close()


def test_monitor_missing_endpoint_and_auth_revocation(browser, monitor_server):
    origin, requests, state = monitor_server
    state["status"] = 404
    page = browser.new_page()
    page.goto(origin)
    assert not any(url == "/api/monitor" for _, url, _ in requests)
    page.get_by_label("Owner access token").fill("fixture-token")
    page.get_by_label("Owner access token").press("Enter")
    page.get_by_text("Monitor endpoint is not available.", exact=False).wait_for()
    assert page.get_by_role("button", name="Refresh", exact=True).is_enabled()
    state["status"] = 200
    page.get_by_role("button", name="Refresh", exact=True).click()
    page.get_by_role("button", name="Fixture project").wait_for()
    state["status"] = 503
    page.get_by_role("button", name="Refresh", exact=True).click()
    page.get_by_text("Showing the previous snapshot.", exact=False).wait_for()
    assert page.get_by_text("Stale snapshot", exact=True).is_visible()
    state["status"] = 401
    page.get_by_role("button", name="Refresh", exact=True).click()
    page.get_by_text("Access denied.", exact=False).wait_for()
    assert page.get_by_role("button", name="Fixture project").count() == 0
    assert page.get_by_role("button", name="Refresh", exact=True).is_disabled()
    assert page.get_by_label("Owner access token").input_value() == ""
    page.close()


def test_monitor_empty_filter_reload_and_network_boundary(browser, monitor_server):
    origin, _, state = monitor_server
    page = browser.new_page(viewport={"width": 320, "height": 700})
    network = []
    errors = []
    page.on("request", lambda request: network.append((request.method, request.url)))
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(origin)
    page.get_by_label("Owner access token").fill("fixture-token")
    page.get_by_label("Owner access token").press("Enter")
    page.get_by_role("button", name="Fixture project").wait_for()
    page.get_by_label("Filter conversations").fill("not-in-any-message")
    assert page.get_by_text("No matching threads.", exact=True).is_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    state["payload"] = {"projects": [], "threads": [], "sessions": []}
    page.get_by_role("button", name="Refresh", exact=True).click()
    page.get_by_text("No accessible projects.", exact=True).wait_for()
    state["payload"] = {"wrong": "schema"}
    page.get_by_role("button", name="Refresh", exact=True).click()
    page.get_by_text("unsupported format.", exact=False).wait_for()
    before = len([url for _, url in network if url.endswith("/api/monitor")])
    page.reload()
    assert page.get_by_label("Owner access token").input_value() == ""
    assert len([url for _, url in network if url.endswith("/api/monitor")]) == before
    assert all(url.startswith(origin + "/") and (method == "GET" or (
        method == "POST" and url == origin + "/browser/logout"
    )) for method, url in network)
    assert errors == []
    page.close()
