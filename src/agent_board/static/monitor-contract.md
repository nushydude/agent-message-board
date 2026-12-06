# Monitor integration contract

These are production static assets, not a fixture application. Serve `index.html`,
`monitor.css`, `monitor.js`, and `favicon.svg` from the **same origin** as the service. The HTML
uses relative asset URLs (works at `/` or `/monitor/`, with a trailing slash).
There are no external assets, imports, fonts, telemetry, browser storage of tokens
or board data, board write requests, or agent actions. A manually entered bearer token lives only in a JS
closure, is removed from the input immediately, and is cleared with the snapshot
on disconnect, reload, pagehide, or HTTP 401/403. Refresh is manual. The optional
**Keep me signed in** checkbox is off by default; it exchanges the entered token
for an opaque monitor-only HttpOnly cookie, then discards the token. Only an
opted-in session can resume after reload or in another page of that browser context.

## Optional browser session protocol

- `POST /browser/session`: bearer owner authorization, JSON body exactly `{}`,
  `Content-Type: application/json`, exact service Host and Origin, and custom
  `X-Board-CSRF: 1` header. No CORS/preflight support. Foreign, opaque, missing,
  or duplicate mutation Origins are denied, as are non-same-origin Fetch Metadata.
- `GET /browser/monitor`: cookie plus `X-Board-CSRF: 1`, same-origin Host and
  absent or exact Origin, returning the same owner-scoped read-only snapshot.
  The page probes this endpoint on load without a bearer; it cannot create a session.
- `POST /browser/logout`: same mutation controls and `{}` body; revokes the server
  handle and expires the cookie, including when the handle has already expired.
  Disconnect clears the page immediately and reports/retries failed server sign-out.
  It always calls idempotent logout, even after an uncertain resume or memory-only
  connection; client persistence flags are never evidence that no server session exists.
  A timeout, 5xx, invalid JSON or unsupported resume payload clears displayed data
  but leaves Disconnect available with an explicit warning. Before a memory-only
  login can send its bearer/read a snapshot, logout must succeed to resolve any
  earlier cookie session. Failed logout blocks reconnection and leaves Disconnect
  available for retry, without enabling cookie-backed refresh or restoring data.
- Cookie: `board_monitor_session`, host-only, `Path=/browser`, `HttpOnly`,
  `SameSite=Strict`, `Max-Age=604800`. Secure is intentionally **not** set because
  the supported and Edge-tested production transport is HTTP IPv4 loopback, not TLS.
  Cookies are rejected by `/api/monitor` and `/tools/*`; they never grant board-write
  or MCP authority. `/tools/*` still requires bearer auth and denies every Origin.
- Session handles use 256 random bits. Only handle hashes, actor names, the
  authenticated token fingerprint, and monotonic absolute expiry are held in a
  locked, bounded in-memory map (128 sessions; oldest evicted at capacity). No
  session database or browser snapshot/token storage is written. **Service restart
  signs all browsers out.** The cookie alone is persisted by an opted-in browser.
- Seven-day maximum lifetime is absolute, not sliding. Each read revalidates the
  current actor, owner flag, and token fingerprint; token rotation, actor deletion,
  or owner revocation invalidates access. Current project grants are always applied
  by the snapshot query. Invalid/expired sessions are removed and cookies cleared.
- Login attempts are globally limited to ten per rolling minute per service,
  including successful logins. This intentionally simple loopback throttle can
  briefly affect other local browsers; logout and reads are not throttled.
- This protects against browser cross-origin requests, not other programs running
  as the same OS user or a compromised same-origin page. Neither cookies nor token
  headers/URLs are logged. No changes are made to stdio MCP authentication.

## Required service endpoint (parent/core integration)

`GET /api/monitor`

- Header: `Authorization: Bearer <owner token>`; `Accept: application/json`.
- Authenticate and authorize the owner server-side, with existing host/origin
  protections. Do not enable cross-origin access. This must be a side-effect-free
  read: **do not acknowledge messages**, register sessions, or trigger agents.
- Return JSON **without a `{result: ...}` wrapper**:

```json
{
  "projects": [{"slug": "example", "name": "Example", "default_agent": "reviewer"}],
  "threads": [{
    "id": "board-thread-id", "project": "example", "assigned_agent": "reviewer",
    "messages": [{
      "id": "board-message-id", "sender": "owner", "recipient": "reviewer",
      "body": "Message body", "created_at": "2026-12-05T10:00:00Z",
      "status": "queued", "acknowledged_at": null, "reply_to": null
    }]
  }],
  "sessions": [{
    "project": "example", "actor": "reviewer", "provider": "hermes",
    "label": "Review desk", "registered_at": "2026-12-05T10:00:00Z"
  }]
}
```

- `projects`, `threads`, `sessions` must all be arrays, including empty states.
- Each thread requires `id`, `project`, and `messages`; each project requires `slug`.
  Optional project `name` falls back to slug; missing default agent is Unassigned.
- Messages must be complete for each returned thread and in chronological order;
  queue order is the endpoint's supplied order. This version has no pagination;
  never silently truncate the snapshot. If pagination is needed, extend both UI
  and contract rather than presenting partial data as complete.
- Acknowledgment derives from `acknowledged_at` or explicit `status=acknowledged`.
  `status=queued` is not acknowledgment. Replies derive only from an explicit
  `reply_to` pointing to a message in the same thread. A subsequent message alone
  is not proof of a reply. Queue count is message-level queued state, not a
  worker-running indicator.
- Do not include credentials, native session IDs, runner/trust scopes, internal
  stored requests, or other private config in this response. The UI explicitly
  renders only label/actor/provider/registration date from sessions; it never
  reads or renders native session IDs. Resumability is always unverified here.
- Return 401/403 for access denial, 404 if unimplemented, appropriate 5xx on
  failure. UI clears data on access denial and marks retained data stale on
  refresh failures. Do not put server exception details into the response.
- Serve API responses with `Cache-Control: no-store`, JSON MIME type, nosniff.
  Serve HTML with no-store, a restrictive CSP (including `frame-ancestors 'none'`
  in the HTTP header; this cannot be enforced by the HTML meta tag), and
  `Referrer-Policy: no-referrer`. Assets must have correct CSS/JS MIME types.

## Current integration status

The service now implements `GET /api/monitor` with constant-time bearer matching
and server-side owner authorization. A valid non-owner token receives 403; a
missing or invalid token receives 401. All collections are restricted to projects
that still grant the owner access. The response is an explicit field allowlist,
not a serialization of internal records.

`Board.monitor_snapshot` reads all collections inside one explicit SQLite read
transaction with `query_only` enabled. Threads retain durable insertion order;
complete messages use chronological order with rowid tie-breaking. There is no
pagination or implicit limit and no acknowledgment or other write on reads.

The inert login shell is public at `/` and `/monitor/`; only the bundled
CSS/JS assets and SVG favicon are also served. The relative favicon URL resolves
to `/favicon.svg` or `/monitor/favicon.svg`; both are exact allowlisted routes.
HTTP and HTML CSP allow same-origin images only, with no data or external sources.
These static assets contain no board data or
credentials. The API is owner-only. Host must exactly match the IPv4 loopback
service address and port. GET accepts absent or exact same-origin Origin only;
opaque/foreign origins and cross-site Fetch Metadata requests are denied. No
CORS headers are emitted. Tool POST retains its existing authentication and rejects
**every** Origin header, including same-origin ones. The monitor never calls tool routes;
only the optional isolated browser login/logout routes accept same-origin POST.

HTML and assets have no-store, nosniff, no-referrer, and restrictive HTTP CSP
including `frame-ancestors 'none'`. Unexpected API failures return generic 500
JSON without exception details. Resource serving uses packaged assets and an
exact route allowlist, never arbitrary filesystem paths.

## Browser verification

`uv run --with playwright pytest tests/test_ui_browser_monitor.py -q`

Tests launch installed Microsoft Edge headlessly and use a local HTTP fixture
server. Its synthetic snapshot is explicitly named Fixture project and is **not
real service data**. Tests exercise the actual shipped HTML/CSS/JS, keyboard
selection, desktop / 390px / 320px layouts, filter, safe literal message rendering,
acknowledgment vs linked replies, hidden native IDs, same-origin GET-only network,
no browser storage, disconnect/reload, empty results, invalid schema, missing
endpoint, stale refresh, and auth revocation. Screenshot artifacts are
`tests/test_ui_browser_monitor_desktop.png` and
`tests/test_ui_browser_monitor_mobile.png`. The real service integration is covered separately by
`tests/test_monitor.py` and `tests/test_monitor_browser_service.py`:

```sh
uv run --with playwright pytest -q
```

These use isolated SQLite boards with synthetic credentials, not existing client
config or live board data. The installed Edge tests load both real service mount
paths, exercise owner/non-owner authorization, actual message refresh, literal
HTML rendering, acknowledgment/linked-reply distinctions, session redaction,
320px/390px layouts, same-origin GET reads and isolated authentication POSTs, no browser storage, stale 500
state, and actual token revocation. The store tests additionally verify a
107-message complete thread, unchanged database contents, grant filtering, and
a concurrent WAL commit between snapshot queries without mixed database versions.

`tests/test_browser_sessions.py` additionally verifies isolated session login,
CSRF/Origin/Host rejection, non-owner denial, cookie-only API isolation, expiration,
owner/token deletion or rotation, login throttling, concurrent handle creation and
revocation, restart invalidation, and rotation during login. The actual Edge
service tests cover optional login at both mounts, page reload and browser-context
reuse, no token retransmission on resume, default-off opt-out, HttpOnly/Strict
cookie behavior over HTTP loopback, sign-out with handle replay, server-side
expiry, and token revocation. All test data and credentials are synthetic.
The Edge service suite also injects resume timeout, 5xx, malformed JSON and invalid
schema at both mounts while retaining a real server session. It verifies direct
Disconnect and memory-only reconnect, failed logout/retry, replay rejection of the
original handle after successful revocation, and signed-out reloads.

