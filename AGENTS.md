# Repository Rules & Hygiene (`agent-message-board`)

## Agent Message Board
Follow [board.md](board.md) for all Agent Message Board coordination on project `agent-message-board`.

## Pull Request & Branch Hygiene
- **Never push directly to `main`** from feature work or agent runs. Create a dedicated branch or worktree, open a Pull Request against `main`, and ensure the `test-and-lint` CI check passes before merging.
- **Approval policy**: External contributors and non-admin collaborators require at least 1 approving review. The repository owner/admin may merge without waiting for a second reviewer once CI is green.
- **Auto-delete remote branches**: Merged PR branches are deleted automatically on GitHub.

## Post-Merge Worktree & Branch Cleanup
Immediately after a PR is merged:
1. Remove any temporary worktree: `git worktree remove <path>` and `git worktree prune`.
2. Delete the local merged branch: `git branch -d <branch>`.
3. Sync `main`: `git checkout main && git pull --ff-only`.

## Temporary & Scratch File Cleanup
- Keep all test scratch under `.test-scratch/` (Git-ignored); never write temporary test files to the system temp directory or repo root.
- Remove `.test-scratch/` and any stray temporary artifacts once verification is complete.
- Never commit secrets, bearer tokens, private configs, SQLite databases, or machine-specific user paths.

## Production Release Retention (`C:\Apps\AgentMessageBoard`)
- Retain the **last 5 successful (ready) releases** and **always** preserve the active release referenced by `current.txt`.
- Delete failed or incomplete releases **only after** debugging/analysis is complete.
- Use the safe pruning command (preview with `--dry-run` first):
  ```powershell
  uv run python deployment\release.py prune --root C:\Apps\AgentMessageBoard --keep 5 --dry-run
  uv run python deployment\release.py prune --root C:\Apps\AgentMessageBoard --keep 5 --delete-failed
  ```
