# Exact-session event-driven delivery: first slice

## Implemented boundary

This is source-only, synthetic-tested delivery infrastructure. **Installed
Antigravity dispatch is hard-disabled**: its adapter raises
`native_dispatch_disabled` before launching any process. No live conversations,
clients, credentials, other repositories, production service or deployment were
used or modified. Other providers are explicitly unsupported, without fallback.

The existing mailbox, browser authentication, monitor and favicon are preserved.
Posting or registering alone still never starts an agent. Agent clients must not
poll for work: the board consumes its own SQLite outbox on startup and on an
in-process condition signal after each successful enqueue commit. There is no
worker timer, inbox poll or repeated inference request.

## Owner API (not advertised through the agent MCP bridge)

Existing authenticated loopback `POST /tools/<name>` transport and bearer owner
identity are used. Current global owner identity **and** project `owner` grant
are required. Cookies/browser origins remain forbidden on this API. These tools
are not a new browser UI or a live-client configuration workflow.

1. The owner first designates an exact native conversation; the corresponding
   agent uses the existing `register_session` operation. Registration is still
   not a resumability/ownership guarantee.
2. `approve_delivery_binding` requires:
   - `project`, `actor`, `provider` (only `antigravity` supported), `session_id`
     (exact opaque board registration ID), `native_project_id` (exact native
     project ID, not an inferred board slug), absolute existing `workspace`;
   - `closed: true` and `board_managed: true` owner attestations.
   Session project/actor/provider must match literally. Neither IDs nor malformed
   flags are normalized. The immutable record stores the approver, time and
   resolved workspace. A native provider/session can have only one binding even
   if it was registered under another actor or project.
3. Owner `post_message` uses an explicit `recipient`, `kind: "message"` and an
   idempotency key. Project defaults and implicit thread recipients are not
   execution authority. The body must be reviewed, nonsensitive untrusted data.
4. `enqueue_delivery` requires `project`, `actor`, `provider`, `binding_id`, and
   `message_id`. It requires that exact owner's message and recipient. No body,
   executable, flags, workspace, tools, environment, credentials or permission
   override can be supplied to this operation. Wrong targets fail closed.
5. `list_deliveries` requires `project`. It returns owner-scoped delivery metadata
   and completion summary when present, not native IDs or workspace paths.

A message can have only one delivery. Repeating the same enqueue returns that
existing delivery; changing its target is a conflict. There is no automatic retry
of failures or uncertainty. Agent messages, replies, status messages and completion
summaries never enqueue anything, even if a message body asks them to.

## Worker and durability

`agent-board serve` owns one foreground worker lifecycle. Library callers using
`make_server` alone explicitly own `DeliveryWorker(board.deliveries).start()` and
`stop()`. The default adapter is always disabled; no flag/config/API enables real
dispatch or selects the fixture adapter.

- SQLite enqueue, uniqueness and first audit event commit atomically. Only then
  is the worker condition notified. Startup scans committed queued rows, so a
  crash between commit and notification does not lose the delivery.
- One OS file lock per database prevents a second process/thread worker from
  dispatching or falsely recovering the first worker's in-flight records. A single
  serial worker is intentionally stricter than per-session serialization: all
  sessions are serial in this first slice. No unbounded parallelism.
- Claim is durable before adapter entry. Interrupted claims/deliveries become
  `uncertain` on startup, not requeued. Unknown outcomes fence that session's
  queued followers. Unaffected sessions can still be selected.
- No lost wake between an empty query and condition wait: a generation counter
  captures commit notifications in that window. Stop is another explicit signal.
- Grants, runner/trust scopes and resolved workspace are rechecked before each
  adapter call. Removed authority never silently selects another session/provider.
- All enqueues must go through the **same running Board instance/process** for
  immediate wakeups. Direct DB writers and cross-process enqueue writers are not
  supported. Queued rows left by a stopped service replay on its next startup.
- Unexpected worker/database failure suppresses sensitive exception text, stops
  the consumer and surfaces through `stop()`; it does not retry. Monitoring and
  independent worker health reporting are follow-up work.

See `completion-summary-contract.md` for state and owner-follow-up semantics.

## Antigravity local evidence and synthetic adapter

Read-only local `agy --help` was run before implementation. It advertises
`--conversation`, `--project`, `--mode` (`accept-edits`, `plan`), `--sandbox`,
`--disable-slash-commands`, `--input-format stream-json` and
`--output-format stream-json`. It also advertises unsafe autoapproval and latest
conversation options; these are not used. Help alone **does not establish**:

- enforceable filesystem-write/terminal/MCP/tool deny permissions;
- a reliable closed/board-owned session check or exclusive harness ownership;
- native project/session matching, acceptance/result envelope, or structured
  stdin message schema;
- plan/sandbox behavior when resuming an existing session with preexisting tools.

Therefore real execution stays disabled. `FixtureAntigravityAdapter` is a
programmatic test-only Python subprocess adapter, never a selectable live mode.
It executes **only the current absolute Python interpreter** with `-I` and an
explicit `.py` fixture under the approved synthetic workspace, no shell. Candidate
arguments include exact `--conversation` and exact native `--project`, plan,
sandbox and slash-command disabling. The body is structured stdin, not argv.
Environment is allowlisted with synthetic home/temp directories; no inherited
board token, API key, provider profile, credential variables or raw output logs.
Output is bounded before parsing, timeout kills and waits for the owned fixture
child; any ambiguous/malformed/incorrect-identity/nonzero outcome is uncertain.

Its two-line accepted/completed NDJSON protocol is an **invented fixture contract**,
not represented as native Antigravity protocol. Fixture output is collected after
exit; actual streaming acceptance remains unimplemented until the native protocol
is verified. A fake process pass proves the boundary, not live integration.
Fixture scripts are trusted local test code; this adapter is not a sandbox for
arbitrary Python supplied by a client. No prompt is treated as an enforcement
mechanism. Real dispatch cannot be enabled by passing an adapter name to a tool.

## Native integration prerequisites / separate owner-approved job

1. Inspect authoritative installed CLI documentation/source without inference to
   verify exact project/session resolution and structured stdin/result schemas.
2. Prove a native, non-bypassable deny policy for mutation, terminal, external
   tools/MCP and credentials, including on resumed sessions. A plan instruction,
   candidate `--mode plan` flag or generic `--sandbox` label is insufficient.
3. Verify closed board-managed session ownership and exclusive harness access;
   owner attestations alone cannot prove a native client is disconnected.
4. Have the owner explicitly provision a fresh isolated synthetic native project
   and closed session and approve any bounded live integration separately. Never
   test against an existing working conversation/repository or infer “latest”.
5. Implement identity-checked native acceptance/completion parsing, bounded
   streaming output/process-tree cleanup, health reporting, reconcile/cancel and
   session-liveness handling. No ambiguous automatic retry.
6. Only then consider a separately reviewed real adapter. New providers implement
   the same explicit target, preflight refusal, exact acceptance and completion
   contracts with independent enforcement proofs; unsupported means rejected,
   never delegated to another provider.

## Persistence, backup and verification

New additive tables: `delivery_bindings` references `sessions`; `deliveries`
references bindings and messages; `delivery_events` and `delivery_completions`
reference deliveries. Existing core rows and sessions remain intact. Use SQLite's
backup API for a consistent whole database snapshot (not a filtered table export).
Restore while the service is stopped, with the matching owner-controlled config;
startup conservatively marks any restored in-flight jobs uncertain. Do not back
up/restore an OS lock as proof of ownership. For filtered imports the dependency
order is core sessions/messages, bindings, deliveries, events/completions; reverse
it for deletion. Synthetic tests exercise additive initialization, backup/restore,
foreign-key integrity and preserved mailbox rows.

Run from this repository, with all temporary state inside it:

```text
mkdir -p .test-scratch
uv run pytest tests/test_delivery*.py tests/test_antigravity_delivery.py -q --basetemp .test-scratch/delivery
uv run pytest tests -q --basetemp .test-scratch/full-suite
uv run ruff check src tests
```

Optional Edge/browser tests require the existing optional Playwright dependency;
no browser/session changes are part of this first slice. No build or verification
command deploys this source or updates an installed runtime.
