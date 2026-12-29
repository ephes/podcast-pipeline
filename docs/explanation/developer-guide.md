# Developer guide

This guide orients contributors to the podcast pipeline architecture, how to extend providers,
and how to run the quality gates.

## Core architecture

The project is split into small modules that map to pipeline stages:

- `src/podcast_pipeline/entrypoints/`: CLI commands (`podcast ...`) that call the pipeline runners.
- `src/podcast_pipeline/pick_core.py`: picking rules shared by the terminal picker, `pick --web` and the dashboard:
  resolving candidates, tag limits, custom text, publishing a selection.
- `src/podcast_pipeline/dashboard_context.py`, `entrypoints/dashboard_web.py` and `entrypoints/dashboard_jobs.py`:
  dashboard state, HTTP API and background jobs. A new job needs a `run_*_job` function and a route.
- `src/podcast_pipeline/static/`: the pages of the dashboard (`dashboard.html`) and of `pick --web` (`pick.html`).
- `src/podcast_pipeline/workspace_store.py`: workspace layout and read/write helpers for `episode.yaml`,
  `state.json`, `copy/`, `transcript/`, and `summaries/`.
- `src/podcast_pipeline/domain/`: Pydantic models for `episode.yaml`, candidates, reviews, and workspace state.
- `src/podcast_pipeline/transcript_chunker.py`: chunk transcript text into overlapping segments.
- `src/podcast_pipeline/summarization_llm.py`: LLM-backed chunk and episode summaries.
- `src/podcast_pipeline/asset_candidates_llm.py`: LLM-backed generation of episode copy candidates.
- `src/podcast_pipeline/draft_checkpoint.py`: finished summaries and asset sets of an interrupted draft or summary.
- `src/podcast_pipeline/summary_artifacts.py`: writes the episode summary files with their completion receipt and
  verifies them, for both summarizers.
- `src/podcast_pipeline/summarization_stub.py` and `asset_candidates_stub.py`: deterministic dry-run implementations.
- `src/podcast_pipeline/drafter_runner.py`: one-shot local CLI runner used by the text pipeline.
- `src/podcast_pipeline/cms_recovery.py`: reads and writes `cms/draft.json`, the remote IDs that let a second
  `podcast cms-draft` update the draft, and the revisions that show edits made on the site.
- `src/podcast_pipeline/cms_compare.py`: compares what the site has with what the workspace sent.
- `src/podcast_pipeline/cms_transcript.py`: reads a finished transcript and checks its times against the audio.
- `src/podcast_pipeline/episode_inputs.py`: chapter limits and the episode context (summary, chapters, transcript
  excerpt, hosts) for review prompts.
- `src/podcast_pipeline/control_json.py`: strict JSON decoding. New readers use `decode_strict_json`, or
  `load_control_json` when size, depth and token limits apply too.
- `src/podcast_pipeline/review_loop_engine.py`: core creator/reviewer loop, produces protocol JSON.
- `src/podcast_pipeline/review_loop_orchestrator.py`: wiring around the loop, writes workspace artifacts.
- `src/podcast_pipeline/agent_runners.py`: CLI agent runners and prompt rendering. `fake_agent_runners.py` replays
  scripted replies for the demo loop and tests.
- `src/podcast_pipeline/cli_process.py`: runs one agent or transcriber process with bounded pipes, a deadline and
  cleanup of its process group (SIGTERM first when it is stopped early, then SIGKILL).
- `src/podcast_pipeline/copy_text.py`: reads titles, summaries and other short values from selected copy and decides
  what counts as a Markdown heading.

Typical production data flow:

1. `podcast transcribe` imports a transcript produced by the configured transcription command.
2. `podcast draft` chunks the transcript, creates LLM-backed summaries, and generates candidates.
3. `podcast pick` or `podcast dashboard` selects candidates for export and downstream use.
4. `podcast review` optionally runs the creator/reviewer loop for an asset.
5. `podcast produce` submits the selected copy and the per-speaker stems to Auphonic as a multitrack production.

For schema details, see:

- `../reference/episode-yaml.md`
- `../reference/review-protocol-schemas.md`

## Adding providers (creator/reviewer CLIs)

Creator and reviewer "providers" are CLI commands that accept a prompt on stdin and return JSON.
The JSON shapes are defined in `../reference/review-protocol-schemas.md`.

To add or swap a provider without code changes:

1. Install or expose the CLI.
2. Add the config in `~/.config/podcast-pipeline/config.yaml` or in a workspace `episode.yaml`:

```yaml
agents:
  creator:
    command: my-creator-cli
    args:
      - --format
      - json
  reviewer:
    command: my-reviewer-cli
    args:
      - --format
      - json
```

If a provider needs custom parsing or different prompt wiring:

- Add a new runner class in `src/podcast_pipeline/agent_runners.py`.
- Update `build_local_cli_runners` to select it (e.g., based on `AgentCliConfig.kind` or `command`).
- Extend `_DEFAULT_HINTS` in `src/podcast_pipeline/agent_cli_config.py` so `podcast status` can show install hints.

## Quality gates

Run these before declaring work done:

```bash
just lint
just typecheck
just test
```

If `just` is not available yet:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
uv run pytest
```

Tests have to pass on a busy machine, too. Check an order of events, not a duration: hold the slow part with an event and
release it after the check. Use the helpers in `tests/session_support.py`: `IdleClock` for idle timeouts, `time_out_once`
for a CLI deadline, and `HANG_GUARD_SECONDS` for waits that only end a hanging test. Measure "renders quickly" with
`time.thread_time()`. The `browser` fixture starts Chromium once per test module and gives every page its own context.
