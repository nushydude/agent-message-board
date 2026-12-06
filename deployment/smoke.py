"""Installed-package smoke; uses only disposable loopback data, never production state."""
import json
import secrets
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import httpx

import agent_board
from agent_board.http import make_server
from agent_board.store import Board


def main():
    release = Path(__file__).resolve().parent
    for module in (agent_board, httpx):
        if not Path(module.__file__).resolve().is_relative_to(release / "venv"):
            raise RuntimeError("module loaded from outside installed release")
    subprocess.run([sys.executable, "-I", "-B", "-c",
                    "from agent_board.cli import main; main()", "--help"],
                   check=True, stdout=subprocess.DEVNULL, timeout=20)
    scratch = Path.home() / "AppData/Local/hermes/cache/scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="amb-smoke-", dir=scratch) as directory:
        token = secrets.token_urlsafe(32)
        config = {"actors": {"owner": {"token": token, "owner": True},
                             "agent": {"token": secrets.token_urlsafe(32)}},
                  "projects": [{"slug": "smoke", "name": "Smoke fixture", "default_agent": "agent",
                                "grants": {"owner": "owner", "agent": "agent"}}]}
        database = Path(directory) / "board.sqlite3"
        board = Board(database, config)
        server = make_server(board, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def call(tool, arguments, bearer=token):
            request = Request(f"http://127.0.0.1:{server.server_port}/tools/{tool}",
                              data=json.dumps(arguments).encode(),
                              headers={"Authorization": "Bearer " + bearer,
                                       "Content-Type": "application/json"})
            with urlopen(request, timeout=5) as response:
                return json.load(response)["result"]
        try:
            try:
                call("list_projects", {}, bearer="invalid")
            except HTTPError as error:
                assert error.code == 401, error.code
            else:
                raise RuntimeError("unauthenticated request was accepted")
            assert call("list_projects", {})[0]["slug"] == "smoke"
            posted = call("post_message", {"project": "smoke", "body": "release fixture",
                                          "idempotency_key": "release-smoke"})
            assert call("read_thread", {"thread_id": posted["thread_id"]})["messages"][0]["body"] == "release fixture"
            assert len(Board(database, config).call("owner", "read_thread",
                                                   {"thread_id": posted["thread_id"]})["messages"]) == 1
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)
    print("Installed smoke PASS: CLI help, loopback auth, write/read, durable reopen; fixture data only.")


if __name__ == "__main__":
    main()
