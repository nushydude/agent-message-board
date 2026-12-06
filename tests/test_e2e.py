"""Real subprocess service and two official SDK stdio clients; synthetic-only env."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_board import config

ROOT = Path(__file__).resolve().parents[1]


def isolated_env(tmp_path):
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC"}
    }
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR"):
        env[name] = str(tmp_path)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def start_service(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(config()), encoding="utf-8")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agent_board.cli",
            "serve",
            "--config",
            str(cfg),
            "--db",
            str(tmp_path / "board.db"),
            "--port",
            "0",
        ],
        cwd=ROOT,
        env=isolated_env(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    # Startup line is bounded by a helper thread to avoid hanging on failed startup.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor() as pool:
        future = pool.submit(process.stdout.readline)
        try:
            line = future.result(timeout=15)
        except Exception:
            process.terminate()
            process.wait(timeout=10)
            raise
    if not line:
        _, stderr = process.communicate(timeout=10)
        raise AssertionError(f"service failed: {stderr}")
    return process, json.loads(line)["url"]


async def connect_identity(tmp_path, url, actor):
    env = isolated_env(tmp_path)
    env["AGENT_BOARD_URL"] = url
    env["AGENT_BOARD_TOKEN"] = config()["actors"][actor]["token"]
    return StdioServerParameters(
        command=sys.executable, args=["-m", "agent_board.cli", "mcp"], env=env, cwd=ROOT
    )


async def run_roundtrip(tmp_path, url):
    owner_params = await connect_identity(tmp_path, url, "owner")
    codex_params = await connect_identity(tmp_path, url, "codex")
    async with (  # noqa: SIM117 - group transports before dependent protocol sessions
        stdio_client(owner_params) as (oread, owrite),
        stdio_client(codex_params) as (cread, cwrite),
    ):
        async with ClientSession(oread, owrite) as owner, ClientSession(cread, cwrite) as codex:
            await owner.initialize()
            await codex.initialize()
            tools = {t.name for t in (await codex.list_tools()).tools}
            assert {
                "list_projects",
                "get_project",
                "list_inbox",
                "read_thread",
                "post_message",
                "ack_message",
                "register_session",
                "list_sessions",
            } <= tools
            result = await owner.call_tool(
                "post_message",
                {"project": "pilot", "body": "Read-only question", "idempotency_key": "e2e-first"},
            )
            assert not result.isError
            first = json.loads(result.content[0].text)
            assert first["sender"] == "owner" and first["recipient"] == "codex"
            dup = await owner.call_tool(
                "post_message",
                {"project": "pilot", "body": "Read-only question", "idempotency_key": "e2e-first"},
            )
            assert json.loads(dup.content[0].text)["id"] == first["id"]
            conflict = await owner.call_tool(
                "post_message",
                {"project": "pilot", "body": "changed", "idempotency_key": "e2e-first"},
            )
            assert conflict.isError
            denied = await codex.call_tool("get_project", {"project": "private"})
            assert denied.isError and "not found" in denied.content[0].text
            spoof = await codex.call_tool(
                "post_message",
                {
                    "project": "pilot",
                    "body": "spoof",
                    "idempotency_key": "spoof",
                    "sender": "owner",
                },
            )
            assert spoof.isError
            read = await codex.call_tool("read_thread", {"thread_id": first["thread_id"]})
            assert json.loads(read.content[0].text)["messages"][0]["acknowledged_at"] is None
            ack = await codex.call_tool("ack_message", {"message_id": first["id"]})
            assert json.loads(ack.content[0].text)["acknowledged_at"]
            reply = await codex.call_tool(
                "post_message",
                {
                    "project": "pilot",
                    "thread_id": first["thread_id"],
                    "reply_to": first["id"],
                    "body": "Read-only result",
                    "kind": "answered",
                    "idempotency_key": "e2e-reply",
                },
            )
            assert not reply.isError
            assert json.loads(reply.content[0].text)["recipient"] == "owner"
            registered = await codex.call_tool(
                "register_session",
                {
                    "project": "pilot",
                    "provider": "codex",
                    "native_session_id": "synthetic-exact-session",
                    "label": "Pilot session",
                },
            )
            assert not registered.isError
            listed = await owner.call_tool("list_sessions", {"project": "pilot"})
            assert "native_session_id" not in json.loads(listed.content[0].text)[0]
            return first


async def check_restart(tmp_path, url, first):
    params = await connect_identity(tmp_path, url, "owner")
    async with stdio_client(params) as (read, write), ClientSession(read, write) as owner:
        await owner.initialize()
        result = await owner.call_tool("read_thread", {"thread_id": first["thread_id"]})
        messages = json.loads(result.content[0].text)["messages"]
        assert len(messages) == 2 and messages[0]["acknowledged_at"]
        assert messages[1]["kind"] == "answered"
        sessions = await owner.call_tool("list_sessions", {"project": "pilot"})
        assert len(json.loads(sessions.content[0].text)) == 1


def stop(process):
    process.terminate()
    process.communicate(timeout=10)
    assert process.poll() is not None


def test_real_mcp_two_identities_restart(tmp_path):
    process, url = start_service(tmp_path)
    try:
        first = asyncio.run(run_roundtrip(tmp_path, url))
    finally:
        stop(process)
    process, url = start_service(tmp_path)
    try:
        asyncio.run(check_restart(tmp_path, url, first))
    finally:
        stop(process)
