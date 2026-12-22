"""The dashboard and ``pick --web`` apply the same rules to the same request."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from podcast_pipeline.dashboard_context import DashboardContext
from podcast_pipeline.domain.models import Candidate, EpisodeWorkspace, TextFormat
from podcast_pipeline.entrypoints.pick_web import _ServerContext
from podcast_pipeline.pick_core import load_candidates, load_workspace
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore

DESCRIPTION = UUID(int=1)
TAGS = UUID(int=2)
MANY_TAGS = UUID(int=3)
UNKNOWN = UUID(int=9)

Picker = DashboardContext | _ServerContext
PickerFactory = Callable[[Path], Picker]


def _dashboard(root: Path) -> Picker:
    return DashboardContext(workspace=root)


def _standalone(root: Path) -> Picker:
    store = EpisodeWorkspaceStore(root)
    return _ServerContext(
        store=store,
        candidates_by_asset=load_candidates(layout=store.layout, asset_id=None),
        workspace_state=load_workspace(store),
        session_token="synthetic",
    )


@pytest.fixture(params=[_dashboard, _standalone], ids=["dashboard", "pick-web"])
def picker(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Picker:
    config = tmp_path / "config.yaml"
    config.write_text("tags:\n  max: 20\n", encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config))
    root = tmp_path / "episode"
    store = EpisodeWorkspaceStore(root)
    store.write_state(EpisodeWorkspace(episode_id="ep", root_dir="."))
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    for candidate_id, asset_id, fmt, content in (
        (DESCRIPTION, "description", TextFormat.markdown, "Synthetic copy"),
        (TAGS, "cms_tags", TextFormat.plain, "Django, Async"),
        (MANY_TAGS, "cms_tags", TextFormat.plain, ", ".join(f"tag{n}" for n in range(200))),
    ):
        store.write_candidate(
            Candidate(candidate_id=candidate_id, asset_id=asset_id, format=fmt, content=content, created_at=created_at)
        )
    factory: PickerFactory = request.param
    return factory(root)


@pytest.mark.parametrize(
    ("asset_id", "candidate_id", "error"),
    [
        ("a/b", str(DESCRIPTION), "asset_id must not contain path separators"),
        ("missing", str(DESCRIPTION), "Unknown asset_id: missing"),
        ("description", "not-a-uuid", "Invalid candidate_id: not-a-uuid"),
        ("description", str(UNKNOWN), f"candidate_id {UNKNOWN} not found for asset description"),
    ],
)
def test_refused_candidate_selection(picker: Picker, asset_id: str, candidate_id: str, error: str) -> None:
    assert picker.select_candidate(asset_id, candidate_id) == error
    assert not picker.store.layout.copy_selected_dir.exists()


@pytest.mark.parametrize(
    ("asset_id", "text", "based_on", "error"),
    [
        ("a\\b", "x", None, "asset_id must not contain path separators"),
        ("missing", "x", None, "Unknown asset_id: missing"),
        ("description", "x", "nope", "Invalid based_on_candidate_id: nope"),
        ("description", "x", str(UNKNOWN), f"candidate_id {UNKNOWN} not found for asset description"),
        ("description", " ", None, "Custom text for description must not be empty"),
        ("cms_tags", "x", None, "cms_tags is curated tag by tag; use the tag editor instead of custom text"),
    ],
)
def test_refused_custom_text(picker: Picker, asset_id: str, text: str, based_on: str | None, error: str) -> None:
    assert picker.select_custom_text(asset_id, text, based_on) == error
    assert not picker.store.layout.copy_selected_dir.exists()


def test_refused_refinement(picker: Picker) -> None:
    assert picker.prepare_refine("missing", "shorter", None, "text") == "Unknown asset_id: missing"
    assert picker.prepare_refine("a/b", "shorter", None, "text") == "asset_id must not contain path separators"


def test_tag_candidates_become_normalized_markdown_within_the_cap(picker: Picker) -> None:
    error = picker.select_candidate("cms_tags", str(MANY_TAGS))
    assert error is not None and error.endswith("tags can be selected for cms_tags (200 given)")
    assert not picker.store.layout.copy_selected_dir.exists()

    assert picker.select_candidate("cms_tags", str(TAGS)) is None
    assert [path.name for path in sorted(picker.store.layout.copy_selected_dir.iterdir())] == [
        "cms_tags.html",
        "cms_tags.md",
    ]
    assert picker.get_selected_tags("cms_tags") == ["Django", "Async"]


def test_custom_text_records_the_candidate_it_started_from(picker: Picker) -> None:
    assert picker.select_custom_text("description", "My own copy", str(DESCRIPTION)) is None
    layout = picker.store.layout
    assert layout.selected_text_path("description", TextFormat.markdown).read_text() == "My own copy\n"
    assert str(DESCRIPTION) in layout.provenance_json_path("manual_selection", "description").read_text()
