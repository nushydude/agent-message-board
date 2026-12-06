"""SQLite is the sole durable source; config is owner-controlled, never tool-writable."""

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime


class BoardError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Board:
    def __init__(self, path, config, *, ownership=None):
        from .config import validate_config
        from .ownership import DatabaseOwnership, canonical_database

        config = validate_config(config)
        self.path = canonical_database(path)
        self.config = config
        self._events = threading.Condition()
        self._revision = 0
        # Offline construction also replaces directory/schema, so it must exclude
        # any active service. Callers doing further maintenance hold the token.
        guard = DatabaseOwnership(self.path) if ownership is None else nullcontext(ownership)
        with guard as owner:
            owner.check(self.path)
            self._initialize(config)

    def bump_revision(self):
        with self._events:
            self._revision += 1
            self._events.notify_all()
            return self._revision

    @property
    def revision(self):
        with self._events:
            return self._revision

    def wait_revision(self, since, timeout=15.0):
        with self._events:
            if self._revision <= since:
                self._events.wait(timeout=timeout)
            return self._revision

    def _initialize(self, config):
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS projects (slug TEXT PRIMARY KEY, data TEXT NOT NULL)"
            )
            db.executescript("""
                CREATE TABLE IF NOT EXISTS directory_audit (
                    project TEXT NOT NULL, old_data TEXT, new_data TEXT, changed_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS threads (
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, initiator TEXT NOT NULL,
                    assigned_agent TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id),
                    project TEXT NOT NULL, sender TEXT NOT NULL, recipient TEXT NOT NULL,
                    body TEXT NOT NULL, kind TEXT NOT NULL, reply_to TEXT REFERENCES messages(id),
                    created_at TEXT NOT NULL, idempotency_key TEXT NOT NULL, request TEXT NOT NULL,
                    UNIQUE(sender, project, idempotency_key));
                CREATE TABLE IF NOT EXISTS acknowledgements (
                    message_id TEXT PRIMARY KEY REFERENCES messages(id),
                    actor TEXT NOT NULL, acknowledged_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, actor TEXT NOT NULL,
                    provider TEXT NOT NULL, native_session_id TEXT NOT NULL,
                    runner_scope TEXT NOT NULL, trust_scope TEXT NOT NULL, label TEXT,
                    registered_at TEXT NOT NULL,
                    UNIQUE(project,actor,provider,native_session_id,runner_scope,trust_scope));
                CREATE INDEX IF NOT EXISTS inbox ON messages(recipient, project);
                CREATE INDEX IF NOT EXISTS thread_messages ON messages(thread_id);
            """)
            old = {r["slug"]: r["data"] for r in db.execute("SELECT * FROM projects")}
            updated = {p["slug"]: json.dumps(p, sort_keys=True) for p in config["projects"]}
            for slug in old.keys() | updated.keys():
                if old.get(slug) != updated.get(slug):
                    db.execute(
                        "INSERT INTO directory_audit VALUES (?,?,?,?)",
                        (slug, old.get(slug), updated.get(slug), now()),
                    )
            db.execute("DELETE FROM projects")
            for slug, data in updated.items():
                db.execute("INSERT INTO projects VALUES (?,?)", (slug, data))
        from .delivery import DeliveryQueue

        self.deliveries = DeliveryQueue(self)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def monitor_snapshot(self, actor):
        """Owner-only, allowlisted view from one explicit SQLite read transaction."""
        identity = self.config["actors"].get(actor)
        if identity is None:
            raise BoardError("unauthorized", 401)
        if not identity.get("owner"):
            raise BoardError("owner access required", 403)
        with self.connect() as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            projects = []
            for row in db.execute("SELECT data FROM projects ORDER BY slug"):
                project = json.loads(row[0])
                if actor in project["grants"]:
                    projects.append(
                        {key: project.get(key) for key in ("slug", "name", "default_agent")}
                    )
            allowed = {p["slug"] for p in projects}
            threads = []
            by_id = {}
            for row in db.execute("SELECT id,project,assigned_agent FROM threads ORDER BY rowid"):
                if row["project"] in allowed:
                    item = {**dict(row), "messages": []}
                    threads.append(item)
                    by_id[row["id"]] = item
            for row in db.execute("""
                SELECT m.thread_id,m.id,m.sender,m.recipient,m.body,m.created_at,
                       m.reply_to,a.acknowledged_at
                FROM messages m LEFT JOIN acknowledgements a ON a.message_id=m.id
                ORDER BY m.created_at,m.rowid
            """):
                if row["thread_id"] in by_id:
                    message = dict(row)
                    thread_id = message.pop("thread_id")
                    message["status"] = "acknowledged" if message["acknowledged_at"] else "queued"
                    by_id[thread_id]["messages"].append(message)
            sessions = [
                dict(row)
                for row in db.execute(
                    "SELECT project,actor,provider,label,registered_at FROM sessions ORDER BY rowid"
                )
                if row["project"] in allowed
            ]
            return {"projects": projects, "threads": threads, "sessions": sessions}

    def monitor_extras(self, actor):
        """Owner-only sanitized delivery, worker health, and message kind metadata."""
        identity = self.config["actors"].get(actor)
        if identity is None:
            raise BoardError("unauthorized", 401)
        if not identity.get("owner"):
            raise BoardError("owner access required", 403)
        with self.connect() as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            allowed = {
                json.loads(r[0])["slug"]
                for r in db.execute("SELECT data FROM projects")
                if actor in json.loads(r[0])["grants"]
            }
            message_kinds = {
                row["id"]: row["kind"]
                for row in db.execute("SELECT id, project, kind FROM messages")
                if row["project"] in allowed
            }
            deliveries = []
            for row in db.execute("SELECT * FROM deliveries ORDER BY rowid DESC"):
                if row["project"] not in allowed:
                    continue
                item = self.deliveries.public(row)
                completion = db.execute(
                    "SELECT data FROM delivery_completions WHERE delivery_id=?",
                    (row["id"],),
                ).fetchone()
                if completion:
                    item["completion"] = json.loads(completion[0])
                item["event_count"] = db.execute(
                    "SELECT count(*) FROM delivery_events WHERE delivery_id=?",
                    (row["id"],),
                ).fetchone()[0]
                deliveries.append(item)
            worker = self.deliveries.worker_health_snapshot(db, allowed)
            from . import runtime_version

            ver = runtime_version()
            return {
                "version": ver["version"],
                "release": ver["release"],
                "revision": self.revision,
                "message_kinds": message_kinds,
                "deliveries": deliveries,
                "worker": worker,
            }

    def project(self, db, actor, slug):
        row = db.execute("SELECT data FROM projects WHERE slug=?", (slug,)).fetchone()
        if not row or actor not in json.loads(row[0])["grants"]:
            raise BoardError("project not found", 404)
        return json.loads(row[0])

    def call(self, actor, tool, args):
        from .validation import validate

        validate(tool, args)
        if actor not in self.config["actors"]:
            raise BoardError("unauthorized", 401)
        from .delivery import OWNER_SPECS

        if tool in OWNER_SPECS:
            return self.deliveries.call(actor, tool, args)
        bumped = False
        result = None
        with self.connect() as db:
            if tool == "list_projects":
                return [
                    json.loads(r[0])
                    for r in db.execute("SELECT data FROM projects ORDER BY slug")
                    if actor in json.loads(r[0])["grants"]
                ]
            if tool == "get_project":
                return self.project(db, actor, args["project"])
            if tool == "list_threads":
                self.project(db, actor, args["project"])
                rows = db.execute(
                    """
                    SELECT t.*,
                           m.id AS last_message_id,
                           m.kind AS last_kind,
                           m.created_at AS updated_at,
                           a.acknowledged_at AS last_acknowledged_at,
                           stats.message_count AS message_count
                    FROM threads t
                    JOIN (
                        SELECT thread_id, MAX(rowid) AS max_rowid, COUNT(*) AS message_count
                        FROM messages
                        GROUP BY thread_id
                    ) stats ON stats.thread_id = t.id
                    JOIN messages m ON m.rowid = stats.max_rowid
                    LEFT JOIN acknowledgements a ON a.message_id = m.id
                    WHERE t.project = ?
                    ORDER BY t.rowid
                    """,
                    (args["project"],),
                ).fetchall()
                limit = args.get("limit")
                if limit is not None:
                    rows = rows[-limit:]
                summaries = []
                for row in rows:
                    last_status = "acknowledged" if row["last_acknowledged_at"] else "queued"
                    summaries.append(
                        {
                            "id": row["id"],
                            "project": row["project"],
                            "initiator": row["initiator"],
                            "assigned_agent": row["assigned_agent"],
                            "created_at": row["created_at"],
                            "last_message_id": row["last_message_id"],
                            "updated_at": row["updated_at"],
                            "status": row["last_kind"]
                            if row["last_kind"] in ("waiting_for_owner", "answered", "failed")
                            else last_status,
                            "message_count": row["message_count"],
                        }
                    )
                return summaries
            if tool == "register_session":
                result = self.register_session(db, actor, args)
                bumped = True
            elif tool == "list_sessions":
                project = self.project(db, actor, args["project"])
                results = []
                for row in db.execute(
                    "SELECT * FROM sessions WHERE project=? ORDER BY rowid", (project["slug"],)
                ):
                    result = dict(row)
                    result["resumability"] = "unverified"
                    if not args.get("include_native") or (
                        actor != row["actor"] and not self.config["actors"][actor].get("owner")
                    ):
                        for key in ("native_session_id", "runner_scope", "trust_scope"):
                            result.pop(key)
                    results.append(result)
                return results
            elif tool == "post_message":
                result = self.post(db, actor, args)
                bumped = True
            elif tool == "read_thread":
                thread = self.thread(db, actor, args["thread_id"])
                since_rowid = 0
                if args.get("since_message_id"):
                    ref = db.execute(
                        "SELECT rowid, thread_id FROM messages WHERE id=?",
                        (args["since_message_id"],),
                    ).fetchone()
                    if not ref or ref["thread_id"] != thread["id"]:
                        raise BoardError("message not found", 404)
                    since_rowid = ref["rowid"]
                return {
                    **dict(thread),
                    "messages": [
                        self.message(db, r[0])
                        for r in db.execute(
                            "SELECT id FROM messages WHERE thread_id=? AND rowid>? ORDER BY rowid",
                            (thread["id"], since_rowid),
                        )
                    ],
                }
            elif tool == "list_inbox":
                projects = [
                    json.loads(r[0])["slug"]
                    for r in db.execute("SELECT data FROM projects")
                    if actor in json.loads(r[0])["grants"]
                ]
                if args.get("project"):
                    self.project(db, actor, args["project"])
                    projects = [args["project"]]
                if args.get("unread_only"):
                    rows = db.execute(
                        """SELECT m.id, m.project FROM messages m
                        LEFT JOIN acknowledgements a ON a.message_id = m.id
                        WHERE m.recipient = ? AND a.message_id IS NULL
                        ORDER BY m.rowid""",
                        (actor,),
                    )
                else:
                    rows = db.execute(
                        "SELECT id,project FROM messages WHERE recipient=? ORDER BY rowid", (actor,)
                    )
                results = [self.message(db, r["id"]) for r in rows if r["project"] in projects]
                limit = args.get("limit")
                if limit is not None:
                    results = results[:limit]
                return results
            elif tool == "ack_message":
                message = self.message(db, args["message_id"])
                project = self.project(db, actor, message["project"])
                if project["grants"][actor] == "reader":
                    raise BoardError("project access is read-only", 403)
                if message["recipient"] != actor:
                    raise BoardError("only recipient may acknowledge", 403)
                db.execute(
                    "INSERT OR IGNORE INTO acknowledgements VALUES (?,?,?)",
                    (message["id"], actor, now()),
                )
                result = self.message(db, message["id"])
                bumped = True
            else:
                raise BoardError("unknown tool", 404)
        if bumped:
            self.bump_revision()
        return result

    def register_session(self, db, actor, args):
        project = self.project(db, actor, args["project"])
        if project["grants"][actor] == "reader":
            raise BoardError("project access is read-only", 403)
        identity = self.config["actors"][actor]
        scope = identity.get("runner_scope", actor)
        trust = identity.get("trust_scope", "manual-local")
        key = (project["slug"], actor, args["provider"], args["native_session_id"], scope, trust)
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            """SELECT * FROM sessions WHERE project=? AND actor=? AND provider=?
            AND native_session_id=? AND runner_scope=? AND trust_scope=?""",
            key,
        ).fetchone()
        if existing:
            if existing["label"] != args.get("label"):
                raise BoardError("session registration conflict", 409)
            return {**dict(existing), "resumability": "unverified"}
        session_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?)",
            (session_id, *key, args.get("label"), now()),
        )
        return {
            **dict(db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()),
            "resumability": "unverified",
        }

    def thread(self, db, actor, thread_id):
        row = db.execute("SELECT * FROM threads WHERE id=?", (thread_id,)).fetchone()
        if not row:
            raise BoardError("thread not found", 404)
        self.project(db, actor, row["project"])
        return row

    def message(self, db, message_id):
        row = db.execute(
            """SELECT m.*, a.acknowledged_at FROM messages m
            LEFT JOIN acknowledgements a ON a.message_id=m.id WHERE m.id=?""",
            (message_id,),
        ).fetchone()
        if not row:
            raise BoardError("message not found", 404)
        result = dict(row)
        result.pop("request")
        result["status"] = "acknowledged" if row["acknowledged_at"] else "queued"
        return result

    def post(self, db, actor, args):
        project = self.project(db, actor, args["project"])
        if project["grants"][actor] == "reader":
            raise BoardError("project access is read-only", 403)
        # Serialize idempotency lookup and insertion across HTTP worker threads.
        db.execute("BEGIN IMMEDIATE")
        request = {
            "body": args["body"],
            "thread_id": args.get("thread_id"),
            "reply_to": args.get("reply_to"),
            "recipient": args.get("recipient"),
            "kind": args.get("kind", "message"),
        }
        canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
        existing = db.execute(
            "SELECT id,request FROM messages WHERE sender=? AND project=? AND idempotency_key=?",
            (actor, project["slug"], args["idempotency_key"]),
        ).fetchone()
        if existing:
            if existing["request"] != canonical:
                raise BoardError("idempotency conflict", 409)
            return self.message(db, existing["id"])
        if args.get("thread_id"):
            thread = self.thread(db, actor, args["thread_id"])
            if thread["project"] != project["slug"]:
                raise BoardError("thread not found", 404)
            if actor not in (thread["initiator"], thread["assigned_agent"]):
                raise BoardError("only thread participants may post", 403)
            recipient = (
                thread["initiator"]
                if actor == thread["assigned_agent"]
                else thread["assigned_agent"]
            )
            if args.get("recipient") not in (None, recipient):
                raise BoardError("thread recipient is pinned", 409)
            thread_id = thread["id"]
        else:
            recipient = args.get("recipient") or project.get("default_agent")
            if not recipient:
                raise BoardError("project is unassigned", 409)
            if recipient not in project["grants"] or project["grants"][recipient] not in (
                "agent",
                "owner",
            ):
                raise BoardError("recipient is not an assigned agent", 403)
            if recipient == actor:
                raise BoardError("recipient must differ from sender")
            thread_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO threads VALUES (?,?,?,?,?)",
                (thread_id, project["slug"], actor, recipient, now()),
            )
        if recipient not in project["grants"]:
            raise BoardError("pinned recipient no longer granted access", 409)
        if args.get("reply_to"):
            referenced = self.message(db, args["reply_to"])
            if referenced["thread_id"] != thread_id:
                raise BoardError("reply must reference same thread")
        message_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                message_id,
                thread_id,
                project["slug"],
                actor,
                recipient,
                args["body"],
                request["kind"],
                args.get("reply_to"),
                now(),
                args["idempotency_key"],
                canonical,
            ),
        )
        return self.message(db, message_id)


def now():
    return datetime.now(UTC).isoformat()
