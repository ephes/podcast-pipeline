from __future__ import annotations

import multiprocessing
from pathlib import Path
from typing import Any

import pytest

from podcast_pipeline.dashboard_context import DashboardContext
from podcast_pipeline.domain.models import Candidate, EpisodeWorkspace, TextFormat
from podcast_pipeline.entrypoints.pick_web import _ServerContext
from podcast_pipeline.pick_core import (
    CustomSelectionChanged,
    has_manual_selection_provenance,
    load_workspace,
    read_current_selection,
    save_custom_selection,
    selection_version,
    write_selected_tags,
)
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore
from tests.session_support import HANG_GUARD_SECONDS, SESSION_TOKEN


def _custom_process(root: str, asset: str, barrier: Any) -> None:
    store = EpisodeWorkspaceStore(Path(root))
    stale = load_workspace(store)
    barrier.wait(HANG_GUARD_SECONDS)
    save_custom_selection(store=store, workspace=stale, asset_id=asset, candidates=[], text=f"synthetic {asset}")


def test_independent_process_selections_survive(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_state(EpisodeWorkspace(episode_id="synthetic", root_dir="."))
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    workers = [
        context.Process(target=_custom_process, args=(str(tmp_path), asset, barrier))
        for asset in ["title_detail", "description"]
    ]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(HANG_GUARD_SECONDS)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(HANG_GUARD_SECONDS)
    state = store.read_state()
    for asset in ["title_detail", "description"]:
        assert has_manual_selection_provenance(state, asset)
        assert any(item.asset_id == asset for item in state.assets)


def test_stale_stores_preserve_other_selections_and_paid_history(tmp_path: Path) -> None:
    first, second = EpisodeWorkspaceStore(tmp_path), EpisodeWorkspaceStore(tmp_path)
    initial = EpisodeWorkspace(episode_id="synthetic", root_dir=".")
    first.write_state(initial)
    stale = second.read_state()
    first.set_auphonic_production_uuid("synthetic-production", default=initial)
    save_custom_selection(store=first, workspace=initial, asset_id="title_detail", candidates=[], text="First")
    updated = save_custom_selection(
        store=second, workspace=stale, asset_id="description", candidates=[], text="Second"
    )
    assert updated.auphonic_production_uuid == "synthetic-production"
    assert {asset.asset_id for asset in updated.assets} == {"title_detail", "description"}
    assert all(has_manual_selection_provenance(updated, asset) for asset in ["title_detail", "description"])
    assert first.layout.selected_text_path("description", TextFormat.markdown).read_text() == "Second\n"
    # A later same-asset writer wins and updates both metadata and artifact provenance.
    save_custom_selection(store=first, workspace=initial, asset_id="description", candidates=[], text="Last")
    assert first.layout.selected_text_path("description", TextFormat.markdown).read_text() == "Last\n"
    assert has_manual_selection_provenance(first.read_state(), "title_detail")


def test_conditional_save_detects_same_text_with_new_manual_provenance(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    asset = "description"
    workspace = EpisodeWorkspace(episode_id="synthetic", root_dir=".")
    original = save_custom_selection(store=store, workspace=workspace, asset_id=asset, candidates=[], text="A")
    version = selection_version(original, asset, read_current_selection(store.layout, asset))
    candidate = Candidate(asset_id=asset, content="A")
    save_custom_selection(
        store=store, workspace=original, asset_id=asset, candidates=[candidate], text="A", based_on=candidate
    )
    receipt = store.layout.provenance_json_path("manual_selection", asset)
    before = receipt.read_bytes()
    with pytest.raises(CustomSelectionChanged):
        save_custom_selection(
            store=store, workspace=original, asset_id=asset, candidates=[], text="C", expected_version=version
        )
    assert receipt.read_bytes() == before
    assert read_current_selection(store.layout, asset) == (TextFormat.markdown, "A\n")


def test_dashboard_and_pick_candidate_writes_preserve_stale_other_assets(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    candidates = {
        asset: [Candidate(asset_id=asset, content=f"Candidate {asset}", format=TextFormat.plain)]
        for asset in ["title_detail", "summary_short"]
    }
    for values in candidates.values():
        store.write_candidate(values[0])
    dashboard = DashboardContext(workspace=tmp_path)
    pick = _ServerContext(
        store=EpisodeWorkspaceStore(tmp_path),
        candidates_by_asset=candidates,
        workspace_state=load_workspace(store),
        session_token=SESSION_TOKEN,
    )
    dashboard._ensure_workspace_state()
    assert dashboard.select_custom_text("title_detail", "Custom title", None) is None
    candidate = candidates["summary_short"][0]
    assert pick.select_candidate("summary_short", str(candidate.candidate_id)) is None
    assert has_manual_selection_provenance(store.read_state(), "title_detail")
    candidate = candidates["title_detail"][0]
    assert dashboard.select_candidate("title_detail", str(candidate.candidate_id)) is None
    state = store.read_state()
    assert not has_manual_selection_provenance(state, "title_detail")
    assert all(asset.selected_candidate_id is not None for asset in state.assets)
    for values in candidates.values():
        chosen = values[0]
        assert store.layout.selected_text_path(chosen.asset_id, chosen.format).read_text().strip() == chosen.content


def test_tag_write_preserves_stale_other_selection(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    candidate = Candidate(asset_id="cms_tags", content="python", format=TextFormat.markdown)
    store.write_candidate(candidate)
    dashboard = DashboardContext(workspace=tmp_path)
    assert dashboard.select_candidate("cms_tags", str(candidate.candidate_id)) is None
    stale = store.read_state()
    save_custom_selection(store=store, workspace=stale, asset_id="title_detail", candidates=[], text="Preserve me")
    updated, error = write_selected_tags(
        store=EpisodeWorkspaceStore(tmp_path),
        workspace_state=stale,
        asset_id="cms_tags",
        tags=["synthetic"],
        max_tags=12,
    )
    assert error is None
    assert has_manual_selection_provenance(updated, "title_detail")
    assert next(a for a in updated.assets if a.asset_id == "cms_tags").selected_candidate_id is None


def test_same_asset_artifacts_and_metadata_share_lock(tmp_path: Path, monkeypatch: Any) -> None:
    import threading

    stores = [EpisodeWorkspaceStore(tmp_path), EpisodeWorkspaceStore(tmp_path)]
    initial = EpisodeWorkspace(episode_id="synthetic", root_dir=".")
    stores[0].write_state(initial)
    candidates = [
        Candidate(asset_id="title_detail", format=TextFormat.plain, content=text) for text in ["First", "Second"]
    ]
    for candidate in candidates:
        stores[0].write_candidate(candidate)
    contexts = [
        _ServerContext(
            store=store,
            candidates_by_asset={"title_detail": candidates},
            workspace_state=initial,
            session_token=SESSION_TOKEN,
        )
        for store in stores
    ]
    published, release, second_done = threading.Event(), threading.Event(), threading.Event()
    original = stores[0].write_selected_text

    def pause(*args: Any, **kwargs: Any) -> Path:
        path = original(*args, **kwargs)
        published.set()
        assert release.wait(HANG_GUARD_SECONDS)
        return path

    monkeypatch.setattr(stores[0], "write_selected_text", pause)
    errors: list[str | None] = []

    def select(index: int) -> None:
        errors.append(contexts[index].select_candidate("title_detail", str(candidates[index].candidate_id)))
        if index == 1:
            second_done.set()

    first, second = threading.Thread(target=select, args=(0,)), threading.Thread(target=select, args=(1,))
    first.start()
    assert published.wait(HANG_GUARD_SECONDS)
    second.start()
    try:
        second_done.wait(0.2)
    finally:
        release.set()
        first.join(HANG_GUARD_SECONDS)
        second.join(HANG_GUARD_SECONDS)
    assert errors == [None, None]
    selected = stores[0].read_state().assets[0].selected_candidate_id
    text = stores[0].layout.selected_text_path("title_detail", TextFormat.plain).read_text().strip()
    assert text == next(candidate.content for candidate in candidates if candidate.candidate_id == selected)


def test_stale_dashboard_delete_preserves_newer_selections(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    candidates = [Candidate(asset_id="description", content=text) for text in ["Old", "New"]]
    for candidate in candidates:
        store.write_candidate(candidate)
    dashboard = DashboardContext(workspace=tmp_path)
    assert dashboard.select_candidate("description", str(candidates[0].candidate_id)) is None
    other = _ServerContext(
        store=EpisodeWorkspaceStore(tmp_path),
        candidates_by_asset={"description": candidates},
        workspace_state=store.read_state(),
        session_token=SESSION_TOKEN,
    )
    assert other.select_candidate("description", str(candidates[1].candidate_id)) is None
    save_custom_selection(
        store=store, workspace=store.read_state(), asset_id="title_detail", candidates=[], text="Keep"
    )
    assert dashboard.delete_candidate("description", str(candidates[0].candidate_id)) is None
    current = store.read_state()
    assert has_manual_selection_provenance(current, "title_detail")
    assert (
        next(a for a in current.assets if a.asset_id == "description").selected_candidate_id
        == candidates[1].candidate_id
    )
    assert store.layout.selected_text_path("description", candidates[1].format).read_text().strip() == "New"


@pytest.mark.parametrize("concurrent_asset", ["title_detail", "description"])
def test_review_completion_preserves_concurrent_selection(
    tmp_path: Path,
    monkeypatch: Any,
    concurrent_asset: str,
) -> None:
    import threading

    from podcast_pipeline.fake_agent_runners import FakeCreatorRunner, FakeReviewerRunner
    from podcast_pipeline.review_loop_orchestrator import run_review_loop_orchestrator

    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    initial = EpisodeWorkspace(episode_id="synthetic", root_dir=".")
    store.write_state(initial)
    read, release, selection_done = threading.Event(), threading.Event(), threading.Event()
    original = EpisodeWorkspaceStore.read_selection_snapshot

    def pause_after_snapshot(self: EpisodeWorkspaceStore, *args: Any, **kwargs: Any) -> Any:
        # Pause after the review captured its selection generation and released
        # the workspace lock, so the concurrent selection deterministically lands
        # before the final in-lock comparison.
        snapshot = original(self, *args, **kwargs)
        if threading.current_thread().name == "synthetic-review":
            read.set()
            assert release.wait(HANG_GUARD_SECONDS)
        return snapshot

    monkeypatch.setattr(EpisodeWorkspaceStore, "read_selection_snapshot", pause_after_snapshot)
    failures: list[BaseException] = []

    def review() -> None:
        try:
            run_review_loop_orchestrator(
                workspace=tmp_path,
                asset_id="description",
                max_iterations=1,
                creator=FakeCreatorRunner(
                    layout=store.layout, replies=[{"done": True, "candidate": {"content": "Reviewed"}}]
                ),
                reviewer=FakeReviewerRunner(layout=store.layout, reviewer="synthetic", replies=[{"verdict": "ok"}]),
            )
        except BaseException as exc:
            failures.append(exc)

    def select() -> None:
        try:
            save_custom_selection(
                store=EpisodeWorkspaceStore(tmp_path),
                workspace=initial,
                asset_id=concurrent_asset,
                candidates=[],
                text="Concurrent",
            )
        except BaseException as exc:
            failures.append(exc)
        finally:
            selection_done.set()

    first = threading.Thread(target=review, name="synthetic-review")
    second = threading.Thread(target=select)
    first.start()
    assert read.wait(HANG_GUARD_SECONDS)
    second.start()
    try:
        assert selection_done.wait(HANG_GUARD_SECONDS)
    finally:
        release.set()
        first.join(HANG_GUARD_SECONDS)
        second.join(HANG_GUARD_SECONDS)
    assert not first.is_alive() and not second.is_alive()
    if concurrent_asset == "description":
        from podcast_pipeline.review_loop_orchestrator import ReviewSelectionConflict

        assert len(failures) == 1 and isinstance(failures[0], ReviewSelectionConflict)
    else:
        assert not failures
    current = store.read_state()
    assert has_manual_selection_provenance(current, concurrent_asset)
    description = next(a for a in current.assets if a.asset_id == "description")
    if concurrent_asset == "description":
        assert description.selected_candidate_id is None
        assert store.layout.selected_text_path("description", TextFormat.markdown).read_text().strip() == "Concurrent"
    else:
        assert description.selected_candidate_id is not None
        assert store.layout.selected_text_path("description", TextFormat.markdown).read_text().strip() == "Reviewed"


def test_nonconverged_review_keeps_published_candidate(tmp_path: Path) -> None:
    from podcast_pipeline.fake_agent_runners import FakeCreatorRunner, FakeReviewerRunner
    from podcast_pipeline.review_loop_orchestrator import run_review_loop_orchestrator

    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    candidate = Candidate(asset_id="description", content="Selected")
    store.write_candidate(candidate)
    dashboard = DashboardContext(workspace=tmp_path)
    assert dashboard.select_candidate("description", str(candidate.candidate_id)) is None
    run_review_loop_orchestrator(
        workspace=tmp_path,
        asset_id="description",
        max_iterations=1,
        creator=FakeCreatorRunner(
            layout=store.layout, replies=[{"done": False, "candidate": {"content": "Unfinished"}}]
        ),
        reviewer=FakeReviewerRunner(
            layout=store.layout, reviewer="synthetic", replies=[{"verdict": "changes_requested"}]
        ),
    )
    selected = store.read_state().assets[0]
    assert selected.selected_candidate_id == candidate.candidate_id
    assert any(c.candidate_id == candidate.candidate_id for c in selected.candidates)
    assert store.layout.selected_text_path("description", candidate.format).read_text().strip() == "Selected"
