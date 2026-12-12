# Episode drafts go to django-cast through its editor API

## Status

Accepted (2026-10-16).

## Context

For pp_72 the python-podcast.de draft (page 141, Audio 83) was created with ad-hoc scripts against django-cast's
editor API (DRF token auth). That run showed what the API needs and where it stops:

- `POST api/editor/media/audios/` takes exactly one file per request; there is no endpoint to change an Audio or add a
  file to it, so M4A, Ogg Vorbis and Opus had to be added in the Wagtail admin.
- The page only shows a player when the overview contains an `audio` block for the Audio; `podcast_audio` alone is not
  enough.
- Host profile links belong in the overview text.
- Transcript generation (Voxhelm) can only be started from the Wagtail editor ("Generate transcript"); the editor API
  has no endpoint for it.
- The transcript only got speaker labels after two more manual changes: the Audio's `transcript_diarization_mode` set
  to Enabled (the upload API rejects `enabled`, and `inherit` resolved to off because the empty Wagtail Voxhelm
  settings checkbox overrides `CAST_VOXHELM_DIARIZATION_ENABLED=true`), and the episode's contributors added (Voxhelm
  uses them for the speaker count and the known speakers). The editor API cannot set contributors.

## Decision

- `podcast cms-draft` builds the audio upload and the episode payload from the workspace (selected copy, chapters,
  Auphonic outputs) and the `cms` config, uploads one audio file, and creates the draft with
  `POST api/editor/episodes/`. Re-runs `PATCH` the same draft with `base_revision_id` and `require_unpublished`, found
  through the ids in `cms/draft.json` or `GET api/editor/posts/?parent=&slug=`. The Audio is reused, because the API
  cannot update it; `--new-audio` uploads a new one on request.
- `cms-draft` never publishes. Publishing is the separate `podcast cms-publish`, which asks for confirmation and sends
  the shown revision in `If-Match`.
- The token is only sent to the configured `https://` base URL; redirects are not followed.
- Endpoints django-cast does not offer yet are feature-detected with `OPTIONS` and used as soon as they exist:
  - `PATCH api/editor/media/audios/<id>/` (multipart, one file per request, field `m4a`/`oga`/`opus`) to add the
    further formats to the uploaded Audio;
  - the same `PATCH` with form field `transcript_diarization_mode` to set the mode of an uploaded Audio;
  - `POST api/editor/episodes/<id>/transcript/` to enqueue Voxhelm transcript generation for the episode's audio.

  Two capabilities are detected from the API's answers: `transcript_diarization_mode=enabled` on the upload (a
  file-less upload confirms support only from the documented missing-file diagnostic and stops on ambiguous
  validation; django-cast emits that diagnostic as a fixed, untranslated string in `api/editor/media.py`, so the
  exact-message match does not depend on the site language), and an episode `contributors` field `[{"slug": ..., "role": "host"|"guest"}]` (sent in a
  follow-up `PATCH` once episode responses contain `contributors`).
  Until then `cms-draft` ends with the numbered manual steps in the order they must happen: add the further formats,
  set the diarization mode, add the contributors, then "Generate transcript", each with its Wagtail URL. If
  django-cast implements these endpoints under other paths or contracts, only the path constants and the client
  methods in `podcast_pipeline.cms_api` (plus the contributor field shape in `cms_draft.CmsDraftPlan`) change.
- The transcript is only started automatically when diarization is Enabled on the Audio and all hosts are credited
  as contributors; a transcript without speaker labels is never started.

## Consequences

- One command replaces the manual upload, page creation and copy pasting; up to four manual steps in Wagtail remain
  until django-cast adds the endpoints above, and the command lists exactly those that remain.
- Re-running `cms-draft` replaces Wagtail edits of the fields it sends (title, slug, SEO fields, tags, keywords,
  explicit, overview, detail) with the workspace copy.
- Changed Audio metadata (title, subtitle, chapter marks) needs `--new-audio` and leaves the old Audio to be deleted in
  Wagtail.

### CMS recovery checkpoints

When reusing Audio, the client checks the editor's inventory by page number. A valid final page
confirms absence if no page contained the ID. Invalid pages or reaching the 50-page limit with more
results pending stop the draft run with an incomplete-inventory error.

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
abandoning them; a stale parent with no IDs is harmless. A missing stored episode under a matching recorded
parent falls back to slug lookup; a moved episode or unverifiable legacy episode requires the explicit reset.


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
A live run holds the production lock from reading its inputs to the last upload, and `cms/draft.json` records
the download an Audio was uploaded from (`audio_generation`), so formats of a later download never join an
older MP3; re-uploading with `--new-audio` is the way to move a draft to a new production.

Implicit CMS audio uses a single filename component for `auphonic.output_basename` or `episode_id`, matching
Auphonic's directory-separator rules. The preferred MP3, single-MP3 fallback and additional formats must resolve
inside `auphonic/outputs`, including symlinks. Use episode-local `cms.audio_file` explicitly for a file elsewhere.

Live drafting reads the selected copy and configuration under CMS ownership and rechecks the complete selected
text/format and effective configuration immediately before episode create/update requests, including contributor
updates. If inputs change during upload/setup, the command stops with a retry message. An uploaded Audio remains
checkpointed for the retry; check the new selection/configuration before rerunning. This check does not lock out
manual edits after the final comparison or roll back an episode request that already succeeded.

CMS JSON reads, write acknowledgements, and error bodies share the same admission limits.
Unreadable successful reads report invalid JSON. Unreadable HTTP error bodies give the method,
endpoint and status. A valid revision-conflict reply still gives the Wagtail recovery diagnostic.

API errors show the trusted method, endpoint, HTTP status and allowlisted error/field categories. Redirects show
only the destination origin (no userinfo, path, query or fragment) and are never followed. Response bodies and raw
server messages are omitted, including revision-conflict payloads; conflicts still explain checking Wagtail before
retrying. Checkpoint recovery instructions omit remote edit URLs too.

## Chapter precision

CMS chapter text retains fractional seconds to django-cast's microsecond precision
(`HH:MM:SS.ffffff Title`); whole seconds keep `HH:MM:SS Title`. Starts are rounded
to the nearest microsecond (ties to even). A sequence that collides at that precision
is refused locally rather than uploading duplicate times.

The optional consumer contract check invokes the real `ChapterMarksField` and
`ChapterMarkForm` in a separate supported `django-cast/develop` checkout (no database
or HTTP requests). In that checkout run `uv sync --no-dev --group test`, then here run:

```bash
DJANGO_CAST_CHECKOUT=/absolute/path/to/django-cast uv run pytest tests/test_cms_cast_consumer.py
```

This was checked against develop `3fc7b9bac2180937e9f5b0ea10ff94d8ee1913f5`.

Numeric chapter starts are seconds; strings accept plain ASCII seconds
(`SS[.fraction]`, e.g. `"90"`), `MM:SS[.fraction]` or `HH:MM:SS[.fraction]`, with
unsigned integer hours/minutes and minutes/seconds below 60. Signs, exponents,
underscores and non-ASCII digits are refused. All starts must be finite, nonnegative and below 24 hours both before and after
rounding. YAML overrides and workspace chapters follow the same strictly increasing
sequence rule; duplicate, decreasing and unrepresentable times fail plan construction
before HTTP. Inputs are never sorted or repaired.

Titles from `auphonic.chapters` and saved `state.json` chapters must contain text.
The formatter joins words with single spaces. A blank title stops plan construction
before HTTP, and the configuration error reports the chapter's 1-based position.

With no `auphonic.chapters` override, the planner reads chapters from `state.json`.
An absent state file gives an empty chapter list. A present file must be a regular
UTF-8 workspace file of at most 8 MiB and contain valid workspace state. Symlinks,
read failures and invalid state stop planning before any CMS request.

## Host text boundaries

Host linking uses Python's HTML tokenizer and source positions. It matches the
first eligible mention using the decoded text, so named and numeric character
references count toward the name and its word boundaries. The link wraps the
original spelling, preserving character references and all other source markup.
A mention must start and end at whole character-reference boundaries.
Existing anchors, comments, script/style, template, head,
title and textarea contents are excluded; an existing anchor to the host URL
suppresses another link regardless of attribute case or quoting. Incomplete tokens,
malformed declarations, attribute character references Python cannot decode, or a raw-text element (xmp, iframe, noembed, noframes,
noscript, plaintext), whose content browsers show literally, leave the input unchanged. Self-closing syntax on an
anchor or excluded nonvoid element (for example `<script/>`) also leaves the input
unchanged because the tokenizer and browser disagree about its text boundaries.
Each host pass feeds the HTML
once as a complete buffer, without repeatedly retrying growing incomplete tokens.
