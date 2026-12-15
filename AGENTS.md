# Agent Instructions

`podcast-pipeline` is a local-first pipeline that turns recordings and transcripts into reviewed episode copy (shownotes/description/announcements via chunking + hierarchical summarization and a multi-model Creator/Reviewer loop), Auphonic outputs and publish-ready assets.

## Git Commits and Pushes (Required)

- Do **not** run `git commit` or `git push` unless the user explicitly asks you to commit/push.
- If the user does not ask for a commit, leave changes uncommitted and report `git status` plus the exact commands the user can run.

## Project Structure

- `src/podcast_pipeline/` – library; `entrypoints/cli.py` is the `podcast` CLI (`[project.scripts]`)
- `tests/` – pytest suite (some tests need Playwright Chromium: `uv run playwright install chromium`)
- `docs/` – Sphinx + MyST docs (`just docs` preview, `just docs-build`)
- `specs/` – local spec docs, gitignored

## Quality Gates (Required)

A bugfix/feature is not finished unless these pass:

```bash
just lint       # ruff check + ruff format --check
just typecheck  # mypy src tests
just test       # pytest
```

`just check` runs all three. Without `just`: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src tests`, `uv run pytest`. CI (`.github/workflows/ci.yml`, manual `workflow_dispatch` only) runs the same gates.

## Session Completion

When ending a work session:

1. **Document remaining work** - include anything that needs follow-up in the handoff
2. **Run quality gates** (if code changed)
3. **Update project documentation** - keep relevant workflow and user-facing docs current
4. **Commit/push only if the user asked for it** (see above); otherwise report `git status` and the commands to run
5. **Hand off** - provide context for the next session
