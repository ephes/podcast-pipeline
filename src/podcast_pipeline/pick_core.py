from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from podcast_pipeline.control_json import load_control_json
from podcast_pipeline.domain.models import (
    Asset,
    AssetKind,
    Candidate,
    EpisodeWorkspace,
    ProvenanceRef,
    TextFormat,
)
from podcast_pipeline.file_inputs import FileByteLimitExceeded, read_regular_bytes, read_workspace_utf8
from podcast_pipeline.tag_assets import (
    TAG_ASSET_IDS,
    TagSettings,
    build_tag_pool,
    render_selected_tags_markdown,
    tag_cap_error,
)
from podcast_pipeline.tag_parsing import itunes_keyword_delimiter_error, normalize_tag_values, parse_tag_list
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout, EpisodeWorkspaceStore

MANUAL_SELECTION_PROVENANCE_KIND = "manual_selection"
TRANSCRIPT_KEY = "transcript_sha256"  # in the provenance metadata of generated candidates
MAX_CATALOG_ENTRIES = 4096
MAX_CATALOG_BYTES = 32 * 1024 * 1024
_MAX_CANDIDATE_BYTES = 8 * 1024 * 1024
_MAX_SELECTED_ARTIFACT_BYTES = 8 * 1024 * 1024

# Short single-value assets are stored as plain text; everything else as markdown
# (which also publishes the derived ``.html`` next to it).
_PLAIN_SELECTION_ASSETS = frozenset(
    {
        AssetKind.slug.value,
        AssetKind.title_detail.value,
        AssetKind.title_seo.value,
        AssetKind.subtitle_auphonic.value,
        AssetKind.summary_short.value,
    }
)
_SINGLE_LINE_ASSETS = frozenset(
    {
        AssetKind.slug.value,
        AssetKind.title_detail.value,
        AssetKind.title_seo.value,
        AssetKind.subtitle_auphonic.value,
    }
)
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_NON_SLUG_CHARS_RE = re.compile(r"[^a-z0-9]+")
_GERMAN_TRANSLITERATIONS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


class CandidateCatalogTooLarge(ValueError):
    """A complete candidate catalog would exceed the picker's load budget."""


class SelectedTextUnreadable(ValueError):
    """A published selection artifact exists but is not a bounded regular UTF-8 file."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"Selected artifact {name} is unreadable or invalid: expected a regular UTF-8 file within 8 MiB."
        )
        self.name = name


class PickRequestError(ValueError):
    """A picking request names something unknown or breaks a selection rule; the message is for the producer."""


def load_candidates(
    *,
    layout: EpisodeWorkspaceLayout,
    asset_id: str | None,
    allow_missing_root: bool = False,
) -> dict[str, list[Candidate]]:
    """Load candidate JSON files from workspace, optionally filtered by asset_id."""
    root = layout.copy_candidates_dir
    entries_remaining = MAX_CATALOG_ENTRIES
    bytes_remaining = MAX_CATALOG_BYTES

    asset_dirs: list[Path]
    if asset_id is not None:
        if not root.exists():
            raise ValueError(f"Missing candidates directory: {root}")
        validate_asset_id(asset_id)
        asset_dir = root / asset_id
        if not asset_dir.exists():
            raise ValueError(f"Missing candidates directory for asset {asset_id}: {asset_dir}")
        asset_dirs = [asset_dir] if asset_dir.is_dir() else []
    else:
        try:
            entries = _scan_catalog(root, entries_remaining)
            entries_remaining -= len(entries)
        except FileNotFoundError:
            if allow_missing_root:
                return {}
            raise ValueError(f"Missing candidates directory: {root}") from None
        asset_dirs = [path for path in entries if path.is_dir()]

    candidates_by_asset: dict[str, list[Candidate]] = {}
    for asset_dir in asset_dirs:
        entries = _scan_catalog(asset_dir, entries_remaining)
        entries_remaining -= len(entries)
        candidates, bytes_remaining = _load_candidates_from_dir(entries, bytes_remaining)
        if candidates:
            candidates_by_asset[asset_dir.name] = candidates

    if asset_id is not None and asset_id not in candidates_by_asset:
        raise ValueError(f"No candidates found for asset {asset_id}")
    return candidates_by_asset


def _scan_catalog(directory: Path, entries_remaining: int) -> list[Path]:
    with os.scandir(directory) as entries:
        paths = [directory / entry.name for entry in islice(entries, entries_remaining + 1)]
    if len(paths) > entries_remaining:
        raise CandidateCatalogTooLarge(f"Picker catalog exceeds {MAX_CATALOG_ENTRIES} directory entries.")
    return sorted(paths)


def _load_candidates_from_dir(paths: list[Path], bytes_remaining: int) -> tuple[list[Candidate], int]:
    candidates = []
    for path in paths:
        if fnmatchcase(path.name, "candidate_*.json"):
            candidate, size = _load_candidate(path, bytes_remaining)
            bytes_remaining -= size
            candidates.append(candidate)
    candidates.sort(key=lambda item: (item.created_at, str(item.candidate_id)))
    return candidates, bytes_remaining


def _load_candidate(path: Path, bytes_remaining: int) -> tuple[Candidate, int]:
    def invalid_file() -> ValueError:
        return ValueError(f"Invalid candidate file at {path}: expected regular UTF-8 JSON within 8 MiB")

    try:
        data = read_regular_bytes(path, max_bytes=min(_MAX_CANDIDATE_BYTES, bytes_remaining))
        raw = json.loads(data.decode("utf-8"))
    except FileByteLimitExceeded:
        if bytes_remaining < _MAX_CANDIDATE_BYTES:
            raise CandidateCatalogTooLarge(
                f"Picker catalog exceeds {MAX_CATALOG_BYTES} candidate JSON bytes."
            ) from None
        raise invalid_file() from None
    except (OSError, ValueError, RecursionError):
        raise invalid_file() from None
    try:
        candidate = Candidate.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"Invalid candidate schema at {path}: {exc}") from exc
    if candidate.asset_id != path.parent.name:
        raise ValueError(f"candidate asset_id mismatch: {path}")
    return candidate, len(data)


def load_workspace(store: EpisodeWorkspaceStore) -> EpisodeWorkspace:
    """Load workspace state, creating a default if state.json doesn't exist."""
    if store.layout.state_json.exists():
        return store.read_state()
    return default_workspace(store)


def default_workspace(store: EpisodeWorkspaceStore) -> EpisodeWorkspace:
    """Return the state of a workspace that has no state.json yet."""
    return EpisodeWorkspace(episode_id=_episode_id_from_yaml(store), root_dir=".")


def _episode_id_from_yaml(store: EpisodeWorkspaceStore) -> str:
    if store.layout.episode_yaml.exists():
        data = store.read_episode_yaml()
        episode_id = data.get("episode_id")
        if isinstance(episode_id, str) and episode_id.strip():
            return episode_id
    return store.layout.root.name


def build_asset(
    *,
    asset_id: str,
    existing: Asset | None,
    candidates: list[Candidate],
    selected_candidate_id: UUID | None,
) -> Asset:
    """Build an Asset model with merged candidates and the selected candidate id.

    ``selected_candidate_id`` is ``None`` for a custom (manually written) selection.
    """
    merged_candidates = _merge_candidates(existing, candidates)
    reviews = list(existing.reviews) if existing else []
    kind = existing.kind if existing and existing.kind is not None else _asset_kind(asset_id)
    return Asset(
        asset_id=asset_id,
        kind=kind,
        candidates=merged_candidates,
        reviews=reviews,
        selected_candidate_id=selected_candidate_id,
    )


def _merge_candidates(existing: Asset | None, candidates: list[Candidate]) -> list[Candidate]:
    by_id: dict[UUID, Candidate] = {}
    if existing is not None:
        for candidate in existing.candidates:
            by_id[candidate.candidate_id] = candidate
    for candidate in candidates:
        by_id[candidate.candidate_id] = candidate

    merged: list[Candidate] = []
    seen: set[UUID] = set()
    for candidate in candidates:
        merged.append(by_id[candidate.candidate_id])
        seen.add(candidate.candidate_id)
    if existing is not None:
        for candidate in existing.candidates:
            if candidate.candidate_id not in seen:
                merged.append(candidate)
    return merged


def update_workspace_assets(
    workspace: EpisodeWorkspace,
    assets_by_id: dict[str, Asset],
) -> EpisodeWorkspace:
    """Return a copy of workspace with merged/updated assets."""
    updated_assets = _merge_assets(workspace.assets, assets_by_id)
    return workspace.model_copy(update={"assets": updated_assets})


def _merge_assets(existing: list[Asset], assets_by_id: dict[str, Asset]) -> list[Asset]:
    out: list[Asset] = []
    seen: set[str] = set()
    for asset in existing:
        replacement = assets_by_id.get(asset.asset_id)
        if replacement is not None:
            out.append(replacement)
        else:
            out.append(asset)
        seen.add(asset.asset_id)
    for asset_id_key in sorted(assets_by_id):
        if asset_id_key not in seen:
            out.append(assets_by_id[asset_id_key])
    return out


def tag_pool_json(
    candidates: Sequence[Candidate],
    *,
    settings: TagSettings,
    hosts: Sequence[str] | None,
) -> list[dict[str, Any]]:
    """Serialize the merged tag suggestion pool of one tag asset."""
    pool = build_tag_pool((c.content for c in candidates), settings=settings, hosts=hosts)
    return [{"tag": entry.tag, "count": entry.count} for entry in pool]


def write_selected_tags(
    *,
    store: EpisodeWorkspaceStore,
    workspace_state: EpisodeWorkspace,
    asset_id: str,
    tags: Sequence[str],
    max_tags: int,
) -> tuple[EpisodeWorkspace, str | None]:
    """Publish a curated tag selection to ``copy/selected/<asset_id>.md``.

    Returns the (possibly updated) workspace state and a validation error, if any.
    Valid selections round-trip through the tag parser and replace any whole-candidate
    selection. Validation errors leave the previous selection intact.
    """
    if any(tag and tag.splitlines() != [tag] for tag in tags):
        return workspace_state, f"Tags for {asset_id} must not contain line breaks"
    if asset_id == AssetKind.itunes_keywords.value:
        error = itunes_keyword_delimiter_error(tags)
        if error is not None:
            return workspace_state, error
    normalized = normalize_tag_values(tags)
    error = tag_cap_error(asset_id, len(normalized), max_tags)
    if error is not None:
        return workspace_state, error
    content = render_selected_tags_markdown(asset_id, normalized)
    if parse_tag_list(content) != normalized:
        return workspace_state, f"Tags for {asset_id} cannot be stored without changing the selection"

    def update(current: EpisodeWorkspace) -> EpisodeWorkspace:
        store.write_selected_text(asset_id, TextFormat.markdown, content)
        assets_by_id = {asset.asset_id: asset for asset in current.assets}
        existing = assets_by_id.get(asset_id)
        if existing is None or existing.selected_candidate_id is None:
            return current
        assets_by_id[asset_id] = existing.model_copy(update={"selected_candidate_id": None})
        return update_workspace_assets(current, assets_by_id)

    return store.update_state(update, default=workspace_state), None


def matches_transcript(candidate: Candidate, transcript_sha256: str | None) -> bool | None:
    """Whether ``candidate`` was generated from this transcript; None if its origin or the transcript is unknown."""
    recorded = next(
        (ref.metadata[TRANSCRIPT_KEY] for ref in candidate.provenance if TRANSCRIPT_KEY in ref.metadata), None
    )
    if recorded is None or transcript_sha256 is None:
        return None
    return bool(recorded == transcript_sha256)


def suggested_candidate(candidates: Sequence[Candidate], transcript_sha256: str | None) -> Candidate | None:
    """The first candidate of this transcript, else the first of unknown origin; never one of another transcript."""
    for wanted in (True, None):
        for candidate in candidates:
            if matches_transcript(candidate, transcript_sha256) is wanted:
                return candidate
    return None


def find_candidate_by_id(candidates: list[Candidate], candidate_id: UUID) -> Candidate | None:
    """Find a candidate by its UUID, or return None."""
    for candidate in candidates:
        if candidate.candidate_id == candidate_id:
            return candidate
    return None


def validate_asset_id(asset_id: str) -> None:
    """Raise PickRequestError if asset_id contains path separators."""
    if "/" in asset_id or "\\" in asset_id:
        raise PickRequestError("asset_id must not contain path separators")


def requested_asset_candidates(candidates_by_asset: dict[str, list[Candidate]], asset_id: str) -> list[Candidate]:
    """Return the candidates of the requested asset, or raise PickRequestError."""
    validate_asset_id(asset_id)
    if asset_id not in candidates_by_asset:
        raise PickRequestError(f"Unknown asset_id: {asset_id}")
    return candidates_by_asset[asset_id]


def requested_candidate(
    candidates: list[Candidate], asset_id: str, candidate_id: str, *, field: str = "candidate_id"
) -> Candidate:
    """Resolve a client-supplied candidate ID, or raise PickRequestError. ``field`` names it in the message."""
    try:
        candidate_uuid = UUID(candidate_id)
    except ValueError:
        raise PickRequestError(f"Invalid {field}: {candidate_id}") from None
    match = find_candidate_by_id(candidates, candidate_uuid)
    if match is None:
        raise PickRequestError(f"candidate_id {candidate_id} not found for asset {asset_id}")
    return match


def candidate_selection(candidate: Candidate, *, max_tags: int) -> tuple[TextFormat, str]:
    """Return the format and text the web pickers publish for ``candidate``.

    Tag assets become normalized Markdown; more than ``max_tags`` tags raise PickRequestError.
    """
    asset_id = candidate.asset_id
    if asset_id not in TAG_ASSET_IDS:
        return candidate.format, candidate.content
    tags = parse_tag_list(candidate.content)
    error = tag_cap_error(asset_id, len(tags), max_tags)
    if error is not None:
        raise PickRequestError(error)
    return TextFormat.markdown, render_selected_tags_markdown(asset_id, tags)


def _asset_kind(asset_id: str) -> AssetKind | None:
    try:
        return AssetKind(asset_id)
    except ValueError:
        return None


def custom_selection_format(asset_id: str) -> TextFormat:
    """Return the format a custom selection of ``asset_id`` is stored in."""
    return TextFormat.plain if asset_id in _PLAIN_SELECTION_ASSETS else TextFormat.markdown


def suggest_slug(text: str) -> str:
    """Turn arbitrary text into a lowercase, hyphen-separated, URL-safe slug."""
    lowered = text.lower().translate(_GERMAN_TRANSLITERATIONS)
    ascii_text = unicodedata.normalize("NFKD", lowered).encode("ascii", "ignore").decode("ascii")
    return _NON_SLUG_CHARS_RE.sub("-", ascii_text).strip("-")


def validate_slug(slug: str) -> None:
    """Raise ValueError unless ``slug`` is lowercase, hyphen-separated and URL-safe."""
    if _SLUG_RE.fullmatch(slug):
        return
    message = f"Invalid slug {slug!r}: use lowercase letters a-z, digits and single hyphens between words"
    suggestion = suggest_slug(slug)
    if suggestion:
        message += f" (e.g. {suggestion!r})"
    raise ValueError(message)


def normalize_custom_selection_text(asset_id: str, text: str) -> str:
    """Validate and normalize producer-written text for ``asset_id``; raise ValueError when invalid."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if asset_id in _SINGLE_LINE_ASSETS:
        normalized = normalized.strip()
        if "\n" in normalized:
            raise ValueError(f"{asset_id} must be a single line")
    else:
        normalized = normalized.strip("\n").rstrip()
    if not normalized.strip():
        raise ValueError(f"Custom text for {asset_id} must not be empty")
    if asset_id == AssetKind.slug.value:
        validate_slug(normalized)
    return normalized


def read_current_selection(layout: EpisodeWorkspaceLayout, asset_id: str) -> tuple[TextFormat, str] | None:
    """Return the format and text of the published selection for ``asset_id``, if any."""
    for fmt in (TextFormat.markdown, TextFormat.plain, TextFormat.html):
        path = layout.selected_text_path(asset_id, fmt)
        try:
            text = read_workspace_utf8(
                layout.root, path.relative_to(layout.root), max_bytes=_MAX_SELECTED_ARTIFACT_BYTES
            )
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise SelectedTextUnreadable(path.name) from None
        return fmt, text.replace("\r\n", "\n").replace("\r", "\n")
    return None


def clear_manual_selection_provenance(workspace: EpisodeWorkspace, asset_id: str) -> EpisodeWorkspace:
    """Drop the manual-selection marker for ``asset_id`` (e.g. after a candidate was picked)."""
    kept = [ref for ref in workspace.provenance if not _is_manual_selection_ref(ref, asset_id)]
    if len(kept) == len(workspace.provenance):
        return workspace
    return workspace.model_copy(update={"provenance": kept})


def has_manual_selection_provenance(workspace: EpisodeWorkspace, asset_id: str) -> bool:
    return bool(manual_selection_refs(workspace, asset_id))


def manual_selection_refs(workspace: EpisodeWorkspace, asset_id: str) -> list[ProvenanceRef]:
    return [ref for ref in workspace.provenance if _is_manual_selection_ref(ref, asset_id)]


def _is_manual_selection_ref(ref: ProvenanceRef, asset_id: str) -> bool:
    return ref.kind == MANUAL_SELECTION_PROVENANCE_KIND and ref.ref == asset_id


class CustomSelectionChanged(RuntimeError):
    """The selection changed since the custom editor loaded its draft."""


def selection_version(workspace: EpisodeWorkspace, asset_id: str, selection: tuple[TextFormat, str] | None) -> str:
    selected_id = next((a.selected_candidate_id for a in workspace.assets if a.asset_id == asset_id), None)
    manual = [ref.model_dump(mode="json") for ref in manual_selection_refs(workspace, asset_id)]
    snapshot = [asset_id, str(selected_id) if selected_id else None, manual, selection]
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def save_custom_selection(
    *,
    store: EpisodeWorkspaceStore,
    workspace: EpisodeWorkspace,
    asset_id: str,
    candidates: list[Candidate],
    text: str,
    based_on: Candidate | None = None,
    expected_version: str | None = None,
) -> EpisodeWorkspace:
    """Publish producer-written ``text`` as the selection for ``asset_id`` and record it in state.json.

    The asset keeps its candidates but has no ``selected_candidate_id``; a
    ``manual_selection`` provenance entry on the workspace (plus a JSON record
    under ``copy/provenance/manual_selection/``) notes the manual edit and the
    candidate it started from. Raises ValueError for invalid input, including tag
    assets: they are curated tag by tag (capped at ``tags.max``) via write_selected_tags.
    """
    validate_asset_id(asset_id)
    if asset_id in TAG_ASSET_IDS:
        raise ValueError(f"{asset_id} is curated tag by tag; use the tag editor instead of custom text")
    normalized = normalize_custom_selection_text(asset_id, text)
    fmt = custom_selection_format(asset_id)

    created_at = datetime.now(UTC)
    provenance = ProvenanceRef(kind=MANUAL_SELECTION_PROVENANCE_KIND, ref=asset_id, created_at=created_at)

    def update(current: EpisodeWorkspace) -> EpisodeWorkspace:
        assets_by_id = {asset.asset_id: asset for asset in current.assets}
        assets_by_id[asset_id] = build_asset(
            asset_id=asset_id,
            existing=assets_by_id.get(asset_id),
            candidates=candidates,
            selected_candidate_id=None,
        )
        updated = update_workspace_assets(clear_manual_selection_provenance(current, asset_id), assets_by_id)
        updated = EpisodeWorkspace.model_validate(
            updated.model_copy(
                update={"provenance": [*updated.provenance, provenance]},
            ).model_dump()
        )
        # Validate intended metadata before publishing text and provenance.
        store.write_selected_text(asset_id, fmt, normalized)
        store.write_provenance_json(
            provenance,
            {
                "asset_id": asset_id,
                "format": fmt.value,
                "based_on_candidate_id": str(based_on.candidate_id) if based_on is not None else None,
                "edited": based_on is None or based_on.content.strip() != normalized.strip(),
            },
        )
        return updated

    def check_version(current: EpisodeWorkspace) -> None:
        observed = read_current_selection(store.layout, asset_id)
        if selection_version(current, asset_id, observed) != expected_version:
            raise CustomSelectionChanged("The saved selection changed. Your draft is still in the editor.")

    paths = [store.layout.selected_text_path(asset_id, fmt) for fmt in TextFormat]
    paths.append(store.layout.provenance_json_path(provenance.kind, provenance.ref))
    return store.update_state(
        update, default=workspace, artifact_paths=paths, check=check_version if expected_version is not None else None
    )


def save_requested_custom_text(
    *,
    store: EpisodeWorkspaceStore,
    workspace: EpisodeWorkspace,
    candidates_by_asset: dict[str, list[Candidate]],
    asset_id: str,
    text: str,
    based_on_candidate_id: str | None,
    expected_version: str | None = None,
) -> EpisodeWorkspace:
    """Resolve a client's custom-text request and publish it; raise ValueError when it is invalid."""
    candidates = requested_asset_candidates(candidates_by_asset, asset_id)
    based_on = (
        None
        if based_on_candidate_id is None
        else requested_candidate(candidates, asset_id, based_on_candidate_id, field="based_on_candidate_id")
    )
    return save_custom_selection(
        store=store,
        workspace=workspace,
        asset_id=asset_id,
        candidates=candidates,
        text=text,
        based_on=based_on,
        expected_version=expected_version,
    )


def selected_content_agrees(asset_id: str, fmt: TextFormat, text: str, expected: str | None) -> bool:
    if expected is not None:
        if text == (expected if expected.endswith("\n") else expected + "\n"):
            return True
        return (
            asset_id in TAG_ASSET_IDS
            and fmt == TextFormat.markdown
            and text == render_selected_tags_markdown(asset_id, parse_tag_list(expected))
        )
    if asset_id in TAG_ASSET_IDS:
        tags = parse_tag_list(text)
        if asset_id == AssetKind.itunes_keywords.value and itunes_keyword_delimiter_error(tags) is not None:
            return False
        return fmt == TextFormat.markdown and text == render_selected_tags_markdown(asset_id, tags)
    return text == normalize_custom_selection_text(asset_id, text) + "\n"


def has_conflicting_selection_format(layout: EpisodeWorkspaceLayout, asset_id: str, fmt: TextFormat) -> bool:
    allowed = {fmt, TextFormat.html} if fmt == TextFormat.markdown else {fmt}
    return any(
        os.path.lexists(layout.selected_text_path(asset_id, other)) for other in TextFormat if other not in allowed
    )


def _manual_receipt_matches(layout: EpisodeWorkspaceLayout, path: Path, ref: ProvenanceRef, fmt: TextFormat) -> bool:
    record = load_control_json(read_workspace_utf8(layout.root, path.relative_to(layout.root), max_bytes=65536))
    return (
        isinstance(record, dict)
        and record.get("asset_id") == ref.ref
        and record.get("format") == fmt.value
        and ref.created_at is not None
        and record.get("created_at") == ref.created_at.isoformat()
    )


def selection_complete(layout: EpisodeWorkspaceLayout, state: EpisodeWorkspace, asset_id: str) -> bool:
    """Check under the publication lock. Partial evidence needs an explicit repair."""
    asset = next((item for item in state.assets if item.asset_id == asset_id), None)
    picked = (
        find_candidate_by_id(asset.candidates, asset.selected_candidate_id)
        if asset and asset.selected_candidate_id
        else None
    )
    references = manual_selection_refs(state, asset_id)
    formats = {fmt for fmt in TextFormat if os.path.lexists(layout.selected_text_path(asset_id, fmt))}
    if not (picked or references or formats):
        return False

    error = ValueError(
        f"Inconsistent selection for {asset_id}. Inspect state.json and repair the saved selection before resuming."
    )
    expected = None
    try:
        if references:
            if len(references) != 1 or asset is None or picked or asset_id in TAG_ASSET_IDS:
                raise error
            fmt = custom_selection_format(asset_id)
            receipt = layout.provenance_json_path(MANUAL_SELECTION_PROVENANCE_KIND, asset_id)
            if not _manual_receipt_matches(layout, receipt, references[0], fmt):
                raise error
        elif picked:
            fmt, expected = picked.format, picked.content
            # The web tag picker publishes normalized Markdown for candidates in any format.
            if asset_id in TAG_ASSET_IDS and fmt != TextFormat.markdown and TextFormat.markdown in formats:
                fmt, expected = TextFormat.markdown, render_selected_tags_markdown(asset_id, parse_tag_list(expected))
        elif asset_id in TAG_ASSET_IDS and layout.state_json.is_file():
            fmt = TextFormat.markdown
        else:
            raise error
        path = layout.selected_text_path(asset_id, fmt)
        text = read_workspace_utf8(layout.root, path.relative_to(layout.root), max_bytes=_MAX_SELECTED_ARTIFACT_BYTES)
        if (
            not text.strip()
            or has_conflicting_selection_format(layout, asset_id, fmt)
            or not selected_content_agrees(asset_id, fmt, text, expected)
        ):
            raise error
    except (OSError, ValueError, RecursionError):
        raise error from None
    return True


@dataclass(frozen=True)
class CandidateGeneration:
    identity: tuple[int, int, int, int, int]
    digest: str


class CandidateSelectionChanged(ValueError):
    """Displayed candidate evidence lost authority before publication."""


def candidate_generation(*, layout: EpisodeWorkspaceLayout, candidate: Candidate) -> CandidateGeneration:
    """Bind displayed copy to coherent canonical bytes and the named file generation."""
    path = layout.candidate_json_path(candidate.asset_id, candidate.candidate_id)
    try:
        before = path.lstat()
        text = read_workspace_utf8(layout.root, path.relative_to(layout.root), max_bytes=8 * 1024 * 1024)
        after = path.lstat()
        identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        current = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        if identity != current or Candidate.model_validate_json(text) != candidate:
            raise ValueError("candidate generation changed")
        return CandidateGeneration(identity, hashlib.sha256(text.encode("utf-8")).hexdigest())
    except (OSError, ValueError, RecursionError):
        raise CandidateSelectionChanged(
            "Candidate changed or disappeared; reload candidates and select again."
        ) from None


def save_candidate_selection(
    *,
    store: EpisodeWorkspaceStore,
    workspace: EpisodeWorkspace,
    candidate: Candidate,
    candidates: list[Candidate],
    selected_format: TextFormat,
    selected_text: str,
    expected_generation: CandidateGeneration | None = None,
    require_unselected: bool = False,
) -> EpisodeWorkspace:
    """Publish under the state lock, optionally requiring the displayed file generation."""
    asset_id = candidate.asset_id

    def update(current: EpisodeWorkspace) -> EpisodeWorkspace:
        if expected_generation is not None:
            observed = candidate_generation(layout=store.layout, candidate=candidate)
            if observed != expected_generation:
                raise CandidateSelectionChanged(
                    "Candidate changed or disappeared; reload candidates and select again."
                )
        assets_by_id = {asset.asset_id: asset for asset in current.assets}
        assets_by_id[asset_id] = build_asset(
            asset_id=asset_id,
            existing=assets_by_id.get(asset_id),
            candidates=candidates,
            selected_candidate_id=candidate.candidate_id,
        )
        updated = EpisodeWorkspace.model_validate(
            update_workspace_assets(
                clear_manual_selection_provenance(current, asset_id),
                assets_by_id,
            ).model_dump()
        )
        store.write_selected_text(asset_id, selected_format, selected_text)
        return updated

    def check_unselected(current: EpisodeWorkspace) -> None:
        if selection_complete(store.layout, current, asset_id):
            raise CandidateSelectionChanged(f"Selection for {asset_id} was saved while choosing.")

    paths = [store.layout.selected_text_path(asset_id, fmt) for fmt in TextFormat]
    return store.update_state(
        update, default=workspace, artifact_paths=paths, check=check_unselected if require_unselected else None
    )
