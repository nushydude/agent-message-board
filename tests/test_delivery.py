"""Synthetic identities and isolated SQLite only; no installed agent calls."""
import pytest
from test_board import make_board, post

from agent_board.store import BoardError


def setup_binding(board, tmp_path):
    session = board.call("codex", "register_session", {
        "project": "pilot", "provider": "antigravity", "native_session_id": "synthetic-exact-ID",
    })
    return board.call("owner", "approve_delivery_binding", {
        "project": "pilot", "actor": "codex", "provider": "antigravity",
        "session_id": session["id"], "workspace": str(tmp_path.resolve()),
        "native_project_id": "synthetic-native-project",
        "closed": True, "board_managed": True,
    })


def enqueue(board, binding, message, **extra):
    return board.call("owner", "enqueue_delivery", {
        "project": "pilot", "actor": "codex", "provider": "antigravity",
        "binding_id": binding["id"], "message_id": message["id"], **extra,
    })


def test_explicit_exact_queue_is_durable_idempotent_and_post_does_not_dispatch(tmp_path):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex")
    assert board.call("owner", "list_deliveries", {"project": "pilot"}) == []
    job = enqueue(board, binding, message)
    assert job["state"] == "queued"
    assert job["binding_id"] == binding["id"]
    assert enqueue(board, binding, message) == job
    restarted = make_board(tmp_path)
    assert restarted.call("owner", "list_deliveries", {"project": "pilot"}) == [job]
    assert "native_session_id" not in job
    assert "workspace" not in job


def test_worker_replays_then_wakes_only_after_commits_and_serializes(tmp_path):
    import threading

    from agent_board.delivery import DeliveryWorker

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    first = enqueue(board, binding, post(board, recipient="codex"))
    seen = []
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class Adapter:
        def dispatch(self, target, message, delivered):
            seen.append((target["native_session_id"], message["id"]))
            delivered()
            if len(seen) == 1:
                entered.set()
                assert release.wait(5)
            else:
                finished.set()
            return {"summary": "Synthetic work done", "owner_follow_up": "Review plan",
                    "new_job": None}

    worker = DeliveryWorker(board.deliveries, Adapter())
    worker.start()
    try:
        assert entered.wait(5)
        assert board.call("owner", "list_deliveries", {"project": "pilot"})[0]["state"] == "delivered"
        second = enqueue(board, binding, post(board, recipient="codex", idempotency_key="second"))
        assert len(seen) == 1
        release.set()
        assert finished.wait(5)
    finally:
        release.set()
        worker.stop()
    jobs = board.call("owner", "list_deliveries", {"project": "pilot"})
    assert [j["id"] for j in jobs] == [first["id"], second["id"]]
    assert [j["state"] for j in jobs] == ["completed", "completed"]
    assert seen == [("synthetic-exact-ID", first["message_id"]),
                    ("synthetic-exact-ID", second["message_id"])]
    assert jobs[0]["completion"]["owner_follow_up"] == "Review plan"
    assert make_board(tmp_path).call("owner", "list_deliveries", {"project": "pilot"}) == jobs


def test_default_adapter_fails_closed_without_process_or_inference(tmp_path):
    from agent_board.delivery import DeliveryWorker

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    enqueue(board, binding, post(board, recipient="codex"))
    worker = DeliveryWorker(board.deliveries)
    worker.start()
    worker.stop(drain=True)
    job = board.call("owner", "list_deliveries", {"project": "pilot"})[0]
    assert job["state"] == "failed"
    assert job["reason"] == "native_dispatch_disabled"


def test_no_delivery_authority_or_fallback_for_agents_statuses_or_mismatches(tmp_path):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex")
    args = {"project": "pilot", "actor": "codex", "provider": "antigravity",
            "binding_id": binding["id"], "message_id": message["id"]}
    for identity in ("codex", "hermes"):
        for tool, payload in (("enqueue_delivery", args), ("list_deliveries", {"project": "pilot"})):
            with pytest.raises(BoardError, match="owner"):
                board.call(identity, tool, payload)
    for change in ({"actor": "hermes"}, {"provider": "cursor"}, {"project": "private"},
                   {"binding_id": "missing"}, {"message_id": "missing"}):
        with pytest.raises(BoardError):
            board.call("owner", "enqueue_delivery", args | change)
    status = post(board, kind="answered", idempotency_key="status")
    with pytest.raises(BoardError, match="owner message"):
        enqueue(board, binding, status)
    reply = post(board, "codex", thread_id=message["thread_id"], reply_to=message["id"],
                 idempotency_key="reply", kind="reply")
    with pytest.raises(BoardError, match="owner message"):
        enqueue(board, binding, reply)
    assert board.call("owner", "list_deliveries", {"project": "pilot"}) == []
