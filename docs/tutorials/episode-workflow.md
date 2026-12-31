# Episode workflow: init → transcribe → draft → review → pick → produce → cms-draft

This guide ties together the MVP pipeline steps for a single episode and shows where each step writes in the
workspace.

## Before you start

Install the `podcast` command as described under "Getting started" in the
[README](https://github.com/ephes/podcast-pipeline#getting-started), and run the commands of this page in the
`podcast-pipeline` directory of that installation. `podcast --help` has to work there.

The examples use one episode, `ep_001`. Each step needs its own tool or account, so you can stop after any step:

- Step 2 needs podcast-transcript, unless you already have a transcript.
- Step 3 needs the [Claude Code](https://github.com/anthropics/claude-code#install) CLI, logged in. Step 4 also needs
  [Codex](https://github.com/openai/codex#install). See `reference/configuration.md` for other CLIs.
- Step 6 needs an Auphonic account, step 7 a django-cast site.

`podcast status --workspace ./workspaces/ep_001` names missing CLIs and the next command at any time.

## 1. Initialize a workspace (init)

```bash
podcast init --episode-id ep_001 --workspace ./workspaces/ep_001
```

Notes:

- `--workspace` must not exist; the command creates it.
- The workspace is assembled in a hidden sibling directory (`.podcast-init-*`) and moved into place in one step,
  so a failed or interrupted initialization leaves nothing at the workspace path and the command can be retried right away;
  parent directories remain. Init never deletes anything on failure: an existing workspace, or content that
  appears at the workspace path while init runs, is preserved and reported, and the partial staging directory
  is left in place. The error includes the failure cause and the staging path; inspect that directory and
  remove it yourself once you no longer need it.
- These guarantees cover failures and interruptions of init itself. Another process running as the same user
  with write access to the parent directory that replaces the workspace or staging directory while init runs
  is outside the threat model: such a process can delete or overwrite the workspace directly.
- If you omit `--workspace`, the default is `./episodes/<episode_id>`.

## 2. Export and transcribe audio

If you recorded with the podcast recorder, start with its ZIP: `podcast ingest --recorder-zip` unpacks the tracks into
the workspace and lists gaps in the recording. See [Ingest a recorder ZIP](../how-to/recorder-ingest.md), also for
what follows without an edit in Reaper.

Export two things from Ultraschall/Reaper once the edit is done:

- **Per-speaker stems for Auphonic** (required): one FLAC per speaker, synced, all the same length and trimmed and
  edited as in the project (in Reaper: render the stems of the selected tracks over the whole project, for example into
  a `stems/` folder next to the project). Auphonic gets these individual tracks and does the mixing itself; see
  [6. Produce with Auphonic](#6-produce-with-auphonic-produce). The raw recordings in the Reaper media folder are not a
  substitute unless they already are synced, trimmed and edited.
- **A master mix for transcription** (optional, for example an MP3): `podcast transcribe` needs a single audio file.
  A master mix is only an input for transcription, never for Auphonic.

If you already have a transcript as a text file, skip the transcription and pass the file to
[`podcast draft`](#3-draft-text-assets-draft) with `--transcript`.

`podcast transcribe` runs [podcast-transcript](https://github.com/ephes/podcast-transcript). Install it with `ffmpeg`,
and for the default `whisper-cpp` backend also `whisper-cli` and a model file, as its README describes:

```bash
uv tool install podcast-transcript
```

`podcast transcribe` reads `inputs.transcription_audio` from `episode.yaml`; it never reads the Auphonic settings. Open
`workspaces/ep_001/episode.yaml` and replace the line `inputs: {}` with the path of your audio file. Do not add a second
`inputs:` key; a repeated key makes the file invalid.

```yaml
inputs:
  transcription_audio: /path/to/ep_001_mix.mp3
```

Transcribe on your own computer. Set the language of the episode, otherwise podcast-transcript assumes English:

```bash
TRANSCRIPT_LANGUAGE=de podcast transcribe --workspace ./workspaces/ep_001
```

Or let a [Voxhelm](https://github.com/ephes/voxhelm) service transcribe:

```bash
VOXHELM_API_BASE=https://voxhelm.example.org \
VOXHELM_API_KEY=your_voxhelm_token_here \
podcast transcribe \
  --workspace ./workspaces/ep_001 \
  --command transcribe \
  --arg=--backend \
  --arg=voxhelm
```

Notes:

- Voxhelm requires a reachable service instance and a valid API key.
- `podcast transcribe` imports the generated plain-text transcript into `transcript/<mode>/transcript.txt` inside the workspace.
- `podcast-transcript` keeps its artifacts (audio copy, chunks, chunk transcripts) in an episode-local cache under
  `transcript/<mode>/.podcast-transcript/<audio-hash>/`, so episodes with the same audio file name never share a
  transcript. Re-running on unchanged audio reuses that cache; see the transcription notes in the episode.yaml reference.
- Warnings of the transcriber appear on stderr even if it succeeds. "The source audio may be incomplete" means that the
  transcript covers only a part of the episode: replace the audio file and transcribe again before drafting.
- Explicit audio sources and track paths must point to regular files. Symlinks to regular files are supported.
- Without `inputs.transcription_audio`, `podcast transcribe` uses a single track with role `mix`/`master`/`final`/
  `mixdown`, or the only distinct audio file. Multiple track entries for the same file count once. With several stems and no mix track it asks you to set `inputs.transcription_audio`.
  Older workspaces that set `auphonic.input_file` for transcription must move that path to
  `inputs.transcription_audio`.
- If you want to override the backend or pass extra transcription flags, add more `--arg` entries. podcast-transcript
  0.1.7 and 0.2.0 accept `--backend` and `--processors`; set the language there with `TRANSCRIPT_LANGUAGE=de` in the environment
  or in `TRANSCRIPT_HOME/.env`. The `--language`, `--model` and `--prompt` flags (for example
  `--arg=--language --arg=de`) need a podcast-transcript release after 0.2.0.
- The pipeline reads the output directories of podcast-transcript 0.1.7, the version on PyPI, and of 0.2.0 and later.
- With podcast-transcript commit `f3a57a7` or later (after 0.2.0), add
  `transcription: {language: "de", prompt: "Ada, Ben, Voxhelm"}` (quote the language code) at the top level of
  `episode.yaml`. For one run, `--arg=--language --arg=en` overrides the language and keeps the prompt.

## 3. Draft text assets (draft)

`podcast draft` runs the transcript chunking + summary + candidate generation pipeline. It reuses an existing workspace
if one is present. Supplying `--transcript` again replaces the workspace transcript and clears the chunks and summaries
built from the previous one.

```bash
podcast draft \
  --workspace ./workspaces/ep_001 \
  --episode-id ep_001 \
  --host Ada --host Ben \
  --candidates 3
```

If an LLM draft stops, retry with the same candidate count, for example:

```bash
podcast draft --workspace ./workspaces/ep_001 --candidates 3 --resume
```

`podcast status` shows this command, with the number of candidates once the first text has its set.

The workspace keeps finished summaries and validated sets in `.draft-candidates/` until publication finishes.
The summaries appear in `summaries/` once the episode summary is complete. The picker receives
candidates after all asset types have returned complete sets. A retry reuses each summary and set whose rendered prompt,
count and drafter command (command, arguments and kind) match. A different `--timeout` keeps completed work. The retry may repeat
`--transcript`; parts whose text is unchanged are reused. Changes to tag filters also regenerate the
affected tag sets. Retrying interrupted publication preserves candidate IDs and existing manual selections.
Omit `--resume` to discard pending work and generate a fresh set for every asset. A complete episode summary is still
reused; to summarize the same transcript again, add `--transcript` without `--resume`, delete `summaries/`, or use
**Summarize Only** in the dashboard.

**Run Full Draft** in the dashboard continues a draft that stopped early, like `--resume`. After a finished draft it
generates a fresh set. To discard pending work, run `podcast draft` without `--resume`.

**Summarize Only** saves its finished parts the same way, in `.summary-parts/`. If it stops early, the next click
continues there. Once the summary is finished, the button makes a new one. Drafts and **Summarize Only** do not use each
other's saved parts. To discard the saved parts of an unfinished summary, delete `.summary-parts/`.

The `--host` flag is repeatable and persists host names to `episode.yaml`. On subsequent runs without `--host`, the
stored names are reused automatically. Host names are injected into all LLM prompts (summarization and candidate
generation) to prevent hallucinated speaker names. The dashboard's Summarize action also uses the stored hosts
in both the chunk and episode summary prompts.

When the workspace already has `transcript/transcript.txt` from `podcast transcribe`, `podcast draft` reuses it. Pass
`--transcript /path/to/file.txt` only when you bring your own transcript or want to replace the transcript currently
stored in the workspace.

Outputs:

- `transcript/` contains the ingested transcript + chunk files.
- `summaries/` contains chunk summaries and the episode summary. Before publishing a completed episode summary,
  the pipeline checks the serialized UTF-8 sizes of the JSON (1 MiB), Markdown (32 MiB), and HTML (64 MiB)
  artifacts. If an artifact exceeds its limit, the error names the file and the previous completed summary
  stays available.
- `copy/candidates/<asset_id>/` contains candidate JSON + Markdown + HTML files.

Tag assets (`cms_tags`, `audio_tags`, `itunes_keywords`) aim for 6-10 specific terms. Generated tag candidates are
filtered deterministically: host names, show-level constants such as `Python Podcast` or `Deutsch`, prose-like entries
and anything beyond the cap (12 by default) are dropped. To teach the drafter your published tag style, export past
episodes once and reference them from the global config:

```bash
podcast rss-examples \
  --feed-url https://example.com/feed.xml \
  --output ~/.config/podcast-pipeline/rss_examples.jsonl
```

```yaml
# ~/.config/podcast-pipeline/config.yaml
tags:
  examples: rss_examples.jsonl
  exclude: [Programmierung, Softwareentwicklung]
```

See `reference/configuration.md` ("Tag assets") for all options.

### Replacing the transcript

- The new transcript is copied completely into a staging file next to `transcript/transcript.txt` before anything else
  changes. A missing or unreadable source, a failed copy or an invalid `episode.yaml` leaves the transcript, chunks and
  summaries untouched.
- Chunks and summaries are then removed, and only after that the staged transcript replaces the old one. Derived
  artifacts therefore never sit next to a transcript they were not built from. If the command is interrupted in
  between, the previous transcript is still in place without chunks and summaries; rerun `podcast draft` (with the new
  `--transcript` to retry the replacement) and they are rebuilt.
- Passing the workspace's own `transcript/transcript.txt` (or a hard link to it) as `--transcript` changes nothing;
  existing chunks and summaries are reused.

## 4. Run the review loop (review)

```bash
podcast review \
  --workspace ./workspaces/ep_001 \
  --episode-id ep_001 \
  --asset-id description \
  --max-iterations 3
```

Notes:

- Add `--fake-runner` to use the built-in stub creator/reviewer.
- Review iterations are written under `copy/reviews/<asset_id>/` and protocol state under `copy/protocol/<asset_id>/`.
- Each completed round checkpoints before the next agent call. Repeating review with the same maximum
  resumes missing rounds; terminal decisions make no agent calls and keep later producer selections.
- A reviewer request for `needs_human` stops immediately. On convergence, the selected draft is written
  to `copy/selected/<asset_id>.*` only if the reviewed selection is still current. A newer pick or custom
  edit is retained and reported as a selection conflict. See [review-loop recovery](../how-to/review-loop.md).

## 5. Pick final copy (pick)

The web UI (recommended) opens a browser for full-text side-by-side comparison:

```bash
podcast pick --workspace ./workspaces/ep_001 --web
```

The terminal version shows numbered previews with an option to read each candidate:

```bash
podcast pick --workspace ./workspaces/ep_001
```

Notes:

- At the terminal prompt, enter `d 1 2` to compare candidates 1 and 2. Lines marked `-` come from the first
  candidate and lines marked `+` from the second. The pager shows up to two context lines on each side.
  Decline the next page to return to the same selection prompt. Enter a candidate number to save your choice.
  For texts over 500 lines or 65,536 characters per candidate, use `v N` to read each candidate individually.
- `--web` opens a local web UI for full-text comparison of all candidates per asset. Select candidates by clicking, then
  press "Done" to shut down the server.
- Tag assets (`cms_tags`, `audio_tags`, `itunes_keywords`) are not picked as whole candidates in `--web` or the
  dashboard. All their candidates (including regenerated ones) are merged into one deduplicated suggestion pool, ordered
  by how many candidates proposed each tag (`×3` means three candidates agreed), after the tag filter (see "Draft text
  assets"). Click a tag to include or exclude it, add your own tags, or use "Use top N" to take the most agreed ones.
  Each change writes `copy/selected/<asset_id>.md` right away (changes are saved one at a time, and "Done"/"Close"
  waits for pending saves); at most `tags.max` entries (default 12, Apple's
  historical iTunes keyword limit) can be selected. In `--web`, tag assets never block "Done": an asset without
  selected tags is simply left empty. The dashboard keeps the raw candidates in a collapsed "Raw candidates" section, where
  they can be deleted but not selected as a whole. Selecting a whole tag candidate through the API is rejected when it
  has more than `tags.max` entries.
- In the terminal, enter `v 2` to read candidate 2. At “Show next page?”, enter `y` to read on or
  press Enter to return to the numbered list. The last page returns automatically. Viewing keeps
  the current default. Enter a number to save that candidate to `copy/selected/`, or press Enter
  at the list to save the default. A single candidate is selected automatically.
- Use `--asset-id` and `--candidate-id` to pick a specific candidate non-interactively (CLI only).
- A selection has one canonical file: `.md` (with a derived `.html`), `.txt` or `.html`. Selecting a candidate in
  another format removes the files of the previous format after the new ones are written, so `copy/selected/` never
  keeps a stale `.html` or `.md` next to a newer selection. If writing fails, the previous canonical file is unchanged;
  if only the final removal fails, the command reports it and repeating the selection finishes the switch.

### Write or edit the selected text

In the standalone web picker, each custom-text draft remembers the saved selection it started from.
If another window saves a new selection for that asset, saving the older draft shows a conflict and
leaves it editable. Copy any passages you want to keep, then choose **Replace draft with saved text**
to load the current selection. Reapply your edits and save. Other assets can be edited independently.

When no candidate is quite right (for example you want the slug `python-315` and none of the candidates offers it),
write the selection yourself. Both `podcast pick --web` and the dashboard's Pick tab show a "Custom text" card below
the candidates of each asset except the tag assets, which use the tag pool editor instead (see above). Custom text
for a tag asset is rejected by both endpoints, so the `tags.max` cap cannot be bypassed:

1. Press "Edit" on a candidate to copy its text into the editor, or type from scratch.
2. Change the text and press "Use custom text" (or "Save" once a custom text is the current selection).

Notes:

- The text is stored in the asset's natural format: plain text (`copy/selected/<asset_id>.txt`) for `slug`,
  `title_detail`, `title_seo`, `subtitle_auphonic` and `summary_short`; Markdown (`.md` plus the derived `.html`) for
  everything else, such as `description` and `shownotes`. "Edit" drops Markdown headings from a candidate when the
  asset is stored as plain text. A heading needs a space after the `#`, so `#100DaysOfCode im Rückblick` is a valid
  title. The Auphonic and CMS steps read these values the same way; a heading without text below it is the value itself.
- `slug`, the titles and `subtitle_auphonic` must be a single line. Slugs must be lowercase letters, digits and single
  hyphens (`python-315`, `python-3-15`); an invalid slug is rejected with a suggested fix. Empty text is rejected.
- A custom selection counts as selected: it gets a check mark, counts toward "Done" in `--web`, and `podcast status`
  and `podcast produce` read it like a picked candidate.
- In `state.json` the asset keeps its candidates but has no `selected_candidate_id`; a `manual_selection` provenance
  entry (`ref` = asset id) marks the manual edit, and `copy/provenance/manual_selection/<asset_id>.json` records the
  format, the candidate the text started from (if any) and whether it was changed. Selecting a candidate again (in a UI,
  with `podcast pick`, or by a converged review loop) replaces the custom text and drops that marker.
- Before a converged review replaces a custom text, curated tags or a hand-edited selection, it saves that text as a
  candidate, unless a candidate holds it already. You can choose it again under Pick.
- Locked assets (`slug`, titles, `subtitle_auphonic`) stay locked for the review loop: a reviewed candidate that
  differs from the custom text is flagged as `locked_selection`.
- The endpoints are `POST /api/select-custom` (`{"asset_id", "text", "based_on_candidate_id"?, "selection_version"}`)
  for `--web` and `PUT /api/assets/<asset_id>/selection` (`{"text", "based_on_candidate_id"?}`) for the dashboard;
  both follow the local web UI rules below. `--web` takes `selection_version` from the asset in `GET /api/assets`
  (or from the last select response) and answers `409` with `"code": "selection_changed"` when the saved selection
  has changed since then.

### Refine a text with an instruction

Typing every change by hand is tedious; you can also tell the drafter agent what to change. Below the custom-text
editor, choose the text to refine (the editor's text or one of the candidates), type an instruction such as `kürzer`,
`ohne Emojis` or `Slug nur python-315`, and press "Refine" (or Enter).

- The drafter (the same agent CLI and timeout as `podcast draft`) rewrites only what the instruction asks for. Its
  prompt contains the asset's guidance, the text, the instruction, the asset's editorial notes (dashboard "Editorial
  Notes") and any episode summary that passes draft input validation as context.
- The complete prompt, including guidance and schema, is limited to 256 KiB of UTF-8 bytes. The pipeline
  checks the trimmed inputs before assembling the prompt and checks the exact UTF-8 size afterwards. Oversized
  requests fail before the agent runs, and both the dashboard and the pick UI show the limit message; shorten the source,
  notes or summary and retry. No factual context is truncated,
  and existing candidates and selections survive the refusal.
- Drafting and refinement apply the same checks to the summary JSON. It must be a coherent regular UTF-8
  workspace file of at most 1 MiB, with no symlink components or duplicate JSON members. Refinement continues
  silently if the summary is missing and emits a diagnostic if validation rejects it. Rebuild the summary
  to restore context. The diagnostic and the refinement progress message are best effort. Refinement can
  still run when stderr is closed or unwritable.
- The result is a new candidate, labelled `refined: <instruction>`, stored in the asset's natural format under
  `copy/candidates/<asset_id>/`. Its provenance (`kind: llm_refine`) records the instruction and the candidate it was
  based on. Select it, press "Edit" to tweak it by hand, or refine it again.
- Nothing is selected automatically. Answers that are empty, or an invalid slug for `slug`, fail with an error instead
  of creating a candidate. The drafter must return a single result. A direct `content` field and a single
  candidate object under `candidate` or `candidates` (optionally in a one-item list) are supported. Responses
  with multiple entries or more than one result field fail before a candidate is created.
- In `--web` the request runs while the page stays usable; in the dashboard it runs as a `refine:<asset_id>` job whose
  log appears below the candidates. One refinement per asset runs at a time (`409` otherwise).
- Unlike "Generate More" (dashboard), which drafts new candidates from the episode summary, refining keeps the chosen
  text and only applies the instruction.
- Endpoints: `POST /api/refine` (`{"asset_id", "instruction", "candidate_id"? | "text"?}`) for `--web`, answering
  with the new candidate, and `POST /api/assets/<asset_id>/refine` (`{"instruction", "candidate_id"? | "text"?}`) for
  the dashboard, answering with a `job_id`. A supplied `candidate_id` must belong to the requested asset.
  Without `candidate_id` and `text`, the current selection is refined.

## 6. Produce with Auphonic (produce)

`podcast produce` builds the Auphonic payload from `episode.yaml`, the global config and the selected copy, starts an
Auphonic **multitrack** production from the per-speaker stems, waits for it and downloads the outputs to
`auphonic/outputs/`. Auphonic mixes the stems itself; never give it a master mix. List the stems you exported in
step 2 and pick a multitrack preset. Add this section to `workspaces/ep_001/episode.yaml`:

```yaml
auphonic:
  preset: your-multitrack-preset-uuid   # or a key from auphonic.presets in the global config
  tracks:
    - id: ada
      path: /path/to/stems/01-ada.flac
    - id: ben
      path: /path/to/stems/02-ben.flac
      algorithms:          # optional Auphonic per-track algorithms
        denoise: true
```

Without `auphonic.tracks`, the ingested `tracks` are the stems (tracks with a mix/master/final/mixdown role are
skipped), so [ingesting the stems folder](../how-to/reaper-ingest.md) or
[a recorder ZIP](../how-to/recorder-ingest.md) works too. The preset is still needed.

Set the API key from your Auphonic account settings:

```bash
export AUPHONIC_API_KEY=your_auphonic_api_key_here
```

A production costs Auphonic credits, so preview the payload first. This makes no API call:

```bash
podcast produce --workspace ./workspaces/ep_001 --dry-run
```

Then start the production, wait for it and download the outputs:

```bash
podcast produce --workspace ./workspaces/ep_001
```

These commands are for special cases, not for a normal episode:

| Command (with `--workspace ./workspaces/ep_001`) | Effect |
| --- | --- |
| `podcast produce --restart` | Discard the stored production and start a new, paid one |
| `podcast produce --update --dry-run` | Print the update requests, no API call |
| `podcast produce --update` | Edit the stored production, start it again (costs credits) and download |
| `podcast auphonic-cleanup` | List superseded productions, no API call |
| `podcast auphonic-cleanup --delete` | Delete them from the Auphonic account |

Notes:

- Credentials: `AUPHONIC_API_KEY` (an API key from your Auphonic account settings, sent as a Bearer token), or
  `AUPHONIC_USER` and `AUPHONIC_PASSWORD` (HTTP Basic). The API key wins when both are set. `AUPHONIC_BASE_URL`
  overrides the API base URL; it must be an `https://` URL with a host and valid port and without credentials, `?` or `#`
  (otherwise `produce` stops before any request), so the key or password never travels in cleartext. Credentials are only sent to that URL's origin, never to output download hosts on
  other origins. Crash reports of the `podcast` CLI do not list local variables, so an unexpected error does not
  print the Auphonic key or password, or the CMS API token, to the terminal.
- The preset must be an Auphonic multitrack preset (created in Auphonic's multitrack mode). Single-track presets, such
  as a mono preset built for one pre-mixed file, do not apply to multitrack productions. Before creating a production,
  `produce` reads the preset and stops on a type mismatch, so nothing is created or paid for.
- The multitrack preset must not contain speaker tracks: Auphonic appends the preset's tracks to the production's, which
  duplicates them ("Multiple tracks with ID ... found"). `produce` stops before creating a production when the preset
  has any; put per-track algorithms into `auphonic.tracks[].algorithms` instead.
- The preset check fails closed: preset data that is not a mapping, an `is_multitrack` other than `true`/`false`
  (a missing field means a legacy single-track preset) or unreadable `multi_input_files` stop `produce` and
  `--update` before anything is created or changed. Auphonic API responses are capped separately at 8 MiB on
  the wire and 8 MiB after decoding. Duplicate JSON object members stop the operation. See "Auphonic control
  response limits" in `reference/configuration.md`.
- `--dry-run` prints the full payload, including `is_multitrack: true`, the `multi_input_files` track list with
  each stem's id and resolved path, and `output_basename`, without loading credentials or calling the API.
- Output files are named after the episode: `output_basename` defaults to `episode_id` (for example `pp_72.mp3`,
  `pp_72.m4a`, `pp_72.opus`); set `auphonic.output_basename` to override it. Without it Auphonic would name the
  outputs after the first track.
- Each stem is a local path (relative to the workspace is ok) or an `http(s)://` URL. `produce` follows Auphonic's
  [multitrack API](https://auphonic.com/help/api/multitrack.html): create the production with `is_multitrack: true`
  and one `multi_input_files` entry `{type: "multitrack", id: <track id>}` per stem (URL stems carry their
  `input_file` in this request), upload all local stems in one multipart request to `production/{uuid}/upload.json`
  with the track id as each file's form field name, then call `production/{uuid}/start.json`.
- `auphonic.input_file` is rejected in a multitrack production. A single-file production is only available as an
  explicit opt-in: `auphonic.mode: single_track` with `auphonic.input_file` and a single-track preset.
- The production's UUID is stored in `state.json` as soon as it is created, before the start request, so a start
  whose outcome is unknown (for example a timeout) is never paid for twice. While it runs, `produce` polls it every
  15 seconds for up to an hour. A failed connection, a server error (HTTP 5xx) or an answer that takes longer than 30
  seconds is retried; the eighth in a row, after two to six minutes, ends the run, and a rerun follows the production.
  The first request of such a rerun is retried in the same way. Status `3` (Done) downloads the
  outputs. Status `2` (Error), `9` (Incomplete),
  `11` (Outdated) and `98` (Empty Production) fail, as do `10` (Not Started Yet; tolerated for two minutes right
  after `produce` started the production) and `15` (Production Changed, edited in Auphonic after it finished). Every
  other status (upload, waiting, audio processing/encoding, file transfers, speech recognition, stopping, and unknown
  codes) counts as still running. The numeric status code decides; `status_string` is only used when the code is
  missing. A numeric status must be an integer from 0 to 999 or a string of one to three ASCII digits; anything else
  numeric-looking (out of range, signs, decimals, exponents, non-ASCII digits, floats, booleans) fails the poll with a safe API error and changes nothing,
  and an unknown code stays running even when its `status_string` says Done.
- A rerun (for example after a timeout or a crash) resumes the stored production instead of starting a second, paid
  one. When the stored production has failed or was never started (for example the upload failed), rerunning reports
  the same status; fix the cause, then use `--update` (same stems) or `--restart` (new production) on purpose. The
  dashboard's produce button always resumes; use the CLI for `--update` and `--restart`.
- A stored production of the other type is never resumed: when `state.json` still holds a single-track production (for
  example a pre-mixed one from before productions became multitrack) and `episode.yaml` now configures stems, `produce`
  stops and asks for `--restart`.

### Re-run a production without uploading the stems again (--update)

When the production itself is fine but its settings are not (the preset lacked an output format such as Ogg Vorbis or
the audiogram video, metadata such as `year` was missing, chapters changed), `--update` edits the production stored in
`state.json` and starts it again instead of creating a new one. The stems stay in Auphonic, so nothing is uploaded
(a 70-minute three-speaker episode is about 750 MB of FLAC).

- Re-running a finished production costs Auphonic credits again, like a new production. `produce` says so before it
  starts.
- `produce --update` rebuilds the payload from `episode.yaml`, the global config and the selected copy as usual and
  sends everything except the inputs as one update to `production/{uuid}.json`: `preset`, `title`,
  `output_basename`, `metadata` and `chapters`. Sending the preset makes Auphonic re-apply it, so the production gets
  the preset's current output files (replacing the old list, not appending to it) and loses its old chapters before the
  payload's chapters are set. Then each track's `offset` (0 when unset) and `algorithms` go to
  `production/{uuid}/multi_input_files/{id}.json`. The UUID in `state.json` does not change.
- Before the paid start request `produce` checks the updated production: it must have exactly the payload's chapters
  and at least one output file, otherwise it stops without starting it.
- `--update` refuses, before changing anything, when there is no stored production, when it is still running (a plain
  rerun follows it), when Auphonic does not allow changes, and when the inputs differ: another production type, other
  track ids, or a stem whose file name differs from the uploaded one. Changed stems need `--restart`, which uploads
  them. A stem re-exported under the same file name is not detected; use `--restart` after re-exporting.
- Auphonic merges per-track algorithms: an algorithm removed from `auphonic.tracks[].algorithms` keeps its previous
  value in the production. Metadata fields the preset leaves empty also keep their previous value when they are
  removed from `episode.yaml`. Use `--restart`, or edit the production in Auphonic, to drop them.
- After the start, the production's previous `Done` (or `Production Changed`) status is ignored for up to two minutes
  until Auphonic reports it running again, so the previous run's outputs are never downloaded as the new ones. The new
  outputs overwrite files of the same name in `auphonic/outputs/`; files of an older run with other names stay.
- `--update` never uses Auphonic's `reset_data` flag: on a multitrack production it deletes all tracks with their
  uploaded stems. `multi_input_files` is never part of the update either, since Auphonic would add the tracks a second
  time.
- Deleting the current production in the Auphonic web UI deletes its uploaded stems too, so it cannot be resumed and
  `--update` no longer works for it. When Auphonic answers 404 for the production stored in `state.json`, a plain
  `produce` and `produce --update` stop before creating, updating or starting anything, record it as `missing` in the
  history and ask for `podcast produce --restart`, which uploads the stems to a new (paid) production. The same
  happens when the production is deleted while `produce` polls it.
- `--update` and `--restart` cannot be combined. `--update --dry-run` prints `production_uuid`, `production_update`
  and `track_updates` without calling the API (it still needs a stored production UUID).

### Clean up superseded productions (auphonic-cleanup)

`--restart` creates a new production and leaves the previous one (never started, failed, or a finished one that was
redone) in the Auphonic account. `state.json` therefore records every production `produce` created for the workspace
in `auphonic_productions`, not only the current one in `auphonic_production_uuid`. Each entry has the production's
`uuid`, its `status` in the history (`current`, `superseded` or `deleted`), `created_at`, `last_known_state` (the
Auphonic state last seen: `done`, `error`, `not_started`, `changed`, `running` or `missing`), `outputs_downloaded_at`
and two maps keyed by workspace-relative path. `output_receipt` stores byte lengths and `output_sha256` stores
SHA-256 digests computed while downloading. Both are saved together after all files have been published.
For a replaced production the history also records `superseded_at`, `superseded_by` and `superseded_reason` (for example
"replaced by `podcast produce --restart`"). A production UUID stored before this history existed is added to it the
next time `produce` replaces it (without `created_at`).

Deleting a production cannot be undone, so cleanup is explicit:

- `podcast auphonic-cleanup` (or `--dry-run`, the default) lists each production that would be deleted, by UUID with
  its reason, without loading credentials or calling the API.
- `podcast auphonic-cleanup --delete` deletes them with `DELETE production/{uuid}.json` and marks them `deleted` in the
  history.
- `podcast produce --cleanup` does the same right after the production finished and its outputs were downloaded. Set
  `auphonic.cleanup_superseded: true` in `episode.yaml` or the global config to make this the default; `--no-cleanup`
  turns it off for one run. In this automatic mode a refused or failed deletion is a warning: the production itself
  succeeded, and `podcast auphonic-cleanup --delete` retries later.

What is deleted, and when:

- Only `superseded` entries of the workspace's own history. The current production, productions already marked
  `deleted`, and anything that is not in the history (for example productions of other episodes, or ones created in
  the Auphonic web UI) are never deleted.
- Before deleting, cleanup confirms with Auphonic that the current production is still Done and checks that every
  file in its latest output receipt is a regular file at the recorded workspace path with the recorded byte length and SHA-256
  (`auphonic/` or `auphonic/outputs/` may be a symlink, for example to an external media disk).
  A missing or size-only receipt also blocks cleanup. Back up any local edits, then run
  `podcast produce --workspace <ep>` to download the existing production again and refresh both maps.
  `--update` clears both maps until the new run's outputs have been downloaded.
- A superseded production that Auphonic reports as still running is skipped; one that no longer exists (404 on the
  status check or on the delete request, for example because it was deleted in the Auphonic web UI) is recorded as
  deleted. Failed deletions stay `superseded` and are retried by the next cleanup.
- If a production is gone from Auphonic but the workspace write fails, cleanup reports its UUID as pending local
  settlement and stops with the outcomes already recorded. Fix the write error and run
  `podcast auphonic-cleanup --delete` again. A 404 on the status check records the deletion locally without sending
  another DELETE.
- When the current production itself was deleted in Auphonic, the cleanup deletes nothing, records it as `missing` and
  asks for `podcast produce --restart`; after the new production finished, the old one is recorded as deleted.
- `auphonic-cleanup --delete` holds the same `auphonic/.produce.lock` as `produce`, so it never runs next to one.
  `podcast ingest --recorder-zip` holds it as well.

Output downloads have a 4 GiB default limit per file and another 4 GiB limit for the whole staged set.
Set `PODCAST_PIPELINE_DOWNLOAD_TOTAL_MAX_BYTES` to change the set limit. Interrupted or oversized
downloads remove partial temporary files and preserve the existing output set.
Publication rolls back even if a rename took effect before the interrupt. If rollback fails
or the file identities are uncertain, keep the staging directory named in the error and
inspect its recovery files before retrying.

## 7. Create the episode draft on the website (cms-draft)

`podcast cms-draft` creates (or updates) the episode page as an unpublished **draft** on a
[django-cast](https://github.com/ephes/django-cast) site such as python-podcast.de, through django-cast's editor API.
It replaces the manual steps of uploading the MP3, creating the episode and pasting the copy into Wagtail. It never
publishes; `podcast cms-publish` does that after a confirmation.

Configure the site once in the global config (`~/.config/podcast-pipeline/config.yaml`; see
`reference/configuration.md` for every key) and put the API token into the environment:

```yaml
cms:
  base_url: https://podcast.example.org/
  token_env: PODCAST_API_TOKEN
  parent_id: 120              # the podcast page; optional when the token sees exactly one podcast
  audio_collection: 1
  detail_intro_html: >-
    <h2>Shownotes</h2><p>Questions and comments:
    <a href="mailto:hello@example.org">hello@example.org</a></p>
  host_links:
    Ada: https://social.example.org/@ada
    Ben: https://social.example.org/@ben
  contributors:               # host name -> django-cast Contributor slug (role host), or {slug, role, name, link}
    Ada: ada
    Ben: ben
```

For a guest, extend the `hosts` list that `podcast draft --host` saved in `episode.yaml` to everyone speaking, and add
a `cms` section with a mapping for the guest there. Do not add a second `hosts:` key.
Use the public name as the key or set `name` explicitly. The token user needs
`cast.add_contributor` to create missing people and the `write` scope if scoped.

```yaml
hosts: [Ada, Ben, Grace]
cms:
  contributors:
    Grace: {slug: grace-example, role: guest, name: Grace Example, link: "https://example.org/"}
```

Check `create_contributors_if_missing` in the dry run. It shows the proposed profiles for this episode
without contacting the site. Check the slugs carefully. A new slug creates a public profile, even
while the episode is a draft. An existing profile is reused unchanged.

Put the API token (DRF token of a user with Wagtail admin access) into the variable named by `token_env`. The dry run
prints the upload and episode payloads without an API call:

```bash
export PODCAST_API_TOKEN=your_api_token_here
podcast cms-draft --workspace ./workspaces/ep_001 --dry-run
```

Upload the MP3 and create or update the draft:

```bash
podcast cms-draft --workspace ./workspaces/ep_001
```

Check the preview in Wagtail, then publish. The command asks first:

```bash
podcast cms-publish --workspace ./workspaces/ep_001
```

What `cms-draft` sends:

- **Audio**: one `POST api/editor/media/audios/` with the Auphonic MP3 of the current production
  (`auphonic/outputs/<output_basename>.mp3`, `output_basename` defaulting to `episode_id`, or the only MP3 in the
  download receipt; see the receipt rules below; set `cms.audio_file` in `episode.yaml` to upload another file), the
  episode title as `title`, `subtitle_auphonic` as `subtitle`, `auphonic.chapters` (or the chapters in `state.json`)
  as `chaptermarks` lines `HH:MM:SS Title` (a chapter may give its time as `start` or `start_sec`; with both, they
  must agree to the microsecond), `cms.audio_collection` as `collection`, and
  `transcript_diarization_mode` (`cms.transcript_diarization`, default `enabled`) when the site accepts it.
  django-cast accepts exactly one file per upload.
- **Episode**: `POST api/editor/episodes/` with the podcast page as `parent`, `title` (`title_detail`), `slug`,
  `seo_title` (`title_seo`), `search_description` (`summary_short`), `tags` (`cms_tags`), `keywords` (the
  `itunes_keywords`, comma-separated), `explicit` (`cms.explicit`, default 2 = no) and `podcast_audio`. The overview is
  the selected description as HTML without its leading title heading, followed by an `audio` block for the uploaded
  Audio: without that block no player renders on the page. Hosts of the episode (`hosts` in `episode.yaml`) are linked
  to their `cms.host_links` profile at their first unlinked mention; links already in the selected description (host
  links, inline topic links) are kept as they are. The detail section is `cms.detail_intro_html` followed by the
  selected shownotes.
- **Contributors**: before changing credits, the command looks up each mapped slug with
  `GET api/editor/contributors/?slug=…`. It creates missing profiles with `POST api/editor/contributors/`,
  then sends just the slugs and episode roles in a draft `PATCH` and checks the returned credits.
  Credits already on the draft stay as they are, including people added and roles changed in Wagtail; only
  missing people are added. To remove someone or change a role on an existing draft, edit it in Wagtail as well.
  Without a mapping for every speaker, the transcript waits. Add the missing entries and rerun, or credit the
  speakers in Wagtail and start the transcript there.
- **Transcript**: the finished transcript of the audio, if the workspace has one and the site takes it (see
  "Finished transcript" below). Otherwise Voxhelm transcript generation, but only once diarization is enabled on the
  Audio and the contributors are set, so the transcript gets speaker labels.
- It prints the Wagtail preview and edit URLs, says plainly that nothing was published, and ends with the numbered
  list of manual steps that remain, in the order to do them (or "No manual steps remain.").

Re-running it updates the same draft instead of creating a second one:

- The episode and Audio ids are stored in `cms/draft.json` (per `cms.base_url` and resolved podcast parent), so the draft is found again even
  after the slug changed. Without that file the draft is looked up with `GET api/editor/posts/?parent=<id>&slug=<slug>`.
  If the stored episode was deleted on the site, the command says so and creates nothing.
- Only what changed in the workspace is sent. Without changes, nothing is written and the page gets no new revision.
- The update is a `PATCH api/editor/episodes/<id>/` with the draft's `latest_revision_id` as `base_revision_id` and
  `require_unpublished: true`. It sends every episode field listed above (not the contributors, whose existing
  credits are kept). django-cast refuses the update when the draft changes between reading and writing it (re-run) and
  when the episode is already live or scheduled; `cms-draft` never changes a published or scheduled episode.
- The Audio is reused: an Audio uploaded by a run whose episode request then failed (stored in `cms/draft.json`
  until it is attached), else the draft's `podcast_audio`. Changed titles, subtitles and chapter marks go to that
  Audio if the site reports a `metadata_revision` for it. Other sites get a manual step with the new values. The
  sound file stays as uploaded. `--new-audio` uploads the file again as a new Audio and points
  the draft at it; once the draft uses it, `cms-draft` says which old Audio to delete in Wagtail. After a new
  `podcast produce`, run `cms-draft --new-audio`: a reused Audio keeps the MP3 of the earlier production, and
  `cms-draft` adds no formats of the new production to it.
- Every run reads the Audio from the editor audio list (paged by number on the configured site) and checks what is
  still missing: further formats, diarization mode. The steps for them are listed again until they are done. The
  transcript of a new Audio stays pending in `cms/draft.json` until it is started or listed as a manual step, so a
  run that failed after the upload does not lose it.

### Edits on the site

After every write, `cms/draft.json` remembers which revision of the draft, the Audio details and the transcript the
workspace sent. If the site has another one, somebody may have edited it. Then `cms-draft` sends nothing at all, ends
with an error and names the part and its link:

```text
Nothing was sent, because the site has something this workspace did not send:
  text: episode 141, differs from the workspace in title: https://podcast.example.org/cms/pages/141/edit/
```

Copy what you want to keep into the workspace. Then decide for each named part. To replace it with the workspace copy:

```bash
podcast cms-draft --workspace ./workspaces/ep_001 --overwrite text
```

To leave it as it is and send the rest:

```bash
podcast cms-draft --workspace ./workspaces/ep_001 --keep text
```

| Part | What it covers |
| --- | --- |
| `text` | The episode page: title, slug, SEO fields, tags, keywords, explicit flag, overview, detail, contributors. |
| `audio` | Title, subtitle, chapter marks and speaker separation of the Audio. Needs a site that reports `metadata_revision`. |
| `transcript` | The transcript of the Audio, also one the site generated. Needs a site that takes finished transcripts. |

Both options can be repeated for several parts. `--keep` is not remembered: the next run asks again.

- A draft from before this check has no remembered revision and counts as possibly edited.
- If the site has exactly what the workspace would send, there is nothing to replace and the run continues. That also
  covers a run that ended before the answer of the site arrived. Text whose markup Wagtail rearranged (for example code
  or paragraphs inside list items) cannot be compared; check it and use `--overwrite text`.
- If the draft uses another Audio, or the Audio no longer has just the sound files that the workspace uploaded, nothing is sent, because the chapter marks
  and the transcript may not fit the recording. The same happens after a lost answer to an added format.
  `--new-audio` uploads the recording of the workspace with both. `--keep audio` leaves the Audio as it is and sends the
  rest without the transcript. `--overwrite` does not help here. Needs a site that reports a `files_revision`.
- If the answer to an audio upload is lost, the next run uploads the file again. An unused Audio can remain in Wagtail.
- `--new-audio` gives the draft another Audio with the chapter marks of the workspace. Edits to the old Audio and its
  transcript stay on the old Audio.

### Check names in a transcript

Speech recognition mishears names and terms: "auf Byton" for "auf Python", "Aphonic" for "Auphonic". For a German
transcript in WebVTT with one line of text per cue (django-cast and Voxhelm write it so):

```bash
VOXHELM_API_BASE=https://voxhelm.example.org \
VOXHELM_API_KEY=your_voxhelm_token_here \
podcast transcript-check ep_001.vtt --audio ep_001.mp3 --notes shownotes.md
```

1. The `drafter` agent reads the transcript with the show notes and proposes corrections. A 90 minute episode takes
   about a minute.
2. Voxhelm compares every proposal with the sound. Only what fits about as well as the transcribed word is used; words
   that the show notes write with a capital letter may fit a little less well. This needs a Voxhelm with
   `POST /v1/audio/text-scores`.
3. The result is `ep_001.checked.vtt`. Times, speakers and everything else stay as they are.
   `ep_001.checked.proposals.json` lists the proposals with their scores, also the unused ones.

Corrections made by hand in `ep_001.vtt` before stay, because the check starts from the text as it is. Read the list of
changes: a few are still wrong. If you correct them in `ep_001.checked.vtt`, a second run does not replace that file
unless you add `--force`. Then name the file in `cms.transcript_file` to send it to the site. For a transcript from
the folder of the Auphonic outputs, write the result elsewhere (`--output final/ep_001.vtt`): `cms-draft` sends nothing
from that folder that is not part of the download.

On eight German episodes with about 109,000 words, wrong names and terms fell from 343 to 97 (two language models
judged the places, nobody listened to all of them).

### Finished transcript

A finished transcript must have times that fit the uploaded audio file, not the raw tracks or a mix from before the
cut. `cms-draft` uses:

1. `cms.transcript_file` in `episode.yaml`: WebVTT, SRT, Podlove or PodcastIndex JSON of up to 10 MiB. Podlove JSON or
   WebVTT with `<v Name>` keeps the speaker names. Naming the file is your statement that it was made from the final
   audio.
2. Otherwise the WebVTT file from the same Auphonic download as the uploaded MP3, if it names speakers. To get one,
   enable speech recognition and a WebVTT output in the Auphonic preset. Where the file has track IDs as speakers,
   `cms-draft` replaces them with the `label` from `tracks` in `episode.yaml`, or the `name` of that person in
   `cms.contributors`. The site then finds the contributor by the exact name. Speakers it cannot find are listed as a
   manual step.

```yaml
cms:
  transcript_file: final/ep_001.podlove.json
```

`podcast transcribe` publishes plain text without times, so its result is not used by itself. The files of
podcast-transcript below `transcript/<mode>/.podcast-transcript/` have times and can be named if you transcribed the
final audio file. They usually have no speaker names.

The transcript is not sent, and a manual step says why, if

- the Audio on the site was not uploaded from the current audio file, or `cms/draft.json` does not show it,
- it lies in the folder of the Auphonic outputs but is not part of the current download,
- podcast-transcript made it from other audio than the uploaded file or its other formats,
- it runs on after the end of the audio (checked if `ffprobe` is installed), or
- it was already sent for another audio file and has not changed since.

After a finished transcript was sent, the site generates none. If a generation is running there, the site refuses the
file; run `cms-draft` again later, with `--overwrite transcript` once the generated one is there. Sites that take no
finished transcripts generate one as before.

On current django-cast, a complete configuration can finish with “No manual steps remain.”
Older servers or incomplete responses can still require action in Wagtail.

- **Further audio formats** are added one at a time with `PATCH api/editor/media/audios/<id>/`
  (fields `m4a`, `oga`, `opus`). If the site lacks support, use the printed paths in the Audio
  editor before another production replaces the files.
- **Diarization** is probed before upload with a file-less request. The missing-file diagnostic
  confirms support for `enabled`. An explicit mode rejection falls back to the site default and
  an Audio update. An ambiguous response stops the upload. Check the Audio in Wagtail if the
  API cannot report its mode or files.
- **Transcript generation** starts via `POST api/editor/episodes/<id>/transcript/` for a new Audio
  once diarization and credits are confirmed. Use `--transcript` to request it for reused Audio.
  If creation of a contributor fails, fix the configuration, permissions or server version and
  rerun. A pending transcript resumes after the credits are confirmed. Only sites without a
  transcript endpoint need “Generate transcript” in the episode editor.

`podcast cms-publish` finds the same draft, shows its title, slug, status, Audio and preview URL, asks for
confirmation (`--yes` skips the question) and publishes it with `POST api/editor/episodes/<id>/publish/` and the
draft's revision in `If-Match`, so a revision edited after the summary was shown is not published. The token needs the
`publish` scope if it is scoped.

Episode detail, update and publish responses must identify the requested episode. A detail mismatch stops the
workflow before it uses the response. If an update or publish response identifies a different episode, check the
requested episode in Wagtail before retrying because the result of the write is uncertain.

Security: the token is read from the environment variable named by `cms.token_env` (default
`PODCAST_PIPELINE_CMS_TOKEN`) and sent as `Authorization: Token <key>`. `cms.base_url` must be `https://`; every
request goes to it, and redirects are never followed (a redirect fails the run), so the token is never sent anywhere
else. `--dry-run` neither reads the token nor calls the site. Concurrent `cms-draft`/`cms-publish` runs for the same
workspace are refused (`cms/.cms.lock`).

## Local web UIs (pick --web, dashboard)

`podcast pick --web` and `podcast dashboard` serve a local UI on `http://127.0.0.1:<random port>/`. Both accept only
requests meant for themselves, so other web pages open in the browser cannot drive them (for example to start a paid
Auphonic production):

- The `Host` header must be `127.0.0.1`, `localhost` or `[::1]` with the server's own port; anything else gets `403`.
  This also blocks DNS-rebinding attacks.
- Every request needs this run's session token. Each start draws a new random token for
  `http://127.0.0.1:<port>/?token=<token>` and prints that URL to the terminal. The URL never goes into a
  command-line argument that other users could list. When Python's `webbrowser` module selects its macOS
  `osascript` controller (which controller it picks depends on the platform, the Python version and `$BROWSER`),
  that controller receives the URL on stdin. In every other case, and if that controller fails, the UI tries to
  open a private launch file (mode `0600` in a temporary directory) that forwards to the URL. If no browser
  opens, the UI keeps running and says so on the terminal: open the printed URL yourself. The launch file is
  removed when the UI closes; a run that is killed with `SIGKILL` can leave it behind, but its
  token stopped working with that server. The first request sets an `HttpOnly`, `SameSite=Strict` cookie and
  forwards to `http://127.0.0.1:<port>/`. Requests without that cookie or the token header get `403`, so a local
  program or another user that does not know the token cannot read or drive the UI.
  Limits: the token is visible in the terminal output, and the browser also sends the cookie to other services on
  `127.0.0.1` that it visits (cookies are not port-specific), so such a service could learn the token of a running
  UI. The token is new for every run and dies when the UI closes.
  If the UI shows the `403` message, or you opened it through `localhost`, open the printed URL again.
  Scripts send the token as a header: `curl -H 'X-Session-Token: <token>' http://127.0.0.1:<port>/api/status`.
- State-changing requests (`POST`, `PUT`, `PATCH`, `DELETE`) must be same-origin: an `Origin` header must equal the
  UI's own origin and `Sec-Fetch-Site`, when sent, must be `same-origin` or `none` (otherwise `403`).
- State-changing requests must send `Content-Type: application/json` (otherwise `415`), including body-less `DELETE`s.
  Scripts calling the API directly (for example with `curl`) need `-H 'Content-Type: application/json'`.
- Every response sends `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`,
  `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`, so other sites cannot embed the UI in a
  frame and trick clicks on its buttons.

An open page keeps the dashboard and the picker running, also while you only read or write in it. Without an open
page, the dashboard closes after one hour. A running job keeps it open; the hour starts again when the job ends.

The dashboard's **Close** button keeps the dashboard open and shows the active stage while a background job
is running. Job progress remains visible. After the job completes or fails, click **Close** again.
Reloading the page shows the progress of running jobs again, including their earlier output.
If the dashboard server has already stopped (for example after Ctrl-C), **Close** shows the closed page
instead of an error.
`POST /api/done` returns 409 with the active job ID in `job_id` while a job is running. Once it accepts
shutdown, new background job requests receive 503.

The standalone picker reads authoritative selections and refreshed candidate membership whenever it loads
assets. Each response uses one workspace snapshot for candidate membership and selections. Preview and
tag-pool rendering run after the workspace lock is released. Custom drafts survive these refreshes and asset
switches in the current page. A save acknowledges the submitted revision. Text typed while saving stays
unsaved. Candidate and custom selections admit one pending choice per asset. After an uncertain mutation,
the picker reloads stored state before allowing another choice and leaves the decision to retry to you.
Each Select sends a digest of the candidate copy its card shows. If that candidate has changed or
disappeared since, even when another picker tab already loaded the new copy, the server refuses the
choice and the picker reloads the candidates and asks you to choose again.

Every picker browser exchange has a thirty-second deadline covering response headers and body, except
refinement: its deadline is the configured drafter agent timeout plus one minute, so normal refinements finish
inside it. A timeout of a mutation means its outcome is unknown: check the stored selection before deliberately
retrying. If the picker cannot render the Markdown preview, the refinement still returns the saved
candidate with a plain-text preview. After a failed or timed-out refinement the picker reloads the assets
to show any candidate the server published meanwhile. Check for it before starting more paid work.
Pending controls are released on failure, drafts remain available, and errors stay with their asset.
**Done** and leaving the page ask first if custom text is unsaved. Done waits for tag saves and is unavailable during refinements or pending choices. The server also refuses
Done while refinement work is running. Once it accepts Done, it shuts down even if the acknowledgment
cannot reach the browser. Without an open page or a running refinement, the picker closes after thirty minutes.
Accepted handlers keep running if you close the browser.

Sidebar assets are native buttons: Tab/Shift-Tab reaches them and Enter/Space activates them. Selection and
tag updates retain the equivalent control's focus, and background saves preserve the editor's text and caret.
Composing or already-handled Enter in tag/refinement inputs never submits; committed Enter and explicit
buttons still work. See [standalone picker limits](../reference/configuration.md#standalone-picker-limits).

Each dashboard status refresh reads the latest workspace state, including selections saved by other
CLI processes or dashboards. A missing candidates directory counts as empty. If a candidate read fails,
status displays an error and the next refresh tries again. Candidate selections count only while the
same asset still has that candidate and usable published text. Assets with stale candidate selections
remain in the total as unselected. Saved manual text also counts as a selection. Status reads each manual
selection without candidates once per refresh, using that read for both asset eligibility and selection counts.
The Pick tab check mark uses the same selection rule against its loaded candidate list.

The dashboard counts chunks from the published manifest when it passes structural validation. This status
counts the entries recorded at publication. Drafting separately verifies the source and chunk contents.
Without a usable manifest, status counts regular `chunk_*.txt` files and skips symlinks. It scans
at most 8,192 directory entries and checks one extra entry to detect overflow. An oversized or unreadable
inventory displays “Count incomplete” and returns `null` in `/api/status` at `stages.chunks`. A missing chunk directory reports zero.

The dashboard marks an unreadable or invalid `episode.yaml` as **Invalid** in Overview. Metadata and production
preview show a repair message. Repair the file as regular UTF-8 YAML of at most 1 MiB, then reload metadata
or retry the preview. A missing file still shows **Missing** and allows initial setup.

Saving or clearing an asset's editorial notes validates the stored `episode.yaml` first. If its
`editorial_notes` value is malformed, the dashboard returns HTTP 400 and preserves the file for repair.
An absent notes field starts empty. An edit to a valid notes map preserves the other assets' entries.

The dashboard also runs each long job single-flight:

- While a `produce`, `transcribe`, `draft`, `summarize` or `candidates` job, or a `regenerate`, `refine` or `review`
  job for the same asset is running, starting another one returns `409` with the running job's `job_id`.
- Agent CLI calls inside these jobs time out after 15 minutes by default (`PODCAST_PIPELINE_AGENT_TIMEOUT` or
  `agents.<role>.timeout_seconds` change it; see `reference/configuration.md`). A timed-out call ends the job as
  `failed` with `<Role> CLI timed out after N s`, and the stage accepts a new request.
- `podcast produce` itself holds an exclusive lock (`auphonic/.produce.lock`) for the whole Auphonic run. A second run
  for the same workspace, from the CLI or a dashboard, fails instead of starting a second production. A rerun after a
  failure reuses the production UUID stored in `state.json` rather than starting a new one; only
  `podcast produce --restart` replaces it (`--update` re-runs that same production under the same lock).
  Other `state.json` writers (pick, dashboard, review loop) never clear or replace that stored UUID or the production
  history (`auphonic_productions`), and all `state.json` updates are serialized with a lock on the workspace
  directory.
- Candidate counts (`candidates`) are clamped to 1-10 and review `max_iterations` to 1-10.

## Episode workspace layout

```
ep_001/
  episode.yaml
  state.json
  transcript/
    transcript.txt
    chapters.txt
    chunks/
      chunk_0001.txt
      chunk_0001.json
  summaries/
    chunks/
      chunk_0001.summary.json
    episode/
      episode_summary.json
      episode_summary.md
      episode_summary.html
  copy/
    candidates/<asset_id>/candidate_<uuid>.{json,md,html}
    reviews/<asset_id>/iteration_XX.<reviewer>.json
    protocol/<asset_id>/iteration_XX.{json,creator.json}
    protocol/<asset_id>/state.json
    selected/<asset_id>.{md,html,txt}
    provenance/<kind>/<ref>.json
  auphonic/
    downloads/
    outputs/
  cms/
    draft.json        # django-cast podcast parent, episode and Audio ids and revisions (podcast cms-draft)
```

## Copy/paste HTML into Wagtail

Use the HTML files produced by `podcast pick` (or by a converged review loop) when pasting into Wagtail RichText
fields.

1. Open `copy/selected/<asset_id>.html`.
2. In Wagtail, switch the RichText field to its HTML/source mode.
3. Paste the HTML and save.

The HTML is generated deterministically from Markdown and supports headings, paragraphs, lists, blockquotes, rules, links,
bare URLs, fenced code, inline code, hard line breaks, emphasis and strikethrough. If you need plain text, use the `.txt`
output instead.

Link URLs may contain balanced parentheses, so links such as
`[Python](https://en.wikipedia.org/wiki/Python_(programming_language))` stay whole. Links keep only `http`, `https`, `mailto`
and relative targets. As in RFC 3986, only a colon before the first `/`, `?` or `#` names a scheme, so relative chapter
and time links such as `[Kapitel](./folge?t=01:20)` or `[Ab 1:20](#t=1:20)` keep their full, HTML-escaped target.
A source can be defined once and linked with different labels:

```markdown
[Source][docs] and [Read more][docs]

[docs]: https://example.org/guide "Guide"
```

Put each definition on its own line at document level. After a paragraph, leave a blank line before
the first definition. Definitions can also precede their uses. The first definition wins, IDs ignore
case, and the title is optional. Escape literal brackets and backticks in IDs with a backslash.
A target can be wrapped in angle brackets, as in `[docs]: <https://example.org/guide>`. A target that
opens with `<` but is empty (`<>`), lacks its unescaped closing `>`, or holds another unescaped `<` or
`>` leaves the line visible as text and does not claim the ID.
Definitions disappear from the HTML. Unknown references keep their brackets, and a disallowed URL
scheme leaves the label as text. Fenced code preserves the original Markdown.

An ordered list keeps the number of its first item, so a list continued with `4. Viertens` renders as
`<ol start="4">`; lists starting at `1.` render as plain `<ol>`. A single `*` only starts emphasis
before non-whitespace and not between two letters or digits, so `2*3*4` and `a * b * c` stay literal; intraword
emphasis such as `foo*bar*` is not supported.
`_kursiv_`, `__fett__` and `___beides___` work like their `*` forms, but a `_` never opens or closes next to a
letter or digit, so `snake_case_name` and `1_000` stay literal.

Bare URLs such as `https://example.org/a` become links, as on GitHub: only `http://` and `https://`, at the start of a
line, after whitespace or after `*`, `_`, `~`, `(`, `[` or a quote. Punctuation at the end (`?!.,:;*_~` and quotes) and a
closing `)` or `]` without its opener in the URL stay outside the link, so `(siehe https://x.example/a).` and
`https://en.wikipedia.org/wiki/Python_(programming_language)` both link the right URL. A URL that really ends in such a
character, such as `https://x.example/_pfad_`, needs an autolink (`<https://x.example/_pfad_>`) or an escaped last
character (`_pfad\_`). A backtick ends a bare URL. URLs in code spans and in link text stay text. An image
`![Alt](https://x.example/bild.png)` becomes a link with the alt text (the URL when the alt text is empty); the HTML
never embeds images. `~~weg~~` becomes `<s>weg</s>`.

For inline code, use the same number of backticks at both ends. For example, enclosing `` a`b `` in double
backticks preserves the single backtick. Stars and link syntax inside stay literal, and a line break within the
span becomes a space. An unmatched run stays visible.

A line of three or more backticks or tildes opens a code block that a line of at least as many of the same character
closes (or the end of the text). Its lines render escaped in `<pre><code>`, so `*`, `[` or `<` inside stay as
written; the language after the opening fence is dropped. A fence indented under a list item, or right after its
marker (`` - ```bash ``), stays in that item; an unindented fence ends the list. A line ending in two spaces or a
backslash continues after a line break (`<br />`) in paragraphs, list items and quotes; at the end of a paragraph the
backslash stays.

In the CMS draft, Wagtail's rich-text editor keeps only what its configured features allow: a code block arrives as
inline code in a paragraph and loses its line breaks, and `<s>` survives only when the site enables the
`strikethrough` feature (python-podcast does not, so the text stays without the line through it). The HTML in
`copy/selected/` and the picker preview keep both.

A line of three or more `-`, `*` or `_` (`---`, `***`, `___`, also spaced as `* * *`) becomes `<hr>`; it is never
a list item, and a `---` under a line of text is a rule, not a heading. Lines starting with `>` become a
`<blockquote>`, and `>>` nests a quote; a blank line or a line without `>` ends the quote. A backslash before
punctuation keeps it literal, so `\*nicht kursiv\*`, `\_` or `\[` render as plain characters; inside code spans the
backslash stays as written.

### Subprocess output and transcription limits

Agent and transcription commands have independent 8 MiB stdout and 1 MiB stderr byte ceilings.
Overflow fails the step and stops the owned process group, as do timeout and interruption: the group gets SIGTERM and
up to five seconds to clean up, then SIGKILL. `transcribe` needs that time to stop its Whisper process, which runs in a
process group of its own (with a podcast-transcript version that handles SIGTERM).
Interruption means Ctrl-C, SIGTERM (`kill`) or SIGHUP (a closed terminal); the last two exit with status 143 and 129.
A SIGHUP that the caller ignores, for example with `nohup`, stays ignored. The dashboard stops the commands of its
running jobs when it closes; `podcast pick --web` finishes a running refinement first. SIGKILL cannot be handled and leaves the command running.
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
If a worker exits without recording an outcome, job polling and streaming report a failed job
with the message `Background worker exited unexpectedly`. The stage can then be retried.
Each job retains the latest 128 KiB / 1024 progress entries. Oversized writes retain a UTF-8 tail
prepared before acquiring the dashboard lock.
JSON/SSE responses include an earlier-progress-truncated notice when history was evicted.
SSE progress IDs increase monotonically and support `Last-Event-ID` reconnects across eviction.
A cursor ahead of the job's newest event replays the retained history and resumes live progress.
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
For the same asset, the last writer to acquire the lock wins and its artifacts match its metadata.
Dashboard deletion removes the candidate JSON discovery marker and syncs its directory before
removing the rendered files. An interruption can leave orphaned renderings. Handled errors
trigger rollback of the candidate, selection files and state, with a separate recovery error
if rollback cannot be confirmed.
Clearing selected text syncs an existing `copy/selected/` directory even when all formats are
already absent, so a retry can confirm deletion after a sync error. A workspace without that
directory needs no cleanup.
RSS example imports stream at most 8 MiB of uncompressed input and share one whole-transfer deadline
across connection, headers, redirects and body reads (`--timeout-seconds`, default 20 seconds).
At most five redirects are followed without consuming intermediate bodies. Compressed feeds are refused;
fetch, HTTP, size or deadline errors preserve the previous atomic JSONL export.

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

### Conflicting local dashboard work

A running draft, summarize, candidates or transcribe job blocks the other three stages and all asset
review/regenerate/refine jobs. Asset operations block other operations on the same asset, while different
assets remain independent. Production has separate single-flight admission. Conflicts return HTTP 409 with
the running stage and job ID, displayed as an error in the dashboard; retry after that job finishes or fails.
Admission is checked together with job creation under the dashboard context lock, including launch failures.
This is a local dashboard policy, not a cross-process scheduler or a lock for independent CLI commands.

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
appear in that receipt. Before contacting the CMS, the command checks every recorded path, byte length and SHA-256.
Reading all files in blocks can take time. For a size-only receipt or missing or changed files, save any
local edits elsewhere and run `podcast produce --workspace <ep>` to download the existing outputs again. Every live
`cms-draft` (also with `cms.audio_file`) takes the workspace's production lock (`auphonic/.produce.lock`, so
`auphonic/` must be writable) before it reads its inputs: it refuses to start while `podcast produce` runs, and
`podcast produce` refuses to start until the draft run has finished its uploads. `cms/draft.json` records which
download and MP3 an uploaded Audio came from (`audio_generation`). Further formats are added or listed only for an Audio
from the current download and MP3; a reused Audio from an earlier (or unrecorded) download or MP3 gets a step to
run `cms-draft --new-audio` instead, also when the new download has no further formats.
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

## Inspect workspace status

Follow the commands under **Next steps** for your workspace. Use `podcast transcribe` for
a missing transcript, `podcast draft` to generate episode copy, and `podcast pick` to select
it. Each command takes `--workspace <episode>`. The steps appear in the order of this page. `podcast review` is optional;
status offers it for texts that have candidates and no selection yet. The separate `draft-candidates` command
generates placeholder text for testing.

The `summaries/episode` line shows `ok` when the completion receipt matches the current
chunk manifest and all three summary files (JSON, Markdown and HTML). An empty workspace
shows `missing`. A partial export, an older summary without a receipt, or changed files
show `inconsistent`. Run `podcast draft --workspace <episode>` to regenerate the summary.
If `transcript`, `transcript/chunks`, `summaries/chunks`, `summaries/episode` or one of their
parents is a symlink or not a directory, status names each such component and asks you to
replace them with regular directories (restoring the transcript if needed) before it suggests
`podcast transcribe` or `podcast draft` again. A redirected `transcript` makes the transcript
line show `inconsistent`; a redirected `transcript/chunks` or `summaries/episode` does the same for
the `summaries/episode` line. A redirected `summaries/chunks` appears only in that repair step.
Status only reads the evidence. These reads count toward its 8 MiB per-file and 32 MiB
total limits. If either prevents verification, status reports an incomplete inspection.

Status shows the current Auphonic UUID, last known state and recorded download time from
`state.json`. It flags missing or incomplete sets of SHA-256 entries without reading the audio files.
Use `podcast produce` to start or resume production. When the recorded
production no longer exists in Auphonic, status names `podcast produce --restart`, which starts
a new paid production; run it only when you want that. The CMS line shows the
episode ID, audio attachment flag and pending transcript flag from `cms/draft.json`.
Use `podcast cms-draft` to create or finish the draft. Status suggests `podcast cms-publish`
only when the checkpoint belongs to the CMS site that `episode.yaml` and the global config name;
otherwise the line ends with `configured site: no`. A checkpoint that stores an episode or Audio ID
for another `cms.parent_id` ends with `configured podcast: no` and status explains the reset; one
without such IDs gets the normal `podcast cms-draft` hint. Without a configured
`parent_id` the podcast cannot be checked offline (`configured podcast: unverified`);
`cms-publish` confirms it before publishing.
Check the preview and any manual steps in Wagtail before publishing. These lines describe local records.
Status never contacts either service. A malformed CMS checkpoint is marked invalid and the
rest of the checklist is still available. The same applies to `episode.yaml`: it is listed as `invalid`, and the
next steps name the reason. The checkpoint's 64 KiB limit applies before the shared inspection budget,
so an oversized checkpoint is reported invalid without ending the inspection. Reading `episode.yaml`
counts against the budget too.

`podcast status --workspace <episode>` is read-only. Status JSON must be coherent regular UTF-8
workspace files (no symlink components), at most 8 MiB each and 64 JSON container levels deep.
An inspection admits at most 10,000 directory entries (including ignored names and repeated scans)
and 32 MiB of file contents. Exceeding an aggregate limit reports **inspection incomplete** with
exit code 1 and omits the checklist; split or clean up the workspace before retrying.
Chunk, chunk-summary and candidate inventory counts use regular files in workspace directories.
The three chunk counts include only canonical filenames (e.g. `chunk_0002.txt`,
`chunk_0002.json` and `chunk_0002.summary.json`). A name like `chunk_2.json` contributes
to the scan budget but does not count as metadata. The summary count can be zero while pairs
await processing. Status lists IDs missing
text or metadata and summaries without a complete source pair. A pair awaiting its summary
appears under **Ready for summary**. Consecutive IDs are shown as ranges such as
`chunk_0001-chunk_0100`, and long lists continue on indented lines. This filename check does not
validate file contents.
Directories, symlinks and special files matching an artifact name leave that evidence missing
unless a regular file also matches.
Invalid state blocks selection readiness; invalid review evidence stops status with a concise error.
Review protocol folders must match a supported asset ID and supply unique evidence for that asset.
Status uses the review engine's persisted protocol contract: contiguous strict integer iterations,
matching creator/reviewer records, and a terminal decision matching the latest terminal review.
A `converged` label alone, a missing final review or a contradictory decision is invalid evidence.
Selection readiness requires the canonical, nonblank selected file in the recorded candidate's
format and matching its content in `state.json`; unrelated stems, superseded formats and stale
text do not count. Custom text uses the asset's canonical custom format and its manual-selection
provenance marker. When a tag asset has no candidate selection recorded, status accepts the
picker's canonical Markdown, including its heading-only output for an explicitly empty selection.
iTunes keywords in that file must be comma-free.
Status lines and CLI picker previews escape terminal controls (including ESC, OSC payload delimiters,
CR and C1) as visible text. Status lines are capped at 1,000 characters and candidate previews at 72;
these display limits never change the stored copy or review evidence.

The terminal picker binds each displayed candidate to its canonical JSON bytes and file generation
(regular UTF-8 JSON within 8 MiB). It rechecks that evidence inside the workspace update lock before
publishing. If the candidate was regenerated, replaced or deleted while you were choosing, the
previous selection survives: reload candidates by running `podcast pick` again and make a fresh choice.
Even replacement with identical bytes requires a fresh choice. Workspace writers share this lock;
manual filesystem edits after the final comparison are outside that coordination guarantee.
Each successful asset prints `Selected <asset>: <path> (candidate=<id>)` immediately after commit.
Cancellation or a later failure prints `Pick incomplete: <saved>/<total> assets committed` and exits
unsuccessfully and prints the command to continue. Run `podcast pick --workspace <ep> --resume`
to skip verified selections, including custom edits and curated tags. Add `--asset-id <id>` to
limit the run to one asset. If the saved state, manual receipt or selected file disagree, the
command stops and names the asset. Inspect its evidence before deliberately replacing it with
an ordinary pick or saving a corrected edit. A selection made in another window while you
were choosing is preserved. Run the printed command again to continue.
