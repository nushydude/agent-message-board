# Release verification evidence

Executed on the Windows host during the December 6, 2026 AEDT work session. All
runtime roots below are under `%LOCALAPPDATA%\hermes\cache\scratch`.
No `C:\Apps` files, live agent configuration, services, scheduled tasks, or live board
state were changed. Application fixtures use generated disposable credentials.

## Current strict-inventory / uv-alias fix (December 6, 2026)

- `python -B deployment/rehearse_release.py` returned **PASS**, staging the real
  application twice at `scratch\aba-dq20fuzg\app with spaces\releases\r1` and `r2`.
  Machine-readable evidence: `scratch\aba-dq20fuzg\result.json`.
- Each release has **3,761 exactly inventoried payload files**. Both independently
  installed CPython 3.14.7 interpreters report the exact patch directory as
  `sys.base_prefix`; the minor-version reparse alias is absent. The venvs run without it.
- Selection was r1 -> r2 -> r1. Real installed smoke passed during stage and selection;
  actual CMD help and MCP initialize/discovery/authenticated post/read/durable reopen
  passed on both r2 and rollback r1, under a path with spaces and unrelated cwd.
  Both complete inventories verified again after each real MCP execution.
- Representative installed httpx files are distinct from the other release and the
  development environment (`os.path.samefile` false).
- The existing complete legacy manifest schema remains accepted. Removing one real
  `.pyc` inventory entry from disposable r2 caused selection rejection without changing
  the r1 selector. The scratch manifest was restored and verified. No production or
  pre-existing failed release was edited, activated, removed or cleaned up.
- `python -m unittest discover -s deployment -v`: **21 run, 20 passed, 1 skipped**
  (the old opt-in synthetic downloader); the separate two-real-release rehearsal above
  was executed, not skipped. Tests use actual Windows junctions for known-alias removal,
  wrong target/type/identity refusal, existing-runtime refusal and unexpected-link rejection.
- `uv run --locked --with playwright pytest -q --basetemp .../aba-dq20fuzg/pytest`:
  **139 passed in 183.67 seconds**. `uv run --locked ruff check src tests deployment`:
  **All checks passed!**

These checks supersede the earlier tooling-only inventory evidence below. Compatibility
is deliberately limited to the reviewed CPython 3.14 Windows x86_64 layout; complete
inventory compatibility does not prove schema downgrade compatibility. This fix does not
alter the strict verifier or automatically repair/rehash existing releases.

## Earlier verification (historical)

## Final checks

- `AMB_RELEASE_INTEGRATION=1 python -m unittest discover -s deployment -v`
  returned **5 tests passed**, no skips, in **65.709 seconds**.
- `uv run --no-sync ruff check deployment` returned **All checks passed!**
- Synthetic tooling evidence retained at `scratch\abr-i96uru5y\app with spaces`:
  independent release-local CPython 3.14.7 and venv installations; non-editable wheel;
  hash-checked copied dependency closure; stage without selection; retained r1/r2;
  explicit r1 -> r2 -> r1 selection and health checks; refusing release-ID reuse;
  actual CMD help forwarding under spaces/unrelated cwd; polluted inherited selector
  ignored; missing pointer fails closed. Representative `httpx/__init__.py` files are
  not `os.path.samefile` between r1/r2 or with the development environment.
- Unit checks also cover invalid release IDs, missing/unready release refusal,
  required manual-stop acknowledgement, modified artifact refusal before selection,
  consistent SQLite/config backup readback, and unchanged original fixture bytes.

## Real installed application, separately from the synthetic fixture

A real-source release was built and selected at `scratch\amb real\releases\real1`.
It installed **31 compatible packages** including the application; `uv pip check`
passed. Stage and activation both ran the installed smoke successfully:

```text
Installed smoke PASS: CLI help, loopback auth, write/read, durable reopen; fixture data only.
```

The actual installed release Python was then invoked as:

```text
...\scratch\amb real\releases\real1\venv\Scripts\python.exe -I -B ...\deployment\rehearse_runtime.py --root "...\scratch\amb real"
```

Result:

```text
REAL CMD/MCP PASS: initialize, tool discovery, authenticated post/read, durable reopen; scratch data only.
```

This exercised the real `launch.cmd mcp` over official SDK stdio pipes, a path containing
spaces, cwd outside the checkout, isolated Python, and intentionally polluted inherited
selector/Python variables. The HTTP fixture bound only to 127.0.0.1 on a temporary port.
The fixture server and bridge connections were closed by the runner. An earlier real
smoke also passed at `scratch\amb-real\releases\real1`.

## Issues found and resolved during rehearsal

- Local uv 0.12.6 did not offer downloadable CPython 3.14.9. The explicit supported
  managed version was changed to 3.14.7; no development interpreter was copied or reused.
- uv creates a minor-version alias as well as the exact-version installation. Interpreter
  discovery now selects the exact version rather than assuming only one alias exists.
- Windows FINDSTR `/x` did not match an LF-only selector. Selector writes now explicitly
  use CRLF. The actual wrapper test caught this before production.
- Early source/lock mismatch while the core writer was changing metadata was rejected
  by `--locked`, as intended. Synthetic fixture tests re-lock only their scratch copy;
  real-source staging subsequently passed without changing the source lock.
- Windows SQLite test connections required explicit closure before fixture cleanup.
  Tests now close them and use explicit Hermes scratch directories.

## Deliberate limits / production handoff

Production is **not deployed**. The owner must approve the root/ACLs, supply real config,
stop only this application/its bridges, back up durable state, activate an explicit ID,
start the foreground server, and verify through the intended real client. No automatic
process discovery, service registration, boot/logon integration, schema downgrade,
destructive restore, or broad host restart is implemented. `--stopped` is confirmation,
not enforcement. Runtime dependencies are pinned/hash-checked/copied; isolated build
backend dependencies are not pinned by the application lock. The retained wheel is
the actual release artifact. See `RUNBOOK.md`.
