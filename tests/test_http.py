import httpx
import pytest
from test_board import config


def test_http_auth_and_transport_boundaries(tmp_path):
    import threading

    from agent_board.http import make_server
    from agent_board.store import Board

    board = Board(tmp_path / "board.db", config())
    server = make_server(board, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/tools/"
    try:
        with httpx.Client(trust_env=False) as client:
            assert client.post(url + "list_projects", json={}).status_code == 401
            auth = {"Authorization": "Bearer " + config()["actors"]["codex"]["token"]}
            assert (
                client.post(url + "list_projects", json={}, headers=auth).json()["result"][0][
                    "slug"
                ]
                == "pilot"
            )
            assert (
                client.post(
                    url + "get_project", json={"project": "private"}, headers=auth
                ).status_code
                == 404
            )
            assert (
                client.post(
                    url + "post_message",
                    json={
                        "project": "pilot",
                        "body": "x",
                        "idempotency_key": "x",
                        "sender": "owner",
                    },
                    headers=auth,
                ).status_code
                == 400
            )
            assert (
                client.post(
                    url + "list_projects",
                    json={},
                    headers={**auth, "Origin": "https://evil.example"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    url + "list_projects", json={}, headers={**auth, "Host": "evil.example"}
                ).status_code
                == 403
            )
            assert (
                client.post(
                    url + "list_projects",
                    content="{",
                    headers={**auth, "Content-Type": "application/json"},
                ).status_code
                == 400
            )
            assert (
                client.post(
                    url + "list_projects",
                    content="{}",
                    headers={**auth, "Content-Type": "text/plain"},
                ).status_code
                == 415
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    with pytest.raises(ValueError, match="loopback"):
        make_server(board, host="0.0.0.0", port=0)
