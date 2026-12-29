# Run the review loop and read status

This guide shows how to run the MVP-1 creator/reviewer loop with the fake runner and how to interpret the `podcast status` output.

## 1. Run the loop

By default, `podcast review` uses the local Codex/Claude CLIs configured in `episode.yaml` or
`~/.config/podcast-pipeline/config.yaml` and writes protocol state under `copy/protocol/<asset_id>/`.

The dashboard review runs the same loop with the same episode context (summary, chapters, transcript excerpt and hosts).
Its log says whether a text was accepted and selected, or whether you have to choose one under **Pick**.

The episode summary is optional. Review uses it when the persisted JSON is a regular UTF-8 workspace
file of at most 1 MiB without symlink components and contains valid summary data. Key points, when
present, must be a list of strings. If the summary is unreadable or invalid, review reports why it was
omitted and continues with the available chapters, transcript excerpt and hosts.

Review prompt context admits up to 65,536 characters across summary, key points, chapter text and
host names, and up to 200 combined key points, nonblank chapter lines and hosts. Excess context stops review
before the creator or reviewer runs. Shorten the supplemental context and retry. The transcript
excerpt still clips at 4,000 characters and includes a truncation marker when clipped.

Prompt receipts under `copy/provenance/prompts/` are addressed by a SHA-256 digest of their
canonical JSON fields, including the template name, rendered text, context, glossary and examples.
Prompt rendering requires Unicode scalar text in template names and sources, all context keys and
values (including unused entries), glossary entries and few-shot examples. An unpaired surrogate
stops rendering before a prompt receipt or model call. Valid text, including characters outside
the Basic Multilingual Plane, keeps its existing receipt identity.
Identical receipts reuse the same reference. Older references still resolve to their original files.
Prompt template names must be unique within the registry. Duplicate names fail at construction.

```bash
podcast review \
  --workspace ./workspaces/ep_001 \
  --episode-id ep_001 \
  --asset-id description \
  --max-iterations 3
```

If you do not have the CLIs installed, use the fake runner instead:

```bash
podcast review \
  --fake-runner \
  --workspace ./workspaces/ep_001 \
  --episode-id ep_001 \
  --asset-id description \
  --max-iterations 3
```

Notes:

- One review loop per asset can run in a workspace at a time, across CLI and dashboard processes.
  If review reports that the asset is already running, wait for it to finish and retry.
  Other assets can run in parallel. The lock releases when the process exits.
  Leave the workspace's `.review-locks/` directories in place when archiving checkpoints.
  They must be real directories; review refuses a symlinked lock path.
  If closing the lock also fails, the review error stays primary and includes the lock path.
  A close failure after a completed review names the saved checkpoint. Check that file and
  rerun to resume once the lock is released.
- `--workspace` can name an existing initialized workspace. Repeating the command resumes
  `copy/protocol/<asset_id>/state.json` with the same `--max-iterations`; completed rounds
  are not sent to the agents again. Locked terminal runs make no agent calls or selection changes;
  the CLI and the dashboard job say so ("no agent calls") instead of reporting a fresh result.
  A selection conflict, invalid protocol state or unreadable saved candidate evidence ends
  `podcast review` with a "Review stopped" message and exit code 1, not a traceback.
  The same 8 MiB UTF-8 JSON limit applies when saving and resuming the state file.
  A proposed checkpoint over the limit reports its size and leaves the previous checkpoint,
  numbered evidence and selection intact. Retry with shorter creator or reviewer output.
  If the saved state path contains a special file or symlink, restore or repair it before retrying.
  Programmatic callers must pass a positive integer for `max_iterations` on both fresh and resumed runs.
- Saved review candidates must use `copy/candidates/<asset_id>/candidate_<UUID>.json`, with
  one file per UUID and the same UUID in the filename and JSON. If review stops on conflicting
  evidence, verify the canonical file against the checkpoint and archive conflicting copies
  outside the active candidate directory before retrying.
- When review publishes an identical immutable candidate again, it restores missing text or
  derived HTML from the saved candidate under the workspace lock. A companion with different
  bytes stops publication and the error names the file. Verify and archive that file before
  retrying to rebuild it from the saved candidate.
- Review loads regular UTF-8 candidate JSON without symlinks, up to 8 MiB per file and
  64 MiB total for the asset. The asset's candidate directory may contain up to 4,096 entries,
  including companion files, unrelated files and subdirectories. If a limit is exceeded,
  move unrelated entries or archive older candidates outside that directory. Keep all
  candidates referenced by the current checkpoint.
  Review stops before calling either agent or changing the checkpoint or selection.
- Each completed candidate/review is checkpointed before the next agent call. After an agent
  failure, fix the cause and repeat the command. Invalid protocol state stops before agent calls.
  On resume, every completed round must match its numbered review in `copy/reviews/<asset_id>/`.
  Older reviews without a reviewer label use `iteration_XX.json`. Review stops before calling agents
  or changing the checkpoint or selection if a numbered review is missing, invalid or changed.
  Every value the file states must equal the checkpoint's saved JSON exactly, so `true` in place
  of `1`, a respelled number or a respelled timestamp counts as a change. Older files may omit fields.
  Review timestamps with a sub-minute UTC offset are saved in UTC, because JSON keeps whole minutes only.
  Numbered reviews from older runs that still say `+00:00` or `-00:00` match a checkpoint that says `Z`
  only when the rest of the timestamp is identical.
  Restore the matching file from backup or archive the run before starting fresh.
  Protocol JSON accepts only finite numbers, including in candidate and review provenance metadata.
  Each new round must satisfy the same protocol validation as a saved round. Invalid creator or
  reviewer output, including nonfinite numbers, stops before the checkpoint or selection is updated.
- For an intentional fresh run, archive `copy/protocol/<asset_id>/` and
  `copy/reviews/<asset_id>/` outside their active paths (for example, under
  `review-archive/<timestamp>/<asset_id>/`) before repeating the command. Keep the candidate
  history and workspace state: a fresh run can use the latest candidate as a seed.
  Do not delete paid review evidence.
- `--asset-id` must match `^[a-z][a-z0-9_]*$`.
- Agent CLI configuration is documented in `reference/configuration.md`.
- On convergence, the command prints the selected asset path. If the accepted text replaces your own text (custom
  text, curated tags or a hand-edited selection) and no candidate holds it, review first saves it as a candidate.
- Review iterations are written under `copy/reviews/<asset_id>/iteration_XX.<reviewer>.json` when the reviewer label is set.
- The loop stops when the reviewer returns `ok` and the creator reports `done`, immediately
  when the reviewer requests `needs_human`, or at `max_iterations`. Human decisions stay locked on resume.
- If a producer changes the selected text, format, candidate or manual provenance while review runs,
  automatic selection stops with a conflict. The newer selection and completed review evidence survive;
  inspect them with `podcast pick` before deliberately starting a fresh run.

## 2. Inspect loop status

```bash
podcast status --workspace ./workspaces/ep_001
```

Example output:

```
Workspace: /absolute/path/to/workspaces/ep_001
Asset: description
  Iteration: 2/3
  Verdict: ok
  Outcome: converged
  Blocking issues: none
  Outstanding issues: none
```

If no protocol state files exist, `podcast status` reports that no state was found under `copy/protocol/`.

## 3. Status fields

- `Asset`: the asset id the loop is drafting.
- `Iteration`: `current/max`; `0/max` means no iterations are recorded yet.
- `Verdict`: the latest reviewer verdict (`ok`, `changes_requested`, `needs_human`, or `none`).
- `Outcome`: `in_progress`, `converged`, or `needs_human`; a decision reason appears as `Outcome: ... (reason=...)`.
- `Blocking issues`: count of issues with `severity=error`.
- `Outstanding issues`: total issue count plus per-issue lines with severity, message, and optional `code` or `field`.

For initialization failures, cleanup and retry behavior, see
[Initialize a workspace](../tutorials/episode-workflow.md#1-initialize-a-workspace-init).
