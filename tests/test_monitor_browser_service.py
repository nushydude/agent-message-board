"""Installed Edge against the actual service and isolated real SQLite database."""

import pytest
from test_board import config, make_board, post
from test_monitor import running, seed

playwright = pytest.importorskip("playwright.sync_api")


@pytest.mark.parametrize("path", ["/", "/monitor/"])
def test_actual_monitor_service_browser(tmp_path, monkeypatch, path):
    board = make_board(tmp_path)
    first = seed(board)
    with board.connect() as db:
        before = list(db.iterdump())
    with running(board) as origin, playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 950})
        requests, errors = [], []
        page.on("request", lambda request: requests.append((request.method, request.url)))
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + path)
        page.get_by_label("Owner access token").fill(config()["actors"]["codex"]["token"])
        page.get_by_label("Owner access token").press("Enter")
        page.get_by_text("Access denied.", exact=False).wait_for()
        page.get_by_label("Owner access token").fill(config()["actors"]["owner"]["token"])
        page.get_by_label("Owner access token").press("Enter")
        page.get_by_role("button", name="Pilot", exact=True).wait_for()
        page.get_by_role("button", name="<img src=x onerror=alert(1)>", exact=False).click()
        assert page.get_by_text("Real integration reply", exact=True).is_visible()
        assert page.get_by_text("Acknowledged", exact=True).is_visible()
        assert page.get_by_text("Replied", exact=True).is_visible()
        assert page.get_by_text("Queued · not acknowledged", exact=True).is_visible()
        assert page.get_by_text("Integration desk", exact=True).is_visible()
        assert "NATIVE-SECRET" not in page.locator("body").inner_text()
        assert page.locator("img").count() == 0
        assert page.get_by_label("Owner access token").input_value() == ""
        assert page.evaluate("localStorage.length + sessionStorage.length") == 0
        for width in (390, 320):
            page.set_viewport_size({"width": width, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        with board.connect() as db:
            assert list(db.iterdump()) == before
        # Actual new service message is visible only after a manual GET refresh.
        post(
            board,
            thread_id=first["thread_id"],
            body="Manual refresh update",
            idempotency_key="manual-refresh",
        )
        assert page.get_by_text("Manual refresh update", exact=True).count() == 0
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Manual refresh update", exact=True).wait_for()
        snapshot_method = board.monitor_snapshot

        def unavailable(_):
            raise RuntimeError("SECRET INTERNAL DETAIL")

        monkeypatch.setattr(board, "monitor_snapshot", unavailable)
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Stale snapshot", exact=True).wait_for()
        assert page.get_by_text("Manual refresh update", exact=True).is_visible()
        assert "SECRET INTERNAL DETAIL" not in page.locator("body").inner_text()
        monkeypatch.setattr(board, "monitor_snapshot", snapshot_method)
        board.config["actors"]["owner"]["token"] = "revoked-for-isolated-test-only"
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Access denied.", exact=False).wait_for()
        assert page.get_by_text("Manual refresh update", exact=True).count() == 0
        assert page.get_by_role("button", name="Refresh", exact=True).is_disabled()
        assert all(url.startswith(origin + "/") and (
            method == "GET" or (method == "POST" and url == origin + "/browser/logout")
        ) for method, url in requests)
        assert errors == []
        browser.close()


@pytest.mark.parametrize("path", ["/", "/monitor/"])
def test_keep_signed_in_actual_edge(tmp_path, monkeypatch, path):
    import agent_board.browser_sessions as sessions

    board = make_board(tmp_path)
    seed(board)
    with running(board) as origin, playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(channel="msedge", headless=True)
        context = browser.new_context()
        page = context.new_page()
        authorizations = []
        context.on("request", lambda request: authorizations.append(
            (request.url, request.headers.get("authorization"))))
        page.goto(origin + path)
        keep = page.get_by_label("Keep me signed in")
        assert not keep.is_checked()
        keep.check()
        page.get_by_label("Owner access token").fill(config()["actors"]["owner"]["token"])
        page.get_by_role("button", name="Connect", exact=True).click()
        page.get_by_role("button", name="Pilot", exact=True).wait_for()
        cookies = context.cookies()
        assert page.get_by_label("Owner access token").input_value() == ""
        assert len(cookies) == 1 and cookies[0]["httpOnly"]
        assert cookies[0]["sameSite"] == "Strict" and not cookies[0]["secure"]
        assert page.evaluate("document.cookie") == ""
        assert page.evaluate("localStorage.length + sessionStorage.length") == 0
        page.reload()
        page.get_by_role("button", name="Pilot", exact=True).wait_for()
        page.close()
        page = context.new_page()
        page.goto(origin + path)
        page.get_by_role("button", name="Pilot", exact=True).wait_for()
        # A same-origin simple request still cannot sign out without our CSRF header.
        assert [url for url, authorization in authorizations if authorization] == [
            origin + "/browser/session"]
        assert page.evaluate("""async () => (await fetch('/browser/logout', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
        })).status""") == 403
        page.get_by_role("button", name="Disconnect", exact=True).click()
        page.get_by_text("Disconnected. Token", exact=False).wait_for()
        assert context.cookies() == []
        # Replaying the revoked opaque handle must fail.
        assert context.request.get(origin + "/browser/monitor", headers={
            "Cookie": cookies[0]["name"] + "=" + cookies[0]["value"], "X-Board-CSRF": "1"
        }).status == 401
        page.reload()
        page.get_by_label("Owner access token").fill(config()["actors"]["owner"]["token"])
        # Opt out preserves memory-only flow and does not reissue a cookie.
        page.get_by_role("button", name="Connect", exact=True).click()
        page.get_by_role("button", name="Pilot", exact=True).wait_for()
        assert context.cookies() == []
        page.reload()
        assert page.get_by_role("button", name="Pilot", exact=True).count() == 0
        page.get_by_label("Keep me signed in").check()
        page.get_by_label("Owner access token").fill(config()["actors"]["owner"]["token"])
        page.get_by_role("button", name="Connect", exact=True).click()
        page.get_by_role("button", name="Pilot", exact=True).wait_for()
        # Expire using the server clock, not a browser-cookie deletion.
        clock = sessions.time.monotonic
        with monkeypatch.context() as patch:
            patch.setattr(sessions.time, "monotonic", lambda: clock() + sessions.LIFETIME + 1)
            page.reload()
            page.get_by_text("Access denied.", exact=False).wait_for()
            assert page.get_by_role("button", name="Pilot", exact=True).count() == 0
        page.get_by_label("Keep me signed in").check()
        page.get_by_label("Owner access token").fill(config()["actors"]["owner"]["token"])
        page.get_by_role("button", name="Connect", exact=True).click()
        page.get_by_role("button", name="Pilot", exact=True).wait_for()
        board.config["actors"]["owner"]["token"] = "rotated-isolated-only"
        page.reload()
        page.get_by_text("Access denied.", exact=False).wait_for()
        assert page.get_by_role("button", name="Pilot", exact=True).count() == 0
        browser.close()


@pytest.mark.parametrize("path", ["/", "/monitor/"])
@pytest.mark.parametrize("failure", ["timeout", "server", "json", "schema"])
@pytest.mark.parametrize("memory_login", [False, True])
@pytest.mark.parametrize("retry_logout", [False, True])
def test_uncertain_resume_revokes_actual_session(tmp_path, path, failure, memory_login, retry_logout):
    board = make_board(tmp_path)
    seed(board)
    with running(board) as origin, playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(channel="msedge", headless=True)
        context = browser.new_context()
        assert context.request.post(origin + "/browser/session", headers={
            "Origin": origin, "Content-Type": "application/json", "X-Board-CSRF": "1",
            "Authorization": "Bearer " + config()["actors"]["owner"]["token"],
        }, data="{}").ok
        cookie = context.cookies()[0]

        def replay_status():
            # Use an independent client: this read must not repair the browser cookie.
            client = engine.request.new_context()
            try:
                return client.get(origin + "/browser/monitor", headers={
                    "Cookie": cookie["name"] + "=" + cookie["value"],
                    "X-Board-CSRF": "1",
                }).status
            finally:
                client.dispose()

        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        # Exercise the real AbortController deadline without a 15-second test wait.
        page.add_init_script("""const schedule = window.setTimeout.bind(window);
            window.setTimeout = (fn, ms, ...args) => schedule(fn, ms === 15000 ? 300 : ms, ...args);
        """)

        def fail_resume(route):
            if failure == "timeout":
                return  # Leave the fetch pending until its real deadline aborts it.
            route.fulfill(status=503 if failure == "server" else 200,
                          content_type="application/json",
                          body="not json" if failure == "json" else '{}')

        page.route("**/browser/monitor", fail_resume)
        page.goto(origin + path)
        page.wait_for_function("() => document.querySelector('#connect').disabled === false")
        # Wait for the failed resume, not merely the initial disconnected shell.
        page.wait_for_function("() => document.querySelector('#notice').className === 'error'")
        assert page.get_by_role("button", name="Disconnect", exact=True).is_enabled()
        assert replay_status() == 200
        page.unroute("**/browser/monitor", fail_resume)

        # A failed revocation must expose failure, retain no snapshot and allow retry.
        if retry_logout:
            page.route("**/browser/logout", lambda route: route.fulfill(status=503, body="{}"), times=1)
        if memory_login:
            page.get_by_label("Owner access token").fill(config()["actors"]["owner"]["token"])
            page.get_by_role("button", name="Connect", exact=True).click()
        else:
            page.get_by_role("button", name="Disconnect", exact=True).click()
        if retry_logout:
            page.get_by_text("session sign-out failed", exact=False).wait_for()
            assert page.get_by_role("button", name="Pilot", exact=True).count() == 0
            assert page.get_by_label("Owner access token").input_value() == ""
            assert replay_status() == 200
            page.get_by_role("button", name="Disconnect", exact=True).click()
        if memory_login and not retry_logout:
            page.get_by_role("button", name="Pilot", exact=True).wait_for()
        else:
            page.get_by_text("Disconnected. Token", exact=False).wait_for()
        assert replay_status() == 401
        assert context.cookies() == []

        if memory_login:
            if retry_logout:
                page.get_by_label("Owner access token").fill(config()["actors"]["owner"]["token"])
                page.get_by_role("button", name="Connect", exact=True).click()
                page.get_by_role("button", name="Pilot", exact=True).wait_for()
            assert context.cookies() == []
            page.get_by_role("button", name="Disconnect", exact=True).click()
            page.get_by_text("Disconnected. Token", exact=False).wait_for()
        page.reload()
        page.get_by_text("Access denied.", exact=False).wait_for()
        assert page.get_by_role("button", name="Pilot", exact=True).count() == 0
        assert errors == []
        browser.close()
