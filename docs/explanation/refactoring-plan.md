# Refactoring plan (December 2026)

The goal is code that is easier to understand, change and test. Behaviour, CLI commands, file
formats and existing workspaces stay compatible. Each step is usable on its own, so the work can
stop after any of them.

## What the code looked like

About 24,000 lines without tests. Most modules have one clear job. The trouble is rules that live
in two places, and shared rules that live in a module about something else:

- **Two web pickers, one rule set.** `pick --web` and the dashboard each resolved a requested
  candidate, rendered tag selections, checked custom text and read the published selection.
  `dashboard_web.py` changes together with `dashboard_context.py` more than any other pair of files.
- **Seven dashboard jobs, seven copies** of progress capture, completion and failure handling.
- **Generic code in specific modules.** Strict JSON hooks lived in the review engine, so the
  workspace store and the Auphonic client depended on it. The summary completion receipt lived in the
  stub summarizer, process supervision in the agent runners and a metadata limit in the dashboard,
  which closed an import cycle.
- **Several readers for the same workspace input** (`inputs.chapters`, `hosts`).
- **Commands importing private parts of other commands**, for example `status` and `cms-draft`.

## Steps, most important first

1. **Web pickers and dashboard jobs.** One implementation of the picking rules in `pick_core`, one job
   lifecycle in `dashboard_jobs`, the picker page as an HTML file like the dashboard's.
2. **Shared foundations.** Strict JSON hooks in `control_json`, process supervision in `cli_process`,
   summary artifacts and their receipt in `summary_artifacts`, chapter and context input in
   `episode_inputs`. This removes the import cycle.
3. **Review loop.** The orchestrator uses the picking rules instead of its own copies; the unreachable
   decision merge goes away.
4. **CMS and Auphonic.** The CMS recovery state and the single-run locks become library code, so
   commands stop importing each other. Downloading and publishing outputs leaves the API client module.
5. **Dead code** without a caller in the package, where no documented interface is involved.

Errors found on the way are fixed in separate commits with their own test.

## Deliberately left alone

- **HTTP clients** (CMS, CMS examples, RSS, Auphonic). They look alike, but redirects, compression,
  byte limits and deadlines differ on purpose. A shared client would need a switch for each of them.
- **Chapter rules** for Auphonic and the CMS, and the two episode summary readers (with and without
  the completion receipt). The differences are documented.
- **Configuration loaders.** Duplicate keys are refused for Auphonic and the CMS but accepted for agents
  and tags. One loader would reject configurations that work today.
- **Saved candidate readers** of the picker and the review loop: the review is stricter by design.
- **`markdown_html`**, `transcribe`, `ingest` and `init`: long in places, but each has one job.
- The dashboard timeout, the "Generate Candidates Only" button and a review replacing custom text.
  These are open product decisions.
