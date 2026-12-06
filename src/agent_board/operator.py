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
