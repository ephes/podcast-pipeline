# Run the text pipeline

This guide walks through the text pipeline: chunk a transcript, summarize it, and generate candidate assets. By
default, `podcast draft` uses the configured local drafter CLI for real LLM-backed output. Add `--dry-run` when you
want deterministic stub output without external agent calls.

Install the `podcast` command first, see "Getting started" in the
[README](https://github.com/ephes/podcast-pipeline#getting-started).

## 1. Prepare inputs

- A transcript plain-text file (UTF-8).
- Optional: a chapters text file with one chapter per line.

## 2. Run the complete pipeline

Run summaries and candidates in one step:

```bash
podcast draft \
  --workspace ./workspaces/ep_001 \
  --transcript /path/to/transcript.txt \
  --chapters /path/to/chapters.txt \
  --episode-id ep_001 \
  --host Ada \
  --host Ben \
  --candidates 3
```

Notes:

- A new workspace requires `--transcript`; an existing workspace can reuse `transcript/transcript.txt`.
- `--host` is repeatable. Stored host names are reused on later runs and included in the LLM prompts.
- The configured drafter CLI defaults to Claude and can be overridden through the agent configuration.
- Existing chunks and summaries are reused unless you supply a replacement transcript.
- A replacement transcript is copied completely before anything is removed, so an unreadable source or a failed copy
  leaves the current transcript, chunks and summaries untouched. Passing the workspace's own
  `transcript/transcript.txt` is a no-op. See the episode workflow tutorial for the exact ordering.
- If the draft stops, repeat the command with `--resume` added. It keeps finished summaries and asset sets.

For a deterministic local smoke test, add `--dry-run`. The dry-run workspace must not already exist.

## 3. Run individual stub stages

The lower-level `summarize` and `draft-candidates` commands remain useful for deterministic tests and demonstrations:

```bash
podcast summarize \
  --dry-run \
  --workspace ./workspaces/stub_001 \
  --transcript /path/to/transcript.txt \
  --episode-id stub_001
```

Notes:

- `--workspace` must not exist; it will be created.
- The transcript is copied into `transcript/transcript.txt` under the workspace.

Then generate stub candidates:

```bash
podcast draft-candidates --workspace ./workspaces/stub_001 --candidates 3
```

With the current ID scheme, repeating a run with unchanged rendered copy reuses candidate IDs.
When a summary or chapter edit changes the copy, the changed variants get new IDs. Earlier candidates,
including those created before this ID scheme, stay available under their original IDs and existing
selections continue to resolve.

If candidate publication fails, the command reports the count and IDs of candidates confirmed in
that run on standard error and propagates the publication error. After addressing the error, rerun
with the same inputs to complete the batch and reuse the confirmed candidates.

## 4. (Optional) Add chapters

Chapters are used when generating assets. With `--chapters /path/to/chapters.txt`, `podcast draft` imports
that file as `transcript/chapters.txt` and uses it; a missing or invalid file stops the command. Without
`--chapters`, the draft uses the first of these workspace sources that exists:

- `inputs.chapters` in `episode.yaml`: a workspace-relative path such as `transcript/chapters.txt` to an
  existing regular file. Absolute paths, `..` components and any symlink component are rejected before
  the agent starts.
- `transcript/chapters.txt` inside the workspace.

Dashboard regeneration reads only `inputs.chapters`; without it, no chapters are passed.

## 5. Inspect outputs

- Chunk text + metadata: `transcript/chunks/chunk_0001.txt` and `.json`.
- Chunk summaries: `summaries/chunks/chunk_0001.summary.json`.
- Episode summary: `summaries/episode/episode_summary.{json,md,html}`.
- Candidate assets: `copy/candidates/<asset_id>/candidate_<uuid>.{json,md,html}`.

Use `podcast pick --workspace ./workspaces/ep_001 --web` or the dashboard to select final candidates.

For initialization failures, cleanup and retry behavior, see
[Initialize a workspace](../tutorials/episode-workflow.md#1-initialize-a-workspace-init).

### Re-transcribing an existing workspace

Successful transcription publishes canonical `transcript.txt` and optional `chapters.txt` through sibling
atomic replacements. The complete mode output is validated before publication. Handled canonical, YAML or
provenance write failures restore the previous canonical generation; the previous mode output is restored as well so mode pointers and provenance continue to agree. An unchaptered result removes `inputs.chapters`, `inputs.chapters_<mode>` and the
canonical chapter file while retaining other modes' files and pointers. This retirement includes manually
imported chapters from `draft --chapters`: canonical chapters always accompany the latest transcript, so pass
`--chapters` again on the next draft if the same source chapters should be reused.

Both draft modes accept a regular UTF-8 chapter file of up to 1 MiB and 200 physical lines,
including blank lines. Drafting uses the validated lines for the whole run. An explicit import
stores the original text at `transcript/chapters.txt` and sets `inputs.chapters` in the same
locked update. If validation or saving fails, the previous chapter file and reference remain usable.
Without an import, a live draft reads the configured chapters, falls back to the canonical file
if the configured file is missing, and can proceed without chapters if both are absent.


Draft chunk manifests bind the canonical transcript bytes, so changing those bytes, also by hand, invalidates reuse of
chunks and their episode summary. The next draft rebuilds them; identical transcription output keeps the
completed caches. Failed publication preserves the old canonical source and its usable caches. These
recoveries cover handled errors, not process death between multiple file replacements; see
`../explanation/text-pipeline.md` for completion validation and retained backup limits.

After a change of the transcript, `podcast status` calls the summary `outdated` and marks the candidates as coming from
an earlier transcript until the next draft; the dashboard marks both, too. **Generate More** and
`podcast draft-candidates` stop and ask for a draft; reviews and **Refine** work without the old summary. Nothing is
deleted: old candidates and your selected texts stay, so check the selection after the draft. Summaries without a
recorded transcript digest, such as those from old versions, stay usable.

Each candidate from `podcast draft` and **Generate More** records which transcript its summary was built from. After
the new draft, `podcast pick` suggests the first candidate of the current transcript and marks the others as `earlier
transcript`, as do the dashboard and `podcast pick --web`. You can still choose them. If all candidates of a text are
from an earlier transcript, for example after a stopped draft, `podcast pick` suggests none and Enter selects nothing.
A text you already selected stays the suggestion. Refined texts, the template texts of `podcast draft-candidates` and
`podcast draft --dry-run`, and candidates from old versions record no transcript: they are not marked, but a candidate
known to be current goes first. The dashboard marks the candidates of an unfinished draft as `draft unfinished`. The
tag suggestions in the browser still combine the tags of all candidates.

### Selection commit failures

Candidate and custom-text saves reload current state under the stable workspace state lock, prepare and
validate the intended metadata, and preserve the affected selected text formats, manual provenance and
`state.json` before publishing. Changing formats or clearing a selection syncs the selection directory after
removing old files and before committing state. A handled deletion sync, provenance, serialization or final
state-replacement failure restores the previous usable selection. Retry after fixing the write error. A recovery error names retained sibling
backups; repair those before retrying. This is rollback for handled failures, not a multi-file rename transaction:
process death can leave mixed files and backups, requiring inspection against `state.json` and provenance.
