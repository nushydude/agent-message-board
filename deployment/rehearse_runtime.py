"""Scratch-only real CMD + MCP pipe check; run with the selected release's Python -I."""
import argparse
import asyncio
import json
import os
import secrets
import tempfile
import threading
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_board.http import make_server
from agent_board.store import Board


async def exercise(root, url, token):
    env = {**os.environ, "AGENT_BOARD_URL": url, "AGENT_BOARD_TOKEN": token,
           "AMB_RELEASE": "invalid-inherited-value", "PYTHONPATH": "C:/does-not-exist"}
    params = StdioServerParameters(command="cmd.exe", args=["/d", "/c", str(root / "launch.cmd"), "mcp"],
                                   cwd=str(root.parent), env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        tools = {tool.name for tool in (await client.list_tools()).tools}
        assert {"list_projects", "post_message", "read_thread"} <= tools
        result = await client.call_tool("post_message", {"project": "smoke", "body": "CMD pipe fixture",
                                                        "idempotency_key": "cmd-pipe-smoke"})
        assert not result.isError, result
        posted = json.loads(result.content[0].text)
        result = await client.call_tool("read_thread", {"thread_id": posted["thread_id"]})
        assert not result.isError and "CMD pipe fixture" in result.content[0].text
        return posted


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    root = parser.parse_args().root.resolve()
    scratch = (Path.home() / "AppData/Local/hermes/cache/scratch").resolve()
    if not root.is_relative_to(scratch):
        parser.error("rehearsal is permitted only under Hermes scratch")
    with tempfile.TemporaryDirectory(prefix="amb-pipe-", dir=scratch) as directory:
        token = secrets.token_urlsafe(32)
        config = {"actors": {"owner": {"token": token, "owner": True},
                             "agent": {"token": secrets.token_urlsafe(32)}},
                  "projects": [{"slug": "smoke", "name": "Smoke", "default_agent": "agent",
                                "grants": {"owner": "owner", "agent": "agent"}}]}
        db = Path(directory) / "board.sqlite3"
        server = make_server(Board(db, config), "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            posted = asyncio.run(asyncio.wait_for(
                exercise(root, f"http://127.0.0.1:{server.server_port}", token), timeout=40))
            assert Board(db, config).call("owner", "read_thread", {"thread_id": posted["thread_id"]})["messages"]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)
    print("REAL CMD/MCP PASS: initialize, tool discovery, authenticated post/read, durable reopen; scratch data only.")


if __name__ == "__main__":
    main()
