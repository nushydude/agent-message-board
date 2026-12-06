import json
from pathlib import Path

import pytest
from test_board import config


def test_foreground_cli_owns_worker_lifecycle(tmp_path, monkeypatch):
    from agent_board import cli, delivery, http
    from agent_board.ownership import DatabaseOwnership

    events = []
    db_path = tmp_path / "board.db"

    def assert_owned():
        with pytest.raises(RuntimeError, match="already owns"):
            DatabaseOwnership(db_path).acquire()

    class Worker:
        thread = None
        def __init__(self, queue, *, ownership):
            assert Path(queue.board.path) == db_path
            ownership.check(db_path)
        def start(self):
            assert_owned()
            events.append("worker-start")
        def stop(self):
            assert_owned()
            events.append("worker-stop")
    class Server:
        server_port = 12345
        def serve_forever(self):
            assert_owned()
            events.append("serve")
        def server_close(self):
            assert_owned()
            events.append("server-close")

    server = Server()
    def bind(*_):
        assert_owned()
        assert not db_path.exists()
        events.append("bind")
        return server

    def attach(board, *_, bound_server):
        assert_owned()
        assert bound_server is server
        assert Path(board.path) == db_path
        events.append("attach")
        return server
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(config()))
    monkeypatch.setattr(delivery, "DeliveryWorker", Worker)
    monkeypatch.setattr(http, "bind_server", bind)
    monkeypatch.setattr(http, "make_server", attach)
    monkeypatch.setattr("sys.argv", ["agent-board", "serve", "--config", str(path), "--db", str(tmp_path / "board.db")])
    cli.main()
    assert events == ["bind", "attach", "worker-start", "serve", "server-close", "worker-stop"]
    with DatabaseOwnership(db_path):
        pass  # Ownership is released only after the full lifecycle.


def test_interrupted_request_shutdown_retains_database_ownership(tmp_path, monkeypatch):
    from agent_board import delivery, http
    from agent_board.ownership import DatabaseOwnership

    owners = []
    events = []
    class Worker:
        thread = None
        def __init__(self, queue, *, ownership):
            owners.append(ownership)
        def start(self):
            pass
        def stop(self):
            events.append("worker-stop")
    class Server:
        server_port = 12345
        def serve_forever(self):
            raise KeyboardInterrupt
        def server_close(self):
            raise RuntimeError("request join interrupted")
    monkeypatch.setattr(delivery, "DeliveryWorker", Worker)
    monkeypatch.setattr(http, "bind_server", lambda *_: Server())
    monkeypatch.setattr(http, "make_server", lambda *_, **kwargs: kwargs["bound_server"])
    db_path = tmp_path / "board.db"
    try:
        from test_startup_ownership import run_cli
        with pytest.raises(RuntimeError, match="request join interrupted"):
            run_cli(monkeypatch, tmp_path, db_path, 0)
        assert events == ["worker-stop"]
        with pytest.raises(RuntimeError, match="already owns"):
            DatabaseOwnership(db_path).acquire()
    finally:
        for owner in owners:
            owner.close()  # Synthetic server has no live requests.
