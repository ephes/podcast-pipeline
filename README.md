# podcast-pipeline

`podcast-pipeline` is an automated, multi-stage production pipeline that turns raw recordings and transcripts into reviewed episode copy, Auphonic outputs, and publish-ready assets.

## Getting started

You need macOS or Linux, Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). uv installs the
Python version the project uses. The package is not on PyPI; install it from this repository:

```bash
git clone https://github.com/ephes/podcast-pipeline.git
cd podcast-pipeline
uv sync
source .venv/bin/activate
podcast --help
```

`source .venv/bin/activate` puts the `podcast` command on the PATH of this terminal. Run it again in every new terminal,
or write `uv run podcast` instead of `podcast`.

Try the text steps with the sample transcript from this repository. `--dry-run` writes placeholder texts and needs
neither an account nor an AI command-line tool:

```bash
podcast draft --dry-run --workspace workspaces/demo --episode-id demo --transcript tests/fixtures/pp_068/transcript.txt
podcast status --workspace workspaces/demo
```

`status` lists what the episode has and what comes next. Tools you have not installed yet are reported as missing;
the dry run does not need them. Choose a text for every part of the episode in the browser, then click **Done**:

```bash
podcast pick --workspace workspaces/demo --web
```

A real episode needs these tools and accounts, each only for its own step:

| Step | Needs |
| --- | --- |
| `podcast transcribe` | [podcast-transcript](https://github.com/ephes/podcast-transcript), or your own transcript file for `podcast draft --transcript` |
| `podcast transcript-check` (optional, German) | Claude Code, ffmpeg and a [Voxhelm](https://github.com/ephes/voxhelm) service with Cohere |
| `podcast draft` | [Claude Code](https://github.com/anthropics/claude-code#install), logged in |
| `podcast review` (optional) | Claude Code and [Codex](https://github.com/openai/codex#install), both logged in |
| `podcast produce` | an [Auphonic](https://auphonic.com/) account with a multitrack preset |
| `podcast cms-draft` | a [django-cast](https://github.com/ephes/django-cast) site and an API token |

Other command-line tools can replace Claude Code and Codex, see `docs/reference/configuration.md`. Continue with the
[episode workflow](docs/tutorials/episode-workflow.md), which takes one episode through all steps.

## Development

The commands use [just](https://just.systems/man/en/packages.html). Quality gates must pass before declaring work done:

```bash
uv sync
uv run playwright install chromium
just lint
just typecheck
just test
```

On Linux, `uv run playwright install --with-deps chromium` also installs the system libraries of the browser.
Without `just`, run the commands from the [developer guide](docs/explanation/developer-guide.md#quality-gates).

## Docs

We use Sphinx with MyST Markdown. Preview locally with:

```bash
just docs
```

For a static build:

```bash
just docs-build
```

The preview runs at http://127.0.0.1:8000 and static output lands in `docs/_build/html/`.

## Auphonic production

Auphonic gets the individual speaker tracks and mixes them itself: export one stem per speaker from
Reaper/Ultraschall (FLAC, synced, same length, trimmed as in the project) and list them in `episode.yaml`
(`auphonic.tracks`, or ingest them as `tracks`). `podcast ingest --recorder-zip` takes the ZIP of the podcast recorder
directly, see `docs/how-to/recorder-ingest.md`. A master mix is at most an input for transcription
(`inputs.transcription_audio`), never for Auphonic. The configured preset must be an Auphonic multitrack preset.

`podcast produce --workspace <ep>` creates an Auphonic multitrack production, uploads the stems (one form field per
track), starts it, polls it until Auphonic reports Done or a failure status, and downloads the outputs. Reruns resume
the production stored in `state.json`; `--restart` deliberately starts a new (paid) one after a failure, and
`--dry-run` only prints the payload, including the track list. `--update` re-runs the stored production without
uploading the stems again: it applies the current preset, metadata, chapters and per-track settings to it and starts it
again (`--update --dry-run` prints the update requests). Re-running a finished production costs credits again.
`state.json` records every production the workspace created; `podcast auphonic-cleanup` lists the ones a `--restart`
superseded and `--delete` removes them from the Auphonic account (irreversible, and only while the current production
is Done and the local output files match the recorded paths, byte lengths and SHA-256 digests). If the receipt
lacks digests or any file is missing or changed, run `podcast produce` to download the current outputs again.
`podcast produce --cleanup`, or `auphonic.cleanup_superseded: true`, cleans up automatically after a successful run.
Deleting the current production in the Auphonic web UI also deletes its stems:
`produce` and `--update` then stop and ask for `--restart`. Outputs are named after the episode (`output_basename`,
default `episode_id`). A single-file production is only available as an
explicit opt-in (`auphonic.mode: single_track`). Credentials: `AUPHONIC_API_KEY`, or `AUPHONIC_USER` +
`AUPHONIC_PASSWORD`. Details: `docs/tutorials/episode-workflow.md` ("Produce with Auphonic") and
`docs/decisions/auphonic-multitrack.md`. Preset data that cannot be checked stops `produce` before anything is created
or changed. Every Auphonic JSON API response is capped separately at 8 MiB on the wire and 8 MiB after decoding.
Duplicate JSON object members are rejected at any depth
(`docs/reference/configuration.md`, "Auphonic control response limits"). Interrupted publication restores the
previous output set when file identities can be verified. If rollback cannot finish safely, the error names
the staging directory that holds the recovery files. Download staging has a 4 GiB default limit for the entire
output set, configurable with `PODCAST_PIPELINE_DOWNLOAD_TOTAL_MAX_BYTES`. The per-file limit also applies.

## Episode draft on django-cast

`podcast cms-draft --workspace <ep>` creates or updates the episode page as an unpublished draft on a django-cast site
(for example python-podcast.de) through django-cast's editor API: it uploads the Auphonic MP3 as an Audio (title,
subtitle, chapter marks), creates the episode with the selected copy (overview = description plus an audio player
block, detail = shownotes), links the hosts, and prints the Wagtail preview and edit URLs. Re-runs update the same
draft (ids in `cms/draft.json`) and reuse the Audio. They send only what changed and stop if somebody edited the draft
on the site (`--overwrite` or `--keep` decides); `--dry-run` prints the payloads without the token. It never
publishes: `podcast cms-publish` does that after a confirmation. Configure `cms.base_url` (https only), the podcast
page, the token's environment variable and the host → contributor mapping in the global config. The draft is meant
to end with a Voxhelm transcript with speaker labels: the Audio gets diarization mode Enabled and the episode its
contributors before the transcript is started. Sites that take finished transcripts get the one from the Auphonic
download or `cms.transcript_file` instead. Current django-cast sites also accept
M4A, Ogg and Opus uploads. Missing contributors are created by slug from the episode's mapped speakers before
the draft credits are set. The offline dry run shows candidate profiles. Existing profiles are left unchanged.
Details:
`docs/tutorials/episode-workflow.md` ("Create the episode draft on the website"), `docs/reference/configuration.md`
and `docs/decisions/cms-draft.md`.

## Local web UIs

`podcast dashboard` and `podcast pick --web` listen on `127.0.0.1` only and reject requests from other origins or
hostnames, and state-changing requests without `Content-Type: application/json`. Each run uses a new random
session token: the browser receives the URL without a process argument, and the printed
`http://127.0.0.1:<port>/?token=...` URL works too; requests without the token get `403`. Their responses forbid framing by other sites. Dashboard jobs such as Auphonic
production run single-flight per episode. **Close** reports an active job and keeps its progress visible.
Click **Close** again after the job finishes. Details: `docs/tutorials/episode-workflow.md` ("Local web UIs").

## Custom selected text

Besides picking a whole generated candidate, `podcast pick --web` and the dashboard let you write or edit the
selected text of an asset (start from a candidate with "Edit", then "Use custom text"); tag assets use the tag pool
instead. The dashboard reads selected copy as regular workspace UTF-8 files up to 8 MiB per file, in
Markdown, plain text, then HTML order. Missing files allow fallback to the next format. An unreadable
or invalid selection returns an error naming the artifact. Slugs are validated as
lowercase, hyphen-separated and URL-safe; custom selections count as selected for "Done", `podcast status` and
`podcast produce`. You can also refine a candidate or your own text with an instruction (`kürzer`, `ohne Emojis`):
the drafter agent rewrites it into a new candidate that records the instruction. Details:
`docs/tutorials/episode-workflow.md` ("Write or edit the selected text", "Refine a text with an instruction").

## Agent CLI timeout

Every agent CLI call (drafter, creator, reviewer) is killed after 15 minutes by default, so a CLI that hangs on a
login prompt, network stall or rate limit fails its dashboard job (which can then be retried) instead of keeping the
stage "running" until the dashboard restarts. Raise or lower it with `PODCAST_PIPELINE_AGENT_TIMEOUT=<seconds>` or
`agents.<role>.timeout_seconds` in the agent config; `podcast draft --timeout <seconds>` overrides both for one run.
Details: `docs/reference/configuration.md`.

## Tag assets

Generated `cms_tags`, `audio_tags` and `itunes_keywords` candidates target 6-10 specific terms and are post-filtered:
host names, show-level constants (`Python Podcast`, `Deutsch`, ...) and a configurable `tags.exclude` list are dropped,
and the count is capped (`tags.max`, default 12). `tags.examples` can point at a `podcast rss-examples` JSONL export so
past episodes' keywords serve as few-shot examples. Corpus files must be coherent regular UTF-8 files
(no symlinks), at most 8 MiB, 256 KiB per line and 10,000 physical lines; ambiguous or excessive JSON
fails as a configuration error before the agent starts. `podcast pick --web` and the dashboard merge all tag candidates
into one pool ordered by agreement, where you toggle individual tags instead of picking a whole list (at most
`tags.max`); tag assets never block "Done". Details: `docs/reference/configuration.md` ("Tag assets").

## Domain models

Core Pydantic models live in `podcast_pipeline.domain` and are intended to back `episode.yaml` + `state.json`.

Chapter times are finite, nonnegative seconds. An optional `end_sec` must exceed `start_sec`.
Infinity and NaN are rejected on construction, JSON loading and assignment, so accepted chapter times
round-trip through JSON without becoming null.

### Subprocess output and transcription limits

Agent and transcription commands have independent 8 MiB stdout and 1 MiB stderr byte ceilings.
Overflow fails the step and stops the owned process group, as do timeout and interruption: the group gets SIGTERM and
up to five seconds to clean up, then SIGKILL.
Interruption means Ctrl-C, SIGTERM or SIGHUP, and for the jobs of the dashboard also its end.
After a command has finished, the rest of its group gets SIGKILL at once, so helpers left in their
session/process group do not survive, and uncertain cleanup fails the step;
transcription diagnostics retain only the final 4096 characters of stderr and, on a nonzero exit, of stdout.
Agent errors omit raw stderr.
Agent stdin must be completely delivered and fit 1 MiB of UTF-8. Successful agent stdout must be valid UTF-8.
On nonzero exit, malformed stdout bytes are decoded with replacement within the same byte limit, preserving the exit code.
Process supervision needs `os.waitid` with `WNOWAIT`: on macOS that means Python 3.13 or newer
(the repository pins 3.14). Older macOS interpreters refuse agent and transcription calls before launch.
Transcription defaults to a finite 7200-second (two-hour) deadline; `podcast transcribe --timeout`
overrides it with finite positive seconds. This deadline is separate from the agent timeout.
Custom transcribers must write UTF-8, nonblank `transcript.txt` (and optionally `chapters.txt`) into
the supplied `--output-dir` / `{output_dir}`, which is a fresh temporary directory for each invocation.
Only successful fresh output is published; missing, empty or failed custom output keeps the previous transcript.
Custom wrappers must use the supplied output directory. CLI and dashboard runs stage each mode's output
before publishing. Publication and rollback share the workspace lock with episode metadata edits.
For commands using `{audio_file}`, publication rechecks the resolved audio path, including a master selected
from the tracks. If the selection changed, rerun transcription for the newly selected source. Edits to the
episode title can be saved during transcription.
A failed run preserves saved edits and the last successful transcript, chapters and provenance.
Draft and final can transcribe concurrently. Built-in runs of the same mode take turns using its audio cache.

### Dashboard request and history limits

Dashboard JSON requests are streamed with a 64 KiB body ceiling (413 on overflow), regardless of
Content-Length. Invalid UTF-8, malformed JSON, duplicate object members at any depth, nonfinite numbers
(including exponent overflow), or nesting beyond 64 levels returns 400 before work starts;
local host/origin checks run before body consumption. Body acquisition has one monotonic 10-second
deadline across all chunks (408 on expiry); disconnects stop reading with 400. Neither starts work or
changes workspace state, and external request cancellation propagates. A worker launch failure records a failed job,
returns 503 and permits immediate retry while preserving single-flight admission.
Each job retains the latest 128 KiB / 1024 progress entries. Oversized writes retain a UTF-8 tail
prepared before acquiring the dashboard lock.
JSON/SSE responses include an earlier-progress-truncated notice when history was evicted.
SSE progress IDs increase monotonically and support `Last-Event-ID` reconnects across eviction.
A cursor ahead of the job's newest event replays the retained history and resumes live progress.
Dashboard job URLs use full UUIDs, reserved under the admission lock while records are retained.
The dashboard retains at most 64 terminal jobs plus all running jobs; evicted job URLs return 404.
Both local UIs admit an explicit Host port only as one to five ASCII decimal digits in 1..65535.
Malformed ports return the existing 403 Forbidden host response before reading a body, including
oversized numbers, Unicode digits and out-of-range values. IPv4/IPv6 loopback hosts remain supported.
Workspace reads/writes, job admission and context-lock acquisition run in Starlette's worker pool.
Status reads workspace state, inventory and selected files under the publication lock. Job snapshots
are copied under the context lock. HTTP/SSE sends and waits happen after those locks are released.
A slow workspace operation or a worker-held lock can delay snapshots and the interactive shutdown
check while the event loop remains responsive. Initialization and ingest use this boundary too.

### Concurrent selections and RSS imports

Candidate, custom-text and curated-tag selections, dashboard deletion and review completion reload state
under the stable workspace state lock. Reviews needing human input keep the published selection.
Only the intended asset/selection provenance changes; its output files are published under the same lock.
Concurrent changes to different assets survive stale UI/CLI state, including Auphonic history.
Producer selections for the same asset follow the state lock order and their artifacts match metadata.
Review convergence compares its starting selection snapshot inside that lock: a newer pick/custom edit
keeps authority, retains completed evidence and reports a terminal selection conflict. Completed review
rounds checkpoint before the next agent call; repeating review resumes missing rounds, while terminal
runs make no agent calls or selection changes. See `docs/how-to/review-loop.md`.
RSS example imports stream at most 8 MiB of uncompressed input and share one whole-transfer deadline
across connection, headers, redirects and body reads (`--timeout-seconds`, default 20 seconds).
At most five redirects are followed without consuming intermediate bodies. Compressed feeds are refused;
fetch, HTTP, size or deadline errors preserve the previous atomic JSONL export. Incremental XML parsing
also caps elements (100,000), depth (64) and text/attributes (4 MiB); DTDs are refused. Exported and
printed RSS sources omit userinfo, queries and fragments; re-export older corpora to remove credentials.

### Dashboard drafts

The dashboard keeps unsaved editorial notes and custom text per asset while you switch assets,
refresh candidates or refine text. A save acknowledges only the submitted revision; newer edits
remain unsaved. Notes and custom-text save buttons are disabled while that asset has a save pending;
newer edits stay marked as unsaved and can be saved after it finishes.
If an asset's stored notes cannot be loaded, the notes field is locked and names the error; **Retry loading notes**
loads them again.
Drafts live in this browser page only. **Close**, reloading and leaving the page ask first if notes, custom text
or episode metadata are unsaved. Slow reads for an earlier
asset cannot replace the current editor.

`just test` includes headless Chromium tests of the shipped dashboard with synthetic API responses;
no episode data, subscription agents or Auphonic calls are used.

### Dashboard keyboard interaction

Dashboard section buttons are reachable with Tab and Shift-Tab; Enter or Space opens the named
section, and the pressed state identifies the current section. Only its panel is exposed.
Pick keeps focus on the equivalent candidate/tag/sidebar control after updates. Deleting a candidate
moves to the next candidate (or previous at the end), or the current asset heading when it disappears.
Background refreshes preserve the focused editor's latest text and caret. Enter in refinement/tag
inputs submits only committed text; composing IME Enter is left to the input method.

### Dashboard loading and retry

Browser API requests have a 30-second total deadline, including reading the response body.
A timed-out change has an unknown outcome: reload and check the stored selection or job state before
deliberately retrying. The dashboard never automatically repeats a mutation. Failed requests release
pending controls and preserve drafts; interrupted job streams can retry their health lookup.
Metadata shows loading/errors and requires a successfully loaded baseline before Save is available.
Use **Retry loading metadata** after a load error; it keeps keyboard focus through retry and
becomes **Reload metadata** after success. Typing during loading, including intentionally
clearing hosts, takes precedence over the loaded field values.

### Draft cache completion

Transcript chunks and episode summaries use `complete.json` manifests with SHA-256 file identities.
Drafting rebuilds legacy, interrupted, missing or changed sets instead of accepting a surviving prefix
or summary JSON alone. Chunk manifests bind the source transcript and requested chunker settings;
changing any setting rebuilds chunks and invalidates the derived episode summary before drafting.
summary manifests bind the chunk manifest and all three summary outputs. A contradictory LLM chunk ID
fails before that result is saved or reduced. Chunk summary JSON uses atomic replacement, keeping
the previous parseable cache on pre-publication failure. RSS example IDs now include the canonical
credential-free feed source; regenerate old RSS corpora instead of mixing old and new IDs. See `docs/explanation/text-pipeline.md` for recovery limits.

Chunk discovery and publication share the stable workspace lock and revalidate the source before swapping.
After an interrupted swap, a unique validated `.chunks-previous-*` backup is restored when current chunks
are absent; ambiguous/damaged backups require explicit repair. If publication and immediate restoration
both fail, the publication error carries a note with the restore failure and retained backup path.
Failed old-backup cleanup after commit attempts a warning and returns the successful new set even if
the logging handler fails. Keep the retained evidence until the canonical set is verified.
`podcast draft` reports recovery, chunking-limit and changed-source refusals as `Error: ...` with exit code 1. Ingesting
a new transcript retires stale backups together with the canonical set.

Canonical transcription publication validates the complete UTF-8 output and atomically replaces each file.
Handled publication or metadata failures restore the previous canonical files, YAML and provenance.
Recovery syncs each restored parent directory before retiring its sibling backup. If recovery cannot
confirm the restore, the error names the retained backups for manual repair.
A new transcript without chapters removes the canonical chapters and current-mode chapter pointers;
manually imported canonical chapters are retired too, so pass `draft --chapters` again to reuse them.
Other modes remain available. Obsolete audio-keyed caches for the current mode are retired after the
canonical files, YAML and provenance commit. Failed retirement warns and the command reports success.
Content-bound draft caches rebuild for changed bytes and survive identical output.

### Durable state and selections

Normal writers refuse invalid or unreadable existing `state.json`; they never initialize over damaged
paid-production history. Repair the existing file explicitly before retrying. Candidate/custom selection
metadata is validated before publication under the state lock. Handled text, provenance or final-state write
failures restore the previous selection files and state. If HTML publication fails before replacement
and a prior HTML selection is still in place, the writer removes the new Markdown and syncs its
directory. An unlink or sync failure adds a rollback durability note to the original error.
Atomic artifact writes reject short writes and verify the synced stage's identity and generation before
replacement. Cleanup only removes a stage name that still points to the writer's file.
Atomic writes and rollback use short temporary names in the destination directory, so filenames at the filesystem limit are supported. Recovery errors
report the original paths and their retained sibling backups.
This covers handled errors, not process death between file replacements.

### Dashboard job conflicts and production inputs

The dashboard admits jobs atomically under its context lock. Draft, summarize, candidates and transcribe
conflict with one another and with per-asset review/regenerate/refine jobs. Those per-asset operations
conflict on the same asset; different assets may run independently. Production retains its own single-flight
admission. A rejected request returns 409 with the conflicting stage and job ID, shown by the existing UI.
This policy covers one dashboard process, not other dashboards or CLI invocations.
Real Auphonic operations acquire production ownership before loading current YAML and building the payload;
concurrent callers are rejected immediately. Dry runs remain read-only and do not acquire that lock.


### Candidate publication and production statuses

Candidate JSON becomes discoverable only after its text and derived HTML are rendered and published.
Handled render or publication failures restore the entire previous artifact set (or remove a new set),
using the workspace state lock and sibling backups. Process death between replacements is outside this guarantee.
Auphonic numeric production statuses accept only 0–999 or one to three ASCII digits; any other status
containing digits (signs, decimals, exponents, non-ASCII digits), floats and booleans raise a safe API error. Unknown admitted codes remain running even with a Done label,
so polling and cleanup cannot mistake them for completion.

### CMS recovery checkpoints

CMS recovery state is validated before mutation: IDs must be positive integers or null and present flags must
be booleans. `cms/draft.json` now records the resolved `parent_id` as well as the site. Changing podcasts requires
an explicit reset after checking the old episode and Audio in Wagtail; no old IDs are reused. Legacy state with
an episode ID is adopted only after verifying its parent. For legacy upload-only state, verify the Audio's
intended podcast and add its `parent_id`, or explicitly reset the state to start fresh. Valid partial upload
checkpoints remain resumable. State for a different site remains ignored.

If a remote upload or episode write succeeds but its local checkpoint fails, the error gives the confirmed
object ID and the fields to merge into `cms/draft.json`. Repair write access and those fields before rerunning,
preserving the previous state and its other fields. The command stops immediately without retrying the remote
write. Malformed successful API identities also stop the run; check Wagtail for the remote outcome before retrying.

To reset deliberately, move `cms/draft.json` to a backup after recording any unattached Audio ID for manual
cleanup/recovery. Reset abandons automatic reuse of those IDs. Alternatively clear both IDs to null when
abandoning them; a stale parent with no IDs is harmless. A stored episode that is missing on the site or belongs to
another podcast requires the explicit reset; nothing new is created before that.


### CMS preview and publication boundaries

`cms-draft --dry-run` includes an `intent` object: normal reuse-or-upload, forced upload with `--new-audio`,
and an explicit transcript request with `--transcript`. Local recovery IDs and pending transcripts are shown
when stored `parent_id` matches an explicit `cms.parent_id`. With `parent_title` or automatic parent resolution,
local IDs remain unresolved in the preview. Legacy upload-only state requires a verified parent binding or the
backup-first reset before a live run; the preview does not verify that binding. Parent verification, remote
draft/audio lookup and endpoint capabilities remain unresolved;
the payloads are conditional request templates. Dry runs do not look up tokens, use the network, take ownership
or write files.

For automatic CMS audio selection, both the dry run and upload use the current production's download receipt
in `state.json`. The preferred MP3 (or the only recorded MP3) and its same-stem additional formats must
appear in that receipt. Before contacting the CMS, the command checks each recorded path and byte length
and reads every output in blocks to compare its SHA-256 with the download. This can take time for large files.
For missing or changed files or older size-only receipts, run `podcast produce --workspace <ep>` without
`--restart` or `--update` to download the existing production again. Save any local edits elsewhere first.
Each download gets a new timestamp, even for identical bytes. A draft can reuse an earlier Audio, but
`cms-draft` will skip adding formats to it. Check the existing Audio in Wagtail before using `--new-audio`,
which creates another Audio and leaves the previous one in place.
Workspaces without production history entries, including older workspaces
with only a production UUID, retain directory discovery. An explicit `cms.audio_file` selects that file
and discovers sibling formats in its directory independently of the production history.

Implicit CMS audio uses a single filename component for `auphonic.output_basename` or `episode_id`, matching
Auphonic's directory-separator rules. The preferred MP3, single-MP3 fallback and additional formats must resolve
inside `auphonic/outputs`, including symlinks. Use episode-local `cms.audio_file` explicitly for a file elsewhere.

Live drafting reads the selected copy and configuration under CMS ownership and rechecks the complete selected
text/format and effective configuration immediately before episode create/update requests, including contributor
updates. If inputs change during upload/setup, the command stops with a retry message. An uploaded Audio remains
checkpointed for the retry; check the new selection/configuration before rerunning. This check does not lock out
manual edits after the final comparison or roll back an episode request that already succeeded.

API errors show the trusted method, endpoint, HTTP status and allowlisted error/field categories. Redirects show
only the destination origin (no userinfo, path, query or fragment) and are never followed. Response bodies and raw
server messages are omitted, including revision-conflict payloads; conflicts still explain checking Wagtail before
retrying. Checkpoint recovery instructions omit remote edit URLs too.

### Standalone picker admission and editing

`podcast pick --web` bounds request bytes, read time and concurrent handlers, reads current selections
under the workspace lock, and waits for accepted refinements before closing. Browser requests have a
30-second whole-response deadline (refinements: the drafter agent timeout plus one minute); a timed-out
mutation has an unknown outcome and is never replayed automatically. Candidate/custom choices are single-flight per asset and newer drafts survive older save
acknowledgements. Native sidebar buttons, focus/caret preservation and IME-aware Enter support keyboard use.
See `docs/tutorials/episode-workflow.md` and `docs/reference/configuration.md` for limits and recovery.
The shipped picker and dashboard Chromium journeys run with `just test`; optional Node tests also exercise
the picker's exchange/draft logic without a browser.

### Summary and regeneration input limits

LLM chunk sources require a coherent regular UTF-8 file of at most 256 KiB. Complete chunk and
reduction prompts, including hosts and schemas, must fit 256 KiB of UTF-8; reduction JSON is admitted
incrementally. A full LLM run publishes its chunk and episode summaries together under the workspace lock.
If the transcript chunks change during a model call, draft reports a conflict. Retry with the current transcript. Context is never silently truncated.
Per-asset regeneration chapters must be coherent regular workspace files without symlink components,
at most 1 MiB and 200 physical lines. Opened file/directory identity checks reject observed swaps
and in-place changes before starting the agent. See `docs/explanation/text-pipeline.md`.
