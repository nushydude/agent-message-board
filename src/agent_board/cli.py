"""Explicit foreground processes only; no autostart or agent configuration edits."""

import argparse
import asyncio
import json
from pathlib import Path


def main():
    from . import runtime_version

    info = runtime_version()
    parser = argparse.ArgumentParser(description="Local authenticated agent message board")
    parser.add_argument(
        "--version",
        action="version",
        version=f"agent-message-board {info['version']} (release: {info['release']})",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Run foreground loopback HTTP service")
    serve.add_argument("--config", type=Path, required=True)
    serve.add_argument("--db", type=Path, required=True)
    serve.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"])
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument(
        "--enable-native-dispatch",
        action="store_true",
        help="Opt in to native agy CLI dispatch (--mode plan --sandbox) for approved bindings",
    )
    serve.add_argument("--agy-bin", default=None, help="Explicit path to agy executable")
    serve.add_argument("--codex-bin", default=None, help="Explicit path to codex executable")
    serve.add_argument("--claude-bin", default=None, help="Explicit path to claude executable")
    serve.add_argument("--cursor-bin", default=None, help="Explicit path to cursor-agent executable")
    serve.add_argument(
        "--grok-build-bin", default=None, help="Explicit path to grok-build/cursor-agent executable"
    )
    serve.add_argument("--native-timeout", type=int, default=120)
    tray = commands.add_parser("tray", help="Run Windows system tray host for the board service")
    tray.add_argument("--config", type=Path, required=True)
    tray.add_argument("--db", type=Path, required=True)
    tray.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"])
    tray.add_argument("--port", type=int, default=18765)
    tray.add_argument(
        "--enable-native-dispatch",
        action="store_true",
        help="Opt in to native CLI dispatch (plan/read-only sandbox) for approved bindings",
    )
    tray.add_argument("--agy-bin", default=None, help="Explicit path to agy executable")
    tray.add_argument("--codex-bin", default=None, help="Explicit path to codex executable")
    tray.add_argument("--claude-bin", default=None, help="Explicit path to claude executable")
    tray.add_argument("--cursor-bin", default=None, help="Explicit path to cursor-agent executable")
    tray.add_argument(
        "--grok-build-bin", default=None, help="Explicit path to grok-build/cursor-agent executable"
    )
    tray.add_argument("--native-timeout", type=int, default=120)
    mcp_parser = commands.add_parser(
        "mcp", help="Run stdio MCP bridge using AGENT_BOARD_URL and AGENT_BOARD_TOKEN"
    )
    mcp_parser.add_argument(
        "--owner",
        action="store_true",
        help="Also expose owner-only delivery tools (for owner front-door clients like Hermes)",
    )
    doc = commands.add_parser("doctor", help="Run read-only diagnostics on config and database")
    doc.add_argument("--config", type=Path, required=True)
    doc.add_argument("--db", type=Path, required=True)

    diff = commands.add_parser("config-diff", help="Dry-run directory diff against existing DB")
    diff.add_argument("--config", type=Path, required=True)
    diff.add_argument("--db", type=Path, required=True)

    bind = commands.add_parser(
        "bind-cli",
        help="Register a dedicated CLI session and approve its delivery binding in one step",
    )
    bind.add_argument("--project", required=True)
    bind.add_argument("--actor", required=True)
    bind.add_argument(
        "--provider",
        required=True,
        choices=["antigravity", "codex", "claude", "grok-build", "cursor"],
    )
    bind.add_argument("--workspace", type=Path, required=True)
    bind.add_argument("--native-session-id", default=None)
    bind.add_argument("--native-project-id", default=None)
    bind.add_argument("--label", default=None)
    bind.add_argument("--config", type=Path, default=None)
    bind.add_argument("--url", default=None)
    bind.add_argument("--binary", default=None)

    owner = commands.add_parser(
        "owner", help="Owner loopback CLI helpers (uses AGENT_BOARD_URL and AGENT_BOARD_TOKEN)"
    )
    owner_sub = owner.add_subparsers(dest="owner_command", required=True)
    p_health = owner_sub.add_parser("health", help="Inspect delivery worker health for a project")
    p_health.add_argument("--project", required=True)
    p_deliv = owner_sub.add_parser("deliveries", help="List project deliveries")
    p_deliv.add_argument("--project", required=True)
    p_events = owner_sub.add_parser("events", help="Inspect audit events for a delivery")
    p_events.add_argument("--project", required=True)
    p_events.add_argument("--delivery-id", required=True)
    p_cancel = owner_sub.add_parser("cancel", help="Cancel a queued delivery")
    p_cancel.add_argument("--project", required=True)
    p_cancel.add_argument("--delivery-id", required=True)
    p_cancel.add_argument("--reason", default=None)
    p_rec = owner_sub.add_parser("reconcile", help="Reconcile an uncertain delivery and unfence")
    p_rec.add_argument("--project", required=True)
    p_rec.add_argument("--delivery-id", required=True)
    p_rec.add_argument(
        "--resolution",
        required=True,
        choices=["confirmed_completed", "confirmed_not_run", "abandoned"],
    )
    p_rec.add_argument("--note", required=True)
    p_post = owner_sub.add_parser("post", help="Post an owner message with explicit recipient")
    p_post.add_argument("--project", required=True)
    p_post.add_argument("--recipient", required=True)
    p_post.add_argument("--body", required=True)
    p_post.add_argument("--thread-id", default=None)
    p_post.add_argument("--reply-to", default=None)
    p_post.add_argument("--kind", default="message")
    p_post.add_argument("--idempotency-key", default=None)

    args = parser.parse_args()
    if args.command == "mcp":
        from .bridge import run_bridge

        asyncio.run(run_bridge(owner_mode=args.owner))
    elif args.command == "tray":
        from .tray import run_tray

        run_tray(
            args.config,
            args.db,
            host=args.host,
            port=args.port,
            enable_native_dispatch=args.enable_native_dispatch,
            agy_bin=args.agy_bin,
            native_timeout=args.native_timeout,
        )
    elif args.command == "doctor":
        import sys

        from .operator import doctor

        report = doctor(args.config, args.db)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        if not report["ok"]:
            sys.exit(1)
    elif args.command == "config-diff":
        from .operator import config_diff

        print(json.dumps(config_diff(args.config, args.db), indent=2, ensure_ascii=False))
    elif args.command == "bind-cli":
        from .operator import bind_cli_session

        res = bind_cli_session(
            project=args.project,
            actor=args.actor,
            provider=args.provider,
            workspace=args.workspace,
            native_session_id=args.native_session_id,
            native_project_id=args.native_project_id,
            label=args.label,
            config_path=args.config,
            board_url=args.url,
            binary=args.binary,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.command == "owner":
        from .operator import build_post_args, owner_call

        if args.owner_command == "health":
            res = owner_call("delivery_health", {"project": args.project})
        elif args.owner_command == "deliveries":
            res = owner_call("list_deliveries", {"project": args.project})
        elif args.owner_command == "events":
            res = owner_call(
                "get_delivery_events", {"project": args.project, "delivery_id": args.delivery_id}
            )
        elif args.owner_command == "cancel":
            payload = {"project": args.project, "delivery_id": args.delivery_id}
            if args.reason is not None:
                payload["reason"] = args.reason
            res = owner_call("cancel_delivery", payload)
        elif args.owner_command == "reconcile":
            res = owner_call(
                "reconcile_delivery",
                {
                    "project": args.project,
                    "delivery_id": args.delivery_id,
                    "resolution": args.resolution,
                    "note": args.note,
                },
            )
        else:
            res = owner_call(
                "post_message",
                build_post_args(
                    project=args.project,
                    recipient=args.recipient,
                    body=args.body,
                    thread_id=args.thread_id,
                    reply_to=args.reply_to,
                    kind=args.kind,
                    idempotency_key=args.idempotency_key,
                ),
            )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        from .delivery import DeliveryWorker
        from .http import bind_server, make_server
        from .ownership import DatabaseOwnership
        from .store import Board

        config = json.loads(args.config.read_text(encoding="utf-8"))
        args.db.parent.mkdir(parents=True, exist_ok=True)
        ownership = DatabaseOwnership(args.db).acquire()
        server = None
        worker = None
        requests_stopped = False
        try:
            server = bind_server(args.host, args.port)
            # Requests retain the server, and therefore the token, if joining
            # them is interrupted. Never rely only on a main-stack reference.
            server.database_ownership = ownership
            board = Board(args.db, config, ownership=ownership)
            make_server(board, args.host, args.port, bound_server=server)
            if args.enable_native_dispatch:
                from .providers import MultiProviderAdapter

                adapter = MultiProviderAdapter(
                    agy_bin=args.agy_bin,
                    codex_bin=args.codex_bin,
                    claude_bin=args.claude_bin,
                    cursor_bin=args.cursor_bin,
                    grok_build_bin=args.grok_build_bin,
                    timeout=args.native_timeout,
                )
                worker = DeliveryWorker(board.deliveries, adapter, ownership=ownership)
            else:
                worker = DeliveryWorker(board.deliveries, ownership=ownership)
            worker.start()
            print(
                json.dumps(
                    {
                        "url": f"http://127.0.0.1:{server.server_port}",
                        "version": info["version"],
                        "release": info["release"],
                    }
                ),
                flush=True,
            )
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            try:
                if server is not None:
                    server.server_close()
                requests_stopped = True
            finally:
                try:
                    if worker is not None:
                        worker.stop()
                finally:
                    # A timed-out worker can still write; retain ownership until
                    # a later stop succeeds or the process exits.
                    worker_stopped = (
                        worker is None or worker.thread is None or not worker.thread.is_alive()
                    )
                    if requests_stopped and worker_stopped:
                        ownership.close()


if __name__ == "__main__":
    main()
