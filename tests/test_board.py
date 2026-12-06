import pytest


def config():
    return {
        "actors": {
            "owner": {"token": "synthetic-owner-token-000000000000", "owner": True},
            "codex": {
                "token": "synthetic-codex-token-000000000000",
                "runner_scope": "local-test-codex",
                "trust_scope": "manual-local",
            },
            "hermes": {"token": "synthetic-hermes-token-00000000000"},
        },
        "projects": [
            {
                "slug": "pilot",
                "name": "Pilot",
                "default_agent": "codex",
                "grants": {"owner": "owner", "codex": "agent", "hermes": "agent"},
            },
            {
                "slug": "private",
                "name": "Private",
                "default_agent": None,
                "grants": {"owner": "owner"},
            },
        ],
    }


def make_board(tmp_path):
    from agent_board.store import Board

    return Board(tmp_path / "board.sqlite3", config())


def post(board, actor="owner", **kw):
    return board.call(
        actor,
        "post_message",
        {"project": "pilot", "body": "Question", "idempotency_key": "first", **kw},
    )


def test_thread_routing_replies_ack_idempotency_restart(tmp_path):
    from agent_board.store import Board, BoardError

    board = make_board(tmp_path)
    first = post(board)
    assert first["sender"] == "owner" and first["recipient"] == "codex"
    assert post(board) == first
    with pytest.raises(BoardError, match="idempotency conflict"):
        post(board, body="different")
    inbox = board.call("codex", "list_inbox", {})
    assert inbox[0]["id"] == first["id"] and inbox[0]["status"] == "queued"
    thread = board.call("codex", "read_thread", {"thread_id": first["thread_id"]})
    assert thread["messages"][0]["acknowledged_at"] is None
    ack = board.call("codex", "ack_message", {"message_id": first["id"]})
    assert ack["status"] == "acknowledged" and ack["acknowledged_at"]
    assert board.call("codex", "ack_message", {"message_id": first["id"]}) == ack
    reply = post(
        board,
        "codex",
        thread_id=first["thread_id"],
        reply_to=first["id"],
        body="Result",
        kind="reply",
        idempotency_key="reply",
    )
    assert reply["recipient"] == "owner" and reply["reply_to"] == first["id"]
    changed = config()
    changed["projects"][0]["default_agent"] = "hermes"
    restarted = Board(tmp_path / "board.sqlite3", changed)
    followup = post(
        restarted, thread_id=first["thread_id"], body="Follow up", idempotency_key="followup"
    )
    assert followup["recipient"] == "codex"
    assert post(restarted, idempotency_key="new-thread")["recipient"] == "hermes"
    assert (
        len(restarted.call("owner", "read_thread", {"thread_id": first["thread_id"]})["messages"])
        == 3
    )
    assert restarted.call("owner", "list_inbox", {})[0]["id"] == reply["id"]


def test_durable_project_directory(tmp_path):
    board = make_board(tmp_path)
    assert [p["slug"] for p in board.call("codex", "list_projects", {})] == ["pilot"]
    assert board.call("owner", "get_project", {"project": "private"})["default_agent"] is None
    assert (
        make_board(tmp_path).call("codex", "get_project", {"project": "pilot"})["name"] == "Pilot"
    )
    with pytest.raises(Exception, match="not found"):
        board.call("codex", "get_project", {"project": "private"})
