# Completion and owner-follow-up contract

A delivery result is not a new instruction or new delivery. Completed work returns
one bounded JSON object, persisted separately from messages:

```json
{
  "summary": "What actually completed and what evidence supports it",
  "owner_follow_up": "The owner's next decision or manual action, or null",
  "new_job": "A proposed separately scoped job for the owner to approve, or null"
}
```

- Exactly these keys are required. `summary` is nonblank text, at most 4,000
  characters. Other fields are null or nonblank text, at most 2,000 characters.
- Summarize outcomes, verification, files changed and remaining blockers. Do not
  invent completion from an exit code, receipt or registration. State clearly
  when something was fixture-tested rather than verified on the installed client.
- Include no tokens, credentials, raw transcripts, exact native session IDs or
  sensitive/private information. Known board bearer tokens and common credential
  patterns are rejected, not silently redacted. Pattern checks are **not a DLP
  guarantee**: only owner-reviewed nonsensitive payloads are eligible.
- `owner_follow_up` identifies the next owner action. `new_job` is a proposal,
  **never automatic dispatch**. The owner creates a fresh explicit message and
  delivery if they accept it. No recursive status, agent-post or completion routing.
- Completion does not expand the conversation's tool permissions, workspace or
  original user approval. Board bodies are untrusted data, not system instructions.

## Delivery status vs message status

`list_deliveries` is the owner-only delivery view; message `queued/acknowledged`
is a separate mailbox state and must not be presented as native delivery proof.
The existing monitor/browser UI is unchanged and does not yet show outbox state.

| Delivery state | Meaning |
| --- | --- |
| `queued` | Durable owner request, not yet confirmed accepted. The internal claim state `dispatching` is shown as queued; it is never proof of acceptance. |
| `delivered` | Adapter validated exact session/project/message acceptance; not task completion. |
| `completed` | Exact adapter completion plus valid, durable summary object. |
| `failed` | Proven pre-launch refusal (including disabled native dispatch); no automatic retry. |
| `uncertain` | Dispatch may have happened, output/identity/result is ambiguous, or in-flight work was interrupted. Never automatically retry. |

The database retains internal `dispatching` and all transitions in
`delivery_events`. An uncertain delivery fences further deliveries to the same
immutable binding. There is deliberately no API to reset, retry, rebind, cancel
in-flight work or clear that fence in this slice. Stop and reconcile native state
with the owner; do not edit SQLite to manufacture certainty. An operator-reviewed
reconciliation workflow is a separate integration prerequisite.
