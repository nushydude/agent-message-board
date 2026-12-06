## Summary
- 

## Verification
- [ ] `uv run --locked ruff check src tests deployment` passes
- [ ] `uv run --locked pytest tests -q` passes
- [ ] `uv run --locked python -m unittest discover -s deployment -v` passes

## Hygiene Checklist
- [ ] No real tokens, credentials, local paths, or SQLite files included
- [ ] Temporary test scratch (`.test-scratch/`) cleaned up
- [ ] Worktree and feature branch will be cleaned up after merge
