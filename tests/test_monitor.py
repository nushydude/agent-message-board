"""Monitor integration against real SQLite and the loopback HTTP service."""

import json
import threading
from contextlib import contextmanager

import httpx
import pytest
from test_board import config, make_board, post

from agent_board.http import make_server
from agent_board.store import BoardError


@contextmanager
def running(board):
    server = make_server(board, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


def auth(actor="owner"):
    return {"Authorization": "Bearer " + config()["actors"][actor]["token"]}


def seed(board):
    first = post(board, body="<img src=x onerror=alert(1)> Real integration question")
    board.call("codex", "ack_message", {"message_id": first["id"]})
    post(
        board,
        "codex",
        thread_id=first["thread_id"],
        reply_to=first["id"],
        body="Real integration reply",
        idempotency_key="reply",
    )
    board.call(
        "codex",
        "register_session",
        {
            "project": "pilot",
            "provider": "hermes",
            "native_session_id": "NATIVE-SECRET",
            "label": "Integration desk",
        },
    )
    return first


def test_snapshot_owner_only_complete_ordered_allowlist_and_readonly(tmp_path):
    board = make_board(tmp_path)
    first = seed(board)
    for index in range(105):
        post(
            board,
            thread_id=first["thread_id"],
            body=f"Followup {index}",
            idempotency_key=f"followup-{index}",
        )
    with board.connect() as db:
        before = list(db.iterdump())
    snapshot = board.monitor_snapshot("owner")
    assert set(snapshot) == {"projects", "threads", "sessions"}
    assert [p["slug"] for p in snapshot["projects"]] == ["pilot", "private"]
    assert all(set(p) == {"slug", "name", "default_agent"} for p in snapshot["projects"])
    messages = snapshot["threads"][0]["messages"]
    assert len(messages) == 107
    assert messages[0]["status"] == "acknowledged"
    assert messages[1]["status"] == "queued"
    assert messages[1]["reply_to"] == first["id"]
    assert [m["body"] for m in messages[2:]] == [f"Followup {i}" for i in range(105)]
    assert all(
        set(m)
        == {
            "id",
            "sender",
            "recipient",
            "body",
            "created_at",
            "status",
            "acknowledged_at",
            "reply_to",
        }
        for m in messages
    )
    assert set(snapshot["sessions"][0]) == {
        "project",
        "actor",
        "provider",
        "label",
        "registered_at",
    }
    text = json.dumps(snapshot)
    for secret in (
        "NATIVE-SECRET",
        "runner_scope",
        "trust_scope",
        "request",
        "grants",
        "idempotency_key",
        config()["actors"]["owner"]["token"],
    ):
        assert secret not in text
    with board.connect() as db:
        assert list(db.iterdump()) == before
    for actor, status in (("codex", 403), ("unknown", 401)):
        with pytest.raises(BoardError) as error:
            board.monitor_snapshot(actor)
        assert error.value.status == status


def test_monitor_http_security_static_and_post_boundaries(tmp_path):
    board = make_board(tmp_path)
    seed(board)
    with running(board) as origin, httpx.Client(trust_env=False) as client:
        endpoint = origin + "/api/monitor"
        assert client.get(endpoint).status_code == 401
        assert client.get(endpoint, headers=auth("codex")).status_code == 403
        response = client.get(endpoint, headers=auth())
        assert response.status_code == 200
        assert response.json() == board.monitor_snapshot("owner")
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-type"].startswith("application/json")
        assert "access-control-allow-origin" not in response.headers
        for path, mime in (
            ("/", "text/html"),
            ("/monitor/", "text/html"),
            ("/monitor.css", "text/css"),
            ("/monitor.js", "text/javascript"),
            ("/monitor/monitor.js", "text/javascript"),
        ):
            response = client.get(origin + path)
            assert response.status_code == 200
            assert response.headers["content-type"].startswith(mime)
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["referrer-policy"] == "no-referrer"
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        for path in ("/api/monitor", "/", "/monitor.js"):
            for headers in (
                {**auth(), "Host": "evil.example"},
                {**auth(), "Origin": "https://evil.example"},
                {**auth(), "Origin": "null"},
                {**auth(), "Sec-Fetch-Site": "cross-site"},
            ):
                assert client.get(origin + path, headers=headers).status_code == 403
        assert client.get(endpoint, headers={**auth(), "Origin": origin}).status_code == 200
        for path in ("/../store.py", "/monitor/%2e%2e/store.py", "/monitor-contract.md"):
            assert client.get(origin + path).status_code == 404
        for headers in (auth(), auth("codex")):
            assert (
                client.post(origin + "/tools/list_projects", json={}, headers=headers).status_code
                == 200
            )
            assert (
                client.post(
                    origin + "/tools/list_projects", json={}, headers={**headers, "Origin": origin}
                ).status_code
                == 403
            )
        assert client.post(origin + "/tools/list_projects", json={}).status_code == 401
        assert client.get(origin + "/tools/list_projects", headers=auth()).status_code == 404


def test_snapshot_retains_one_sqlite_version_during_concurrent_commit(tmp_path, monkeypatch):
    """A WAL writer commits between directory and thread reads: never mix versions."""
    from contextlib import contextmanager

    board = make_board(tmp_path)
    first = post(board)
    with board.connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
    connect = board.connect
    committed = threading.Event()
    failures = []

    def writer():
        try:
            with connect() as db:
                db.execute("BEGIN IMMEDIATE")
                project = json.loads(
                    db.execute("SELECT data FROM projects WHERE slug='pilot'").fetchone()[0]
                )
                project["name"] = "New version"
                db.execute("UPDATE projects SET data=? WHERE slug='pilot'", (json.dumps(project),))
                db.execute("UPDATE messages SET body='New version' WHERE id=?", (first["id"],))
        except Exception as error:  # noqa: BLE001 - propagate worker failures to assertions
            failures.append(error)
        finally:
            committed.set()

    workers = []

    @contextmanager
    def interleaved_connect():
        with connect() as db:

            def interleave(sql):
                if "SELECT id,project,assigned_agent FROM threads" in sql:
                    worker = threading.Thread(target=writer)
                    workers.append(worker)
                    worker.start()
                    assert committed.wait(5)

            db.set_trace_callback(interleave)
            yield db

    monkeypatch.setattr(board, "connect", interleaved_connect)
    snapshot = board.monitor_snapshot("owner")
    for worker in workers:
        worker.join(5)
    assert committed.is_set() and not failures
    assert snapshot["projects"][0]["name"] == "Pilot"
    assert snapshot["threads"][0]["messages"][0]["body"] == "Question"
    monkeypatch.setattr(board, "connect", connect)
    assert board.monitor_snapshot("owner")["threads"][0]["messages"][0]["body"] == "New version"


def test_snapshot_scopes_all_collections_to_owner_grants(tmp_path):
    board = make_board(tmp_path)
    seed(board)
    with board.connect() as db:
        project = json.loads(
            db.execute("SELECT data FROM projects WHERE slug='pilot'").fetchone()[0]
        )
        del project["grants"]["owner"]
        db.execute("UPDATE projects SET data=? WHERE slug='pilot'", (json.dumps(project),))
    snapshot = board.monitor_snapshot("owner")
    assert [p["slug"] for p in snapshot["projects"]] == ["private"]
    assert snapshot["threads"] == [] and snapshot["sessions"] == []


def test_monitor_failure_is_generic_and_not_cached(tmp_path, monkeypatch):
    board = make_board(tmp_path)

    def unavailable(_):
        raise RuntimeError("PRIVATE database path and token")

    monkeypatch.setattr(board, "monitor_snapshot", unavailable)
    with running(board) as origin, httpx.Client(trust_env=False) as client:
        response = client.get(origin + "/api/monitor", headers=auth())
        assert response.status_code == 500
        assert response.json() == {"error": "internal error"}
        assert response.headers["cache-control"] == "no-store"


def test_snapshot_empty(tmp_path):
    board = make_board(tmp_path)
    snapshot = board.monitor_snapshot("owner")
    assert snapshot["threads"] == [] and snapshot["sessions"] == []
