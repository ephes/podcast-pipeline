# Changelog

## Unreleased

- New: `podcast transcript-check` corrects misheard names and terms in a German WebVTT transcript ("auf Byton" to "auf
  Python"). The drafter model proposes corrections from the text and the show notes, and Voxhelm checks each one at the
  sound. Only what fits is used; the result is a new file and a list of all proposals. Needs a Voxhelm with
  `POST /v1/audio/text-scores`.

- `podcast cms-draft` no longer replaces what somebody edited on the site. Before, a second run wrote the workspace copy
  over texts changed in Wagtail. Now the workspace remembers what it sent. If the draft, the Audio details or the
  transcript changed since, nothing is sent and the command names the part with its link. `--overwrite text`, `audio`
  or `transcript` replaces that part, `--keep` leaves it and sends the rest. Drafts from before this version count as
  possibly edited, unless the site has exactly the workspace copy.

- When the site is still taking another upload of the same user (HTTP 429), `podcast cms-draft` now says so and that
  the request changed nothing. Run the command again when that upload is done. Leave out `--new-audio` if the first run
  already uploaded an Audio: the second run then adds the missing formats to it.

- A second `podcast cms-draft` without changes writes nothing, so no new page revision appears. A draft that was
  deleted on the site is reported and no longer created again. Scheduled episodes are refused like published ones.

- `podcast cms-draft` sends changed chapter marks, title and subtitle to the Audio the draft already uses, and sends a
  finished transcript with times and speaker names instead of having the site generate one. It takes the WebVTT of the
  Auphonic download the audio comes from, or the file in `cms.transcript_file`. A transcript that does not fit the
  uploaded audio is not sent. Both need a django-cast version that is not released yet. Older sites work as before.

- Chapter marks and transcripts reach only the recording they were made from. `cms/draft.json` remembers which files the
  Audio had after the upload (`audio_files_revision`). If somebody replaced, added or removed a sound file on the site
  since, or chose another Audio for the draft, `podcast cms-draft` sends nothing. `--new-audio` then uploads your recording as a new Audio, `--keep audio`
  sends the rest without the transcript.

- `podcast ingest --recorder-zip session.zip` takes the ZIP of the podcast recorder directly. It unpacks the tracks into
  the workspace, enters them in `episode.yaml` with the names of the people, and reports gaps in the recording, several
  takes of one person and people without audio. A new export of the same session replaces the tracks and keeps your
  changes. The files of the previous export stay until you delete them. If `episode.yaml` or the global configuration
  names other files for Auphonic, the command says so and does not recommend a paid restart. Ingesting the same ZIP
  again names files whose audio was edited or swapped. See `docs/how-to/recorder-ingest.md`.

- `podcast pick` no longer suggests a text of an earlier transcript. After a new transcription and draft, Enter still
  selected the first old candidate. Now drafted candidates record their transcript, the first current one is
  suggested, and older ones are marked there and in the dashboard. After a stopped draft, the dashboard no longer shows
  the old candidates as ready.

- **Generate More** and reviews read summary, chapters and transcript in one step. A transcription that finished in between
  could mix the texts of two recordings in one request.

- Texts from an earlier transcript no longer count as current. After a new transcription, `podcast status` and the
  dashboard still called the old summary and candidates ready, and "Generate More" wrote about the previous recording.
  Now the status marks them and asks for a new draft, and "Generate More" stops until then. Reviews and "Refine" leave
  out the old summary. Your selected texts stay as they are, and the draft reminds you to check them.

- After a stopped draft, `podcast status` suggests `podcast draft --resume` with the same number of candidates. The
  command it showed before threw the finished parts away.

- `podcast produce` also retries the first status request for a stored Auphonic production. A single HTTP 503 ended the
  run. A status answer that takes longer than 30 seconds in total is requested again; before, a slow one could
  hold up the run for as long as the production was allowed to take.

- The README has a "Getting started" section: installation, a first try without any account, and what each step needs.
  The tutorial uses one episode throughout, and its commands can be pasted into zsh, the default shell of macOS. There,
  the comments after the commands caused errors, and one command made `episode.yaml` invalid.

- `podcast status` lists the next steps in the order of the workflow. It put the review of all texts first, even without
  a transcript. The review is now shown as optional, with its command, for texts that have candidates and no selection.
  The hint about a missing agent CLI has line breaks again instead of `\n`.

- `podcast draft` and the dashboard name a missing agent CLI and how to install it, like `podcast review`. They said
  "CLI could not start". `podcast transcribe` without a transcriber and `podcast pick` without candidates name the next
  step, too.

- Git ignores `episodes/`, the default directory of `podcast init`, and the demo workspaces of `podcast review`.

- Update dependencies.

- A review no longer discards your own text. When it replaces a custom text, curated tags or a hand-edited selection
  that no candidate holds, it first saves that text as a candidate, and the log says so.

- The dashboard no longer deletes editorial notes that it could not load. The field was empty, and saving it removed
  the stored notes. Now it names the error and offers to load the notes again.

- Auphonic gets the whole `summary_short`, joined into one line like the search description in the CMS. It got only
  the first line.

- When an agent fails before it has read a prompt of more than about 64 KB, the message names its exit code. It said
  "CLI stdin delivery failed".

- The dashboard stays usable while many texts are generated at once. With six jobs running, every click waited
  until one of them had ended.

- Reloading the dashboard shows running jobs with their progress again. Before, their buttons looked idle, and a click
  only reported a conflict.

- The dashboard's review log says whether a text was accepted. A review that needs your decision ended with a plain
  "Job completed".

- The dashboard's production log says whether a new Auphonic production was started or the stored one is followed, and
  where the outputs are. `podcast produce` prints the first of these lines on stderr, like other progress.

- "Generate More" and "Refine" start only once per text, and the reason of a failure stays when you look at another
  text in between. A double click hid the progress of the running job.

- The dashboard and `podcast pick --web` ask before unsaved text is lost by "Close", "Done", a reload or leaving the page.

- An empty episode ID in the dashboard is reported. It said "saved" and kept the old one.

- The Review tab keeps the chosen text when you switch tabs, and points out an iteration limit outside 1-10. It used
  another number without saying so.

- When the dashboard or the picker no longer runs, the page says so instead of "Failed to fetch" or "Load failed". An
  empty Pick tab tells you to run the draft first.

- Both web pages fit on a phone without scrolling sideways. Labels for screen readers were missing, the page language
  was wrong, and some buttons had too little contrast.

- `podcast dashboard` and `podcast pick --web` stay open while a page is open or a job is running. The dashboard
  closes after one hour without either, the picker after thirty minutes. Before, they closed one hour and thirty
  minutes after their start: a running job was stopped and unsaved text could no longer be saved.

- `podcast produce` and the dashboard keep waiting for a running Auphonic production when the connection fails or
  Auphonic answers with a server error. Eight failed status requests in a row, after two to six minutes, end the run.
  Before, the first one did.

- When "Generate More" fails in the dashboard, the reason stays visible. The page refreshed at once and removed it.

- The dashboard's job table says when a review had already finished and made no agent calls. The note was missing.

- Ending `podcast` with SIGTERM or by closing the terminal stops the running agent or transcriber, as Ctrl-C did, and
  exits with status 143 or 129. A SIGHUP that the caller ignores (`nohup`) stays ignored. `podcast dashboard` stops
  the commands of its running jobs when it closes. Before, the transcriber kept
  running unnoticed and locked the episode for the next attempt.

- When `transcribe` fails, `podcast transcribe` and the dashboard name the reason, for example a missing model or a
  locked episode. podcast-transcript reports it on stdout, which was dropped. Warnings on stderr are shown as well and
  no longer hide the reason.

- `podcast transcribe` and the dashboard job show the warnings of a successful `transcribe`, for example that the audio
  file is incomplete and the transcript covers only a part of it. They were dropped.

- `podcast draft --resume` keeps the finished chunk summaries of a draft that stopped during summarization. It asked
  the model for all of them again.

- Repeating an interrupted `podcast draft --transcript` command with `--resume` added keeps the finished summaries if
  their text, prompt, hosts and drafter command are unchanged. It deleted them and started all model calls over.
  Without `--resume`, `--transcript` still summarizes the transcript again.

- "Run Full Draft" in the dashboard continues a draft that stopped early instead of starting all texts over. To start
  over on purpose, run `podcast draft` without `--resume`.

- "Summarize Only" in the dashboard keeps the finished chunk summaries of a run that stopped early. The next click
  continues there if text, prompt, hosts and drafter command are unchanged; it asked the model for all of them again.
  After a finished summary, the button still makes a new one.

- An agent or transcriber that is stopped early (time limit, output limit, Ctrl-C) gets SIGTERM and up to five seconds
  to clean up before SIGKILL. Before, `transcribe` could not stop its Whisper process, which kept running unnoticed.
  This needs a podcast-transcript version that handles SIGTERM.

- `podcast status` reports a broken `episode.yaml` as `invalid` and names the reason. It said `ok`. An impossible date
  such as `2026-99-99` ended the command in a traceback; in the global `config.yaml` it did
  the same to `podcast produce` and `podcast pick --web`, and the dashboard could not list the texts.

- Titles, subtitles and short summaries that start with `#`, such as `#100DaysOfCode im Rückblick`, reach Auphonic and
  the CMS. They were taken for a Markdown heading, and the SEO title or the episode ID was used instead. "Edit" in the
  web pickers keeps such text, too. Only a `#` followed by a space marks a heading; a heading without any text below
  it is now used as the value.

- The Auphonic description keeps a first line such as `#Python`. It was removed like a heading.

- `podcast draft` and dashboard regeneration leave out tag candidates that are empty after the tag filter, and stop with
  a message if no candidate has a tag left. Answers written as hashtags (`#python #django`) keep their tags; they
  produced an empty candidate.

- `podcast produce`, `cms-draft`, `cms-publish` and `review` report a broken `episode.yaml` with its place, for example
  a duplicate key. They printed a traceback.

- An empty `auphonic.input_file` is reported as missing instead of naming the workspace directory as input, and a
  malformed `cms.base_url` is reported instead of ending in a traceback.

- A tag example keeps its own tags when another record in the corpus has the same ID. The prompt paired the first
  record's text with the last record's tags.

- `podcast ingest` keeps longer numbers in track names together. `Interview 2024.wav` became `interview_2_24` with the
  label "Interview 2 24"; it is now `interview_2024`. Tracks already in `episode.yaml` keep their ID and label.

- `podcast review` and `podcast draft` name the reason when an agent fails or answers in the wrong format.
  They printed a long traceback, for example when an agent CLI was not logged in or returned too few candidates.

- A failed dashboard job always names its reason. A draft without a transcript showed an empty error, and jobs
  other than reviews dropped the hint to check leftover processes. `podcast transcribe` also gives the hint when it
  stops a transcriber with too much output.
  An agent answer in the wrong format is described as in the CLI; the dashboard showed parts of the answer and a link
  to developer documentation.

- Re-running `podcast cms-draft` keeps the contributors already credited on the draft and only adds missing ones.
  Before, it removed people added in Wagtail. Remove a contributor or change a role in Wagtail.

- Reviews started in the dashboard give creator and reviewer the episode context (summary, chapters, transcript
  excerpt, hosts), like `podcast review`.

- `podcast review` works without agent configuration: the default creator runs `codex exec` with a read-only sandbox
  instead of bare `codex`, which needs a terminal. The documented `--format json` examples were invalid for both CLIs;
  replace them in existing configurations as shown in the [configuration reference](docs/reference/configuration.md).

- `podcast cms-draft` creates missing contributors by slug before attaching the episode credits.
  Set optional `name` and `link` in `cms.contributors`. The offline dry run previews the profiles.

- `podcast precut` previews cuts and candidates, shortens pauses and shifts chapters.
  `--install` preserves the original once and replaces the single working REAPER project.
  `podcast reaper-audit` reports local media dependencies and a read-only relocation plan.
  The audit flags discarded recording IDs 68–71 and proposes `_verworfen/pp_NN/`
  without reusing their numbers. Absolute project bay links follow relocated sources.
  See [Folge schneiden](docs/how-to/folge-schneiden.md).

- Automatic CMS audio selection and Auphonic cleanup now check SHA-256 for every recorded output, catching
  same-size edits. Refresh older size-only receipts with `podcast produce --workspace <ep>`. Status flags incomplete receipts.
  A refresh changes the download timestamp, so an existing CMS Audio no longer gets additional formats.
  Check it in Wagtail before using `--new-audio`, which creates another Audio.

- The standalone web picker preserves both the saved selection and the local custom-text draft when two windows edit the same asset. The editor can reload the saved text after a conflict.

- `podcast cms-examples` counts overlapping episodes once toward `--limit` and preserves the previous export if it encounters conflicting records for one example ID.

- `podcast draft --resume` continues an interrupted LLM draft from its completed asset sets and preserves candidate IDs when retrying publication.

- A rejected transcript import preserves the existing transcript, chunks and summaries. A failed transcript import into a new workspace leaves the target available for immediate retry.

- Draft and dashboard LLM summarization discard results if the transcript chunks change during a run. A completed summary for the replacement transcript stays available.

- Both draft modes validate an explicit chapter import before summarization and preserve the previous chapters and YAML reference if the import fails. Live drafts also validate workspace chapters before calling an agent. Chapter files must be regular UTF-8 files of at most 1 MiB and 200 physical lines, including blank lines. Workspace references must be relative, without symlink components or `..`; invalid existing files stop the draft.

- CLI and dashboard transcription now refuse to publish if the selected audio path changed during the run or can no longer be confirmed (missing file, unreadable `episode.yaml`). Rerun transcription to use the current source.

- Reaper ingest and its preview report unreadable media directories and preserve the saved tracks on an incomplete scan.

- Transcription rejects named pipes and other non-regular audio sources before launching the transcriber, including sources replaced by a pipe just before cache hashing.

- A failed CLI or dashboard transcription preserves concurrent episode edits and the last successful draft or final publication, including chapter files, input paths and provenance.

- `podcast cms-draft` selects automatic audio formats from the current Auphonic download receipt, checks all recorded byte lengths before contacting the CMS and holds the production lock during a live run. Further formats join only an Audio uploaded from the same download and MP3 (recorded in `cms/draft.json`); a reused Audio from another download or another MP3 of it gets a `cms-draft --new-audio` step, also without further formats.

- In the terminal picker, `d N M` shows the line differences between two candidates before selection.

- Atom example exports resolve relative episode links against the feed URL and inherited `xml:base`. Re-imports retain example IDs for entries with an Atom ID.

- `podcast status` now verifies episode summaries against the same completion receipt as `podcast draft`, identifies summaries that need regeneration, and asks for redirected `transcript` or `summaries` directories to be replaced before suggesting generation.

- RSS example imports preserve XML-decoded GUIDs and links, keeping episodes distinct when their identifiers differ by literal entity text or internal whitespace.

- RSS and CMS example exports enforce the few-shot reader’s line, file and record limits before replacing the output.

- `podcast cms-examples` reads subsequent Wagtail pages to fill `--limit` when earlier pages contain unusable episodes.

- RSS and CMS example exports preserve indentation, tabs and blank lines in HTML `<pre>` blocks.

- `podcast rss-examples` includes RSS item categories and Atom entry category terms in exported keywords so topic selection can rank matching episodes first.

- Shownotes HTML resolves explicit Markdown reference links such as `[Source][docs]` against the first document-level definition, including definitions later in the text.

- `podcast rss-examples --limit` counts distinct usable episodes in feed order. Identical repeats leave room for later episodes.

- `podcast rss-examples` imports Atom 1.0 feeds, including offline XML snapshots with inline text or HTML.

- Shownotes HTML preserves literal backticks inside inline code delimited by longer backtick runs.

- Shownotes HTML scans an unclosed link destination once, however many opening brackets share its closing bracket.

- RSS example imports ignore extension items and unrelated fields with RSS names. Known extension fields such as Content descriptions and iTunes keywords work with any XML prefix. A comment-only description falls back to the next usable description. Episodes without one do not count toward the import limit.

- Few-shot selection keeps distinct multiline input/output pairs in tag prompts. New selections generate new IDs for examples without an explicit ID. Saved prompt payloads retain the example text.

- `podcast status` lists chunk IDs with missing text or metadata, orphan summaries and pairs ready for summarization. Counts cover canonical filenames only, and zero summaries is a normal intermediate state.

- `podcast transcribe` counts aliases of the same track file once, including hardlinks. A mix role on any alias gives that file priority.

- Resume an interrupted terminal selection with `podcast pick --workspace <ep> --resume`. Verified selections and manual edits are preserved. Inconsistent selections are reported by asset ID.

- Check a local few-shot dataset before drafting with `podcast check-examples FILE`. It reports valid records and distinct example IDs.

- Preview added, retained and removed Reaper tracks with `podcast ingest --dry-run` before applying a new track glob.

- `podcast draft` rejects candidate counts outside 1–10 before writing workspace files or calling an agent, including with `--dry-run`.

- Export a saved RSS snapshot offline with `podcast rss-examples --feed-file feed.xml --feed-url URL`. The original feed URL keeps example IDs stable. Both modes honor the XML encoding when no HTTP charset is supplied. Use `--feed-charset` to reproduce an explicit HTTP charset offline. Online imports previously replaced undecodable bytes with U+FFFD. Both modes now reject misencoded feeds and preserve the previous corpus.

- In the terminal, `podcast pick` accepts `v N` to read candidate N a page at a time before choosing.

- Re-importing Reaper media preserves existing track IDs when a newly added filename generates the same ID. Ingest lists a file once when the tracks glob matches its path more than once (for example `**/set/**/*.flac` on Python 3.14). A new symlink to an already assigned file no longer takes that file's ID.

- `podcast status` guides transcription, drafting and selection, then shows the recorded Auphonic production and CMS draft with their next commands. The CLI help identifies `draft-candidates` as a stub.

- Find the transcript of podcast-transcript 0.2.0 and later again. Since 0.2.0 it writes `<name>-<12 hex>/<name>.txt`, so `podcast transcribe` with `--command transcribe` (also with Voxhelm) ended with "Missing transcript output" after a complete transcription. The pipeline now reads that layout, including names cut to 200 bytes and umlauts, and reads the `<stem>/<stem>.txt` layout of earlier releases only when the new one has no output. No output, or more than one output in the new layout, now fails with an error naming the cache directory instead of a bare "Missing transcript output". A symlinked `.podcast-transcript` or `<hash>` cache directory, or a symlink directly inside `<hash>`, is refused before podcast-transcript runs; a symlinked `<name>.txt` is never imported. The episode workflow tutorial names podcast-transcript 0.2.0 as the minimum and notes that `--language` needs a later release; with 0.2.0 use `TRANSCRIPT_LANGUAGE`.

- Set `transcription.language` and `transcription.prompt` per episode with podcast-transcript commit `f3a57a7` or later. Explicit command-line arguments take precedence. Episodes using these settings record the effective options in transcription provenance.

- Render the rest of the common shownote Markdown. Bare URLs such as `https://example.org/a` become links, as on GitHub, with only `http` and `https`; punctuation at the end and an unmatched `)` stay outside the link, and URLs in code or link text are not linked twice. Fenced code blocks (```` ``` ```` or `~~~`) render escaped as `<pre><code>` instead of broken inline code, also inside list items. A line ending in two spaces or a backslash keeps its line break as `<br />` instead of losing it or leaving the backslash. `![Alt](url)` becomes a link with the alt text instead of `!` before a link, and `~~weg~~` becomes `<s>weg</s>`. In the CMS draft, Wagtail turns a code block into inline code without line breaks, and keeps `<s>` only where the `strikethrough` feature is on.

- Update the development-only lock entry filelock 4.2.11 -> 4.4.2 for its advisories; soupsieve 2.10 for Python 3.11.0-3.11.4 remains as documented.

- Render more shownote Markdown. `---`, `***`, `___` and `* * *` become `<hr>` instead of a `<p>---</p>` paragraph or, for `* * *`, a list item. `> Zitat` lines become a `<blockquote>`, and `>>` nests. Backslash escapes such as `\*nicht kursiv\*` keep the character literal instead of leaving the backslash in front of an `<em>`. `__fett__` and `_kursiv_` render like their `*` forms, while underscores next to letters or digits, as in `snake_case_name` or `1_000`, stay literal.

- Keep terminal fields that fit their limit whole: `terminal_text` no longer cuts a value that is exactly at or just under the limit, and a cut value never exceeds the limit. Format characters above U+FFFF are escaped as `\UNNNNNNNN` instead of an ambiguous five-digit `\u` sequence.

- Render more of the Markdown that LLM shownotes use. Items indented by at least two more spaces than their parent item now become nested lists, and other indented lines inside a list continue their item instead of breaking it into paragraphs; outside a list, indentation keeps its paragraph meaning. Link titles such as `[Doku](https://x/doc "Titel")` become a `title` attribute instead of ending up in the URL. Autolinks such as `<https://example.org/a>` and `<name@example.org>` become links, limited to the same `http`, `https` and `mailto` schemes. `***beides***` renders as `<em><strong>beides</strong></em>`.

- Keep relative chapter and time links such as `[Kapitel](./folge?t=01:20)` in rendered HTML. A colon after the first `/`, `?` or `#` no longer counts as a URL scheme; the allowed schemes stay `http`, `https` and `mailto`.

- Render ordered lists that start at another number, such as a continued `4. Viertens`, as `<ol start="4">`. Lists starting at `1.` keep their plain `<ol>`.

- Read `+` bullets in selected tag files, so mixed `+ Python` / `- Audio` lists keep every tag in source order. `+` needs whitespace after it, so `+ C++` stays `C++` and `+1` is no bullet. A file with a single line, such as an `itunes_keywords` line whose first keyword starts with `+ `, is read as before.

- Split transcript chunks after sentences closed by typographic quotes (`„fertig.“`, `»fertig.«`) and at blank lines that contain only whitespace such as spaces or tabs, including `\r\n` line endings. Already complete chunk sets stay in use until the transcript or chunker config changes.

- Make candidate deletion durable before removing its rendered files. Report incomplete retirement and preserve dashboard rollback on handled failures.

- Retry the selected-copy directory sync when clearing a selection whose files are already absent.

- Refuse changed workspace stages before replacing saved files, and leave temporary names taken over by another file intact.

- Sync the selected-copy directory after rolling back new Markdown on HTML publication failure. Keep the original error and report an unconfirmed rollback.

- Require alternate chunking inputs to match the canonical workspace transcript byte for byte before replacing cached chunks.

- Write chunk text, metadata and the completion manifest as UTF-8 bytes so newline translation cannot invalidate recorded digests.

- Preserve the published chunk metadata or original publication error when staging directory cleanup fails, and report the staging path.

- Keep the previous transcript chunk generation when the new completion manifest exceeds the 2 MiB discovery limit.

- Enforce the 8 MiB checkpoint limit before publishing a review round's numbered evidence, candidate or selection. Report the proposed size and keep the previous checkpoint resumable.

- Validate new creator and reviewer evidence against the resume protocol before publishing a checkpoint or selecting a candidate. An invalid round leaves the previous checkpoint available for resume.

- Bound review candidate scans to 4,096 directory entries per asset, including unrelated entries. Above the limit, review names the directory to clean up and stops before calling either agent.

- Preserve the original review failure when closing the asset lock also fails. A close failure after completion points to the saved checkpoint for resume.

- Allow one review loop per workspace and asset across CLI and dashboard processes. Concurrent attempts on the same asset stop before calling agents. Symlinked lock directories are refused, and the CLI and dashboard report a resumed finished review from the checkpoint read under the lock.

- Check each completed round's numbered review against the checkpoint on resume. Missing, invalid or changed reviews stop the run with the path to restore; every value a review file states must equal the checkpoint's saved JSON exactly, except that an older `+00:00` or `-00:00` timestamp matches a checkpoint `Z` with an otherwise identical timestamp. New reviews with a sub-minute UTC offset are saved in UTC, because JSON keeps whole-minute offsets only.

- Refuse CMS `host_links` or `contributors` keys that name the same host once whitespace is stripped, instead of letting the later key silently replace the earlier URL or contributor.

- Refuse CMS chapters whose `start` and `start_sec` disagree at microsecond precision, instead of silently using `start`. An invalid `start_sec` is reported under its own name.

- Credit host aliases that map to the same contributor slug and role once in the CMS draft, so django-cast no longer rejects the contributors `PATCH` as a duplicate.

- Link hosts in CMS draft overviews when their names contain HTML character references, preserving the original HTML. HTML containing raw-text elements such as `xmp` or `noscript`, or attribute character references too long to decode, is left unchanged instead of failing.

- Stop CMS draft planning before HTTP when saved chapter state is unreadable or invalid. An absent `state.json` still gives empty chapter marks.

- Preserve the previous transcript chunk generation when staging its replacement encounters a short write.

- Refuse short workspace backup and restore writes, retaining the complete sibling backup when a restore fails.

- Derive standalone picker tags and selected text from the same bounded selection read.

- Bound directory scans and total candidate JSON bytes before offering picker choices. The dashboard reports
  an over-budget catalog with 409 instead of showing an empty Pick tab; a job whose published candidates push
  the catalog over budget still completes.

- Refuse unreadable selected artifacts in `cms-draft` and `cms-publish` with the file name instead of a traceback.

- Preserve the canonical workspace artifact when its temporary stage accepts fewer bytes than requested.

- Refuse oversized refinement inputs before assembling the prompt when their trimmed lengths already exceed the limit.

- Continue refinement when stderr cannot report progress or the omission of an invalid optional episode summary.

- Reject refinement replies with multiple candidates or competing result fields.

- Reject refinement requests whose candidate ID belongs to a different asset.

- Share episode summary validation with drafting, so refinement omits rejected context such as duplicate JSON members and reports why.

- Reject duplicate chunk IDs before LLM summarization reads sources or calls the drafter.

- Continue writing chunk and episode summaries when stderr cannot report progress.

- Admit UTF-8 control JSON without re-encoding the full document.

- Rank only the requested number of distinct matching few-shot examples, then fill from corpus order.

- Report confirmed standalone draft candidate IDs when publication fails partway through a run.

- Keep existing standalone draft candidates and selections when regenerated copy changes by assigning the new copy its own IDs.

- Read each manual selection without candidates once per dashboard status refresh.

- Show repair guidance for invalid episode YAML in dashboard status, metadata and production preview.

- Use the workspace hosts in dashboard chunk and episode summary prompts.

- Refuse oversized episode summary artifacts before replacing the last completed summary.

- Acknowledge a saved standalone picker refinement with a plain-text preview if Markdown preview rendering fails.

- Finish standalone picker shutdown if sending the Done acknowledgment times out.

- Reject standalone picker choices when the candidate was changed or removed by another workspace writer,
  including copies another picker tab reloaded after this page rendered the candidate.

- Release the standalone picker workspace lock before rendering candidate previews and tag pools.

- Preserve completed cleanup receipts and report Auphonic deletions pending a local state update.

- Verify downloaded Auphonic output paths and byte lengths before deleting superseded productions.

- Require a matching generation receipt for automatic CMS transcript requests and report already-active jobs separately.

- Reject NaN and infinite Auphonic track offsets in episode YAML during production planning.

- Count only regular MP3 files when selecting fallback audio for a CMS draft.

- Prepare bounded UTF-8 progress tails before taking the dashboard lock.

- Count only regular files in the dashboard’s legacy chunk inventory.

- Count a dashboard candidate selection only when its asset still has the candidate and usable published text; the Pick tab check mark uses the same rule.

- Retry failed candidate inventory reads on the next dashboard status refresh and report the read error.

- Refresh dashboard status from the current workspace state so external selections appear without a restart.

- Preserve the agent CLI exit code when stdout contains invalid UTF-8 on a nonzero exit.

- Retire agent and transcription CLI processes and close their pipes if supervision setup fails after launch.

- Coalesce identical RSS example records and preserve the previous export when the same ID has conflicting records.

- Require an RSS root and a direct channel for RSS examples, skipping namespaced channel extensions.

- Read picker tag overrides and host exclusions from the same admitted episode YAML snapshot.

- Apply workspace YAML structure checks and a 1 MiB regular-file limit to the optional global CMS configuration (a symlinked config is followed to its target).

- Omit invalid or unreadable episode summaries from review prompts with a warning, keeping other available episode context.

- Validate the persisted episode summary before LLM candidate regeneration using the same workspace file and JSON rules as stub drafting.

- Check Auphonic production UUIDs after updates and starts, keeping the saved production available for recovery.

- Require matching Auphonic production UUIDs when resuming, polling or checking whether cleanup can delete a production.

- Stream the bounded UTF-8 transcript digest during the final chunk publication check, keeping source changes from replacing the current set.

- Keep dashboard chunk counts consistent with the published generation during a chunk swap.

- Keep the dashboard open when Close is requested during an active job, and stop admitting new jobs once shutdown is accepted. Close still finishes when the server has already stopped.

- Mark dashboard jobs failed when their workers exit without recording an outcome, allowing retry.

- Generate asset candidates from the exact summary JSON snapshot verified on resume, and regenerate when that snapshot is invalid.

- Bound draft resume verification of summary manifests and artifacts, and regenerate incomplete summaries when a file fails admission.

- Reject nonfinite numbers in review protocol JSON before resuming or publishing a checkpoint.

- Require a positive integer review iteration limit before running callbacks or resuming saved state.

- Check Auphonic downloads against their declared Content-Length before staging, preserving existing outputs on mismatch.

- Refuse nonregular review protocol state files before calling either agent.

- Validate curated tag Markdown in `podcast status` when no candidate selection is recorded.

- Count only regular workspace files as chunk, chunk-summary and candidate evidence in `podcast status`.

- Enforce the transcript token limit during chunk discovery and backup recovery without building a byte-offset index.

- Validate transcript chunk metadata against its manifest slot and canonical text path before cache reuse or backup recovery.

- Require the editor's missing-file diagnostic to confirm CMS upload diarization support and stop before uploading on ambiguous validation responses.

- Reject CMS episode detail, update and publish responses with a different episode ID, and direct users to Wagtail to reconcile uncertain writes.

- Require a bounded regular CMS recovery file and reject duplicate JSON members before using stored checkpoint data.

- Stop CMS draft updates and publishing if the episode detail no longer matches the fallback slug lookup.

- Bound expanded episode YAML node count and depth before loading the model, and reject cyclic aliases.

- Reject duplicate episode YAML mapping keys before applying workspace updates, reporting the location without printing the key.

- Reject surrogate code points in prompt inputs before rendering or computing provenance receipts, preserving receipt IDs for valid prompts.

- Refuse supplemental episode context above 65,536 characters or 200 combined list entries before building asset candidate or review prompts. `podcast draft` no longer silently keeps only the first 200 chapter lines; a longer chapters file now stops candidate generation (after summarization) with an error.

- Return committed transcript chunk metadata if old-backup cleanup fails and its warning handler raises an exception.

- Preserve the original transcript chunk publication error when restoring the previous generation fails, and report the restore failure and retained backup path.

- Repair missing text or HTML when retrying an identical immutable review candidate, and report conflicting companion files without changing them.

- Sync the selection directory after removing old formats during a format change or clear, and recover the previous selection if the sync fails.

- Use the public link or title for CMS example identity when the page ID is missing or is neither an integer nor a nonblank string.

- Reject blank saved chapter titles with an indexed configuration error before building CMS chapter text.

- Reject duplicate keys in the global YAML configuration before building an Auphonic payload.

- Report global Auphonic configuration read and UTF-8 decoding errors with the file path.

- Use the published chunk manifest for dashboard counts and flag incomplete fallback inventories.

- Return a validation error when dashboard note edits encounter malformed stored notes, preserving the episode file.

- Apply bounded JSON admission to CMS reads and report unreadable error bodies using the HTTP status.

- Report incomplete CMS audio inventories separately from a confirmed absent ID.

- Bound dashboard selection reads and report unreadable artifacts separately from missing selections.

- Reserve full dashboard job UUIDs so collisions cannot replace retained jobs or bypass conflict checks.

- Bound review candidate evidence reads to regular UTF-8 JSON files and per-file and per-asset byte limits.

- Refuse saved review candidates whose filenames disagree with their UUIDs before replay.

- Support maximum-length workspace filenames during atomic writes and rollback.

- Publish creator iteration records atomically so a failed replacement preserves the previous record.

- Report invalid CMS contributor roles as configuration errors before upload planning.
  An omitted role still defaults to `host`.

- Reject incomplete or conflicting few-shot text pairs with a JSONL line number.
  Legacy `user`/`assistant` pairs and identical dual pairs remain supported.

- Fill remaining few-shot slots in corpus order without re-sorting scores.

- Restore the caller's stderr after dashboard startup failures and shutdown, and keep old jobs'
  stderr out of progress capture after a restart.

- Replay retained dashboard progress when an SSE reconnect cursor is ahead of the current job.

- Report a CMS client error with worker-thread guidance when called from a running asyncio event loop.

- Reject ambiguous or invalid JSON in successful CMS mutation receipts before any follow-up work.

- Apply the pipeline's strict, bounded JSON decoder to the public candidate and review artifact parsers.
- Resolve nested candidate references within the complete drafter response schema.
- Bind prompt provenance references to the full exported receipt, including unused context.
  Existing references still resolve to their original files.
- Reject duplicate prompt template names when constructing the registry.
- Reject all line boundaries in curated tags and preserve the previous selection when
  the normalized tags cannot be read back exactly.
- Refuse commas within individual iTunes keywords when picking or exporting an existing
  selection to django-cast or Auphonic. CMS and audio tags can still contain commas.

- Retire obsolete transcription mode caches after canonical output, YAML and provenance commit.
  Cleanup failures warn and preserve the successful transcription result.

- Sync restored workspace file directories before retiring recovery backups. When rollback cannot
  confirm durability, report the affected files and retain their last-good backups. `podcast transcribe`
  prints the triggering error and every retained backup, including those of nested recovery scopes.

- Auphonic control responses enforce the 8 MiB limit on compressed input and decoded output independently.
- Auphonic control responses with duplicate JSON object members fail before the response is used.
- Auphonic output publication rolls back renames that took effect before an interrupt and retains
  recovery files when it cannot verify ownership.
- Cap the entire staged Auphonic output set at 4 GiB by default, configurable through
  `PODCAST_PIPELINE_DOWNLOAD_TOTAL_MAX_BYTES`. Exceeding the cap preserves the published set.

- Security: the dashboard and `podcast pick --web` require a random per-run session token. The browser receives
  `/?token=...` without a process argument (Python's macOS `osascript` controller, when selected, reads it on
  stdin; otherwise the UI tries a private `0600` launch file that forwards to it). If no browser opens, the UI
  keeps serving and asks you to open the printed URL. The server sets an `HttpOnly`,
  `SameSite=Strict` cookie and forwards to `/`. Requests without the cookie or an `X-Session-Token` header get
  `403`, in the picker for every HTTP method. Responses also send `Referrer-Policy: no-referrer`.

- Security: `AUPHONIC_BASE_URL` must be an `https://` URL with a host and valid port and without credentials,
  `?` or `#`;
  `produce` refuses other values before sending the Auphonic API key or password. An empty value uses the default.

- Security: the `podcast` CLI no longer prints local variables in crash reports, which exposed the Auphonic
  API key or password and the CMS API token; Auphonic credential reprs hide the secrets.

- Security: dashboard and picker responses forbid framing (`X-Frame-Options: DENY`,
  `Content-Security-Policy: frame-ancestors 'none'`) and content sniffing, so other sites cannot clickjack the UIs.

- Update development-only lock entries with known advisories: filelock 4.0.7 -> 4.2.11, virtualenv
  21.14.1 -> 21.15.8 and soupsieve 2.9 -> 4.1.1 (Python 3.11.0-3.11.4 still resolve soupsieve 2.10,
  which keeps some advisories); distlib 0.4.0 -> 0.4.4 and packaging 25.0 -> 26.3 move with them.

- Preserve RSS HTML entity syntax and mixed-XML leading text so quoted markup stays text;
  the shared CMS example normalizer retains entity syntax too.

- Honor declared RSS content, summary and publication tag priorities before document order.

- Retain each RSS mixed-content child tail exactly once during example extraction.

- Remove RSS HTML comments with linear search work, discarding unterminated comment suffixes.

- Tokenize CMS host-link HTML without changing attributes, comments or script/style contents;
  leave ambiguous self-closing anchor/script and other excluded nonvoid elements unchanged.

- Validate CMS chapter clocks (plain ASCII seconds or MM:SS/HH:MM:SS), increasing starts and the TimeField
  day range locally before HTTP.

- Preserve fractional CMS chapter starts at microsecond precision; refuse rounding collisions.

- Disambiguate canonically equivalent Unicode and case-folded Auphonic output names before
  staging, retaining spelling and order with distinct suffixes. Validate publication names
  before moving originals so filename aliases cannot overwrite rollback backups.

- Require complete, nonempty Auphonic downloads: HTTP 200 without Content-Range and with
  identity encoding. Refused partial or empty outputs preserve the previous output set.

- Return committed chunk metadata when old-backup retirement fails; warn with its retained path
  instead of reporting a failed publication or rolling back the accepted generation.
  Ingesting a new transcript retires such stale backups together with the canonical set, so they
  are never mistaken for an interrupted swap of the new source.

- Report chunk recovery, chunking-limit and source-changed-during-staging refusals from `podcast draft`
  as `Error: ...` with exit code 1 instead of a traceback.

- Recover a unique validated retained chunk generation after process death between directory renames,
  before new staging; refuse ambiguous or damaged backups and preserve all recovery evidence.

- Serialize chunk publication, rollback, discovery and transcript invalidation on the stable workspace
  lock; stage outside it and revalidate source before swapping complete generations.

- Bind draft cache reuse to all requested chunker settings and regenerate incompatible summaries
  before candidate generation; unchanged completed generations remain reusable.

- Bound chunk source bytes, tokens, chunk count and aggregate overlap output before retention or writes;
  apply compatible limits to cache discovery and preserve completed chunks on refusal.

- Require exact integer chunker settings before processing; reject booleans, floats and nonfinite values.

- Reject malformed local dashboard/picker Host ports before body reads: require one to five ASCII
  decimal digits in 1..65535, with the existing 403 response instead of parser exceptions.

- Move dashboard storage operations, job admission and SSE snapshots with their context locks into
  the worker pool so slow storage or lock contention cannot block the event loop or shutdown endpoint.

- Bound complete dashboard request-body acquisition to ten seconds; stop on timeout or disconnect
  before starting work or changing workspace state.

- Reject dashboard JSON with duplicate members at any depth or nonfinite numbers before endpoint dispatch.

- Keep control JSON admission linear for unterminated or escape-heavy strings so adversarial agent
  output cannot stall summary or result parsing. Transcriber stdout keeps replacement decoding; only
  agent protocol stdout must be exact UTF-8. Agent and transcription supervision needs `os.waitid`
  (Python 3.13+ on macOS); older interpreters are refused before launch with an explicit message.
  Successful transcription commands retire their process group like agent calls, and a transcription
  timeout reports uncertain cleanup with the same retry guidance.

- Require strict unambiguous summary JSON evidence for deterministic drafts. Limit candidate variants
  to integers from 1 to 10 at CLI and generator admission before rendering or storage.

- Bound deterministic draft and fake-demo input reads to coherent regular UTF-8 files, enforce chapter
  byte/line limits before generation, and contain episode-controlled references within the workspace.

- Admit prompt files through coherent bounded regular UTF-8 reads and cap complete runner input at 1 MiB
  before launch. Keep raw agent stderr, decoder details and launch errors out of default diagnostics.

- Require one unambiguous agent JSON object (or one complete json fence), reject duplicate members and
  nonfinite/invalid scalars, and admit structural work before decoding or writing artifacts.

- Bound agent cleanup to a one-second reap allowance, retain primary failures with safe cleanup uncertainty,
  and reject malformed UTF-8 protocol output instead of replacing its bytes. Recheck unreaped child
  authority before signaling; late feeder errors cannot race a successful result.

- Agent calls require complete UTF-8 stdin delivery and retire the owned process group before reaping the leader, including successful calls.

- Recheck the terminal picker's displayed candidate bytes and file generation under the update lock.
  Preserve the prior selection on change and print each commit receipt immediately, with saved/total
  progress on cancellation or later failure.

- Check canonical selected text against candidate state or custom provenance before declaring it ready.
  Escape terminal controls and bound status lines and CLI candidate previews without changing stored text.

- Validate status protocol directory identity and complete review-engine evidence before reporting
  convergence; refuse duplicate JSON members and duplicate, coerced or contradictory review histories.

- Bound read-only status inspection to regular UTF-8 JSON, 8 MiB per file, 32 MiB total and
  10,000 visited entries; report invalid evidence or incomplete inspection without a ready checklist.
  Refused reads count their file size, not the whole per-file allowance; invalid candidate files are named.

- Bind regeneration chapter reads to opened workspace/file authority with coherent UTF-8 byte/line
  limits; refuse swaps, special files and excessive chapter input before starting the agent.
- Cap chunk source and complete chunk/reduction prompts at 256 KiB of UTF-8. Admit reduction JSON
  incrementally and refuse excessive context without truncation or publication for that call.

- Admit few-shot corpora through a bounded nonblocking regular-file read with generation checks.
  Refuse duplicate JSON members, nonstandard/nonfinite numbers and excessive nesting/integers with
  content-free line diagnostics before tag generation starts.

- Bind RSS example IDs to canonical credential-free feed sources; regenerate old corpora to avoid mixed IDs.
  Atomically publish validated chunk summary JSON so pre-publication failures preserve the old cache.

- Bound RSS XML elements, depth and text during incremental item extraction; refuse DTDs and preserve
  prior exports on admission failure. Remove source credentials, query and fragment from RSS corpora and CLI output.

- Bound optional refinement summary reads to coherent regular UTF-8 files of at most 1 MiB; omit unusable
  context with a safe diagnostic. Refuse complete refinement prompts over 256 KiB before starting the agent,
  preserving existing candidates and selections; the pick UI reports this refusal as an input error (400).
- Own generated candidate IDs, observation dates and drafter provenance in the application. Validate generated
  titles, subtitles and slugs before publishing a response; store short copy in its natural plain-text format.
- Refuse stored candidates and reviews whose embedded identity differs from the requested path, preserving
  their bytes for repair. Restore candidate artifacts, affected selections and state together after handled
  dashboard deletion failures.
