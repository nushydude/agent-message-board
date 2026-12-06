"""Fail-closed policy, recovery and event-driven worker regression cases."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_board import config, make_board, post
from test_delivery import enqueue, setup_binding

from agent_board.store import Board, BoardError


@pytest.mark.parametrize("change", [
    {"closed": False}, {"board_managed": False}, {"closed": "true"},
    {"provider": "cursor"}, {"actor": "hermes"}, {"project": "private"},
    {"session_id": "missing"}, {"workspace": "relative"},
    {"native_project_id": "--continue"}, {"native_project_id": "line\nbreak"},
    {"cwd": "forged"}, {"tools": "all"}, {"token": "forged"},
])
def test_approval_rejects_unsafe_or_unsupported_bindings(tmp_path, change):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    args = {"project": "pilot", "actor": "codex", "provider": "antigravity",
            "session_id": binding["session_id"], "workspace": str(tmp_path),
            "native_project_id": "synthetic-native-project", "closed": True, "board_managed": True}
    with pytest.raises(BoardError):
        board.call("owner", "approve_delivery_binding", args | change)


@pytest.mark.parametrize("body", ["Bearer hidden-value", "api_key=some-secret-value",
    "-----BEGIN PRIVATE KEY-----", "synthetic-owner-token-000000000000"])
def test_sensitive_content_never_enters_outbox(tmp_path, body):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    with pytest.raises(BoardError, match="sensitive"):
        enqueue(board, binding, post(board, recipient="codex", body=body))
    assert board.call("owner", "list_deliveries", {"project": "pilot"}) == []


def test_default_recipient_is_not_execution_authority(tmp_path):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    with pytest.raises(BoardError, match="explicit recipient"):
        enqueue(board, binding, post(board))


def test_native_session_cannot_be_bound_under_second_actor(tmp_path):
    board = make_board(tmp_path)
    setup_binding(board, tmp_path)
    session = board.call("hermes", "register_session", {
        "project": "pilot", "provider": "antigravity", "native_session_id": "synthetic-exact-ID"})
    with pytest.raises(BoardError, match="already bound"):
        board.call("owner", "approve_delivery_binding", {
            "project": "pilot", "actor": "hermes", "provider": "antigravity",
            "session_id": session["id"], "workspace": str(tmp_path),
            "native_project_id": "synthetic-native-project", "closed": True, "board_managed": True})


def test_concurrent_enqueue_is_single_durable_job(tmp_path):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex")
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = list(pool.map(lambda _: enqueue(board, binding, message), range(16)))
    assert len({j["id"] for j in jobs}) == 1
    assert len(board.call("owner", "list_deliveries", {"project": "pilot"})) == 1


def test_idle_worker_wakes_after_commit_without_lost_signal(tmp_path):
    from agent_board.delivery import DeliveryWorker
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    waiting = threading.Event()
    ran = threading.Event()

    class Condition(threading.Condition):
        def wait(self, timeout=None):
            assert timeout is None
            waiting.set()
            return super().wait(timeout)

    class Adapter:
        def dispatch(self, target, message, delivered):
            # This connection cannot see an uncommitted enqueue.
            with board.connect() as db:
                assert db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1
            delivered()
            ran.set()
            return {"summary": "Done", "owner_follow_up": None, "new_job": "Owner may create next job"}

    board.deliveries.wakeup = Condition()
    worker = DeliveryWorker(board.deliveries, Adapter())
    worker.start()
    try:
        assert waiting.wait(5)
        enqueue(board, binding, post(board, recipient="codex"))
        assert ran.wait(5)
    finally:
        worker.stop()
    assert len(board.call("owner", "list_deliveries", {"project": "pilot"})) == 1


@pytest.mark.parametrize("interrupted_state", ["dispatching", "delivered"])
def test_startup_marks_inflight_uncertain_and_never_retries_session(tmp_path, interrupted_state):
    from agent_board.delivery import DeliveryWorker
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    first = enqueue(board, binding, post(board, recipient="codex"))
    enqueue(board, binding, post(board, recipient="codex", idempotency_key="second"))
    with board.connect() as db:
        board.deliveries.event(db, first["id"], interrupted_state, None)
    class Never:
        def dispatch(self, *_):
            pytest.fail("uncertain session was retried")
    for _ in range(2):
        worker = DeliveryWorker(board.deliveries, Never())
        worker.start()
        worker.stop(drain=True)
    jobs = board.call("owner", "list_deliveries", {"project": "pilot"})
    assert [j["state"] for j in jobs] == ["uncertain", "queued"]
    assert enqueue(board, binding, post(board, recipient="codex"))["id"] == first["id"]


def test_second_worker_cannot_claim_or_recover_first_workers_jobs(tmp_path):
    from agent_board.delivery import DeliveryWorker
    board = make_board(tmp_path)
    first = DeliveryWorker(board.deliveries)
    first.start()
    try:
        second = DeliveryWorker(board.deliveries)
        with pytest.raises(RuntimeError, match="already owns"):
            second.start()
    finally:
        first.stop()


def test_dead_worker_rejects_enqueue_without_persisting_work(tmp_path, monkeypatch, caplog):
    import httpx

    from agent_board.delivery import DeliveryWorker
    from agent_board.http import make_server

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex")
    worker = DeliveryWorker(board.deliveries)

    def crash():
        raise RuntimeError("private failure details")

    monkeypatch.setattr(worker, "_claim", crash)
    worker.start()
    try:
        worker.thread.join(5)
        assert not worker.thread.is_alive()
        with pytest.raises(BoardError, match="delivery worker unavailable") as rejected:
            enqueue(board, binding, message)
        assert rejected.value.status == 503
        assert board.call("owner", "list_deliveries", {"project": "pilot"}) == []
        assert "delivery worker stopped unexpectedly (details suppressed)" in caplog.text
        assert "private failure details" not in caplog.text
        server = make_server(board, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(trust_env=False) as client:
                response = client.post(
                    f"http://127.0.0.1:{server.server_port}/tools/enqueue_delivery",
                    headers={"Authorization": "Bearer " + config()["actors"]["owner"]["token"]},
                    json={"project": "pilot", "actor": "codex", "provider": "antigravity",
                          "binding_id": binding["id"], "message_id": message["id"]})
            assert response.status_code == 503
            assert response.json() == {"error": "delivery worker unavailable"}
            assert board.call("owner", "list_deliveries", {"project": "pilot"}) == []
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        # Communication and inspection remain available; they do not promise execution.
        post(board, recipient="codex", idempotency_key="after-worker-death")
    finally:
        with pytest.raises(RuntimeError, match="stopped unexpectedly"):
            worker.stop()


def test_scope_revocation_blocks_queued_dispatch_before_adapter(tmp_path):
    from agent_board.delivery import DeliveryWorker
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    enqueue(board, binding, post(board, recipient="codex"))
    changed = config()
    changed["actors"]["codex"]["runner_scope"] = "changed-scope"
    restarted = Board(board.path, changed)
    class Never:
        def dispatch(self, *_):
            pytest.fail("revoked binding was dispatched")
    worker = DeliveryWorker(restarted.deliveries, Never())
    worker.start()
    worker.stop(drain=True)
    job = restarted.call("owner", "list_deliveries", {"project": "pilot"})[0]
    assert job["state"] == "failed"
    assert job["reason"] == "binding_authority_changed"


@pytest.mark.parametrize("change,reason", [
    ("owner_grant_removed", "binding_authority_changed"),
    ("project_removed", "binding_authority_changed"),
    ("new_sensitive_token", "sensitive_content"),
])
def test_known_prelaunch_rejection_is_failed_not_uncertain(tmp_path, change, reason):
    from agent_board.delivery import DeliveryWorker

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    enqueue(board, binding, post(board, recipient="codex", body="previously-harmless-synthetic-text-00000000"))
    changed = config()
    if change == "owner_grant_removed":
        del changed["projects"][0]["grants"]["owner"]
    elif change == "project_removed":
        changed["projects"].pop(0)
    else:
        changed["actors"]["hermes"]["token"] = "previously-harmless-synthetic-text-00000000"
    restarted = Board(board.path, changed)
    calls = []

    class Never:
        def dispatch(self, *_):
            calls.append(True)
            raise AssertionError("prelaunch rejection reached adapter")

    worker = DeliveryWorker(restarted.deliveries, Never())
    worker.start()
    worker.stop(drain=True)
    assert calls == []
    # Revoked owners cannot list the project; inspect only this synthetic database.
    with restarted.connect() as db:
        job = db.execute("SELECT state,reason FROM deliveries").fetchone()
        events = db.execute("SELECT state,reason FROM delivery_events ORDER BY id").fetchall()
    assert tuple(job) == ("failed", reason)
    assert [tuple(event) for event in events] == [
        ("queued", None), ("dispatching", None), ("failed", reason)]


@pytest.mark.parametrize("mode", ["board_error_before_acceptance", "sensitive_completion"])
def test_adapter_side_failures_remain_uncertain(tmp_path, mode):
    from agent_board.delivery import DeliveryWorker

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    enqueue(board, binding, post(board, recipient="codex"))

    class Adapter:
        def dispatch(self, target, message, delivered):
            if mode == "board_error_before_acceptance":
                raise BoardError("unproven private adapter outcome", 403)
            delivered()
            return {"summary": "api_key=synthetic-sensitive-value",
                    "owner_follow_up": None, "new_job": None}

    worker = DeliveryWorker(board.deliveries, Adapter())
    worker.start()
    worker.stop(drain=True)
    job = board.call("owner", "list_deliveries", {"project": "pilot"})[0]
    assert job["state"] == "uncertain"
    assert job["reason"] == "ambiguous_dispatch"
    assert "completion" not in job


def test_stopped_worker_rejects_new_jobs_but_preserves_idempotent_retries(tmp_path):
    from agent_board.delivery import DeliveryWorker

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex")
    first = enqueue(board, binding, message)
    worker = DeliveryWorker(board.deliveries)
    worker.start()
    worker.stop(drain=True)
    assert enqueue(board, binding, message)["id"] == first["id"]
    with pytest.raises(BoardError, match="delivery worker unavailable"):
        enqueue(board, binding, post(board, recipient="codex", idempotency_key="new-job"))
    assert len(board.call("owner", "list_deliveries", {"project": "pilot"})) == 1
