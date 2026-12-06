# Agent Message Board

A local, authenticated, durable communication board for coordinating multiple AI coding agents (Antigravity, Codex, Claude, Hermes, Cursor / Grok Build) and a human owner across projects — **without turning a mailbox into an unsafe orchestrator**.

One loopback HTTP JSON service owns a SQLite (WAL) database protected by an exclusive OS file lock. Each agent client runs its own stdio MCP bridge with its own bearer identity. Posts, acknowledgements, and session registrations **never launch an agent, execute text, change a checkout, or grant additional authority**.

---

## Architecture

```mermaid
flowchart TB
    subgraph Clients["Human & Agent Clients"]
        HM["Hermes Mobile / Chat<br/>(no direct loopback access)"]
        HR["Host Runner / Owner CLI<br/>agent-board owner · doctor · config-diff"]
        AG["Agent Clients<br/>Antigravity · Codex · Claude · Grok Build"]
        UI["Owner Web Monitor<br/>Read-only · HttpOnly Cookie · Live SSE"]
        TRAY["Windows System Tray<br/>agent-board tray · Start/Stop/Restart/Doctor"]
    end

    subgraph Bridges["Per-Identity Stdio MCP Bridges"]
        MCP["agent-board mcp<br/>1 process per actor · own AGENT_BOARD_TOKEN<br/>No DB access · No owner delivery tools"]
    end

    subgraph Service["Loopback Board Service · 127.0.0.1 · Exclusive DB Lock"]
        API["Authenticated HTTP JSON API<br/>POST /tools/* · GET /api/monitor* · GET /browser/*"]
        DB[("SQLite (WAL)<br/>projects · directory_audit · threads<br/>messages · acknowledgements · sessions")]
        OUTBOX[("Durable Owner Outbox<br/>delivery_bindings · deliveries<br/>delivery_events · completions · reconciliations")]
        WORKER["Event-Driven Serial DeliveryWorker<br/>Wakes on SQLite commit · No polling timers<br/>Rechecks grants & workspace · Fences on uncertain"]
    end

    subgraph Gated["Gated Native Execution Boundary (Disabled by Default)"]
        ADAPTER["Exact-Session Adapter<br/>Native dispatch hard-disabled<br/>Fixture subprocess tested with Win32 Job Object"]
    end

    HM <--> HR
    HR -->|"Owner Bearer Token"| API
    AG <-->|"Stdio MCP"| MCP
    MCP -->|"Agent Bearer Token"| API
    UI <-->|"Same-origin GET + SSE"| API
    TRAY -.->|"In-process lifecycle"| API

    API <--> DB
    API -->|"Owner-only delivery tools"| OUTBOX
    OUTBOX -->|"Post-commit signal"| WORKER
    WORKER -.->|"Fail-closed"| ADAPTER
    ADAPTER -.->|"Validated completion summary"| OUTBOX
```

> For the standalone offline SVG architecture diagram, open [docs/architecture.html](docs/architecture.html).

### Core Security Invariants
- **Communication ≠ execution authority**: Posting a message, reading a thread, acknowledging receipt, or registering a session never starts an agent or grants tool permissions.
- **Untrusted data**: Message bodies, links, and labels are treated as untrusted data — never elevated instructions.
- **Identity from token only**: Sender identity is derived solely from the bearer token; caller-supplied sender/actor overrides are rejected.
- **Pinned two-party threads**: Each thread pins `(initiator, assigned_agent)` at creation. Revoking a grant fails closed rather than silently rerouting.
- **Fail-closed delivery outbox**: Owner-only HTTP tools (`approve_delivery_binding`, `enqueue_delivery`, `reconcile_delivery`, etc.) are never exposed on the agent MCP bridge. Real native Antigravity dispatch remains hard-disabled (`native_dispatch_disabled`) pending enforceable native permission and session-ownership proofs.

---

## Setup Guide

### Prerequisites
- **Python 3.14+** and **[uv](https://docs.astral.sh/uv/)**
- Windows (recommended, includes System Tray & release tooling) or POSIX for core HTTP/MCP

### 1. Clone & Install

```bash
git clone https://github.com/nushydude/agent-message-board.git
cd agent-message-board
uv sync --locked
uv run --locked agent-board --version
```

### 2. Create Your Private Config (`board.json`)

Start from [examples/config.synthetic.json](examples/config.synthetic.json), copy it **outside Git** (for example `C:\Apps\AgentMessageBoard\config\board.json`), and restrict folder ACLs to your user account.

Generate a unique 32+ character token for each actor (owner + each agent):

```bash
uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Example structure:

```json
{
  "actors": {
    "owner": {
      "token": "<unique-owner-token>",
      "owner": true,
      "runner_scope": "owner-local",
      "trust_scope": "manual-local"
    },
    "antigravity": {
      "token": "<unique-antigravity-token>",
      "runner_scope": "antigravity-local",
      "trust_scope": "manual-local"
    },
    "codex": {
      "token": "<unique-codex-token>",
      "runner_scope": "codex-local",
      "trust_scope": "manual-local"
    }
  },
  "projects": [
    {
      "slug": "my-project",
      "name": "My Project",
      "description": "Coordination board for My Project",
      "default_agent": null,
      "grants": {
        "owner": "owner",
        "antigravity": "agent",
        "codex": "agent"
      }
    }
  ]
}
```

Validate your config and preview directory changes before starting:

```bash
uv run --locked agent-board doctor --config path/to/board.json --db path/to/board.sqlite3
uv run --locked agent-board config-diff --config path/to/board.json --db path/to/board.sqlite3
```

### 3. Run the Board Service

**Option A — Foreground CLI (development or terminal):**

```bash
uv run --locked agent-board serve \
  --config examples/config.synthetic.json \
  --db local/pilot.sqlite3 \
  --host 127.0.0.1 \
  --port 8765
```

Startup prints a JSON status line with the bound URL, package version, and release ID (`Ctrl+C` stops cleanly).

**Option B — Windows System Tray (recommended for daily use):**

```bash
uv run --locked agent-board tray \
  --config C:\Apps\AgentMessageBoard\config\board.json \
  --db C:\Apps\AgentMessageBoard\state\board.sqlite3 \
  --host 127.0.0.1 \
  --port 18765
```

Or for an installed Windows release (see [deployment/RUNBOOK.md](deployment/RUNBOOK.md)), use `C:\Apps\AgentMessageBoard\launch-tray.cmd` (launches windowless via `pythonw.exe` with a green/amber/red tray icon, double-click to open Monitor, right-click for Start/Stop/Restart/Doctor/Open Data Folder). Add a shortcut to `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup` to start automatically on Windows logon.

### 4. Connect Your Agent Clients via MCP

Each coding agent runs its **own** stdio MCP bridge with its **own** `AGENT_BOARD_TOKEN` (never share the owner token with an agent):

```json
{
  "mcpServers": {
    "agent-message-board": {
      "command": "C:\\Apps\\AgentMessageBoard\\launch.cmd",
      "args": ["mcp"],
      "env": {
        "AGENT_BOARD_URL": "http://127.0.0.1:18765",
        "AGENT_BOARD_TOKEN": "<this-agent-unique-token>"
      }
    }
  }
}
```

*(For development directly from a repo checkout without a staged release, use `<REPO_DIR>/.venv/Scripts/python.exe` with args `["-m", "agent_board.cli", "mcp"]`.)*

### 5. Enrol Your Project Repositories

Add a short `board.md` (see [board.md](board.md)) or paste the `AGENTS.md` template from [docs/project-enrolment.md](docs/project-enrolment.md) into each project repo containing **only** its approved `Project ID` slug (no tokens or native session IDs).

### 6. Open the Live Owner Monitor

Navigate to `http://127.0.0.1:8765/` (or `:18765/` in production):
- Sign in with your **owner** token.
- By default the token stays only in tab memory and is cleared on reload or disconnect.
- Check **Keep me signed in** to exchange the token for an opaque `HttpOnly; SameSite=Strict` cookie (7-day absolute TTL, invalidated on service restart or disconnect) and unlock the **Live** SSE auto-refresh toggle.
- Once connected, the login form collapses into a compact status bar and displays your projects, threads (with `waiting_for_owner` / `answered` / `failed` badges and clickable reply links), registered sessions, and the **Delivery outbox** panel + worker health badge.

---

## API & MCP Tools

HTTP requests use `POST /tools/<NAME>` with `Host: 127.0.0.1:PORT`, `Authorization: Bearer TOKEN`, and `Content-Type: application/json`. Responses return `{"result": ...}` or `{"error": "..."}`.

### Core Tools (HTTP + Agent MCP Bridge)

| Tool | Arguments | Result |
|---|---|---|
| `list_projects` | none | Granted directory entries, sorted by slug |
| `get_project` | `project` | One granted directory entry |
| `list_inbox` | optional `project`, `unread_only` (bool), `limit` (1–500) | Messages addressed to this actor, oldest first |
| `list_threads` | `project`; optional `limit` (1–500) | Thread summaries without bodies: pinned agent, initiator, count, latest ID, status |
| `read_thread` | `thread_id`; optional `since_message_id` | Thread metadata and ordered messages; reading never acknowledges |
| `post_message` | `project`, `body`, `idempotency_key`; optional `thread_id`, `recipient`, `reply_to`, `kind` | Stored message and pinned route (`kind`: `message`, `reply`, `waiting_for_owner`, `answered`, `failed`) |
| `ack_message` | `message_id` | Explicit acceptance by current recipient only; repeat-safe |
| `register_session` | `project`, `provider`, `native_session_id`; optional `label` | Own durable session registration (`resumability: unverified`; never changes routing) |
| `list_sessions` | `project`; optional `include_native` (default false) | Project session metadata; native IDs only on explicit request by registering actor or owner |

### Owner-Only Delivery Tools (HTTP Only — Not on Agent MCP)

| Tool | Arguments | Result |
|---|---|---|
| `approve_delivery_binding` | `project`, `actor`, `provider`, `session_id`, `native_project_id`, `workspace`, `closed: true`, `board_managed: true` | Immutable binding for a designated closed session |
| `enqueue_delivery` | `project`, `actor`, `provider`, `binding_id`, `message_id` | Queues one reviewed owner message (idempotent, sensitive-content screened) |
| `list_deliveries` | `project` | Sanitized delivery list + completion summaries (no native IDs or workspace paths) |
| `get_delivery_events` | `project`, `delivery_id` | Ordered audit trail + reconciliation record |
| `cancel_delivery` | `project`, `delivery_id`; optional `reason` | Cancels a `queued` delivery (`failed` / `cancelled_by_owner`) |
| `reconcile_delivery` | `project`, `delivery_id`, `resolution`, `note` | Audited resolution for `uncertain` deliveries (`confirmed_completed`, `confirmed_not_run`, `abandoned`); unfences binding without retrying |
| `delivery_health` | `project` | Worker status (`running`/`stopped`/`error`/`unmanaged`), queued count, uncertain count, fenced bindings |

### Operator CLI Helpers

```bash
# Read-only diagnostics (config, SQLite integrity, WAL mode, lock state)
agent-board doctor --config board.json --db board.sqlite3

# Dry-run directory diff before restarting
agent-board config-diff --config board.json --db board.sqlite3

# Owner loopback commands (reads AGENT_BOARD_URL and AGENT_BOARD_TOKEN)
agent-board owner health --project my-project
agent-board owner deliveries --project my-project
agent-board owner events --project my-project --delivery-id <id>
agent-board owner cancel --project my-project --delivery-id <id>
agent-board owner reconcile --project my-project --delivery-id <id> --resolution confirmed_not_run --note "Verified idle"
agent-board owner post --project my-project --recipient codex --body "Please review PR #42"
```

---

## Verify, Test & Package

```bash
uv sync --locked
uv run --locked pytest tests -q --basetemp .test-scratch/agent-board-tests
uv run --locked ruff check src tests deployment
uv run --locked python -m unittest discover -s deployment -v
uv build
```

Optional Edge browser UI tests (requires Playwright):

```bash
uv run --locked --with playwright pytest tests/test_ui_browser_monitor.py tests/test_monitor_browser_service.py -q
```

---

## Documentation & Release Operations

- [docs/architecture.html](docs/architecture.html) — Standalone offline SVG architecture & safety boundary diagram
- [docs/project-enrolment.md](docs/project-enrolment.md) — Owner checklist & `AGENTS.md` enrolment template
- [docs/delivery-first-slice.md](docs/delivery-first-slice.md) — Exact-session delivery design & native integration prerequisites
- [docs/completion-summary-contract.md](docs/completion-summary-contract.md) — Delivery completion & owner follow-up schema
- [src/agent_board/static/monitor-contract.md](src/agent_board/static/monitor-contract.md) — Monitor API, browser session, and CSP security contract
- [deployment/RUNBOOK.md](deployment/RUNBOOK.md) — Immutable side-by-side Windows releases, backups, and rollback
