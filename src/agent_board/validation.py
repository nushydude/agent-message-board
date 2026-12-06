"""Shared strict argument contract, enforced on the HTTP boundary and store."""

from .store import BoardError

SPECS = {
    "register_session": ({"project": 80, "provider": 80, "native_session_id": 512}, {"label": 120}),
    "list_sessions": ({"project": 80}, {"include_native": "boolean"}),
    "list_threads": ({"project": 80}, {"limit": ("integer", 1, 500)}),
    "list_projects": ({}, {}),
    "get_project": ({"project": 80}, {}),
    "list_inbox": ({}, {"project": 80, "unread_only": "boolean", "limit": ("integer", 1, 500)}),
    "read_thread": ({"thread_id": 80}, {"since_message_id": 80}),
    "post_message": (
        {"project": 80, "body": 16000, "idempotency_key": 128},
        {"thread_id": 80, "recipient": 80, "reply_to": 80, "kind": 30},
    ),
    "ack_message": ({"message_id": 80}, {}),
}


def validate(tool, args):
    from .delivery import OWNER_SPECS

    specs = SPECS | OWNER_SPECS
    if tool not in specs:
        raise BoardError("unknown tool", 404)
    if not isinstance(args, dict):
        raise BoardError("arguments must be an object")
    required, optional = specs[tool]
    if args.keys() - (required.keys() | optional.keys()):
        raise BoardError("unknown arguments")
    for key, limit in (required | optional).items():
        if key not in args or args[key] is None:
            if key in required:
                raise BoardError(f"missing {key}")
            continue
        if limit == "boolean":
            if not isinstance(args[key], bool):
                raise BoardError(f"invalid {key}")
            continue
        if isinstance(limit, tuple) and limit[0] == "integer":
            _, low, high = limit
            if isinstance(args[key], bool) or not isinstance(args[key], int) or not (low <= args[key] <= high):
                raise BoardError(f"invalid {key}")
            continue
        if not isinstance(args[key], str) or not args[key].strip() or len(args[key]) > limit:
            raise BoardError(f"invalid {key}")
    if args.get("kind", "message") not in (
        "message",
        "reply",
        "waiting_for_owner",
        "answered",
        "failed",
    ):
        raise BoardError("invalid kind")
