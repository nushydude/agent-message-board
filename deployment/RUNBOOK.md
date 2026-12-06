# Windows release runbook

This is a foreground application plus host-owned stdio bridges, not a Windows service.
Nothing here installs tasks, edits agent configuration, opens firewall ports, kills other
Python processes, or restarts Hermes. Production changes require owner approval.

## Layout and rules

```text
C:\Apps\AgentMessageBoard\
  releases\20261206-1\    # standalone managed Python + venv + installed wheel + manifest
    python\
    venv\
    artifacts\           # wheel, SHA-256 in manifest, uv.lock, exported hash lock
    runtime.py
    smoke.py
  current.txt             # atomic, explicit release ID; CRLF required by FINDSTR
  launch.cmd              # stable entry point; no Python/uv lookup on PATH
  config\board.json       # owner-maintained secrets/config, NOT inside a release
  state\board.sqlite3     # durable data, NOT inside a release
  backups\                # sensitive config + consistent SQLite snapshots
```

- Use a short absolute root. Do not relocate a completed release or its venv. Never
  run `pip install`, `uv sync`, or edit installed files in a retained release.
- Treat source as immutable while staging. Source and runtime must be separate.
- Stage uses a temporary source snapshot, `uv export --locked`, hash-checked wheel-only
  dependencies, and `uv pip install --link-mode copy`. It never fixes a stale source lock.
- Python is installed **inside the final release path** using uv-managed standalone
  CPython, with no registry/bin registration. The default is the explicitly rehearsed
  **3.14.7**, not a claim that this is the newest Python. The local uv catalog did not
  offer a 3.14.9 download; a newer reviewed uv may support a different exact patch.
- Stage does not select a release or touch durable configuration/data. Incomplete
  releases lack a ready manifest and cannot activate. Use a new ID after a failed stage;
  inspect/remove failed scratch builds manually, never overwrite a retained ID.
- Selection verifies every retained payload file (including `.pyc` and cache contents),
  rejects every remaining link/reparse point, and reruns installed-package
  smoke against temporary fixture data. Hashes detect accidental change, not a hostile
  administrator rewriting the manifest. Release immutability is an operating rule,
  not an ACL lockdown. Configure the root's Windows ACL before storing secrets:
  owner/admin/runtime identity only as appropriate. Backups contain bearer tokens.
- Only one operator may stage/select/change config at a time. `--stopped` is an explicit
  operator confirmation, **not** process discovery or enforcement. No PID-wide kills.
- The launcher clears inherited selector values, rejects missing/invalid pointers,
  uses isolated Python (`-I -B`), forwards stdio, and works outside the source cwd.
  Do not pass untrusted shell text as launcher arguments; use fixed owner-controlled args.

## Managed Python alias and inventory compatibility

uv 0.12.6 creates `python/cpython-3.14-windows-x86_64-none` as a directory
reparse alias even with `--no-bin --no-registry`; those flags concern registration,
not this alias. Stage removes **only** this known alias, immediately after install
and before creating any venv. It requires a junction/symlink whose resolved target
is exactly the regular in-release `cpython-3.14.PATCH-windows-x86_64-none` directory
containing the selected interpreter. A regular directory, different target, different
interpreter identity, or existing venv fails closed. No recursive deletion is used.
All later uv operations receive the exact patch interpreter path. Installed interpreter
base-prefix readback plus actual smoke/MCP runs in the real rehearsal establish that
the venv does not depend on the removed alias. Unexpected links remain forbidden by
the unchanged exact inventory policy; this is not an allowlist in verification.

The current implementation is intentionally scoped to standard CPython 3.14 Windows
x86_64 (`none` ABI). Other layouts require a separately reviewed staging change.
Complete legacy `status`/`sha256` manifests still verify. Older manifests omitting
bytecode, any other payload, or containing links do **not** activate/rollback: restage
from trusted source under a fresh ID. Never regenerate a retained manifest to bless
a changed release. A failed stage without a manifest remains unselectable; nothing
here repairs or removes existing failed/production releases. Inventory compatibility
is separate from application/database compatibility; rollback does not restore data.

## Database ownership (AUD-001)

`serve` resolves the database's canonical absolute path, acquires its exclusive
`<database>.delivery.lock` sidecar, then reserves the loopback listener **before**
opening SQLite, applying schema/directory changes, or recovering delivery jobs.
An occupied port leaves an existing database byte-for-byte unchanged and does not
create a new database. Parent directories and an empty lock sidecar may be created;
the sidecar is coordination metadata, not board data. Never delete, rename, or replace
the sidecar while any board/maintenance process is running. Lock ownership is released
by closing the handle, not by deleting the file. Windows listeners use exclusive socket
binding rather than address reuse.

Ownership covers HTTP startup, request handling, delivery recovery/dispatch, and shutdown.
Shutdown stops accepting requests, joins admitted request handlers, then stops the worker,
and only then releases ownership. If request joining is interrupted or the worker's bounded
join times out, ownership is retained while those components may still be active; do not
start a replacement writer until the original process has fully exited. A stopped-service
restart intentionally applies the new owner-reviewed directory and records its audit delta;
existing messages, sessions, acknowledgements, and delivery history are not reset.

Offline maintenance is also a writer: stop the service first and acquire the **same** token
before constructing a Board, changing config-backed directory/schema, restoring/replacing
database files, or making any direct SQLite writes. Hold it until all maintenance connections
and writers have closed. For an in-process maintenance operation:

```python
from agent_board.ownership import DatabaseOwnership
from agent_board.store import Board

with DatabaseOwnership(db_path) as ownership:
    board = Board(db_path, reviewed_config, ownership=ownership)
    # Perform approved maintenance here; close every connection before leaving.
```

`Board(path, config)` without an explicit token acquires ownership only for its complete
constructor/schema/directory initialization; it rejects an active service but is **not**
a lifetime maintenance/service guard. Embedded services must acquire one token before
binding/initializing and retain it through HTTP and worker shutdown, passing it to Board
and DeliveryWorker. Standalone workers still acquire the same lock before recovery and
retain it through stop. Do not reuse stale Board instances/configs across maintenance or
service restarts. The lock is cooperative, not an ACL or protection from raw SQLite tools,
old code that writes before locking, or an administrator. Use one local canonical DB path;
do not use hard-link aliases, rename/replace an active DB, or place it on a network share.
`--stopped` in release tooling remains an operator assertion, not ownership acquisition.

## Stage (while the old version can keep running)

Examples below are **CMD** commands, not executed production changes. Have Python 3.14
and uv available to the release operator. Runtime startup needs neither tool on PATH.

```bat
python <REPO_DIR>\deployment\release.py stage --source <REPO_DIR> --root C:\Apps\AgentMessageBoard --release 20261206-1 --python 3.14.7
```

Successful output says `Staged ...`; `current.txt` has not changed. Smoke verifies
installed CLI help, import provenance, loopback authentication denial, authenticated
post/read, and SQLite reopen using disposable data. It is **not** a production health
probe or a schema migration compatibility guarantee. Build-backend isolation is used;
runtime dependency pins/hashes are retained, but the build backend itself is not locked
by uv.lock. Retain the built wheel rather than assuming a future rebuild is identical.

For first install, create `config` and `state` outside releases, apply restrictive
Windows ACLs, and supply a reviewed config matching the README/config schema. Do not
put real tokens in this repository or shell history. Do not overwrite an existing config.

## Activate (one short manual handoff)

1. Record the old ID from `current.txt`. Stop **only this board's foreground server**
   with Ctrl+C and disconnect its MCP bridges through their owning clients. Do not
   terminate all Python processes or restart the entire desktop/gateway.
2. Freeze config edits and make a verified backup:

   ```bat
   python <REPO_DIR>\deployment\release.py backup --root C:\Apps\AgentMessageBoard --stopped
   ```

   This creates a fresh backup directory, copies config, uses SQLite's backup API and
   `integrity_check`, retains hashes, and leaves originals alone. With no existing DB it
   explicitly records `database_present: false`; this is valid for first installation.
   Backup is a required operator step, not silently triggered by selection.
3. Activate the explicit new release (integrity + fixture smoke + atomic pointer):

   ```bat
   python <REPO_DIR>\deployment\release.py activate --root C:\Apps\AgentMessageBoard --release 20261206-1 --stopped
   C:\Apps\AgentMessageBoard\launch.cmd serve --config C:\Apps\AgentMessageBoard\config\board.json --db C:\Apps\AgentMessageBoard\state\board.sqlite3 --host 127.0.0.1 --port 18765
   ```

4. Confirm the foreground server prints its loopback URL. Reconnect only the board's
   bridge clients; their fixed command is `C:\Apps\AgentMessageBoard\launch.cmd mcp`
   (or `cmd.exe /d /c ...` for a host that requires an executable). The bridge reads
   `AGENT_BOARD_URL=http://127.0.0.1:18765` and its own actor's `AGENT_BOARD_TOKEN`
   from the host environment. The HTTP server must already be running. Never launch an
   independent stdio bridge as a service; it must own the host's actual input/output pipes.
5. Check tool discovery, authenticated read, and a clearly labelled test post through
   the actual intended client. Confirm existing threads remain readable. Do not call
   fixture smoke alone a successful live handoff. If any check fails, roll back.

## Rollback

Stop only the board and disconnect only its bridges, as above. Then select a retained
**explicit old ID**; rollback reruns its hashes and fixture smoke and never reinstalls:

```bat
python <REPO_DIR>\deployment\release.py rollback --root C:\Apps\AgentMessageBoard --release OLD_RELEASE_ID --stopped
C:\Apps\AgentMessageBoard\launch.cmd serve --config C:\Apps\AgentMessageBoard\config\board.json --db C:\Apps\AgentMessageBoard\state\board.sqlite3 --host 127.0.0.1 --port 18765
```

No automatic data downgrade/restore occurs. Review schema compatibility before every
release. If the new release changed data incompatibly, **do not** start the old binary
against it. Preserve the current state/config and all SQLite sidecars first, then arrange
an owner-approved offline restore of a verified backup; account for messages created
since that backup. The tooling deliberately has no destructive restore command.

## Scratch verification

```bat
python -m unittest discover -s deployment -v
set AMB_RELEASE_INTEGRATION=1
python -m unittest discover -s deployment -v
```

The opt-in test downloads two independent runtimes, builds a **synthetic CLI fixture**,
stages r1/r2, selects r1 -> r2 -> r1, rejects ID reuse/missing pointers, checks copied
httpx files against development and another release using `os.path.samefile`, and runs
the actual CMD wrapper under a path containing spaces from an unrelated cwd. It keeps
its unique `abr-*` evidence directory under Hermes scratch. This is release-tool testing,
not a real-application CLI/MCP smoke.

For a real-source scratch release, stage/activate with a scratch `--root`, then use its
installed interpreter to exercise the actual CMD/MCP pipes:

```bat
SCRATCH_ROOT\releases\REAL_ID\venv\Scripts\python.exe -I -B <REPO_DIR>\deployment\rehearse_runtime.py --root SCRATCH_ROOT
```

That script refuses roots outside Hermes scratch. It uses installed application code,
temporary loopback HTTP + SQLite fixtures, actual MCP initialize/tool discovery and
post/read over the batch wrapper's pipes, polluted inherited selector/Python variables,
and an unrelated cwd. It is not a production-state test. Rehearsal results and paths are
recorded in `deployment/VERIFICATION.md`.

For a repeatable **two-real-release** stage/activate/rollback rehearsal (no synthetic
CLI), run `python -B deployment/rehearse_release.py`. It creates a new `aba-*` scratch
root, retains both releases and `result.json`, verifies exact inventories before/after
real CMD/MCP runs for r2 and rollback r1, checks the interpreter base and copied
dependencies, and proves omitted-bytecode manifests fail without selector changes.
It does not touch production and does not prove database migration compatibility.
