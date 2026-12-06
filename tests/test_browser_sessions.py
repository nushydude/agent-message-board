"""Browser sessions use isolated credentials, never production configuration."""

import httpx
import pytest
from test_board import make_board
from test_monitor import auth, running, seed


def browser_headers(origin):
    return {"Origin": origin, "X-Board-CSRF": "1"}


def test_opt_in_session_resume_logout_and_api_isolation(tmp_path):
    board = make_board(tmp_path)
    seed(board)
    with running(board) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        headers = browser_headers(origin)
        login = client.post("/browser/session", headers={**headers, **auth()}, json={})
        assert login.status_code == 200
        cookie = login.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
        assert "Path=/browser" in cookie and "Max-Age=604800" in cookie
        assert "Secure" not in cookie  # production is HTTP loopback
        assert auth()["Authorization"][7:] not in cookie + login.text
        assert client.get("/browser/monitor", headers=headers).json() == board.monitor_snapshot("owner")
        # A stolen cookie is not a bearer credential, even if deliberately sent to MCP/API.
        raw_cookie = cookie.split(";", 1)[0]
        assert client.get("/api/monitor", headers={"Cookie": raw_cookie}).status_code == 403
        assert client.post("/tools/list_projects", headers={"Cookie": raw_cookie}, json={}).status_code == 403
        assert client.post("/tools/list_projects", headers=auth(), json={}).status_code == 200
        assert client.post("/tools/list_projects", headers={**auth(), "Origin": origin}, json={}).status_code == 403
        assert client.post("/browser/logout", headers=headers, json={}).status_code == 200
        assert not list(client.cookies)
        assert client.get("/browser/monitor", headers={**headers, "Cookie": raw_cookie}).status_code == 401


@pytest.mark.parametrize("change", ["expiry", "token", "owner", "deleted"])
def test_session_revalidation_clears_revoked_cookie(tmp_path, monkeypatch, change):
    import agent_board.browser_sessions as sessions

    board = make_board(tmp_path)
    with running(board) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        headers = browser_headers(origin)
        assert client.post("/browser/session", headers={**headers, **auth()}, json={}).status_code == 200
        if change == "expiry":
            now = sessions.time.monotonic()
            monkeypatch.setattr(sessions.time, "monotonic", lambda: now + sessions.LIFETIME)
        elif change == "token":
            board.config["actors"]["owner"]["token"] = "rotated-isolated-token"
        elif change == "owner":
            board.config["actors"]["owner"]["owner"] = False
        else:
            del board.config["actors"]["owner"]
        response = client.get("/browser/monitor", headers=headers)
        assert response.status_code == 401
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert not list(client.cookies)


def test_browser_csrf_and_owner_boundaries(tmp_path):
    board = make_board(tmp_path)
    with running(board) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        good = {**browser_headers(origin), **auth()}
        for path in ("/browser/session", "/browser/logout"):
            for headers in (
                {**auth(), "Origin": origin},
                {**auth(), "X-Board-CSRF": "1"},
                {**good, "Origin": "null"},
                {**good, "Origin": "http://evil.example"},
                {**good, "Host": "localhost"},
                {**good, "Sec-Fetch-Site": "cross-site"},
                {**good, "Sec-Fetch-Site": "same-site"},
            ):
                assert client.post(path, headers=headers, json={}).status_code == 403
        assert client.post("/browser/session", headers={**good, **auth("codex")}, json={}).status_code == 403
        assert client.post("/browser/session", headers=browser_headers(origin), json={}).status_code == 401
        assert client.post("/browser/session", headers=good, json={}).status_code == 200
        assert client.get("/browser/monitor").status_code == 403
        assert client.get("/browser/monitor", headers={**good, "Origin": "null"}).status_code == 403
        assert client.post("/browser/logout", headers=good, content="{}").status_code == 415
        assert client.get("/browser/monitor", headers=good).status_code == 200


def test_session_store_concurrency_expiry_and_restart(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agent_board.browser_sessions import COOKIE, LIFETIME, BrowserSessions, fingerprint
    from agent_board.store import BoardError

    board = make_board(tmp_path)
    sessions = BrowserSessions(board)
    with ThreadPoolExecutor(max_workers=8) as pool:
        digest = fingerprint(board.config["actors"]["owner"]["token"])
        handles = list(pool.map(lambda _: sessions.create("owner", None, digest), range(100)))
    assert len(set(handles)) == 100
    assert len(sessions.records) == 100
    assert all(handle.encode() not in repr(sessions.records).encode() for handle in handles)
    cookie = COOKIE + "=" + handles[0]
    assert sessions.actor(cookie) == "owner"
    with pytest.raises(BoardError, match="unauthorized"):
        BrowserSessions(board).actor(cookie)  # Service restart has no persisted sessions.
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda h: sessions.revoke(COOKIE + "=" + h), handles))
    assert sessions.records == {}
    assert LIFETIME == 604800


def test_login_throttle(tmp_path):
    board = make_board(tmp_path)
    with running(board) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        for _ in range(10):
            assert client.post("/browser/session", headers=browser_headers(origin), json={}).status_code == 401
        assert client.post("/browser/session", headers=browser_headers(origin), json={}).status_code == 429


def test_rotation_during_login_cannot_upgrade_old_bearer(tmp_path, monkeypatch):
    board = make_board(tmp_path)
    snapshot = board.monitor_snapshot

    def rotate(actor):
        result = snapshot(actor)
        board.config["actors"]["owner"]["token"] = "new-isolated-token"
        return result

    monkeypatch.setattr(board, "monitor_snapshot", rotate)
    with running(board) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
        response = client.post("/browser/session", headers={**browser_headers(origin), **auth()}, json={})
        assert response.status_code == 401
        assert not client.cookies
