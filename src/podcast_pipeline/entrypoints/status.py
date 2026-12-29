from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import typer

from podcast_pipeline.agent_cli_config import collect_agent_cli_issues
from podcast_pipeline.auphonic_outputs import has_complete_receipt
from podcast_pipeline.cms_api import CmsApiError
from podcast_pipeline.cms_draft import CmsConfig, load_cms_config
from podcast_pipeline.cms_recovery import CMS_RECOVERY_MAX_BYTES, parse_cms_draft_state
from podcast_pipeline.control_json import json_depth_allowed, load_control_json, unique_json_members
from podcast_pipeline.domain.episode_yaml import EpisodeYaml, try_load_episode_yaml
from podcast_pipeline.domain.models import (
    AssetKind,
    EpisodeWorkspace,
    IssueSeverity,
    ReviewIssue,
    TextFormat,
)
from podcast_pipeline.draft_checkpoint import first_candidates_path, has_interrupted_draft
from podcast_pipeline.file_inputs import FileByteLimitExceeded, read_workspace_bytes
from podcast_pipeline.pick_core import (
    custom_selection_format,
    has_conflicting_selection_format,
    has_manual_selection_provenance,
    selected_content_agrees,
)
from podcast_pipeline.review_loop_engine import LoopOutcome, parse_loop_protocol_state
from podcast_pipeline.review_loop_engine import LoopProtocolState as _ProtocolState
from podcast_pipeline.summary_artifacts import load_complete_episode_summary
from podcast_pipeline.summary_inputs import is_summary_outdated
from podcast_pipeline.tag_assets import TAG_ASSET_IDS
from podcast_pipeline.terminal_text import terminal_text
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout, WorkspaceStoreError, parse_yaml_mapping

MAX_STATUS_FILE_BYTES = 8 * 1024 * 1024
MAX_STATUS_TOTAL_BYTES = 32 * 1024 * 1024
MAX_STATUS_ENTRIES = 10_000
_OUTDATED_SUMMARY = "outdated (from an earlier transcript)"


class _IncompleteInspection(Exception):
    pass


@dataclass
class _Inspection:
    layout: EpisodeWorkspaceLayout
    entries: int = 0
    bytes_read: int = 0

    def paths(self, directory: Path, pattern: str = "*", *, regular_only: bool = False) -> Iterator[Path]:
        # Inventory counts (regular_only) admit only real directories down to regular files.
        # Other scans still follow redirected directories so that their evidence is refused loudly when read.
        if regular_only:
            if not self._is_real_directory(directory):
                return
        elif not directory.exists():
            return
        with os.scandir(directory) as entries:
            for entry in entries:
                self.entries += 1
                if self.entries > MAX_STATUS_ENTRIES:
                    raise _IncompleteInspection("directory entry limit exceeded")
                if fnmatchcase(entry.name, pattern) and (not regular_only or entry.is_file(follow_symlinks=False)):
                    yield directory / entry.name

    def _is_real_directory(self, directory: Path) -> bool:
        parent = self.layout.root
        for part in directory.relative_to(parent).parts:
            parent /= part
            try:
                if not stat.S_ISDIR(parent.lstat().st_mode):
                    return False
            except FileNotFoundError:
                return False
        return True

    def read_text(self, path: Path, *, max_bytes: int | None = None) -> str:
        return self.read_bytes(path, max_bytes=max_bytes).decode("utf-8")

    def read_bytes(self, path: Path, *, max_bytes: int | None = None) -> bytes:
        remaining = MAX_STATUS_TOTAL_BYTES - self.bytes_read
        size = path.lstat().st_size
        if max_bytes is not None and size > max_bytes:
            # Refused unread by its own cap, so it neither uses nor exhausts the shared budget.
            raise ValueError(f"{path.name} exceeds its {max_bytes}-byte limit")
        if size > remaining:
            raise _IncompleteInspection("cumulative byte limit exceeded")
        limit = min(MAX_STATUS_FILE_BYTES, remaining)
        if max_bytes is not None:
            limit = min(limit, max_bytes)
        try:
            data = read_workspace_bytes(self.layout.root, path.relative_to(self.layout.root), max_bytes=limit)
        except (OSError, ValueError) as exc:
            # Charge the observed size of a refused file, not the whole per-file allowance (best effort under races).
            try:
                size = max(size, path.lstat().st_size)
            except OSError:
                pass
            self.bytes_read += min(size, limit)
            if isinstance(exc, FileByteLimitExceeded) and remaining == limit:
                raise _IncompleteInspection("cumulative byte limit exceeded") from exc
            raise
        self.bytes_read += len(data)
        return data

    def summary_bytes(self, path: Path, *, max_bytes: int) -> bytes:
        try:
            return self.read_bytes(path, max_bytes=max_bytes)
        except FileByteLimitExceeded as exc:
            if MAX_STATUS_FILE_BYTES < max_bytes:
                raise _IncompleteInspection("per-file byte limit exceeded") from exc
            raise

    def summary_digest(self, path: Path, *, max_bytes: int) -> str:
        return hashlib.sha256(self.summary_bytes(path, max_bytes=max_bytes)).hexdigest()

    def read_json(self, path: Path, *, control_limit: int | None = None) -> Any:
        text = self.read_text(path, max_bytes=control_limit)
        raw = (
            load_control_json(text)
            if control_limit is not None
            else json.loads(text, object_pairs_hook=unique_json_members)
        )
        if not json_depth_allowed(raw):
            raise ValueError("JSON nesting limit exceeded")
        return raw


@dataclass(frozen=True)
class _AssetStatus:
    asset_id: str
    iteration: int | None
    max_iterations: int
    verdict: str | None
    outcome: str
    decision_reason: str | None
    blocking_issues: tuple[ReviewIssue, ...]
    outstanding_issues: tuple[ReviewIssue, ...]


def run_status(*, workspace: Path) -> None:
    issues = collect_agent_cli_issues(workspace=workspace)
    for issue in issues:
        for line in issue.splitlines():
            typer.echo(terminal_text(line), err=True)

    layout = EpisodeWorkspaceLayout(root=workspace)
    try:
        _inspect_status(layout)
    except (_IncompleteInspection, OSError):
        typer.echo("Status inspection incomplete: workspace entry/byte limit or directory read failure.", err=True)
        raise typer.Exit(1) from None


def _inspect_status(layout: EpisodeWorkspaceLayout) -> None:
    inspection = _Inspection(layout)
    workspace = layout.root
    protocol_states = _find_protocol_states(layout, inspection)

    statuses: list[_AssetStatus] = []
    if not protocol_states:
        lines = [
            f"Workspace: {workspace.resolve()}",
            f"No protocol state files found under {layout.copy_protocol_dir}",
        ]
    else:
        statuses = [_build_status(state) for state in protocol_states]
        statuses.sort(key=lambda status: status.asset_id)
        lines = [f"Workspace: {workspace.resolve()}"]
        for status in statuses:
            lines.extend(_render_status(status))

    checklist_lines, next_steps = _build_checklist(
        layout=layout, statuses=statuses, protocol_states=protocol_states, inspection=inspection
    )
    if checklist_lines:
        lines.append("Checklist:")
        lines.extend(checklist_lines)
    if next_steps:
        lines.append("Next steps:")
        lines.extend(next_steps)
    typer.echo("\n".join(terminal_text(line) for line in lines))


def _find_protocol_states(layout: EpisodeWorkspaceLayout, inspection: _Inspection) -> list[_ProtocolState]:
    protocol_root = layout.copy_protocol_dir
    if not protocol_root.exists():
        return []
    states: list[_ProtocolState] = []
    for directory in inspection.paths(protocol_root):
        if directory.is_dir():
            for path in inspection.paths(directory, "state.json"):
                state = _load_protocol_state(path, inspection)
                if state.asset_id != directory.name or state.asset_id not in _required_asset_ids():
                    raise typer.BadParameter("Invalid protocol directory/asset identity")
                if any(previous.asset_id == state.asset_id for previous in states):
                    raise typer.BadParameter("Invalid duplicate protocol asset evidence")
                states.append(state)
    return states


def _build_checklist(
    *,
    layout: EpisodeWorkspaceLayout,
    statuses: list[_AssetStatus],
    protocol_states: list[_ProtocolState],
    inspection: _Inspection,
) -> tuple[list[str], list[str]]:
    checklist: list[str] = []
    next_steps: list[str] = []

    workspace_state, state_error = _load_workspace_state(layout, inspection)
    state_status = "ok" if state_error is None and layout.state_json.exists() else "missing"
    if state_error is not None:
        state_status = "invalid"
    episode, episode_status, episode_steps = _load_episode_yaml(inspection)
    next_steps.extend(episode_steps)
    checklist.extend(
        [
            _format_check("episode.yaml", episode_status),
            _format_check("state.json", state_status),
        ],
    )

    # Generating commands follow redirected directories that status refuses, so repairing them comes first.
    redirects = _redirected_components(layout)
    transcript_path = layout.transcript_dir / "transcript.txt"
    transcript_ok = layout.transcript_dir not in redirects and transcript_path.exists()
    if layout.transcript_dir in redirects:
        transcript_status = _redirect_status(layout, redirects[layout.transcript_dir])
    else:
        transcript_status = "ok" if transcript_ok else "missing"
    checklist.append(_format_check("transcript/transcript.txt", transcript_status))

    checklist.extend(_chunk_checks(layout, inspection))

    summary_status = _episode_summary_check(layout, inspection, redirects)
    checklist.append(_format_check("summaries/episode", summary_status))
    # Only a draft replaces the texts, so without a current summary they belong to the earlier transcript, too.
    outdated = summary_status == _OUTDATED_SUMMARY

    required_assets = _required_asset_ids()
    candidate_assets = _candidate_assets(layout, inspection)
    missing_candidates = sorted(asset for asset in required_assets if asset not in candidate_assets)
    candidates_line = _format_asset_check("copy/candidates", missing_candidates)
    if outdated and candidate_assets:
        candidates_line += " (from an earlier transcript)"
    checklist.append(candidates_line)

    selected_assets = _selected_assets(layout, inspection, workspace_state)
    missing_selections = sorted(asset for asset in required_assets if asset not in selected_assets)
    blocked_selections = sorted(asset for asset in missing_selections if asset in missing_candidates)
    pending_selections = sorted(asset for asset in missing_selections if asset not in missing_candidates)
    checklist.append(
        _format_selection_check(
            missing=missing_selections,
            pending=pending_selections,
            blocked=blocked_selections,
            state=workspace_state,
            state_error=state_error,
        ),
    )

    workspace_arg = shlex.quote(str(layout.root))
    review_lines, review_steps = _review_checks(
        required_assets=required_assets,
        protocol_states=protocol_states,
        statuses=statuses,
        pending_selections=pending_selections,
        workspace_arg=workspace_arg,
    )
    checklist.extend(review_lines)

    if state_error is not None:
        next_steps.append("Fix invalid state.json before updating selections.")

    resume_options = _resume_options(inspection)
    if redirects:
        labels = ", ".join(sorted({f"`{_workspace_label(layout, path)}`" for path in redirects.values()}))
        next_steps.append(
            f"Replace {labels} with regular directories inside the workspace (restore the transcript if needed),"
            f" then run `podcast status --workspace {workspace_arg}` again."
        )
    else:
        next_steps.extend(
            _drafting_steps(
                transcript_ok=transcript_ok,
                summary_status=summary_status,
                missing_candidates=missing_candidates,
                workspace_arg=workspace_arg,
                resume_options=resume_options,
            )
        )
    # Until the draft has finished, all candidates on disk are from before it, maybe from an earlier transcript.
    if not outdated and resume_options is None:
        next_steps.extend(review_steps)
        if pending_selections:
            next_steps.append(f"Run `podcast pick --workspace {workspace_arg}` to select final copy.")

    production, produce_step = _production_status(workspace_state, state_error, workspace_arg)
    checklist.append(_format_check("Auphonic", production))
    if produce_step:
        next_steps.append(produce_step)

    cms_line, cms_step = _cms_status(inspection, episode, workspace_arg)
    checklist.append(_format_check("cms/draft.json", cms_line))
    next_steps.append(cms_step)
    return _dedupe_lines(checklist), _dedupe_lines(next_steps)


def _resume_options(inspection: _Inspection) -> str | None:
    """The options that continue an interrupted draft with its candidate count; None without such a draft."""
    workspace = inspection.layout.root
    if not has_interrupted_draft(workspace):
        return None
    try:
        saved = inspection.read_json(first_candidates_path(workspace))
        return f"--candidates {len(saved['candidates'])} --resume"
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return "--resume"


def _drafting_steps(
    *,
    transcript_ok: bool,
    summary_status: str,
    missing_candidates: list[str],
    workspace_arg: str,
    resume_options: str | None,
) -> list[str]:
    steps: list[str] = []
    if not transcript_ok:
        steps.append(f"Run `podcast transcribe --workspace {workspace_arg}` to generate the transcript.")
    draft = f"podcast draft --workspace {workspace_arg}"
    outdated = summary_status == _OUTDATED_SUMMARY
    check = (
        f" Your selected texts stay; check them afterwards with `podcast pick --workspace {workspace_arg}`."
        if outdated
        else ""
    )
    if resume_options is not None:
        count = "" if "--candidates" in resume_options else " (add `--candidates` if you had set it)"
        steps.append(
            f"Run `{draft} {resume_options}`{count} to continue the unfinished draft with its finished parts, "
            "unless it is still running. "
            f"To start over and generate all parts again, leave out `--resume`.{check}"
        )
    elif outdated:
        steps.append(f"Run `{draft}` to renew summary and candidates from the current transcript.{check}")
    elif missing_candidates and summary_status in ("ok", "missing"):
        steps.append(f"Run `podcast draft --workspace {workspace_arg}` to generate copy candidates.")
    elif summary_status != "ok":
        steps.append(f"Run `podcast draft --workspace {workspace_arg}` to regenerate the episode summary.")
    return steps


def _production_status(
    state: EpisodeWorkspace | None, state_error: str | None, workspace_arg: str
) -> tuple[str, str | None]:
    uuid = state.auphonic_production_uuid if state else None
    record = next((r for r in state.auphonic_productions if r.uuid == uuid), None) if state else None
    downloaded = record.outputs_downloaded_at if record else None
    last_state = record.last_known_state if record else None
    if state_error:
        production = "unknown (state.json invalid)"
    elif uuid:
        production = (
            f"uuid={uuid}, last_known_state={last_state or 'unknown'}, "
            f"outputs_downloaded_at={downloaded.isoformat() if downloaded else 'unknown'}"
        )
    else:
        production = "no production recorded"
    if state_error or (downloaded and record and has_complete_receipt(record)):
        return production, None
    if downloaded:
        production += ", incomplete SHA-256 receipt"
        if last_state != "missing":
            return production, (
                f"Before automatic CMS audio selection or cleanup, save local edits and run "
                f"`podcast produce --workspace {workspace_arg}` to refresh the receipt."
            )
    if uuid and last_state == "missing":
        # Plain `podcast produce` fails again on a deleted production; a restart is a new paid production.
        return production, (
            f"Auphonic production {uuid} no longer exists. Only if a new paid production is intended, "
            f"run `podcast produce --restart --workspace {workspace_arg}`."
        )
    return production, f"After selecting copy, run `podcast produce --workspace {workspace_arg}` for Auphonic outputs."


def _cms_status(inspection: _Inspection, episode: EpisodeYaml | None, workspace_arg: str) -> tuple[str, str]:
    draft_step = f"Run `podcast cms-draft --workspace {workspace_arg}` after preparing the audio and copy."
    try:
        data = inspection.read_json(inspection.layout.cms_draft_json, control_limit=CMS_RECOVERY_MAX_BYTES)
        draft = parse_cms_draft_state(data)
    except _IncompleteInspection:
        raise
    except FileNotFoundError:
        return "missing", draft_step
    except (OSError, ValueError, RecursionError, CmsApiError):
        return "invalid", "Check cms/draft.json before continuing the CMS workflow."

    fields = (
        f"episode_id={draft.episode_id or 'none'}, audio_attached={str(draft.audio_attached).lower()}, "
        f"transcript_pending={str(draft.transcript_pending).lower()}"
    )
    config = _configured_cms(episode)
    # cms-draft and cms-publish ignore ids recorded for another site and refuse another podcast's
    # checkpoint, so only a checkpoint for the configured target can justify the publish hint.
    if config is None or draft.base_url != config.base_url:
        return f"{fields}, configured site: no", draft_step
    stored_ids = draft.episode_id is not None or draft.audio_id is not None
    if stored_ids and config.parent_id is not None and draft.parent_id not in (None, config.parent_id):
        return f"{fields}, configured podcast: no", (
            "cms/draft.json belongs to another podcast: restore its cms.parent_id, or check the old episode "
            "and Audio in Wagtail and move cms/draft.json to a backup before "
            f"`podcast cms-draft --workspace {workspace_arg}`."
        )
    if draft.episode_id and draft.audio_attached and not draft.transcript_pending:
        publish_step = f"After checking the draft in Wagtail, use `podcast cms-publish --workspace {workspace_arg}`"
        if config.parent_id is not None and draft.parent_id == config.parent_id:
            return fields, f"{publish_step}."
        return f"{fields}, configured podcast: unverified", (
            f"{publish_step}; it confirms the configured podcast before publishing."
        )
    return fields, draft_step


def _configured_cms(episode: EpisodeYaml | None) -> CmsConfig | None:
    """The locally configured CMS target, or None when it cannot be determined (no network)."""
    if episode is None:
        return None
    try:
        return load_cms_config(episode.to_mapping(exclude_unset=True))
    except (OSError, ValueError, RecursionError, WorkspaceStoreError):
        return None


def _load_episode_yaml(inspection: _Inspection) -> tuple[EpisodeYaml | None, str, list[str]]:
    """Read episode.yaml through the inspection budget; return it with its status and next steps."""
    path = inspection.layout.episode_yaml
    if not os.path.lexists(path):
        return None, "missing", []
    try:
        result = try_load_episode_yaml(parse_yaml_mapping(inspection.read_text(path), path))
    except WorkspaceStoreError as exc:
        error = str(exc)
    except (OSError, ValueError, RecursionError) as exc:
        error = f"expected a regular UTF-8 file of at most 8 MiB ({exc})"
    else:
        if result.value is not None:
            return result.value, "ok", []
        error = result.error or "unknown error"
    return None, "invalid", [f"Fix episode.yaml: {' '.join(error.split())}"]


def _load_workspace_state(
    layout: EpisodeWorkspaceLayout,
    inspection: _Inspection,
) -> tuple[EpisodeWorkspace | None, str | None]:
    if not layout.state_json.exists():
        return None, None
    try:
        return EpisodeWorkspace.model_validate(inspection.read_json(layout.state_json)), None
    except _IncompleteInspection:
        raise
    except (OSError, ValueError, RecursionError):
        return None, "Invalid state.json: expected bounded regular UTF-8 workspace JSON"


def _required_asset_ids() -> tuple[str, ...]:
    return tuple(kind.value for kind in AssetKind)


def _glob_count(path: Path, pattern: str, inspection: _Inspection) -> int:
    return sum(1 for _ in inspection.paths(path, pattern, regular_only=True))


# Wrap chunk ID lists well below the 1,000-character output cap (a single range is at most ~60 characters).
_CHUNK_LINE_LIMIT = 200


def _chunk_ids(directory: Path, suffix: str, inspection: _Inspection) -> set[int]:
    ids: set[int] = set()
    for path in inspection.paths(directory, f"chunk_*{suffix}", regular_only=True):
        digits = path.name.removeprefix("chunk_").removesuffix(suffix)
        if digits.isascii() and digits.isdecimal():
            chunk_id = int(digits)
            if chunk_id > 0 and digits == f"{chunk_id:04d}":
                ids.add(chunk_id)
    return ids


def _redirected_components(layout: EpisodeWorkspaceLayout) -> dict[Path, Path]:
    """Map each generated directory to its first existing component that is not a real directory, root-first."""
    redirects: dict[Path, Path] = {}
    generated = (
        layout.transcript_dir,
        layout.transcript_chunks_dir,
        layout.chunk_summaries_dir,
        layout.episode_summary_dir,
    )
    for directory in generated:
        current = layout.root
        for part in directory.relative_to(layout.root).parts:
            current /= part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(mode):
                redirects[directory] = current
                break
    return redirects


def _workspace_label(layout: EpisodeWorkspaceLayout, path: Path) -> str:
    return path.relative_to(layout.root).as_posix()


def _redirect_status(layout: EpisodeWorkspaceLayout, component: Path) -> str:
    return f"inconsistent ({_workspace_label(layout, component)} is not a regular workspace directory)"


def _episode_summary_check(
    layout: EpisodeWorkspaceLayout, inspection: _Inspection, redirects: dict[Path, Path]
) -> str:
    """Verify the summary like `podcast draft` does, without probing below a redirected directory."""
    for directory in (layout.episode_summary_dir, layout.transcript_chunks_dir):
        if directory in redirects:
            return _redirect_status(layout, redirects[directory])
    summary = load_complete_episode_summary(
        layout, read_bytes=inspection.summary_bytes, digest_file=inspection.summary_digest
    )
    if summary is None and not any(
        os.path.lexists(path)
        for path in (
            layout.episode_summary_dir / "complete.json",
            layout.episode_summary_json_path(),
            layout.episode_summary_markdown_path(),
            layout.episode_summary_html_path(),
        )
    ):
        return "missing"
    if is_summary_outdated(layout, read_bytes=inspection.summary_bytes):
        return _OUTDATED_SUMMARY
    return "ok" if summary is not None else "inconsistent (completion receipt missing or artifacts do not match)"


def _chunk_checks(layout: EpisodeWorkspaceLayout, inspection: _Inspection) -> list[str]:
    texts = _chunk_ids(layout.transcript_chunks_dir, ".txt", inspection)
    metadata = _chunk_ids(layout.transcript_chunks_dir, ".json", inspection)
    summaries = _chunk_ids(layout.chunk_summaries_dir, ".summary.json", inspection)
    pairs = texts & metadata
    lines = [
        _format_count_check("transcript/chunks/*.txt", len(texts)),
        _format_count_check("transcript/chunks/*.json", len(metadata)),
        _format_check("summaries/chunks/*.summary.json", f"{len(summaries)} file(s)"),
    ]
    for label, ids in (
        ("Missing chunk text", metadata - texts),
        ("Missing chunk metadata", texts - metadata),
        ("Orphan chunk summaries", summaries - pairs),
        ("Ready for summary", pairs - summaries),
    ):
        if ids:
            lines.extend(_format_chunk_ids(label, ids))
    return lines


def _format_chunk_ids(label: str, ids: set[int]) -> list[str]:
    """Render consecutive IDs as ranges, wrapped so no line reaches the output length cap."""
    ranges: list[str] = []
    ordered = sorted(ids)
    start = previous = ordered[0]
    for chunk_id in [*ordered[1:], None]:
        if chunk_id is not None and chunk_id == previous + 1:
            previous = chunk_id
            continue
        ranges.append(f"chunk_{start:04d}" if start == previous else f"chunk_{start:04d}-chunk_{previous:04d}")
        if chunk_id is not None:
            start = previous = chunk_id
    lines = [_format_check(label, ranges[0])]
    for item in ranges[1:]:
        if len(lines[-1]) + len(item) + 2 > _CHUNK_LINE_LIMIT:
            lines[-1] += ","
            lines.append(f"    {item}")
        else:
            lines[-1] += f", {item}"
    return lines


def _candidate_assets(layout: EpisodeWorkspaceLayout, inspection: _Inspection) -> set[str]:
    root = layout.copy_candidates_dir
    if not root.exists():
        return set()
    assets: set[str] = set()
    for asset_dir in inspection.paths(root):
        if not asset_dir.is_dir():
            continue
        if _glob_count(asset_dir, "candidate_*.json", inspection) > 0:
            assets.add(asset_dir.name)
    return assets


def _selected_assets(
    layout: EpisodeWorkspaceLayout, inspection: _Inspection, state: EpisodeWorkspace | None
) -> set[str]:
    # Admit every entry, including irrelevant files, before declaring readiness.
    list(inspection.paths(layout.copy_selected_dir))
    if state is None:
        return set()
    assets = {asset.asset_id: asset for asset in state.assets}
    selected: set[str] = set()
    for asset_id in _required_asset_ids():
        asset = assets.get(asset_id)
        candidate = (
            next((c for c in asset.candidates if c.candidate_id == asset.selected_candidate_id), None)
            if asset is not None
            else None
        )
        if candidate is not None:
            fmt, expected = candidate.format, candidate.content
        elif has_manual_selection_provenance(state, asset_id):
            fmt, expected = custom_selection_format(asset_id), None
        elif asset_id in TAG_ASSET_IDS:
            fmt, expected = TextFormat.markdown, None
        else:
            continue
        try:
            if not _selected_text_agrees(layout, inspection, asset_id, fmt, expected):
                continue
        except _IncompleteInspection:
            raise
        except (OSError, ValueError):
            continue
        selected.add(asset_id)
    return selected


def _selected_text_agrees(
    layout: EpisodeWorkspaceLayout, inspection: _Inspection, asset_id: str, fmt: TextFormat, expected: str | None
) -> bool:
    text = inspection.read_text(layout.selected_text_path(asset_id, fmt))
    if not text.strip() or has_conflicting_selection_format(layout, asset_id, fmt):
        return False
    return selected_content_agrees(asset_id, fmt, text, expected)


def _format_check(label: str, status: str) -> str:
    return f"  - {label}: {status}"


def _format_count_check(label: str, count: int) -> str:
    status = "ok" if count > 0 else "missing"
    detail = f"{count} file(s)" if count > 0 else "none found"
    return f"  - {label}: {status} ({detail})"


def _format_asset_check(label: str, missing: list[str]) -> str:
    if not missing:
        return f"  - {label}: ok"
    return f"  - {label}: missing for {', '.join(missing)}"


def _format_selection_check(
    *,
    missing: list[str],
    pending: list[str],
    blocked: list[str],
    state: EpisodeWorkspace | None,
    state_error: str | None,
) -> str:
    if state_error is not None:
        return "  - copy/selected: blocked (state.json invalid)"
    if not missing:
        return "  - copy/selected: ok"
    details: list[str] = []
    if pending:
        details.append(f"needs pick: {', '.join(pending)}")
    if blocked:
        details.append(f"blocked (no candidates): {', '.join(blocked)}")
    if state is not None:
        missing_state = _missing_selected_in_state(state=state, missing=missing)
        if missing_state:
            details.append(f"not recorded in state.json: {', '.join(missing_state)}")
    detail_text = "; ".join(details) if details else "missing selections"
    return f"  - copy/selected: missing ({detail_text})"


def _missing_selected_in_state(*, state: EpisodeWorkspace, missing: list[str]) -> list[str]:
    selection_by_asset = {
        asset.asset_id: asset.selected_candidate_id
        for asset in state.assets
        if asset.selected_candidate_id is not None
    }
    known_assets = {asset.asset_id for asset in state.assets}
    return [
        asset_id
        for asset_id in missing
        if asset_id in known_assets
        and asset_id not in selection_by_asset
        and not has_manual_selection_provenance(state, asset_id)
    ]


def _review_checks(
    *,
    required_assets: tuple[str, ...],
    protocol_states: list[_ProtocolState],
    statuses: list[_AssetStatus],
    pending_selections: list[str],
    workspace_arg: str,
) -> tuple[list[str], list[str]]:
    state_by_asset = {state.asset_id: state for state in protocol_states}
    status_by_asset = {status.asset_id: status for status in statuses}
    buckets = _collect_review_buckets(required_assets=required_assets, state_by_asset=state_by_asset)
    lines = _review_summary_lines(buckets)
    steps = _review_next_steps(buckets, status_by_asset)
    # The review of a text is optional and makes sense between draft and pick.
    reviewable = [asset_id for asset_id in pending_selections if asset_id in buckets["missing"]]
    if reviewable:
        steps.append(
            f"Optionally run `podcast review --workspace {workspace_arg} --asset-id <asset>` "
            f"for one of: {', '.join(reviewable)}."
        )
    return lines, steps


def _collect_review_buckets(
    *,
    required_assets: tuple[str, ...],
    state_by_asset: dict[str, _ProtocolState],
) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = {
        "converged": [],
        "needs_human": [],
        "in_progress": [],
        "missing": [],
    }
    for asset_id in required_assets:
        bucket = _review_bucket_for_state(state_by_asset.get(asset_id))
        buckets[bucket].append(asset_id)
    return buckets


def _review_bucket_for_state(state: _ProtocolState | None) -> str:
    if state is None:
        return "missing"
    if state.decision is None:
        return "in_progress"
    outcome = state.decision.outcome
    if outcome == LoopOutcome.converged.value:
        return "converged"
    if outcome == LoopOutcome.needs_human.value:
        return "needs_human"
    return "in_progress"


def _review_summary_lines(buckets: dict[str, list[str]]) -> list[str]:
    missing = buckets["missing"]
    in_progress = buckets["in_progress"]
    needs_human = buckets["needs_human"]
    converged = buckets["converged"]

    if not (missing or in_progress or needs_human):
        return ["  - review convergence: ok"]

    status = "blocked" if needs_human else "in_progress"
    details: list[str] = []
    if needs_human:
        details.append(f"needs_human: {', '.join(sorted(needs_human))}")
    if in_progress:
        details.append(f"in_progress: {', '.join(sorted(in_progress))}")
    if missing:
        details.append(f"missing: {', '.join(sorted(missing))}")

    lines = [f"  - review convergence: {status} ({'; '.join(details)})"]
    if converged:
        lines.append(f"  - review converged: {', '.join(sorted(converged))}")
    return lines


def _review_next_steps(
    buckets: dict[str, list[str]],
    status_by_asset: dict[str, _AssetStatus],
) -> list[str]:
    in_progress = buckets["in_progress"]
    needs_human = buckets["needs_human"]

    steps: list[str] = []
    if needs_human:
        steps.append(f"Manual review needed for: {', '.join(sorted(needs_human))}.")
    if in_progress:
        blocked_assets = _blocked_assets(status_by_asset, in_progress)
        if blocked_assets:
            steps.append(
                f"Resolve blocking review issues for: {', '.join(sorted(blocked_assets))}.",
            )
        steps.append(f"Continue review loop for: {', '.join(sorted(in_progress))}.")
    return steps


def _blocked_assets(
    status_by_asset: dict[str, _AssetStatus],
    assets: list[str],
) -> list[str]:
    blocked: list[str] = []
    for asset_id in assets:
        status = status_by_asset.get(asset_id)
        if status is None:
            continue
        if status.blocking_issues:
            blocked.append(asset_id)
    return blocked


def _dedupe_lines(lines: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
    return out


def _load_protocol_state(path: Path, inspection: _Inspection) -> _ProtocolState:
    try:
        return parse_loop_protocol_state(inspection.read_json(path))
    except _IncompleteInspection:
        raise
    except (OSError, ValueError, RecursionError):
        raise typer.BadParameter("Invalid protocol state: repair bounded regular UTF-8 review evidence") from None


def _build_status(state: _ProtocolState) -> _AssetStatus:
    if state.iterations:
        latest = state.iterations[-1]
        iteration = latest.iteration
        verdict = latest.review.verdict.value
        issues = tuple(latest.review.issues)
    else:
        iteration = None
        verdict = None
        issues = ()

    blocking = tuple(issue for issue in issues if issue.severity == IssueSeverity.error)
    outcome = state.decision.outcome if state.decision is not None else LoopOutcome.in_progress.value
    reason = state.decision.reason if state.decision is not None else None

    return _AssetStatus(
        asset_id=state.asset_id,
        iteration=iteration,
        max_iterations=state.max_iterations,
        verdict=verdict,
        outcome=outcome,
        decision_reason=reason,
        blocking_issues=blocking,
        outstanding_issues=issues,
    )


def _render_status(status: _AssetStatus) -> list[str]:
    lines = [f"Asset: {status.asset_id}"]
    lines.append(f"  Iteration: {_format_iteration(status.iteration, status.max_iterations)}")
    lines.append(f"  Verdict: {status.verdict or 'none'}")
    outcome_line = f"  Outcome: {status.outcome}"
    if status.decision_reason:
        outcome_line += f" (reason={status.decision_reason})"
    lines.append(outcome_line)
    lines.append(_format_blocking_line(status.blocking_issues))
    lines.extend(_format_issue_lines("Outstanding issues", status.outstanding_issues))
    return lines


def _format_iteration(iteration: int | None, max_iterations: int) -> str:
    if iteration is None:
        return f"0/{max_iterations}"
    return f"{iteration}/{max_iterations}"


def _format_blocking_line(issues: tuple[ReviewIssue, ...]) -> str:
    if not issues:
        return "  Blocking issues: none"
    return f"  Blocking issues: {len(issues)}"


def _format_issue_lines(title: str, issues: tuple[ReviewIssue, ...]) -> list[str]:
    if not issues:
        return [f"  {title}: none"]
    lines = [f"  {title}: {len(issues)}"]
    for issue in issues:
        lines.append(f"    - {_format_issue(issue)}")
    return lines


def _format_issue(issue: ReviewIssue) -> str:
    suffix: list[str] = []
    if issue.code:
        suffix.append(f"code={issue.code}")
    if issue.field:
        suffix.append(f"field={issue.field}")
    if suffix:
        return f"{issue.severity.value}: {issue.message} ({', '.join(suffix)})"
    return f"{issue.severity.value}: {issue.message}"
