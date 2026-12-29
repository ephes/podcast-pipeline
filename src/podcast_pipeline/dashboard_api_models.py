from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class _DashboardApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssetCandidateOut(_DashboardApiModel):
    candidate_id: str
    content: str
    content_html: str
    format: str
    tags: list[str] | None = None
    instruction: str | None = None
    current_transcript: bool | None = None  # None: unknown origin


class TagPoolEntryOut(_DashboardApiModel):
    tag: str
    count: int


class AssetOut(_DashboardApiModel):
    asset_id: str
    selected_candidate_id: str | None = None
    has_selection: bool
    custom_selected: bool = False
    selected_text: str | None = None
    selection_format: str = "markdown"
    candidates: list[AssetCandidateOut]
    selected_tags: list[str] | None = None
    tag_pool: list[TagPoolEntryOut] | None = None
    max_tags: int | None = None


class AssetTagsOut(_DashboardApiModel):
    asset_id: str
    tags: list[str]


class AssetNotesOut(_DashboardApiModel):
    asset_id: str
    notes: str


class StatusStagesOut(_DashboardApiModel):
    episode_yaml: bool
    episode_yaml_error: str | None = None
    state_json: bool
    transcript: bool
    chunks: int | None
    summary: bool
    summary_outdated: bool
    candidates: int
    candidates_outdated: bool
    draft_unfinished: bool
    candidate_assets: int
    selected: int
    total_assets: int


class StatusOut(_DashboardApiModel):
    workspace: str
    episode_id: str
    hosts: list[str]
    stages: StatusStagesOut
