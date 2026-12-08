"""Tests for MCP ergonomics, delivery reconciliation/health, SSE/extras, and operator CLI."""

import json
import threading

import httpx
import pytest
from test_board import config, make_board, post
from test_delivery import enqueue, setup_binding
from test_monitor import auth, running

from agent_board.delivery import DeliveryWorker
from agent_board.operator import build_post_args, config_diff, doctor
from agent_board.ownership import DatabaseOwnership
from agent_board.store import BoardError


def test_inbox_unread_only_limit_and_thread_delta(tmp_path):
    board = make_board(tmp_path)
    m1 = post(board, recipient="codex", body="First", idempotency_key="k1")
    m2 = post(
        board,
        recipient="codex",
        thread_id=m1["thread_id"],
        body="Second",
        idempotency_key="k2",
    )
    m3 = post(
        board,
        recipient="codex",
        thread_id=m1["thread_id"],
        body="Third",
        idempotency_key="k3",
    )
    board.call("codex", "ack_message", {"message_id": m1["id"]})

    all_inbox = board.call("codex", "list_inbox", {"project": "pilot"})
    assert [m["id"] for m in all_inbox] == [m1["id"], m2["id"], m3["id"]]

    unread = board.call("codex", "list_inbox", {"project": "pilot", "unread_only": True})
    assert [m["id"] for m in unread] == [m2["id"], m3["id"]]

    capped = board.call("codex", "list_inbox", {"project": "pilot", "unread_only": True, "limit": 1})
    assert [m["id"] for m in capped] == [m2["id"]]

    delta = board.call(
        "codex", "read_thread", {"thread_id": m1["thread_id"], "since_message_id": m1["id"]}
    )
    assert [m["id"] for m in delta["messages"]] == [m2["id"], m3["id"]]

    with pytest.raises(BoardError) as exc:
        board.call("codex", "read_thread", {"thread_id": m1["thread_id"], "since_message_id": "nope"})
    assert exc.value.status == 404

    for bad_limit in (0, -1, 501, True, "5"):
        with pytest.raises(BoardError):
            board.call("codex", "list_inbox", {"limit": bad_limit})


def test_list_threads_limit_and_wal_mode(tmp_path):
    board = make_board(tmp_path)
    with board.connect() as db:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"

    t1 = post(board, recipient="codex", body="T1", idempotency_key="t1")["thread_id"]
    t2 = post(board, recipient="codex", body="T2", idempotency_key="t2")["thread_id"]
    t3 = post(board, recipient="codex", body="T3", idempotency_key="t3")["thread_id"]

    all_threads = board.call("owner", "list_threads", {"project": "pilot"})
    assert [t["id"] for t in all_threads] == [t1, t2, t3]
    limited = board.call("owner", "list_threads", {"project": "pilot", "limit": 2})
    assert [t["id"] for t in limited] == [t2, t3]


def test_cancel_reconcile_events_and_health(tmp_path):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)

    m1 = post(board, recipient="codex", body="Task 1", idempotency_key="d1")
    m2 = post(board, recipient="codex", body="Task 2", idempotency_key="d2")
    m3 = post(board, recipient="codex", body="Task 3", idempotency_key="d3")
    j1 = enqueue(board, binding, m1)
    j2 = enqueue(board, binding, m2)
    j3 = enqueue(board, binding, m3)

    # Cancel j3 while queued.
    cancelled = board.call(
        "owner", "cancel_delivery", {"project": "pilot", "delivery_id": j3["id"], "reason": "no longer needed"}
    )
    assert cancelled["state"] == "failed"
    assert cancelled["reason"] == "cancelled_by_owner"
    with pytest.raises(BoardError) as exc:
        board.call("owner", "cancel_delivery", {"project": "pilot", "delivery_id": j3["id"]})
    assert exc.value.status == 409

    # Mark j1 uncertain (simulating interrupted dispatch) — binding is now fenced.
    with board.connect() as db:
        board.deliveries.event(db, j1["id"], "uncertain", "interrupted_dispatch")

    health = board.call("owner", "delivery_health", {"project": "pilot"})
    assert health["status"] == "unmanaged"
    assert health["uncertain_count"] == 1
    assert health["fenced_bindings"] == [binding["id"]]

    # Non-owner is denied on all new owner tools.
    for tool, payload in (
        ("delivery_health", {"project": "pilot"}),
        ("get_delivery_events", {"project": "pilot", "delivery_id": j1["id"]}),
        ("cancel_delivery", {"project": "pilot", "delivery_id": j2["id"]}),
        (
            "reconcile_delivery",
            {
                "project": "pilot",
                "delivery_id": j1["id"],
                "resolution": "abandoned",
                "note": "checked",
            },
        ),
    ):
        with pytest.raises(BoardError) as exc:
            board.call("codex", tool, payload)
        assert exc.value.status == 403

    # Sensitive note rejected.
    with pytest.raises(BoardError, match="sensitive"):
        board.call(
            "owner",
            "reconcile_delivery",
            {
                "project": "pilot",
                "delivery_id": j1["id"],
                "resolution": "abandoned",
                "note": "Bearer leaked-secret",
            },
        )

    # Start worker; j2 stays fenced while j1 is uncertain.
    ran = []
    done = threading.Event()

    class Adapter:
        def dispatch(self, target, message, delivered):
            ran.append(message["id"])
            delivered()
            done.set()
            return {"summary": "Ran after unfence", "owner_follow_up": None, "new_job": None}

    worker = DeliveryWorker(board.deliveries, Adapter())
    worker.start()
    try:
        running_health = board.call("owner", "delivery_health", {"project": "pilot"})
        assert running_health["status"] == "running"
        assert ran == []

        # Reconcile j1 -> unfences binding and wakes worker to run j2 (never retrying j1).
        reconciled = board.call(
            "owner",
            "reconcile_delivery",
            {
                "project": "pilot",
                "delivery_id": j1["id"],
                "resolution": "confirmed_not_run",
                "note": "Verified native session had no turn",
            },
        )
        assert reconciled["state"] == "failed"
        assert reconciled["reason"] == "reconciled:confirmed_not_run"
        assert reconciled["reconciliation"]["reconciled_by"] == "owner"

        assert done.wait(5)
    finally:
        worker.stop()

    assert ran == [m2["id"]]
    events_view = board.call(
        "owner", "get_delivery_events", {"project": "pilot", "delivery_id": j1["id"]}
    )
    assert events_view["reconciliation"]["resolution"] == "confirmed_not_run"
    assert len(events_view["events"]) >= 3


def test_monitor_extras_and_sse_live_events(tmp_path):
    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    msg = post(board, recipient="codex", body="Check this", idempotency_key="m-enqueue")
    enqueue(board, binding, msg)
    wait_msg = post(
        board,
        "codex",
        thread_id=msg["thread_id"],
        reply_to=msg["id"],
        body="Need decision",
        kind="waiting_for_owner",
        idempotency_key="m-wait",
    )

    with running(board) as origin, httpx.Client(trust_env=False) as client:
        # /api/monitor/extras bearer-only
        assert client.get(origin + "/api/monitor/extras").status_code == 401
        assert client.get(origin + "/api/monitor/extras", headers=auth("codex")).status_code == 403
        resp = client.get(origin + "/api/monitor/extras", headers=auth())
        assert resp.status_code == 200
        extras = resp.json()
        assert extras["version"]
        assert extras["release"]
        assert extras["message_kinds"][wait_msg["id"]] == "waiting_for_owner"
        assert len(extras["deliveries"]) == 1
        assert "native_session_id" not in json.dumps(extras)
        assert "workspace" not in json.dumps(extras)

        # Create browser session cookie and verify /browser/extras + /browser/events SSE
        login = client.post(
            origin + "/browser/session",
            content="{}",
            headers={
                **auth(),
                "Content-Type": "application/json",
                "Origin": origin,
                "X-Board-CSRF": "1",
            },
        )
        assert login.status_code == 200
        assert (
            client.get(origin + "/browser/extras", headers={"X-Board-CSRF": "1"}).status_code == 200
        )

        # SSE rejects foreign origin
        assert (
            client.get(origin + "/browser/events", headers={"Origin": "https://evil.example"}).status_code
            == 403
        )

        received = []
        connected = threading.Event()

        def read_sse():
            with client.stream("GET", origin + "/browser/events", timeout=10) as stream:
                assert stream.status_code == 200
                for line in stream.iter_lines():
                    if line.startswith("data: "):
                        received.append(json.loads(line[6:])["revision"])
                        if len(received) == 1:
                            connected.set()
                        elif len(received) >= 2:
                            break

        reader = threading.Thread(target=read_sse, daemon=True)
        reader.start()
        assert connected.wait(5)
        post(board, recipient="codex", body="Trigger SSE", idempotency_key="sse-trigger")
        reader.join(5)
        assert len(received) >= 2
        assert received[1] > received[0]


def test_operator_doctor_and_config_diff(tmp_path):
    cfg = config()
    cfg_path = tmp_path / "board.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    board = make_board(tmp_path)
    db_path = board.path

    report = doctor(cfg_path, db_path)
    assert report["ok"] is True
    assert report["config_valid"] is True
    assert report["db_integrity"] == "ok"
    assert report["journal_mode"].lower() == "wal"
    assert report["lock_held"] is False
    assert cfg["actors"]["owner"]["token"] not in json.dumps(report)

    with DatabaseOwnership(db_path):
        held_report = doctor(cfg_path, db_path)
        assert held_report["lock_held"] is True

    # Modify config copy and preview diff without touching DB.
    updated = json.loads(json.dumps(cfg))
    updated["projects"][0]["description"] = "Updated description"
    updated["projects"].append(
        {
            "slug": "new-proj",
            "name": "New Project",
            "default_agent": None,
            "grants": {"owner": "owner"},
        }
    )
    updated_path = tmp_path / "board-next.json"
    updated_path.write_text(json.dumps(updated), encoding="utf-8")

    diff = config_diff(updated_path, db_path)
    assert [p["slug"] for p in diff["added"]] == ["new-proj"]
    assert [c["slug"] for c in diff["changed"]] == ["pilot"]
    assert diff["unchanged"] == ["private"]
    assert diff["removed"] == []

    post_args = build_post_args(project="pilot", recipient="codex", body="Hello")
    assert post_args["idempotency_key"].startswith("owner-")
    assert post_args["kind"] == "message"


def test_tray_controller_lifecycle_and_icon(tmp_path):
    import os

    from agent_board.tray import TrayController, _make_colored_icon

    cfg = config()
    cfg_path = tmp_path / "board.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    db_path = tmp_path / "tray.sqlite3"

    ctrl = TrayController(cfg_path, db_path, host="127.0.0.1", port=0)
    assert ctrl.state == "stopped"
    ok, url = ctrl.start()
    assert ok is True
    assert ctrl.state == "running"
    try:
        with httpx.Client(trust_env=False) as client:
            resp = client.get(url + "api/monitor/extras", headers=auth())
            assert resp.status_code == 200
            assert resp.json()["version"]
        rep = ctrl.run_doctor()
        assert rep["ok"] is True
        assert rep["lock_held"] is True

        ok2, _ = ctrl.restart()
        assert ok2 is True
        assert ctrl.state == "running"
    finally:
        ctrl.stop()
    assert ctrl.state == "stopped"
    assert ctrl.run_doctor()["lock_held"] is False

    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        hicon = _make_colored_icon(0x4ADE80)
        assert hicon
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL
        assert user32.DestroyIcon(hicon)


def test_agent_can_start_thread_to_owner_while_reader_remains_blocked(tmp_path):
    board = make_board(tmp_path)
    proactive = board.call(
        "codex",
        "post_message",
        {
            "project": "pilot",
            "recipient": "owner",
            "body": "Milestone 6 ready for PR authorization",
            "kind": "waiting_for_owner",
            "idempotency_key": "agent-to-owner-1",
        },
    )
    assert proactive["sender"] == "codex"
    assert proactive["recipient"] == "owner"
    assert proactive["kind"] == "waiting_for_owner"

    owner_reply = board.call(
        "owner",
        "post_message",
        {
            "project": "pilot",
            "thread_id": proactive["thread_id"],
            "reply_to": proactive["id"],
            "body": "Go ahead and open the PR",
            "kind": "reply",
            "idempotency_key": "owner-reply-1",
        },
    )
    assert owner_reply["recipient"] == "codex"

    # Reader still cannot be a thread recipient; self-post still rejected.
    with pytest.raises(BoardError) as exc:
        board.call(
            "codex",
            "post_message",
            {
                "project": "pilot",
                "recipient": "monitor",
                "body": "Should fail",
                "idempotency_key": "to-reader",
            },
        )
    assert exc.value.status == 403

    with pytest.raises(BoardError):
        board.call(
            "owner",
            "post_message",
            {
                "project": "pilot",
                "recipient": "owner",
                "body": "Self post",
                "idempotency_key": "self-owner",
            },
        )


def test_native_antigravity_adapter_opt_in_and_fail_closed(tmp_path):
    import sys

    from agent_board.antigravity import NativeAntigravityAdapter

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)

    # Missing binary fails closed before process launch.
    m_missing = post(board, recipient="codex", body="Check status", idempotency_key="nat-miss")
    enqueue(board, binding, m_missing)
    worker = DeliveryWorker(
        board.deliveries, NativeAntigravityAdapter(binary=str(tmp_path / "missing-agy.exe"))
    )
    worker.start()
    worker.stop(drain=True)
    jobs = board.call("owner", "list_deliveries", {"project": "pilot"})
    assert jobs[0]["state"] == "failed"
    assert jobs[0]["reason"] == "native_binary_missing"

    # Fake agy shim verifying exact safe flags and wrapped JSON completion extraction.
    observed_file = tmp_path / "observed.json"
    shim_py = tmp_path / "fake_agy_cli.py"
    shim_py.write_text(
        "import json, sys\n"
        f"open({str(observed_file)!r}, 'w', encoding='utf-8').write(json.dumps({{'argv': sys.argv[1:]}}))\n"
        "completion = {'summary': 'Milestone 6 ready', 'owner_follow_up': 'Approve PR', 'new_job': None}\n"
        "print(json.dumps({'conversation_id': 'synthetic-exact-ID', 'status': 'SUCCESS', 'structured_output': completion}))\n",
        encoding="utf-8",
    )
    shim_cmd = tmp_path / "fake_agy.cmd"
    shim_cmd.write_text(
        f'@echo off\r\n"{sys.executable}" -I "{shim_py}" %*\r\n', encoding="utf-8"
    )

    board2 = make_board(tmp_path)
    m_ok = post(board2, recipient="codex", body="Summarize Milestone 6", idempotency_key="nat-ok")
    enqueue(board2, binding, m_ok)
    worker2 = DeliveryWorker(
        board2.deliveries, NativeAntigravityAdapter(binary=str(shim_cmd), timeout=15)
    )
    worker2.start()
    worker2.stop(drain=True)

    jobs2 = board2.call("owner", "list_deliveries", {"project": "pilot"})
    ok_job = next(j for j in jobs2 if j["message_id"] == m_ok["id"])
    assert ok_job["state"] == "completed"
    assert ok_job["completion"]["summary"] == "Milestone 6 ready"
    assert ok_job["completion"]["owner_follow_up"] == "Approve PR"

    observed = json.loads(observed_file.read_text(encoding="utf-8"))
    argv = observed["argv"]
    assert "--conversation" in argv and "synthetic-exact-ID" in argv
    assert "--project" in argv and "synthetic-native-project" in argv
    assert "--mode" in argv and "plan" in argv
    assert "--sandbox" in argv
    assert "--dangerously-skip-permissions" not in argv
    assert "--continue" not in argv
    assert "--print" in argv
    assert argv.index("--print") > argv.index("--print-timeout")


def test_tray_staged_update_detection_and_backup_switch(tmp_path, monkeypatch):
    from agent_board.tray import TrayController, find_staged_update

    root = tmp_path / "AppRoot"
    cfg_dir = root / "config"
    state_dir = root / "state"
    releases_dir = root / "releases"
    cfg_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    releases_dir.mkdir(parents=True)

    cfg_path = cfg_dir / "board.json"
    cfg_path.write_text(json.dumps(config()), encoding="utf-8")
    db_path = state_dir / "board.sqlite3"
    (root / "current.txt").write_text("20261206-8\r\n", encoding="utf-8")

    def make_release(name, status="ready", stamp="2026-12-06T08:00:00+00:00"):
        rel = releases_dir / name
        (rel / "venv" / "Scripts").mkdir(parents=True)
        (rel / "venv" / "Scripts" / "pythonw.exe").write_bytes(b"stub")
        (rel / "runtime.py").write_text("pass\n", encoding="utf-8")
        if status is not None:
            (rel / "manifest.json").write_text(
                json.dumps({"status": status, "created_at": stamp}), encoding="utf-8"
            )

    make_release("20261206-8", "ready", "2026-12-06T08:00:00+00:00")
    make_release("20261206-9", "ready", "2026-12-06T09:00:00+00:00")
    make_release("20261206-broken", None)

    assert find_staged_update(root, "20261206-8") == "20261206-9"
    assert find_staged_update(root, "20261206-9") is None

    monkeypatch.setenv("AMB_RELEASE", "20261206-8")
    ctrl = TrayController(cfg_path, db_path, host="127.0.0.1", port=0)
    ok, _ = ctrl.start()
    assert ok is True
    assert ctrl.staged_update() == "20261206-9"

    upgraded, info = ctrl.upgrade_to("20261206-9", relaunch=False)
    assert upgraded is True
    assert info["release"] == "20261206-9"
    assert ctrl.state == "stopped"
    assert (root / "current.txt").read_bytes() == b"20261206-9\r\n"
    backup_dir = tmp_path / info["backup_dir"]
    assert (backup_dir / "board.json").is_file()
    assert (backup_dir / "board.sqlite3").is_file()
    assert (backup_dir / "backup.json").is_file()
    assert ctrl.run_doctor()["lock_held"] is False


def test_tray_needs_you_notifications_metadata_only(tmp_path):
    from agent_board.tray import TrayController

    cfg = config()
    cfg_path = tmp_path / "board.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # Seed a historical waiting_for_owner message BEFORE tray starts — must NOT trigger alert.
    pre_board = make_board(tmp_path)
    pre_board.call(
        "codex",
        "post_message",
        {
            "project": "pilot",
            "recipient": "owner",
            "body": "OLD-SECRET-BODY",
            "kind": "waiting_for_owner",
            "idempotency_key": "hist-1",
        },
    )

    alerts = []
    got_alert = threading.Event()

    def on_notify(title, text):
        alerts.append((title, text))
        if len(alerts) >= 2:
            got_alert.set()

    ctrl = TrayController(
        cfg_path, pre_board.path, host="127.0.0.1", port=0, on_notify=on_notify
    )
    ok, _ = ctrl.start()
    assert ok is True
    try:
        # Normal message should NOT trigger an alert.
        ctrl._board.call(
            "owner",
            "post_message",
            {
                "project": "pilot",
                "recipient": "codex",
                "body": "Normal chatter",
                "kind": "message",
                "idempotency_key": "norm-1",
            },
        )
        # waiting_for_owner and failed SHOULD trigger metadata-only alerts (never leaking body).
        ctrl._board.call(
            "codex",
            "post_message",
            {
                "project": "pilot",
                "recipient": "owner",
                "body": "SENSITIVE-BODY-TEXT",
                "kind": "waiting_for_owner",
                "idempotency_key": "wait-1",
            },
        )
        ctrl._board.call(
            "codex",
            "post_message",
            {
                "project": "pilot",
                "recipient": "owner",
                "body": "ANOTHER-SECRET-BODY",
                "kind": "failed",
                "idempotency_key": "fail-1",
            },
        )
        assert got_alert.wait(5)
    finally:
        ctrl.stop()

    assert len(alerts) == 2
    assert "Action Needed" in alerts[0][0]
    assert "pilot" in alerts[0][1]
    assert "Agent Failed" in alerts[1][0]
    combined = json.dumps(alerts)
    assert "OLD-SECRET-BODY" not in combined
    assert "SENSITIVE-BODY-TEXT" not in combined
    assert "ANOTHER-SECRET-BODY" not in combined


def test_tray_prune_in_use_and_toggle_native(tmp_path, monkeypatch):
    import shutil

    from agent_board.tray import TrayController

    root = tmp_path / "AppRoot"
    cfg_dir = root / "config"
    state_dir = root / "state"
    releases_dir = root / "releases"
    cfg_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    releases_dir.mkdir(parents=True)
    cfg_path = cfg_dir / "board.json"
    cfg_path.write_text(json.dumps(config()), encoding="utf-8")
    db_path = state_dir / "board.sqlite3"
    (root / "current.txt").write_text("20261206-7\r\n", encoding="utf-8")

    for idx in range(1, 8):
        rel = releases_dir / f"20261206-{idx}"
        (rel / "venv" / "Scripts").mkdir(parents=True)
        (rel / "venv" / "Scripts" / "pythonw.exe").write_bytes(b"stub")
        (rel / "runtime.py").write_text("pass\n", encoding="utf-8")
        (rel / "manifest.json").write_text(
            json.dumps({"status": "ready", "created_at": f"2026-12-06T0{idx}:00:00+00:00"}),
            encoding="utf-8",
        )
    bad = releases_dir / "20261206-bad"
    bad.mkdir()

    monkeypatch.setenv("AMB_RELEASE", "20261206-7")
    ctrl = TrayController(cfg_path, db_path, host="127.0.0.1", port=0)
    ok, _ = ctrl.start()
    assert ok is True
    try:
        assert ctrl.enable_native_dispatch is False
        ok2, _ = ctrl.toggle_native_dispatch()
        assert ok2 is True
        assert ctrl.enable_native_dispatch is True
        assert "Native push ON" in ctrl.status_summary()

        # Simulate release 20261206-1 locked by an old MCP bridge while 20261206-2 and bad can delete.
        real_rmtree = shutil.rmtree

        def flaky_rmtree(path, *args, **kwargs):
            if str(path).endswith("20261206-1"):
                raise PermissionError("DLL in use")
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", flaky_rmtree)
        res = ctrl.prune_old_releases(keep=5, delete_failed=True)
        assert res["removed_ready"] == ["20261206-2"]
        assert res["removed_failed"] == ["20261206-bad"]
        assert res["skipped_in_use"] == ["20261206-1"]
        assert not bad.exists()
        assert (releases_dir / "20261206-7").exists()
    finally:
        ctrl.stop()


def test_multi_provider_codex_and_claude_adapters(tmp_path):
    import sys

    from agent_board.providers import MultiProviderAdapter

    board = make_board(tmp_path)

    # Register & approve Codex and Claude bindings.
    s_codex = board.call(
        "codex",
        "register_session",
        {"project": "pilot", "provider": "codex", "native_session_id": "codex-sess-1"},
    )
    b_codex = board.call(
        "owner",
        "approve_delivery_binding",
        {
            "project": "pilot",
            "actor": "codex",
            "provider": "codex",
            "session_id": s_codex["id"],
            "workspace": str(tmp_path.resolve()),
            "native_project_id": "pilot-proj",
            "closed": True,
            "board_managed": True,
        },
    )
    s_claude = board.call(
        "hermes",
        "register_session",
        {"project": "pilot", "provider": "claude", "native_session_id": "claude-sess-1"},
    )
    b_claude = board.call(
        "owner",
        "approve_delivery_binding",
        {
            "project": "pilot",
            "actor": "hermes",
            "provider": "claude",
            "session_id": s_claude["id"],
            "workspace": str(tmp_path.resolve()),
            "native_project_id": "pilot-proj",
            "closed": True,
            "board_managed": True,
        },
    )

    obs_codex = tmp_path / "obs_codex.json"
    py_codex = tmp_path / "fake_codex.py"
    py_codex.write_text(
        "import json, sys\n"
        f"open({str(obs_codex)!r}, 'w', encoding='utf-8').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}))\n"
        "print(json.dumps({'type': 'turn.started'}))\n"
        "c = {'summary': 'Codex checked status', 'owner_follow_up': None, 'new_job': None}\n"
        "print(json.dumps({'type': 'item.completed', 'item': {'text': json.dumps(c)}}))\n",
        encoding="utf-8",
    )
    cmd_codex = tmp_path / "fake_codex.cmd"
    cmd_codex.write_text(f'@echo off\r\n"{sys.executable}" -I "{py_codex}" %*\r\n', encoding="utf-8")

    obs_claude = tmp_path / "obs_claude.json"
    py_claude = tmp_path / "fake_claude.py"
    py_claude.write_text(
        "import json, sys\n"
        f"open({str(obs_claude)!r}, 'w', encoding='utf-8').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read()}}))\n"
        "c = {'summary': 'Claude reviewed plan', 'owner_follow_up': 'Merge PR', 'new_job': None}\n"
        "print(json.dumps({'structured_output': c}))\n",
        encoding="utf-8",
    )
    cmd_claude = tmp_path / "fake_claude.cmd"
    cmd_claude.write_text(
        f'@echo off\r\n"{sys.executable}" -I "{py_claude}" %*\r\n', encoding="utf-8"
    )

    m1 = post(board, recipient="codex", body="Check codex status", idempotency_key="mp-1")
    m2 = post(board, recipient="hermes", body="Check claude plan", idempotency_key="mp-2")
    board.call(
        "owner",
        "enqueue_delivery",
        {
            "project": "pilot",
            "actor": "codex",
            "provider": "codex",
            "binding_id": b_codex["id"],
            "message_id": m1["id"],
        },
    )
    board.call(
        "owner",
        "enqueue_delivery",
        {
            "project": "pilot",
            "actor": "hermes",
            "provider": "claude",
            "binding_id": b_claude["id"],
            "message_id": m2["id"],
        },
    )

    adapter = MultiProviderAdapter(
        codex_bin=str(cmd_codex), claude_bin=str(cmd_claude), timeout=15
    )
    worker = DeliveryWorker(board.deliveries, adapter)
    worker.start()
    worker.stop(drain=True)

    jobs = {j["message_id"]: j for j in board.call("owner", "list_deliveries", {"project": "pilot"})}
    assert jobs[m1["id"]]["state"] == "completed"
    assert jobs[m1["id"]]["completion"]["summary"] == "Codex checked status"
    assert jobs[m2["id"]]["state"] == "completed"
    assert jobs[m2["id"]]["completion"]["summary"] == "Claude reviewed plan"

    c_argv = json.loads(obs_codex.read_text(encoding="utf-8"))["argv"]
    assert c_argv[:4] == ["exec", "resume", "codex-sess-1", "--sandbox"]
    assert "read-only" in c_argv
    assert "--full-auto" not in c_argv

    cl_argv = json.loads(obs_claude.read_text(encoding="utf-8"))["argv"]
    assert "--resume" in cl_argv and "claude-sess-1" in cl_argv
    assert "--permission-mode" in cl_argv and "plan" in cl_argv
    assert "--dangerously-skip-permissions" not in cl_argv


def test_grok_build_cursor_bind_cli_and_tray_mutex(tmp_path):
    import os
    import sys

    from agent_board.operator import bind_cli_session
    from agent_board.providers import MultiProviderAdapter
    from agent_board.tray import TraySingleInstance

    cfg = config()
    cfg_path = tmp_path / "board.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    board = make_board(tmp_path)

    obs = tmp_path / "obs_grok.json"
    py_shim = tmp_path / "fake_cursor_agent.py"
    py_shim.write_text(
        "import json, sys\n"
        f"open({str(obs)!r}, 'w', encoding='utf-8').write(json.dumps({{'argv': sys.argv[1:]}}))\n"
        "c = {'summary': 'Grok Build checked repo', 'owner_follow_up': None, 'new_job': None}\n"
        "print(json.dumps({'result': json.dumps(c)}))\n",
        encoding="utf-8",
    )
    cmd_shim = tmp_path / "fake_cursor_agent.cmd"
    cmd_shim.write_text(
        f'@echo off\r\n"{sys.executable}" -I "{py_shim}" %*\r\n', encoding="utf-8"
    )

    with running(board) as origin:
        bound = bind_cli_session(
            project="pilot",
            actor="codex",
            provider="grok-build",
            workspace=tmp_path,
            native_session_id="grok-sess-42",
            config_path=cfg_path,
            board_url=origin,
        )
    assert bound["provider"] == "grok-build"
    assert bound["binding_id"]
    assert cfg["actors"]["owner"]["token"] not in json.dumps(bound)

    msg = post(board, recipient="codex", body="Check grok status", idempotency_key="gb-1")
    board.call(
        "owner",
        "enqueue_delivery",
        {
            "project": "pilot",
            "actor": "codex",
            "provider": "grok-build",
            "binding_id": bound["binding_id"],
            "message_id": msg["id"],
        },
    )
    adapter = MultiProviderAdapter(grok_build_bin=str(cmd_shim), timeout=15)
    worker = DeliveryWorker(board.deliveries, adapter)
    worker.start()
    worker.stop(drain=True)

    jobs = board.call("owner", "list_deliveries", {"project": "pilot"})
    assert jobs[0]["state"] == "completed"
    assert jobs[0]["completion"]["summary"] == "Grok Build checked repo"

    argv = json.loads(obs.read_text(encoding="utf-8"))["argv"]
    assert "--resume" in argv and "grok-sess-42" in argv
    assert "--trust" in argv
    assert "--mode" in argv and "plan" in argv
    if os.name != "nt":
        assert "--sandbox" in argv and "enabled" in argv
    assert "--force" not in argv and "--yolo" not in argv

    if os.name == "nt":
        m1 = TraySingleInstance(tmp_path / "board.sqlite3")
        m2 = TraySingleInstance(tmp_path / "board.sqlite3")
        assert m1.acquire() is True
        assert m2.acquire() is False
        m1.release()
        assert m2.acquire() is True
        m2.release()


def test_list_bindings_and_owner_mcp_mode(tmp_path):
    from agent_board.bridge import bridge_tool_specs

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)

    # Non-owner is denied list_bindings.
    with pytest.raises(BoardError) as exc:
        board.call("codex", "list_bindings", {"project": "pilot"})
    assert exc.value.status == 403

    bindings = board.call("owner", "list_bindings", {"project": "pilot"})
    assert len(bindings) == 1
    assert bindings[0]["id"] == binding["id"]
    assert bindings[0]["actor"] == "codex"
    assert bindings[0]["provider"] == "antigravity"
    dumped = json.dumps(bindings)
    assert "synthetic-exact-ID" not in dumped
    assert "synthetic-native-project" not in dumped
    assert str(tmp_path) not in dumped

    agent_specs, _ = bridge_tool_specs(owner_mode=False)
    assert "enqueue_delivery" not in agent_specs
    assert "list_bindings" not in agent_specs

    owner_specs, owner_descs = bridge_tool_specs(owner_mode=True)
    for expected in (
        "list_bindings",
        "enqueue_delivery",
        "list_deliveries",
        "delivery_health",
        "get_delivery_events",
        "cancel_delivery",
        "reconcile_delivery",
    ):
        assert expected in owner_specs
        assert expected in owner_descs
    assert "approve_delivery_binding" not in owner_specs








