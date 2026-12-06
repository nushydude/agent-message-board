# Delivery first-slice verification

Source-only synthetic verification; no production deployment or installed-client
integration is claimed.

## Executed checks

- `uv run ruff check src tests` — **All checks passed**.
- `uv run pytest tests -q --basetemp .test-scratch/final-suite` —
  **78 passed, 4 skipped**. Optional Playwright/browser checks were skipped;
  no browser profile or existing browser session was modified.
- `uv run pytest tests/test_delivery*.py tests/test_antigravity_delivery.py -q --basetemp .test-scratch/delivery-final` —
  **43 passed**.
- Local read-only `agy --help` succeeded. No installed native CLI invocation
  beyond help, no inference and no credentials/client setup occurred.

TDD red/green checkpoints were executed for missing owner APIs, missing worker,
missing fixture adapter, missing credential/duplicate-session protection, and
missing foreground CLI worker lifecycle before implementing those behaviors.

## Exercised contracts

- Durable exact binding and owner-only enqueue/read; explicit recipient required;
  idempotent concurrent requests; no project/provider/actor/session fallback.
- Unsupported providers, forged command/tool/token/actor fields, wrong project,
  session or message, non-owner requests, owner/agent authority boundaries and
  owner-status/agent-reply recursion denied.
- Startup replay, idle condition wake after committed enqueue, no timed worker
  wait, serialized deliveries, independent-worker ownership lock, interrupted
  claim/delivery -> uncertain, fenced same-session followers and no retry.
- Fresh subprocess fake CLI with exact native IDs, approved cwd, no shell,
  structured stdin, plan/sandbox/slash-disable candidate flags, sanitized env.
- Wrong native project/session/message acceptance, missing acknowledgement,
  malformed JSON, invalid completion, nonzero exit, oversized output and timeout
  produce uncertainty rather than success/retry. Unapproved fixture paths reject
  before process launch.
- Known tokens/common credential markers cannot enter the outbox. Scope changes
  reject before adapter entry. Completion summary survives Board restart and
  never creates a new job.
- Real authenticated loopback owner API plus fake adapter completion/readback;
  hostile Origin, extra execution arguments and agent enqueue denied.
- Additive initialization on a pre-feature store, SQLite backup/restore,
  foreign-key integrity, audit history and preserved mailbox messages.

## Limits and retained state

- Real Antigravity dispatch is hard-disabled; help does not prove enforced
  no-mutation permissions, native ownership/liveness or the native wire protocol.
  The Python fake protocol is explicitly synthetic, not fabricated native output.
- Other providers remain unsupported. The browser monitor remains unchanged and
  its mailbox statuses are not delivery statuses.
- One serial worker is intentionally stricter than per-session concurrency.
  Immediate notifications require the same running Board process. Reconciliation
  for uncertain work, native streaming/process-tree cleanup and live-client
  integration require a separate scoped job; see `delivery-first-slice.md`.
- No independent model review was invoked under the no-inference constraint;
  the parent/owner can review this source and recorded execution evidence.
- Repository began with no commits and all core files untracked. No staging,
  commits, pushes, releases, client edits or production changes were made.
- `.test-scratch/` is ignored and intentionally retains synthetic test fixtures
  and databases for inspection. The first red run used pytest's default system
  temporary directory; its exact task-owned `pytest-13` tree was subsequently
  removed and absence verified. All subsequent pytest base directories were
  explicitly inside this repository. Test-owned subprocesses/HTTP workers were
  terminated/joined by their tests; no delivery daemon remains.
