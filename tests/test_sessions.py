import pytest
from test_board import make_board, post


def test_session_registration_is_private_idempotent_and_not_routing(tmp_path):
    board = make_board(tmp_path)
    args = {
        "project": "pilot",
        "provider": "openai-codex",
        "native_session_id": "exact-session/ABC",
        "label": "Chosen long-lived session",
    }
    binding = board.call("codex", "register_session", args)
    assert board.call("codex", "register_session", args) == binding
    assert binding["actor"] == "codex" and binding["native_session_id"] == "exact-session/ABC"
    assert binding["runner_scope"] == "local-test-codex"
    assert binding["trust_scope"] == "manual-local"
    assert binding["resumability"] == "unverified"
    own = board.call("codex", "list_sessions", {"project": "pilot", "include_native": True})
    assert own[0]["native_session_id"] == "exact-session/ABC"
    metadata = board.call("hermes", "list_sessions", {"project": "pilot"})
    assert "native_session_id" not in metadata[0]
    assert "runner_scope" not in metadata[0]
    assert "native_session_id" not in board.call("owner", "list_sessions", {"project": "pilot"})[0]
    assert (
        board.call("owner", "list_sessions", {"project": "pilot", "include_native": True})[0][
            "native_session_id"
        ]
        == "exact-session/ABC"
    )
    second = board.call(
        "codex", "register_session", {**args, "native_session_id": "second-exact-id"}
    )
    assert second["id"] != binding["id"]
    assert len(board.call("codex", "list_sessions", {"project": "pilot"})) == 2
    assert post(board)["recipient"] == "codex"
    assert board.call("owner", "get_project", {"project": "pilot"})["default_agent"] == "codex"
    assert len(make_board(tmp_path).call("codex", "list_sessions", {"project": "pilot"})) == 2
    with pytest.raises(Exception, match="conflict"):
        board.call("codex", "register_session", {**args, "label": "changed label"})
    for extra in (
        {"actor": "owner"},
        {"runner_scope": "forged"},
        {"cwd": "C:/secret"},
        {"transcript": "secret"},
        {"token": "secret"},
    ):
        with pytest.raises(Exception, match="unknown arguments"):
            board.call("codex", "register_session", {**args, **extra})
    with pytest.raises(Exception, match="not found"):
        board.call("codex", "register_session", {**args, "project": "private"})
    with pytest.raises(Exception, match="not found"):
        board.call("codex", "list_sessions", {"project": "private"})
    with pytest.raises(Exception, match="native_session_id"):
        board.call("codex", "register_session", {**args, "native_session_id": " "})
