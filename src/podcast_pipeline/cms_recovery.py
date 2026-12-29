"""``cms/draft.json``: the remote IDs and revisions that let ``cms-draft`` update a draft without duplicating it
or replacing edits made on the site."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from podcast_pipeline.cms_api import CmsApiError
from podcast_pipeline.cms_draft import CmsConfig
from podcast_pipeline.control_json import load_control_json
from podcast_pipeline.file_inputs import read_regular_utf8
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore, atomic_write_text

CMS_RECOVERY_MAX_BYTES = 64 * 1024
_TEXT_FIELDS = (
    "audio_generation",
    "audio_sha256",
    "episode_sent",
    "audio_revision",
    "audio_files_revision",
    "audio_sent",
    "transcript_revision",
    "transcript_sha256",
    "transcript_audio_sha256",
)


@dataclass(frozen=True)
class CmsDraftState:
    """What ``cms/draft.json`` remembers between runs, so a re-run updates instead of duplicating."""

    base_url: str
    parent_id: int | None = None
    episode_id: int | None = None
    audio_id: int | None = None
    audio_edit_url: str | None = None
    audio_attached: bool = True
    """False between uploading an Audio and the episode request that attaches it."""
    transcript_pending: bool = False
    """A transcript request still awaiting confirmation or manual handoff."""
    audio_generation: str | None = None
    """The Auphonic download ``audio_id`` was uploaded from (``CmsDraftPlan.audio_generation``)."""
    audio_sha256: str | None = None
    """Hash of the file ``audio_id`` was uploaded from."""
    episode_revision: int | None = None
    """The page's revision after the last own write; a newer one means somebody else changed the draft."""
    episode_sent: str | None = None
    """Hash of the episode fields sent last, so an unchanged workspace writes no new revision."""
    audio_revision: str | None = None
    """The Audio's ``metadata_revision`` after the last own write (sites that report one)."""
    audio_files_revision: str | None = None
    """The Audio's ``files_revision`` with exactly the files this workspace uploaded (sites that report one)."""
    audio_sent: str | None = None
    """Hash of the title, subtitle and chapter marks sent last."""
    transcript_revision: str | None = None
    """The revision of the transcript this workspace sent for ``audio_id``."""
    transcript_sha256: str | None = None
    transcript_audio_sha256: str | None = None
    """Hashes of the transcript file sent last and of the audio file it was sent for."""


def read_cms_draft_state(store: EpisodeWorkspaceStore, config: CmsConfig) -> CmsDraftState:
    """The stored ids for ``config.base_url``; ids stored for another site are ignored."""
    path = store.layout.cms_draft_json
    empty = CmsDraftState(base_url=config.base_url)
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return empty
        # A checkpoint seen at admission must still exist when the snapshot is read.
        data = load_control_json(read_regular_utf8(path, max_bytes=CMS_RECOVERY_MAX_BYTES))
    except (OSError, ValueError):
        raise CmsApiError(
            "Could not read CMS recovery state in cms/draft.json. "
            "Expected a stable regular UTF-8 JSON file within 64 KiB with unique object members."
        ) from None
    return parse_cms_draft_state(data, base_url=config.base_url)


def parse_cms_draft_state(data: Any, *, base_url: str | None = None) -> CmsDraftState:
    """Decode a local checkpoint, optionally selecting the configured site."""
    if not isinstance(data, dict) or not isinstance(data.get("base_url"), str) or not data["base_url"]:
        raise CmsApiError("Invalid CMS recovery state in cms/draft.json: expected an object with base_url.")
    if base_url is not None and data["base_url"] != base_url:
        return CmsDraftState(base_url=base_url)
    for field in ("parent_id", "episode_id", "audio_id", "episode_revision"):
        value = data.get(field)
        if value is not None and (type(value) is not int or value < 1):
            raise CmsApiError(
                f"Invalid CMS recovery state in cms/draft.json: {field} must be a positive integer or null."
            )
    for field in ("audio_attached", "transcript_pending"):
        if field in data and type(data[field]) is not bool:
            raise CmsApiError(f"Invalid CMS recovery state in cms/draft.json: {field} must be a boolean.")
    for field in _TEXT_FIELDS:
        if data.get(field) is not None and type(data[field]) is not str:
            raise CmsApiError(f"Invalid CMS recovery state in cms/draft.json: {field} must be a string or null.")
    return CmsDraftState(
        base_url=data["base_url"],
        parent_id=data.get("parent_id"),
        episode_id=data.get("episode_id"),
        audio_id=data.get("audio_id"),
        audio_edit_url=_optional_text(data.get("audio_edit_url")),
        audio_attached=data.get("audio_attached") is not False,
        transcript_pending=data.get("transcript_pending") is True,
        episode_revision=data.get("episode_revision"),
        **{field: data.get(field) for field in _TEXT_FIELDS},
    )


def write_cms_draft_state(store: EpisodeWorkspaceStore, state: CmsDraftState) -> None:
    path = store.layout.cms_draft_json
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "base_url": state.base_url,
        "parent_id": state.parent_id,
        "episode_id": state.episode_id,
        "audio_id": state.audio_id,
        "audio_edit_url": state.audio_edit_url,
        "audio_attached": state.audio_attached,
        "transcript_pending": state.transcript_pending,
        "episode_revision": state.episode_revision,
        **{field: getattr(state, field) for field in _TEXT_FIELDS},
    }
    text = json.dumps(data, indent=2) + "\n"
    if len(text) > CMS_RECOVERY_MAX_BYTES and state.audio_edit_url is not None:
        # Keep the recovery IDs even when the optional editor link is too large.
        data["audio_edit_url"] = None
        text = json.dumps(data, indent=2) + "\n"
    if len(text) > CMS_RECOVERY_MAX_BYTES:
        raise OSError("CMS recovery state exceeds the byte limit")
    atomic_write_text(path, text)


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
