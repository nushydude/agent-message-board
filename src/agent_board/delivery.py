"""Owner-only durable outbox. Native execution is disabled in this first slice."""
import json
import logging
import re
import threading
import uuid
from pathlib import Path

from .store import BoardError, now

OWNER_SPECS = {
    "approve_delivery_binding": ({"project": 80, "actor": 80, "provider": 80,
        "session_id": 80, "native_project_id": 512, "workspace": 2000,
        "closed": "boolean", "board_managed": "boolean"}, {}),
    "enqueue_delivery": ({"project": 80, "actor": 80, "provider": 80,
        "binding_id": 80, "message_id": 80}, {}),
    "list_deliveries": ({"project": 80}, {}),
    "list_bindings": ({"project": 80}, {}),
    "get_delivery_events": ({"project": 80, "delivery_id": 80}, {}),
    "cancel_delivery": ({"project": 80, "delivery_id": 80}, {"reason": 200}),
    "reconcile_delivery": (
        {"project": 80, "delivery_id": 80, "resolution": 40, "note": 1000},
        {},
    ),
    "delivery_health": ({"project": 80}, {}),
}

RESOLUTIONS = {
    "confirmed_completed": "completed",
    "confirmed_not_run": "failed",
    "abandoned": "failed",
}


class DeliveryQueue:
    def __init__(self, board):
        self.board = board
        self.wakeup = threading.Condition()
        self.generation = 0
        self.worker = None
        with board.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS delivery_bindings (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
                    project TEXT NOT NULL, actor TEXT NOT NULL, provider TEXT NOT NULL,
                    workspace TEXT NOT NULL, approved_by TEXT NOT NULL, approved_at TEXT NOT NULL,
                    native_project_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deliveries (
                    id TEXT PRIMARY KEY, binding_id TEXT NOT NULL REFERENCES delivery_bindings(id),
                    message_id TEXT NOT NULL UNIQUE REFERENCES messages(id),
                    project TEXT NOT NULL, requested_by TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN
                        ('queued','dispatching','delivered','completed','failed','uncertain')),
                    reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS delivery_events (
                    id INTEGER PRIMARY KEY, delivery_id TEXT NOT NULL REFERENCES deliveries(id),
                    state TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS delivery_completions (
                    delivery_id TEXT PRIMARY KEY REFERENCES deliveries(id), data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS delivery_reconciliations (
                    delivery_id TEXT PRIMARY KEY REFERENCES deliveries(id),
                    resolution TEXT NOT NULL CHECK(resolution IN
                        ('confirmed_completed','confirmed_not_run','abandoned')),
                    note TEXT NOT NULL, reconciled_by TEXT NOT NULL, reconciled_at TEXT NOT NULL);
            """)

    def notify(self):
        with self.wakeup:
            self.generation += 1
            self.wakeup.notify_all()
        self.board.bump_revision()

    def worker_health_snapshot(self, db, allowed_projects):
        if self.worker is None:
            status = "unmanaged"
        elif self.worker.error:
            status = "error"
        elif self.worker.stopping:
            status = "stopping"
        elif self.worker.thread is not None and self.worker.thread.is_alive():
            status = "running"
        else:
            status = "stopped"
        queued = 0
        uncertain = 0
        fenced = set()
        for row in db.execute(
            "SELECT project, binding_id, state FROM deliveries WHERE state IN ('queued','dispatching','delivered','uncertain')"
        ):
            if row["project"] not in allowed_projects:
                continue
            if row["state"] in ("queued", "dispatching"):
                queued += 1
            elif row["state"] == "uncertain":
                uncertain += 1
                fenced.add(row["binding_id"])
        return {
            "status": status,
            "queued_count": queued,
            "uncertain_count": uncertain,
            "fenced_bindings": sorted(fenced),
        }

    def call(self, actor, tool, args):
        # Serialize admission with stop/failure publication. Boards without a worker
        # may stage an offline outbox; once managed, a dead consumer must fail closed.
        with self.wakeup:
            outcome = self._call(actor, tool, args)
        if isinstance(outcome, tuple) and len(outcome) == 2 and outcome[0] == "__notify__":
            self.notify()
            return outcome[1]
        if tool == "cancel_delivery":
            self.board.bump_revision()
        return outcome

    def _call(self, actor, tool, args):
        board = self.board
        if not board.config["actors"].get(actor, {}).get("owner"):
            raise BoardError("owner access required", 403)
        with board.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            project = board.project(db, actor, args["project"])
            if project["grants"].get(actor) != "owner":
                raise BoardError("project owner access required", 403)
            if tool == "list_deliveries":
                results = []
                for row in db.execute("SELECT * FROM deliveries WHERE project=? ORDER BY rowid",
                                      (project["slug"],)):
                    result = self.public(row)
                    completion = db.execute("SELECT data FROM delivery_completions WHERE delivery_id=?",
                                            (row["id"],)).fetchone()
                    if completion:
                        result["completion"] = json.loads(completion[0])
                    results.append(result)
                return results
            if tool == "delivery_health":
                return self.worker_health_snapshot(db, {project["slug"]})
            if tool == "list_bindings":
                return [
                    {
                        "id": row["id"],
                        "session_id": row["session_id"],
                        "project": row["project"],
                        "actor": row["actor"],
                        "provider": row["provider"],
                        "label": row["label"],
                        "approved_by": row["approved_by"],
                        "approved_at": row["approved_at"],
                    }
                    for row in db.execute(
                        "SELECT b.id, b.session_id, b.project, b.actor, b.provider, "
                        "s.label, b.approved_by, b.approved_at "
                        "FROM delivery_bindings b JOIN sessions s ON s.id = b.session_id "
                        "WHERE b.project = ? ORDER BY b.rowid",
                        (project["slug"],),
                    )
                ]
            if tool == "get_delivery_events":
                row = db.execute(
                    "SELECT * FROM deliveries WHERE id=? AND project=?",
                    (args["delivery_id"], project["slug"]),
                ).fetchone()
                if not row:
                    raise BoardError("delivery not found", 404)
                events = [
                    dict(event)
                    for event in db.execute(
                        "SELECT id, delivery_id, state, reason, created_at FROM delivery_events "
                        "WHERE delivery_id=? ORDER BY id",
                        (row["id"],),
                    )
                ]
                rec = db.execute(
                    "SELECT resolution, note, reconciled_by, reconciled_at "
                    "FROM delivery_reconciliations WHERE delivery_id=?",
                    (row["id"],),
                ).fetchone()
                return {
                    "delivery": self.public(row),
                    "events": events,
                    "reconciliation": dict(rec) if rec else None,
                }
            if tool == "cancel_delivery":
                row = db.execute(
                    "SELECT * FROM deliveries WHERE id=? AND project=?",
                    (args["delivery_id"], project["slug"]),
                ).fetchone()
                if not row:
                    raise BoardError("delivery not found", 404)
                if row["state"] != "queued":
                    raise BoardError("only queued deliveries can be cancelled", 409)
                reason = "cancelled_by_owner"
                if args.get("reason"):
                    self.check_sensitive(args["reason"])
                self.event(db, row["id"], "failed", reason)
                result = self.public(
                    db.execute("SELECT * FROM deliveries WHERE id=?", (row["id"],)).fetchone()
                )
                return result
            if tool == "reconcile_delivery":
                if args["resolution"] not in RESOLUTIONS:
                    raise BoardError("invalid resolution")
                self.check_sensitive(args["note"])
                row = db.execute(
                    "SELECT * FROM deliveries WHERE id=? AND project=?",
                    (args["delivery_id"], project["slug"]),
                ).fetchone()
                if not row:
                    raise BoardError("delivery not found", 404)
                if row["state"] != "uncertain":
                    raise BoardError("only uncertain deliveries can be reconciled", 409)
                timestamp = now()
                db.execute(
                    "INSERT INTO delivery_reconciliations VALUES (?,?,?,?,?)",
                    (row["id"], args["resolution"], args["note"], actor, timestamp),
                )
                target_state = RESOLUTIONS[args["resolution"]]
                self.event(db, row["id"], target_state, f"reconciled:{args['resolution']}")
                result = self.public(
                    db.execute("SELECT * FROM deliveries WHERE id=?", (row["id"],)).fetchone()
                )
                result["reconciliation"] = {
                    "resolution": args["resolution"],
                    "note": args["note"],
                    "reconciled_by": actor,
                    "reconciled_at": timestamp,
                }
                should_notify = True
                return self._finish_reconcile(result, should_notify)
            if project["grants"].get(args["actor"]) != "agent":
                raise BoardError("target is not an assigned agent", 403)
            if tool == "approve_delivery_binding":
                from .providers import SUPPORTED_PROVIDERS

                if args["provider"] not in SUPPORTED_PROVIDERS:
                    raise BoardError("unsupported provider", 409)
                if args["closed"] is not True or args["board_managed"] is not True:
                    raise BoardError("only closed board-managed sessions allowed", 409)
                session = db.execute("SELECT * FROM sessions WHERE id=?", (args["session_id"],)).fetchone()
                if not session or any(session[k] != args[k] for k in ("project", "actor", "provider")):
                    raise BoardError("exact registered session mismatch", 409)
                for value in (session["native_session_id"], args["native_project_id"]):
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,511}", value):
                        raise BoardError("invalid exact native identifier")
                    self.check_sensitive(value)
                workspace = Path(args["workspace"])
                if not workspace.is_absolute() or not workspace.is_dir():
                    raise BoardError("approved workspace must be an existing absolute directory")
                workspace = str(workspace.resolve())
                existing = db.execute("SELECT * FROM delivery_bindings WHERE session_id=?",
                                      (session["id"],)).fetchone()
                if existing:
                    if (existing["workspace"] != workspace or existing["approved_by"] != actor
                            or existing["native_project_id"] != args["native_project_id"]):
                        raise BoardError("immutable binding conflict", 409)
                    return {"id": existing["id"], "session_id": session["id"]}
                duplicate = db.execute("""SELECT b.id FROM delivery_bindings b
                    JOIN sessions s ON s.id=b.session_id WHERE b.provider=? AND s.native_session_id=?""",
                    (args["provider"], session["native_session_id"])).fetchone()
                if duplicate:
                    raise BoardError("native session already bound", 409)
                binding_id = str(uuid.uuid4())
                db.execute("INSERT INTO delivery_bindings VALUES (?,?,?,?,?,?,?,?,?)",
                           (binding_id, session["id"], args["project"], args["actor"], args["provider"],
                            workspace, actor, now(), args["native_project_id"]))
                return {"id": binding_id, "session_id": session["id"]}
            binding = db.execute("SELECT * FROM delivery_bindings WHERE id=?",
                                 (args["binding_id"],)).fetchone()
            if not binding or any(binding[k] != args[k] for k in ("project", "actor", "provider")):
                raise BoardError("exact binding mismatch", 409)
            message = board.message(db, args["message_id"])
            if (message["sender"] != actor or message["kind"] != "message"
                    or message["recipient"] != args["actor"] or message["project"] != args["project"]):
                raise BoardError("delivery requires an owner message to exact target", 403)
            request = json.loads(db.execute("SELECT request FROM messages WHERE id=?",
                                           (message["id"],)).fetchone()[0])
            # Never turn a project default or an implicit thread recipient into execution authority.
            if request.get("recipient") != args["actor"]:
                raise BoardError("delivery requires explicit recipient", 409)
            self.check_sensitive(message["body"])
            existing = db.execute("SELECT * FROM deliveries WHERE message_id=?", (message["id"],)).fetchone()
            if existing:
                if existing["binding_id"] != binding["id"]:
                    raise BoardError("delivery binding conflict", 409)
                return self.public(existing)
            if self.worker is not None and (
                    self.worker.error or self.worker.stopping or self.worker.thread is None
                    or not self.worker.thread.is_alive()):
                raise BoardError("delivery worker unavailable", 503)
            job_id = str(uuid.uuid4())
            timestamp = now()
            db.execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?)",
                       (job_id, binding["id"], message["id"], args["project"], actor,
                        "queued", None, timestamp, timestamp))
            self.event(db, job_id, "queued", None)
            result = self.public(db.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone())
        # Only after SQLite commit, never on an uncommitted row or agent post.
        self.notify()
        return result

    def _finish_reconcile(self, result, should_notify):
        # Marker returned from _call; actual notify runs after the SQLite transaction commits.
        return ("__notify__", result) if should_notify else result

    @staticmethod
    def public(row):
        result = dict(row)
        if result["state"] == "dispatching":
            result["state"] = "queued"
        return result

    def check_sensitive(self, text):
        if (any(identity["token"] in text for identity in self.board.config["actors"].values())
                or re.search(r"(?i)\bbearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
                             r"\b(?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]|"
                             r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,})", text)):
            raise BoardError("sensitive content is not eligible for delivery", 403)

    @staticmethod
    def event(db, job_id, state, reason):
        timestamp = now()
        db.execute("UPDATE deliveries SET state=?,reason=?,updated_at=? WHERE id=?",
                   (state, reason, timestamp, job_id))
        db.execute("INSERT INTO delivery_events(delivery_id,state,reason,created_at) VALUES (?,?,?,?)",
                   (job_id, state, reason, timestamp))


class DeliveryWorker:
    """One event-driven serial consumer per DB; no timers or agent inbox polls."""

    def __init__(self, queue, adapter=None, *, ownership=None):
        from .antigravity import AntigravityAdapter

        self.queue = queue
        self.adapter = adapter if adapter is not None else AntigravityAdapter()
        self.thread = None
        self.stopping = False
        self.drain = False
        self.error = None
        self.lock = None
        self.ownership = ownership
        self.owns_lock = ownership is None

    def start(self):
        from .ownership import DatabaseOwnership

        if self.thread is not None:
            raise RuntimeError("worker already started")
        if self.owns_lock:
            self.ownership = DatabaseOwnership(self.queue.board.path).acquire()
        self.ownership.check(self.queue.board.path)
        self.lock = self.ownership.lock
        try:
            with self.queue.board.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                for row in db.execute("SELECT id FROM deliveries WHERE state IN ('dispatching','delivered')").fetchall():
                    self.queue.event(db, row[0], "uncertain", "interrupted_dispatch")
            self.thread = threading.Thread(target=self._run, name="board-delivery", daemon=True)
            with self.queue.wakeup:
                self.queue.worker = self
                self.thread.start()
        except BaseException:
            if self.owns_lock:
                self.ownership.close()
            self.lock = None
            raise

    def stop(self, drain=False):
        with self.queue.wakeup:
            self.stopping = True
            self.drain = drain
            self.queue.wakeup.notify_all()
        if self.thread:
            self.thread.join(15)
            if self.thread.is_alive():
                raise RuntimeError("delivery worker still active; ownership lock retained")
        if self.lock:
            if self.owns_lock:
                self.ownership.close()
            self.lock = None
        if self.error:
            raise RuntimeError("delivery worker stopped unexpectedly (details suppressed)") from None

    def _claim(self):
        with self.queue.board.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Uncertainty fences the exact binding; operator reconciliation is required.
            row = db.execute("""SELECT d.* FROM deliveries d WHERE d.state='queued'
                AND NOT EXISTS (SELECT 1 FROM deliveries active
                    WHERE active.binding_id=d.binding_id
                    AND active.state IN ('dispatching','delivered','uncertain'))
                ORDER BY d.rowid LIMIT 1""").fetchone()
            if row:
                self.queue.event(db, row["id"], "dispatching", None)
                return dict(row)

    def _run(self):
        try:
            while True:
                with self.queue.wakeup:
                    generation = self.queue.generation
                    if self.stopping and not self.drain:
                        return
                job = self._claim()
                if job:
                    self._dispatch(job)
                    continue
                with self.queue.wakeup:
                    if self.stopping:
                        return
                    if generation == self.queue.generation:
                        self.queue.wakeup.wait()  # No timeout; only commit/stop signals.
        except Exception:  # noqa: BLE001 - suppress sensitive details, preserve ambiguity
            # Do not leak exception/CLI text or retry. Startup turns a claim uncertain.
            with self.queue.wakeup:
                self.error = True
                self.queue.wakeup.notify_all()
            logging.getLogger(__name__).error("delivery worker stopped unexpectedly (details suppressed)")

    def _dispatch(self, job):
        from .antigravity import DispatchRejected

        board = self.queue.board
        accepted = False

        def delivered():
            nonlocal accepted
            if accepted:
                raise ValueError("duplicate acceptance")
            with board.connect() as db:
                self.queue.event(db, job["id"], "delivered", None)
            accepted = True
            board.bump_revision()

        try:
            with board.connect() as db:
                target = dict(db.execute("""SELECT b.*,s.native_session_id,s.runner_scope,s.trust_scope
                    FROM delivery_bindings b JOIN sessions s ON s.id=b.session_id WHERE b.id=?""",
                    (job["binding_id"],)).fetchone())
                try:
                    project = board.project(db, job["requested_by"], job["project"])
                except BoardError:
                    # Known authorization denial before the adapter is entered.
                    raise DispatchRejected("binding_authority_changed") from None
                identity = board.config["actors"].get(target["actor"], {})
                if (not board.config["actors"].get(job["requested_by"], {}).get("owner")
                        or project["grants"].get(job["requested_by"]) != "owner"
                        or project["grants"].get(target["actor"]) != "agent"
                        or identity.get("runner_scope") != target["runner_scope"]
                        or identity.get("trust_scope") != target["trust_scope"]):
                    raise DispatchRejected("binding_authority_changed")
                workspace = Path(target["workspace"])
                if not workspace.is_dir() or str(workspace.resolve()) != target["workspace"]:
                    raise DispatchRejected("workspace_changed")
                from .providers import SUPPORTED_PROVIDERS

                if target["provider"] not in SUPPORTED_PROVIDERS:
                    raise DispatchRejected("unsupported_provider")
                message = board.message(db, job["message_id"])
                try:
                    self.queue.check_sensitive(message["body"])
                except BoardError:
                    raise DispatchRejected("sensitive_content") from None
            completion = self.adapter.dispatch(target, message, delivered)
            if not accepted:
                raise ValueError("completion without acceptance")
            if (not isinstance(completion, dict)
                    or set(completion) != {"summary", "owner_follow_up", "new_job"}
                    or not isinstance(completion["summary"], str) or not completion["summary"].strip()
                    or len(completion["summary"]) > 4000
                    or any(value is not None and (not isinstance(value, str) or not value.strip()
                           or len(value) > 2000)
                           for value in (completion["owner_follow_up"], completion["new_job"]))):
                raise ValueError("invalid completion")
            self.queue.check_sensitive(json.dumps(completion))
            with board.connect() as db:
                db.execute("INSERT INTO delivery_completions VALUES (?,?)",
                           (job["id"], json.dumps(completion)))
                self.queue.event(db, job["id"], "completed", None)
            board.bump_revision()
        except DispatchRejected as exc:
            # Only fixed reason codes, never arbitrary adapter output/exception text.
            reason = str(exc)
            if reason not in {"native_dispatch_disabled", "native_binary_missing",
                              "binding_authority_changed", "workspace_changed",
                              "unsupported_provider", "fixture_preflight_failed", "sensitive_content"}:
                reason = "dispatch_rejected"
            with board.connect() as db:
                self.queue.event(db, job["id"], "uncertain" if accepted else "failed", reason)
            board.bump_revision()
        except Exception:  # noqa: BLE001 - unproven dispatch outcomes are uncertain
            with board.connect() as db:
                self.queue.event(db, job["id"], "uncertain", "ambiguous_dispatch")
            board.bump_revision()
