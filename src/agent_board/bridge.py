"""One stdio bridge per bearer identity, forwarding to the same authenticated API."""

import json
import os
from urllib.parse import urlsplit

import httpx
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from .validation import SPECS

DESCRIPTIONS = {
    "list_threads": "Read project thread summaries and status without message bodies or acknowledgement.",
    "list_projects": "List directory entries granted to this authenticated actor.",
    "get_project": "Read routing and approved project metadata.",
    "list_inbox": "List messages addressed to this actor; reading does not acknowledge.",
    "read_thread": "Read ordered project thread messages without acknowledgement.",
    "post_message": "Store a message only; never dispatch or execute. Reuse an idempotency key on retry.",
    "ack_message": "Explicitly accept an addressed message; does not run an agent.",
    "register_session": "Register an explicitly selected exact native session; no routing or resumability promise.",
    "list_sessions": "List project session metadata. Native IDs opt-in and restricted to own or owner.",
}


def bridge_settings():
    url = os.environ.get("AGENT_BOARD_URL", "http://127.0.0.1:8765")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or not parsed.port
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError("AGENT_BOARD_URL must be http://127.0.0.1:PORT")
    token = os.environ.get("AGENT_BOARD_TOKEN", "")
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError(
            "AGENT_BOARD_TOKEN must be an ASCII bearer token of at least 32 characters"
        )
    return url.rstrip("/"), token


async def run_bridge():
    url, token = bridge_settings()
    server = Server("agent-message-board")

    @server.list_tools()
    async def list_tools():
        tools = []
        for name, (required, optional) in SPECS.items():
            properties = {}
            for key, limit in (required | optional).items():
                if limit == "boolean":
                    properties[key] = {"type": "boolean"}
                elif isinstance(limit, tuple) and limit[0] == "integer":
                    properties[key] = {"type": "integer", "minimum": limit[1], "maximum": limit[2]}
                else:
                    properties[key] = {"type": "string", "minLength": 1, "maxLength": limit}
            tools.append(
                types.Tool(
                    name=name,
                    description=DESCRIPTIONS[name],
                    inputSchema={
                        "type": "object",
                        "properties": properties,
                        "required": list(required),
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(
                        readOnlyHint=name.startswith(("list_", "get_", "read_")),
                        destructiveHint=False,
                        openWorldHint=False,
                    ),
                )
            )
        return tools

    async with httpx.AsyncClient(trust_env=False, timeout=15, follow_redirects=False) as client:

        @server.call_tool()
        async def call_tool(name, arguments):
            try:
                response = await client.post(
                    f"{url}/tools/{name}",
                    json=arguments or {},
                    headers={"Authorization": "Bearer " + token},
                )
                payload = response.json()
                if response.status_code != 200:
                    return types.CallToolResult(
                        isError=True,
                        content=[
                            types.TextContent(
                                type="text", text=payload.get("error", "board request failed")
                            )
                        ],
                    )
                return [
                    types.TextContent(
                        type="text", text=json.dumps(payload["result"], ensure_ascii=False)
                    )
                ]
            except httpx.HTTPError, ValueError, KeyError:
                return types.CallToolResult(
                    isError=True,
                    content=[
                        types.TextContent(
                            type="text",
                            text="board unavailable or invalid response; retry with same idempotency key",
                        )
                    ],
                )

        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
