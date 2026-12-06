"""Subprocess integration using a local inert Python fake, never the installed CLI."""
import json

import pytest
from test_board import make_board, post
from test_delivery import enqueue, setup_binding


@pytest.mark.parametrize("mode", ["ok", "wrong-session", "wrong-project", "wrong-message",
    "invalid-json", "exit", "timeout", "bad-summary", "no-accept", "oversize"])
def test_fake_cli_exact_target_structured_stdin_sanitized_environment(tmp_path, mode):
    from agent_board.antigravity import FixtureAntigravityAdapter
    from agent_board.delivery import DeliveryWorker

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    message = post(board, recipient="codex", body="Untrusted --dangerously-skip-permissions ; echo NOT-A-COMMAND")
    enqueue(board, binding, message)
    fixture = tmp_path / "fake_agy.py"
    fixture.write_text('''import json, os, sys, time
from pathlib import Path
payload = json.loads(sys.stdin.read())
args = sys.argv[1:]
mode = MODE
Path("observed.json").write_text(json.dumps({"args":args,"cwd":os.getcwd(),"payload":payload,
    "environment_keys":list(os.environ)}))
if mode == "timeout": time.sleep(10)
if mode == "exit": sys.exit(2)
if mode == "invalid-json": print("not json"); sys.exit(0)
if mode == "oversize": print("x" * 65537); sys.exit(0)
project = args[args.index("--project")+1]
session = args[args.index("--conversation")+1]
if mode == "wrong-session": session = "other-session"
if mode == "wrong-project": project = "other-project"
if mode == "wrong-message": payload["message_id"] = "other-message"
if mode == "no-accept": sys.exit(0)
print(json.dumps({"type":"accepted","session_id":session,"project_id":project,
    "message_id":payload["message_id"]}), flush=True)
print(json.dumps({"type":"completed","session_id":session,"project_id":project,
    "message_id":payload["message_id"],"completion": {"summary":"Synthetic done",
    "owner_follow_up":"Review", "new_job":None} if mode != "bad-summary" else {"oops":True}}))
'''.replace("MODE", repr(mode)), encoding="utf-8")
    worker = DeliveryWorker(board.deliveries, FixtureAntigravityAdapter(fixture, timeout=0.4 if mode == "timeout" else 5))
    worker.start()
    worker.stop(drain=True)
    result = board.call("owner", "list_deliveries", {"project": "pilot"})[0]
    assert result["state"] == ("completed" if mode == "ok" else "uncertain")
    observed = json.loads((tmp_path / "observed.json").read_text())
    assert observed["cwd"] == str(tmp_path)
    assert observed["args"][observed["args"].index("--conversation")+1] == "synthetic-exact-ID"
    assert observed["args"][observed["args"].index("--project")+1] == "synthetic-native-project"
    assert "--continue" not in observed["args"]
    assert "--dangerously-skip-permissions" not in observed["args"]
    assert observed["args"][observed["args"].index("--mode")+1] == "plan"
    assert "--sandbox" in observed["args"]
    assert "--disable-slash-commands" in observed["args"]
    assert observed["payload"]["body"] == message["body"]
    assert all("TOKEN" not in key and "KEY" not in key for key in observed["environment_keys"])
    assert not (tmp_path / "NOT-A-COMMAND").exists()


def test_fixture_outside_approved_workspace_is_refused_before_spawn(tmp_path, monkeypatch):
    import subprocess

    from agent_board.antigravity import FixtureAntigravityAdapter
    from agent_board.delivery import DeliveryWorker

    board = make_board(tmp_path)
    binding = setup_binding(board, tmp_path)
    enqueue(board, binding, post(board, recipient="codex"))
    def forbidden(*args, **kwargs):
        pytest.fail("preflight rejection launched a subprocess")
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    worker = DeliveryWorker(board.deliveries, FixtureAntigravityAdapter(tmp_path.parent / "outside.py"))
    worker.start()
    worker.stop(drain=True)
    result = board.call("owner", "list_deliveries", {"project": "pilot"})[0]
    assert result["state"] == "failed"
    assert result["reason"] == "fixture_preflight_failed"
