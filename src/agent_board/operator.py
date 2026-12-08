"""Read-only diagnostics, config dry-run diff, and loopback owner CLI helpers."""

import json
import sqlite3
import uuid
from pathlib import Path

import httpx

from .bridge import bridge_settings
from .config import validate_config
from .ownership import DatabaseOwnership


def _readonly_connect(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def doctor(config_path, db_path):
    """Run non-destructive diagnostics on config, database, and ownership lock."""
    issues = []
    report = {
        "ok": True,
        "config_valid": False,
        "actor_count": 0,
        "project_count": 0,
        "db_exists": False,
        "db_integrity": None,
        "journal_mode": None,
        "lock_held": None,
        "issues": issues,
    }
    try:
        raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
        validated = validate_config(raw)
        report["config_valid"] = True
        report["actor_count"] = len(validated["actors"])
        report["project_count"] = len(validated["projects"])
    except Exception as exc:  # noqa: BLE001
        issues.append(f"config error: {exc}")

    db_file = Path(db_path)
    if db_file.exists():
        report["db_exists"] = True
        try:
            db = _readonly_connect(db_file)
            try:
                integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
                report["db_integrity"] = integrity
                if integrity != "ok":
                    issues.append(f"database integrity check failed: {integrity}")
                report["journal_mode"] = db.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                db.close()
        except sqlite3.Error as exc:
            issues.append(f"database read error: {exc}")

        lock_file = Path(str(db_file.resolve()) + ".delivery.lock")
        if lock_file.exists():
            try:
                with DatabaseOwnership(db_file):
                    report["lock_held"] = False
            except RuntimeError:
                report["lock_held"] = True
        else:
            report["lock_held"] = False
    else:
        issues.append("database file does not exist yet")

    report["ok"] = report["config_valid"] and (
        not report["db_exists"] or report["db_integrity"] == "ok"
    )
    return report


def config_diff(config_path, db_path):
    """Preview directory changes between a config file and an existing database without writing."""
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    validated = validate_config(raw)
    proposed = {p["slug"]: p for p in validated["projects"]}
    current = {}
    db_file = Path(db_path)
    if db_file.exists():
        db = _readonly_connect(db_file)
        try:
            tables = {
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='projects'"
                )
            }
            if "projects" in tables:
                for row in db.execute("SELECT slug, data FROM projects"):
                    current[row["slug"]] = json.loads(row["data"])
        finally:
            db.close()

    added = sorted(proposed.keys() - current.keys())
    removed = sorted(current.keys() - proposed.keys())
    changed = []
    unchanged = []
    for slug in sorted(proposed.keys() & current.keys()):
        if json.dumps(current[slug], sort_keys=True) != json.dumps(proposed[slug], sort_keys=True):
            changed.append({"slug": slug, "before": current[slug], "after": proposed[slug]})
        else:
            unchanged.append(slug)
    return {
        "added": [proposed[s] for s in added],
        "removed": [current[s] for s in removed],
        "changed": changed,
        "unchanged": unchanged,
    }


def owner_call(tool, args):
    """Call an authenticated loopback board tool using AGENT_BOARD_URL and AGENT_BOARD_TOKEN."""
    url, token = bridge_settings()
    with httpx.Client(trust_env=False, timeout=15, follow_redirects=False) as client:
        response = client.post(
            f"{url}/tools/{tool}",
            json=args,
            headers={"Authorization": "Bearer " + token},
        )
    payload = response.json()
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}: {payload.get('error', 'request failed')}")
    return payload["result"]


def build_post_args(
    *,
    project,
    recipient,
    body,
    thread_id=None,
    reply_to=None,
    kind="message",
    idempotency_key=None,
):
    args = {
        "project": project,
        "recipient": recipient,
        "body": body,
        "idempotency_key": idempotency_key or f"owner-{uuid.uuid4()}",
        "kind": kind,
    }
    if thread_id:
        args["thread_id"] = thread_id
    if reply_to:
        args["reply_to"] = reply_to
    return args


def _tool_post(url, token, tool, args):
    with httpx.Client(trust_env=False, timeout=15, follow_redirects=False) as client:
        response = client.post(
            f"{url.rstrip('/')}/tools/{tool}",
            json=args,
            headers={"Authorization": "Bearer " + token},
        )
    payload = response.json()
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}: {payload.get('error', 'request failed')}")
    return payload["result"]


def _seed_native_session(provider, workspace, binary=None):
    """Create one fresh dedicated CLI session in plan/sandbox mode and return its exact ID."""
    import shutil
    import subprocess

    prompt = "Initialize dedicated board-managed session. Reply with ONLY the word READY."
    if provider == "antigravity":
        exe = binary or shutil.which("agy")
        if not exe:
            raise RuntimeError("agy executable not found on PATH; supply --binary or --native-session-id")
        cmd = [
            exe,
            "--new-project",
            "--mode",
            "plan",
            "--sandbox",
            "--print-timeout",
            "45s",
            "--output-format",
            "json",
            "--print",
            prompt,
        ]
    elif provider in ("cursor", "grok-build"):
        import os

        exe = binary or shutil.which("cursor-agent") or shutil.which("agent")
        if not exe:
            raise RuntimeError(
                "cursor-agent executable not found on PATH; supply --binary or --native-session-id"
            )
        cmd = [exe, "--trust", "--mode", "plan"]
        if os.name != "nt":
            cmd.extend(["--sandbox", "enabled"])
        cmd.extend(["--workspace", str(workspace), "--print", "--output-format", "json", prompt])
    else:
        raise RuntimeError(
            f"automatic session seeding is not supported for {provider}; supply --native-session-id"
        )
    res = subprocess.run(
        cmd,
        cwd=str(workspace),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        detail = next(
            (line.strip() for line in (res.stderr or "").splitlines() if line.strip()),
            "",
        )
        suffix = f": {detail[:200]}" if detail else ""
        raise RuntimeError(f"failed to seed {provider} CLI session (exit {res.returncode}){suffix}")
    data = json.loads(res.stdout.strip().splitlines()[-1])
    for key in ("conversation_id", "session_id", "chat_id", "id"):
        if isinstance(data, dict) and isinstance(data.get(key), str) and data[key].strip():
            return data[key].strip()
    raise RuntimeError(f"could not extract native session ID from {provider} output")


def bind_cli_session(
    *,
    project,
    actor,
    provider,
    workspace,
    native_session_id=None,
    native_project_id=None,
    label=None,
    config_path=None,
    owner_actor="owner",
    owner_token=None,
    actor_token=None,
    board_url=None,
    binary=None,
):
    """Register a dedicated CLI session and approve its immutable delivery binding in one step."""
    import os

    from .providers import SUPPORTED_PROVIDERS

    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(f"unsupported provider: {provider}")
    ws = Path(workspace)
    if not ws.is_absolute() or not ws.is_dir():
        raise ValueError("workspace must be an existing absolute directory")
    ws = ws.resolve()

    if config_path:
        cfg = validate_config(json.loads(Path(config_path).read_text(encoding="utf-8")))
        if owner_token is None:
            owner_info = cfg["actors"].get(owner_actor)
            if not owner_info or not owner_info.get("owner"):
                raise ValueError(f"owner actor {owner_actor!r} not found in config")
            owner_token = owner_info["token"]
        if actor_token is None:
            actor_info = cfg["actors"].get(actor)
            if not actor_info:
                raise ValueError(f"actor {actor!r} not found in config")
            actor_token = actor_info["token"]

    url = board_url or os.environ.get("AGENT_BOARD_URL", "http://127.0.0.1:18765")
    owner_token = owner_token or os.environ.get("AGENT_BOARD_TOKEN", "")
    actor_token = actor_token or os.environ.get("AGENT_BOARD_ACTOR_TOKEN", "")
    if not owner_token or not actor_token:
        raise ValueError("provide --config or both AGENT_BOARD_TOKEN and AGENT_BOARD_ACTOR_TOKEN")

    session_native_id = native_session_id or _seed_native_session(provider, ws, binary=binary)
    proj_native_id = native_project_id or project

    reg_args = {
        "project": project,
        "provider": provider,
        "native_session_id": session_native_id,
        "label": label or f"{provider} board-managed CLI ({project})",
    }
    session = _tool_post(url, actor_token, "register_session", reg_args)
    binding = _tool_post(
        url,
        owner_token,
        "approve_delivery_binding",
        {
            "project": project,
            "actor": actor,
            "provider": provider,
            "session_id": session["id"],
            "native_project_id": proj_native_id,
            "workspace": str(ws),
            "closed": True,
            "board_managed": True,
        },
    )
    return {
        "project": project,
        "actor": actor,
        "provider": provider,
        "session_id": session["id"],
        "binding_id": binding["id"],
        "workspace": str(ws),
    }
