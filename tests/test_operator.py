import copy
import sqlite3

import pytest
from test_board import config, make_board, post


def test_read_only_thread_summaries_and_routing_audit(tmp_path):
    from agent_board.store import Board

    board = make_board(tmp_path)
    first = post(board)
    summaries = board.call("owner", "list_threads", {"project": "pilot"})
    assert summaries[0]["id"] == first["thread_id"]
    assert summaries[0]["assigned_agent"] == "codex"
    assert summaries[0]["status"] == "queued"
    assert summaries[0]["message_count"] == 1
    assert "body" not in summaries[0]
    board.call("codex", "ack_message", {"message_id": first["id"]})
    assert board.call("owner", "list_threads", {"project": "pilot"})[0]["status"] == "acknowledged"
    post(
        board,
        "codex",
        thread_id=first["thread_id"],
        reply_to=first["id"],
        kind="waiting_for_owner",
        idempotency_key="waiting",
    )
    assert (
        board.call("owner", "list_threads", {"project": "pilot"})[0]["status"]
        == "waiting_for_owner"
    )
    changed = config()
    changed["projects"][0]["default_agent"] = "hermes"
    Board(tmp_path / "board.sqlite3", changed)
    with sqlite3.connect(tmp_path / "board.sqlite3") as db:
        audit = db.execute(
            "SELECT old_data,new_data FROM directory_audit WHERE project='pilot' ORDER BY rowid DESC"
        ).fetchone()
    assert '"codex"' in audit[0] and '"hermes"' in audit[1]
    with pytest.raises(Exception, match="not found"):
        board.call("codex", "list_threads", {"project": "private"})


@pytest.mark.parametrize(
    "change",
    [
        "duplicate_token",
        "short_token",
        "bad_default",
        "unknown_grant",
        "bad_role",
        "bad_slug",
        "duplicate_project",
        "unknown_config",
    ],
)
def test_invalid_config_fails_before_database_write(tmp_path, change):
    from agent_board.store import Board

    c = copy.deepcopy(config())
    if change == "duplicate_token":
        c["actors"]["codex"]["token"] = c["actors"]["owner"]["token"]
    elif change == "short_token":
        c["actors"]["codex"]["token"] = "bad"
    elif change == "bad_default":
        c["projects"][0]["default_agent"] = "absent"
    elif change == "unknown_grant":
        c["projects"][0]["grants"]["absent"] = "agent"
    elif change == "bad_role":
        c["projects"][0]["grants"]["codex"] = "god"
    elif change == "bad_slug":
        c["projects"][0]["slug"] = "../escape"
    elif change == "duplicate_project":
        c["projects"].append(c["projects"][0])
    else:
        c["untrusted"] = True
    path = tmp_path / "invalid.db"
    with pytest.raises(ValueError):
        Board(path, c)
    assert not path.exists()


def test_read_only_grant_cannot_ack_existing_message(tmp_path):
    from agent_board.store import Board, BoardError

    board = make_board(tmp_path)
    first = post(board)
    changed = config()
    changed["projects"][0]["grants"]["codex"] = "reader"
    changed["projects"][0]["default_agent"] = None
    board = Board(tmp_path / "board.sqlite3", changed)
    with pytest.raises(BoardError, match="read.only"):
        board.call("codex", "ack_message", {"message_id": first["id"]})
