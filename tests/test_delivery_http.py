"""Real loopback owner API, fake adapter, isolated store; no external clients."""
import sqlite3
import threading

import httpx
from test_board import config, make_board, post
from test_delivery import enqueue, setup_binding


def test_owner_http_delivery_and_agent_authority_boundaries(tmp_path):
    from agent_board.delivery import DeliveryWorker
    from agent_board.http import make_server

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex")
    received = threading.Event()
    class Adapter:
        def dispatch(self, target, msg, delivered):
            assert target["native_session_id"] == "synthetic-exact-ID"
            assert msg["id"] == message["id"]
            delivered()
            received.set()
            return {"summary": "Reviewed synthetic request", "owner_follow_up": "Read summary", "new_job": None}
    worker = DeliveryWorker(board.deliveries, Adapter())
    server = make_server(board, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/tools/"
    args = {"project": "pilot", "actor": "codex", "provider": "antigravity",
            "binding_id": binding["id"], "message_id": message["id"]}
    try:
        with httpx.Client(trust_env=False, timeout=5) as client:
            owner = {"Authorization": "Bearer " + config()["actors"]["owner"]["token"]}
            agent = {"Authorization": "Bearer " + config()["actors"]["codex"]["token"]}
            assert client.post(url + "enqueue_delivery", json=args, headers=agent).status_code == 403
            assert client.post(url + "enqueue_delivery", json=args | {"command": "echo escalation"}, headers=owner).status_code == 400
            assert client.post(url + "enqueue_delivery", json=args, headers=owner | {"Origin": "https://evil.invalid"}).status_code == 403
            response = client.post(url + "enqueue_delivery", json=args, headers=owner)
            assert response.status_code == 200
            assert received.wait(5)
            worker.stop(drain=True)
            result = client.post(url + "list_deliveries", json={"project": "pilot"}, headers=owner).json()["result"]
            assert len(result) == 1 and result[0]["state"] == "completed"
            assert "synthetic-exact-ID" not in str(result)
            assert "workspace" not in str(result)
    finally:
        worker.stop()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_additive_migration_backup_restore_preserves_outbox_and_audit(tmp_path):
    from agent_board.delivery import DeliveryWorker
    from agent_board.store import Board

    board = make_board(tmp_path)
    original = post(board, recipient="codex")
    # Recreate a pre-feature database by removing ONLY the new empty tables.
    with board.connect() as db:
        for table in ("delivery_completions", "delivery_events", "deliveries", "delivery_bindings"):
            db.execute(f"DROP TABLE {table}")
    board = Board(board.path, config())
    binding = setup_binding(board, tmp_path)
    enqueue(board, binding, original)
    worker = DeliveryWorker(board.deliveries)
    worker.start()
    worker.stop(drain=True)
    with board.connect() as db, sqlite3.connect(tmp_path / "restored.db") as backup:
        db.backup(backup)
    restored = Board(tmp_path / "restored.db", config())
    assert restored.call("owner", "list_deliveries", {"project": "pilot"}) == board.call("owner", "list_deliveries", {"project": "pilot"})
    with restored.connect() as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert [r[0] for r in db.execute("SELECT state FROM delivery_events ORDER BY id")] == ["queued", "dispatching", "failed"]
    assert restored.call("codex", "read_thread", {"thread_id": original["thread_id"]})["messages"][0]["id"] == original["id"]
