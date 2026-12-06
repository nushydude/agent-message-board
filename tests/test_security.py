import pytest
from test_board import config, make_board, post


def test_security_and_invalid_posts(tmp_path):
    from agent_board.store import BoardError

    board = make_board(tmp_path)
    first = post(board)
    for args, error in [
        ({"sender": "codex"}, "unknown arguments"),
        ({"actor": "codex"}, "unknown arguments"),
        ({"body": ""}, "body"),
        ({"idempotency_key": ""}, "idempotency_key"),
        ({"recipient": "nobody"}, "assigned agent"),
        ({"kind": "execute"}, "kind"),
        ({"project": "private"}, "unassigned"),
        ({"thread_id": first["thread_id"], "recipient": "hermes"}, "pinned"),
    ]:
        with pytest.raises(BoardError, match=error):
            board.call(
                "owner",
                "post_message",
                {"project": "pilot", "body": "Question", "idempotency_key": "invalid", **args},
            )
    with pytest.raises(BoardError, match="recipient"):
        board.call("owner", "ack_message", {"message_id": first["id"]})
    with pytest.raises(BoardError, match="not found"):
        post(board, "codex", project="private")
    other = post(board, recipient="hermes", idempotency_key="other")
    with pytest.raises(BoardError, match="same thread"):
        post(
            board,
            "codex",
            thread_id=first["thread_id"],
            reply_to=other["id"],
            idempotency_key="cross-reply",
        )
    assert (
        len(board.call("owner", "read_thread", {"thread_id": first["thread_id"]})["messages"]) == 1
    )


def test_revoked_grant_and_reader_fail_closed(tmp_path):
    from agent_board.store import Board, BoardError

    board = make_board(tmp_path)
    first = post(board)
    changed = config()
    changed["projects"][0]["default_agent"] = None
    del changed["projects"][0]["grants"]["codex"]
    changed["projects"][0]["grants"]["hermes"] = "reader"
    board = Board(tmp_path / "board.sqlite3", changed)
    with pytest.raises(BoardError, match="not found"):
        board.call("codex", "read_thread", {"thread_id": first["thread_id"]})
    with pytest.raises(BoardError, match="no longer granted"):
        post(board, thread_id=first["thread_id"], idempotency_key="revoked")
    with pytest.raises(BoardError, match="read.only"):
        post(board, "hermes")


def test_concurrent_idempotency(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    board = make_board(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(lambda _: post(board), range(16)))
    assert len({r["id"] for r in replies}) == 1
