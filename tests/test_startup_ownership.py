"""AUD-001 regressions: disposable databases/configs, no native dispatch."""
import json
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
from test_board import config, make_board, post
from test_delivery import enqueue, setup_binding

from agent_board import cli
from agent_board.delivery import DeliveryWorker
from agent_board.http import make_server
from agent_board.ownership import DatabaseOwnership
from agent_board.store import Board


def run_cli(monkeypatch, tmp_path, db_path, port, replacement=None):
    path = tmp_path / "replacement.json"
    changed = replacement if replacement is not None else config()
    path.write_text(json.dumps(changed), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["agent-board", "serve", "--config", str(path),
                                   "--db", str(db_path), "--port", str(port)])
    cli.main()


def snapshot(board):
    with board.connect() as db:
        return list(db.iterdump())


def seeded_board(tmp_path):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex")
    job = enqueue(board, binding, message)
    with board.connect() as db:
        board.deliveries.event(db, job["id"], "delivered", None)
    return board


def replacement_config():
    changed = config()
    changed["projects"][0]["default_agent"] = "hermes"
    del changed["projects"][0]["grants"]["codex"]
    return changed


@pytest.mark.parametrize("existing", [True, False])
def test_occupied_port_leaves_database_untouched(tmp_path, monkeypatch, existing):
    board = seeded_board(tmp_path) if existing else None
    db_path = board.path if board else tmp_path / "new.sqlite3"
    before = snapshot(board) if board else None
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        with pytest.raises(OSError):
            run_cli(monkeypatch, tmp_path, db_path, occupied.getsockname()[1], replacement_config())
    if board:
        assert snapshot(board) == before
        assert board.call("codex", "get_project", {"project": "pilot"})["default_agent"] == "codex"
        with sqlite3.connect(board.path) as db:
            assert db.execute("SELECT state FROM deliveries").fetchone()[0] == "delivered"
    else:
        assert not db_path.exists()
    with DatabaseOwnership(db_path):
        pass  # Failed bind released ownership; only the lock sidecar may exist.


@pytest.mark.parametrize("attempt", ["occupied-port", "other-port", "canonical-alias", "offline-board"])
def test_rejected_start_cannot_change_active_authorization(tmp_path, monkeypatch, attempt):
    board = seeded_board(tmp_path)
    worker = DeliveryWorker(board.deliveries)
    worker.start()
    server = make_server(board, port=0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        # Startup recovered the interrupted job; queued work behind it stays fenced.
        binding = setup_binding(board, tmp_path)
        enqueue(board, binding, post(board, recipient="codex", idempotency_key="fenced"))
        before = snapshot(board)
        before_bytes = Path(board.path).read_bytes()
        if attempt == "offline-board":
            with pytest.raises(RuntimeError, match="already owns"):
                Board(board.path, replacement_config())
        else:
            db_path = board.path
            if attempt == "canonical-alias":
                monkeypatch.chdir(tmp_path)
                db_path = "./board.sqlite3"
            port = server.server_port if attempt == "occupied-port" else 0
            with pytest.raises((RuntimeError, OSError)):
                run_cli(monkeypatch, tmp_path, db_path, port, replacement_config())
        assert snapshot(board) == before
        assert Path(board.path).read_bytes() == before_bytes
        with httpx.Client(trust_env=False) as client:
            response = client.post(
                f"http://127.0.0.1:{server.server_port}/tools/get_project",
                headers={"Authorization": "Bearer " + config()["actors"]["codex"]["token"]},
                json={"project": "pilot"})
        assert response.status_code == 200
        assert response.json()["result"]["default_agent"] == "codex"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        worker.stop()


@pytest.mark.parametrize("occupied", [True, False])
def test_cross_process_duplicate_rejected_without_durable_changes(tmp_path, occupied):
    board = seeded_board(tmp_path)
    worker = DeliveryWorker(board.deliveries)
    worker.start()
    server = make_server(board, port=0)
    path = tmp_path / "replacement.json"
    path.write_text(json.dumps(replacement_config()), encoding="utf-8")
    try:
        before = snapshot(board)
        port = server.server_port if occupied else 0
        result = subprocess.run(
            [sys.executable, "-m", "agent_board.cli", "serve", "--config", str(path),
             "--db", board.path, "--port", str(port)],
            check=False, capture_output=True, text=True, timeout=10, cwd=tmp_path)
        assert result.returncode == 1
        assert "already owns this database" in result.stderr
        assert result.stdout == ""
        assert snapshot(board) == before
    finally:
        server.server_close()
        worker.stop()


def test_stopped_restart_deliberately_replaces_config_and_preserves_lifecycle(tmp_path, monkeypatch):
    from agent_board import http

    board = seeded_board(tmp_path)
    worker = DeliveryWorker(board.deliveries)
    worker.start()
    worker.stop()
    with board.connect() as db:
        before_audit = db.execute("SELECT count(*) FROM directory_audit").fetchone()[0]
        preserved = {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]
                     for table in ("messages", "threads", "sessions", "deliveries", "delivery_events")}
    monkeypatch.setattr(http.BoardHTTPServer, "serve_forever", lambda self: None)
    run_cli(monkeypatch, tmp_path, board.path, 0, replacement_config())
    with DatabaseOwnership(board.path) as ownership:
        restarted = Board(board.path, replacement_config(), ownership=ownership)
        assert restarted.call("codex", "list_projects", {}) == []
        assert restarted.call("owner", "get_project", {"project": "pilot"})["default_agent"] == "hermes"
        with restarted.connect() as db:
            assert db.execute("SELECT count(*) FROM directory_audit").fetchone()[0] == before_audit + 1
            assert {table: [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]
                    for table in preserved} == preserved
        assert post(restarted, idempotency_key="new-thread")["recipient"] == "hermes"


@pytest.mark.parametrize("invalid", ["closed", "wrong-database"])
def test_board_rejects_invalid_ownership_before_creating_database(tmp_path, invalid):
    target = tmp_path / "target.sqlite3"
    ownership = DatabaseOwnership(target if invalid == "closed" else tmp_path / "other.sqlite3")
    if invalid == "wrong-database":
        ownership.acquire()
    try:
        with pytest.raises(RuntimeError, match="active ownership"):
            Board(target, config(), ownership=ownership)
        assert not target.exists()
    finally:
        ownership.close()


def test_worker_timeout_keeps_ownership_until_worker_finishes(tmp_path, monkeypatch):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    enqueue(board, binding, post(board, recipient="codex"))
    entered, release = threading.Event(), threading.Event()

    class FixtureAdapter:
        def dispatch(self, target, message, delivered):
            entered.set()
            assert release.wait(10)
            delivered()
            return {"summary": "Synthetic completion", "owner_follow_up": None, "new_job": None}

    worker = DeliveryWorker(board.deliveries, FixtureAdapter())
    worker.start()
    original_join = worker.thread.join
    try:
        assert entered.wait(5)
        monkeypatch.setattr(worker.thread, "join", lambda timeout: None)
        with pytest.raises(RuntimeError, match="ownership lock retained"):
            worker.stop()
        with pytest.raises(RuntimeError, match="already owns"):
            Board(board.path, replacement_config())
    finally:
        release.set()
        monkeypatch.setattr(worker.thread, "join", original_join)
        worker.stop()
    with DatabaseOwnership(board.path):
        pass
