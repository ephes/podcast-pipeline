from __future__ import annotations

import json
from collections.abc import Collection
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any

import typer

from podcast_pipeline.cms_api import (
    AUDIOS_PATH,
    EPISODE_DETAIL_PATH,
    EPISODE_TRANSCRIPT_PATH,
    EPISODES_PATH,
    PARENTS_PATH,
    POST_LOOKUP_PATH,
    CmsApiError,
    CmsGenerationActiveError,
    CmsOutcomeUnknownError,
    CmsRevisionConflictError,
    DjangoCastClient,
    SiteTranscript,
    audio_file_label,
    load_cms_token,
)
from podcast_pipeline.cms_compare import CmsPart, audio_fingerprint, differing_fields, fingerprint
from podcast_pipeline.cms_draft import (
    AUDIO_ID_PLACEHOLDER,
    CmsConfig,
    CmsConfigError,
    CmsDraftPlan,
    build_cms_draft_plan,
    load_cms_config,
    selected_slug,
)
from podcast_pipeline.cms_recovery import CmsDraftState, read_cms_draft_state, write_cms_draft_state
from podcast_pipeline.cms_transcript import length_problem
from podcast_pipeline.entrypoints.produce import ProduceInProgressError, produce_lock
from podcast_pipeline.file_inputs import sha256_regular_file
from podcast_pipeline.pick_core import SelectedTextUnreadable
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore, WorkspaceStoreError, exclusive_lock

_EPISODE_TYPE = "cast.Episode"
_PODCAST_TYPE = "cast.Podcast"
_DIARIZATION_LABELS = {"enabled": "Enabled", "disabled": "Disabled", "inherit": "Inherit"}


@dataclass
class _DraftRun:
    """Per-run context: the client, the workspace state and the manual steps that remain, in order."""

    client: DjangoCastClient
    store: EpisodeWorkspaceStore
    config: CmsConfig
    plan: CmsDraftPlan
    state: CmsDraftState
    steps: list[str]
    overwrite: frozenset[CmsPart] = frozenset()
    keep: frozenset[CmsPart] = frozenset()
    audio_revision: str | None = None
    """The Audio's ``metadata_revision`` as last reported; None on sites without one."""
    files_revision: str | None = None
    """The Audio's ``files_revision`` as last reported; None on sites without one."""
    transcript_problem: tuple[str, str] | None = None
    """Why the finished transcript cannot be sent for this Audio, and what to do."""
    transcript_base: str | None = None
    """The transcript revision to replace, when the workspace has not sent that one itself."""
    unknown_speakers: tuple[str, ...] = ()
    """Speakers of the workspace's transcript that the site knows no contributor for."""
    _audio_patch_supported: bool | None = None
    _transcript_methods: frozenset[str] | None = None

    def save(self, *, checkpoint: str | None = None, **changes: Any) -> None:
        state = replace(self.state, **changes)
        try:
            write_cms_draft_state(self.store, state)
        except OSError as exc:
            recovery = (
                f"{checkpoint} succeeded remotely, but could not checkpoint cms/draft.json. "
                if checkpoint
                else "Could not save CMS recovery state in cms/draft.json. "
            )
            raise CmsApiError(
                recovery + "Stop before rerunning. Repair local write access, then merge these confirmed fields "
                "into cms/draft.json (preserving its other fields): "
                + json.dumps(
                    {
                        "base_url": state.base_url,
                        "parent_id": state.parent_id,
                        **{key: None if key == "audio_edit_url" else value for key, value in changes.items()},
                    }
                )
            ) from exc
        self.state = state

    def audio_patch_supported(self, audio_id: int) -> bool:
        if self._audio_patch_supported is None:
            self._audio_patch_supported = self.client.supports_adding_audio_files(audio_id)
        return self._audio_patch_supported

    def transcript_methods(self, episode_id: int) -> frozenset[str]:
        if self._transcript_methods is None:
            self._transcript_methods = self.client.transcript_methods(episode_id)
        return self._transcript_methods

    @cached_property
    def audio_file_sha256(self) -> str:
        path = self.plan.audio.file.path
        try:
            return sha256_regular_file(path.resolve(), max_bytes=1 << 40)
        except (OSError, ValueError) as exc:
            raise CmsApiError(f"Could not read {path}: {exc}") from exc

    def audio_changed(self, audio: dict[str, Any], **changes: Any) -> None:
        """Remember the Audio's revisions after an own write.

        The write was bound to the files reported before it. They count as ours afterwards only if they did before.
        """
        if self.files_revision is not None and self.state.audio_files_revision == self.files_revision:
            changes["audio_files_revision"] = _revision(audio, "files_revision")
        self.read_revisions(audio)
        self.save(checkpoint=f"Update of Audio {audio['id']}", audio_revision=self.audio_revision, **changes)

    def read_revisions(self, audio: dict[str, Any] | None) -> None:
        self.audio_revision = _revision(audio, "metadata_revision")
        self.files_revision = _revision(audio, "files_revision")

    def other_recording(self, audio_id: int | None) -> str | None:
        """How the Audio of the draft is known not to be the recording this workspace uploaded."""
        ours, state = self.state.audio_files_revision, self.state
        if audio_id is None or self.files_revision is None or state.audio_id is None:
            return None
        if state.audio_id != audio_id:
            return f"the draft uses Audio {audio_id}, not Audio {state.audio_id} of this workspace"
        if ours is not None and ours != self.files_revision:
            return f"Audio {audio_id} no longer has just the files this workspace uploaded"
        return None

    @property
    def unknown_recording(self) -> bool:
        """Whether the site reports files that nothing ties to an upload of this workspace."""
        return self.files_revision is not None and self.state.audio_files_revision is None

    def audio_editor(self, audio_id: int) -> str:
        url = self.state.audio_edit_url if self.state.audio_id == audio_id else None
        return url or f"the Wagtail audio editor (Audio {audio_id})"


def run_cms_draft(
    *,
    workspace: Path,
    dry_run: bool,
    new_audio: bool = False,
    transcript: bool = False,
    overwrite: Collection[CmsPart] = (),
    keep: Collection[CmsPart] = (),
) -> None:
    if both := set(overwrite) & set(keep):
        raise typer.BadParameter(f"Use either --overwrite or --keep for {', '.join(sorted(both))}, not both.")
    if new_audio and CmsPart.text in keep:
        raise typer.BadParameter("--new-audio changes the episode, so it cannot be combined with --keep text.")
    store = EpisodeWorkspaceStore(workspace)
    try:
        if dry_run:
            config, plan = _load_plan(store, workspace)
            state = read_cms_draft_state(store, config)
            typer.echo(
                json.dumps(
                    _describe_plan(config, plan, state, new_audio=new_audio, transcript=transcript),
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return
        with _cms_lock(store), ExitStack() as production:
            # Taken before the plan: `podcast produce` must neither be half-way through
            # replacing outputs nor replace any planned file before the last upload.
            try:
                production.enter_context(produce_lock(store))
            except OSError as exc:
                raise typer.BadParameter(
                    f"Cannot take the production lock in {store.layout.auphonic_dir}: {exc}"
                ) from exc
            config, plan = _load_plan(store, workspace)
            token = load_cms_token(config.token_env)
            with DjangoCastClient(config.base_url, token) as client:
                run = _DraftRun(client, store, config, plan, read_cms_draft_state(store, config), steps=[])
                run.overwrite, run.keep = frozenset(overwrite), frozenset(keep)
                _create_or_update(run, new_audio=new_audio, transcript=transcript)
    except ProduceInProgressError as exc:
        raise typer.BadParameter(f"{exc}; retry `podcast cms-draft` after it finishes.") from exc
    except CmsApiError as exc:
        raise typer.BadParameter(str(exc)) from exc


def run_cms_publish(*, workspace: Path, yes: bool) -> None:
    store = EpisodeWorkspaceStore(workspace)
    episode_yaml = _read_episode_yaml(store, workspace)
    try:
        config = load_cms_config(episode_yaml)
        slug = selected_slug(workspace)
    except (CmsConfigError, SelectedTextUnreadable) as exc:
        raise typer.BadParameter(str(exc)) from exc
    try:
        token = load_cms_token(config.token_env)
        with _cms_lock(store), DjangoCastClient(config.base_url, token) as client:
            _publish(client, store, config, slug=slug, yes=yes)
    except CmsApiError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _read_episode_yaml(store: EpisodeWorkspaceStore, workspace: Path) -> dict[str, Any]:
    if not store.layout.episode_yaml.exists():
        raise typer.BadParameter(f"Missing episode.yaml in {workspace}")
    return store.read_episode_yaml()


def _load_plan(store: EpisodeWorkspaceStore, workspace: Path) -> tuple[CmsConfig, CmsDraftPlan]:
    episode_yaml = _read_episode_yaml(store, workspace)
    try:
        config = load_cms_config(episode_yaml)
        plan = build_cms_draft_plan(episode_yaml=episode_yaml, workspace=workspace, config=config)
    except (CmsConfigError, SelectedTextUnreadable) as exc:
        raise typer.BadParameter(str(exc)) from exc
    return config, plan


def _describe_plan(
    config: CmsConfig, plan: CmsDraftPlan, state: CmsDraftState, *, new_audio: bool, transcript: bool
) -> dict[str, Any]:
    parent: int | str = config.parent_id if config.parent_id is not None else f"<resolved from GET {PARENTS_PATH}>"
    bound = state.parent_id is not None and state.parent_id == config.parent_id
    local_audio_id = state.audio_id if bound and not new_audio else None
    return {
        "intent": {
            "audio": "force_upload" if new_audio else "reuse_or_upload",
            "local_audio_id": local_audio_id,
            "local_audio_attached": state.audio_attached if local_audio_id is not None else None,
            "transcript": (
                "requested"
                if transcript
                else "pending"
                if local_audio_id is not None and state.transcript_pending
                else "if_audio_uploaded"
            ),
            "remote_decisions": (
                "unresolved: parent verification, episode lookup, edits on the site, Audio availability "
                "and API capabilities"
            ),
            "recovery": (
                "blocked: stored podcast differs; explicitly reset cms/draft.json before a live run"
                if state.parent_id is not None
                and config.parent_id is not None
                and state.parent_id != config.parent_id
                and (state.episode_id or state.audio_id)
                else "local IDs remain subject to remote parent verification"
            ),
        },
        "base_url": config.base_url,
        "token_env": config.token_env,
        "lookup": {"path": POST_LOOKUP_PATH, "params": {"parent": parent, "slug": plan.slug}},
        "audio_upload": {
            "path": AUDIOS_PATH,
            "file": {plan.audio.file.field: str(plan.audio.file.path)},
            "fields": plan.audio.form_fields(),
        },
        "extra_audio_files": {item.field: str(item.path) for item in plan.extra_audio_files},
        "finished_transcript": (
            {
                "path": EPISODE_TRANSCRIPT_PATH,
                "file": str(plan.transcript.path),
                "mismatch": plan.transcript.mismatch,
                "sent_if": "the site takes finished transcripts and the Audio was uploaded from the file above",
            }
            if plan.transcript is not None
            else None
        ),
        "episode_create": {"path": EPISODES_PATH, "body": {"parent": {"id": parent}, **_dry_run_episode(plan)}},
        "episode_update": {
            "path": EPISODE_DETAIL_PATH,
            "body": {
                **_dry_run_episode(plan),
                "base_revision_id": "<latest_revision_id>",
                "require_unpublished": True,
            },
        },
        "contributors": plan.contributors_payload(),
        "create_contributors_if_missing": list(plan.contributor_profiles),
        "hosts_without_contributor": list(plan.unmapped_hosts),
    }


def _dry_run_episode(plan: CmsDraftPlan) -> dict[str, Any]:
    return plan.episode_payload(AUDIO_ID_PLACEHOLDER)


def _create_or_update(run: _DraftRun, *, new_audio: bool, transcript: bool) -> None:
    client, plan = run.client, run.plan
    parent_id = _resolve_parent(client, run.config)
    _validate_parent_binding(client, run.state, parent_id)
    run.state = replace(run.state, parent_id=parent_id)
    existing = _find_existing_episode(client, run.state, parent_id=parent_id, slug=plan.slug)
    if existing is not None:
        _refuse_live(existing)
    if plan.transcript_note:
        typer.echo(plan.transcript_note)

    # Everything that may stop the run because of an edit on the site is read before the first write.
    audio_id = None if new_audio else _reusable_audio_id(run.state, existing)
    audio = client.find_audio(audio_id) if audio_id is not None else None
    run.read_revisions(audio)
    run.transcript_problem = _transcript_problem(run, audio_id)
    _refuse_unknown_edits(run, existing, audio_id, audio, regenerate=transcript)

    audio_id, audio = _audio_for_draft(run, audio_id, audio)
    audio = _update_audio_metadata(run, audio_id, audio)
    _add_missing_formats(run, audio_id, audio)
    diarization_ready = _ensure_diarization(run, audio_id, audio)

    previous_audio_id = _podcast_audio_id(existing)
    episode = _write_episode(run, existing, audio_id)
    if previous_audio_id not in {None, audio_id} and _podcast_audio_id(episode) == audio_id:
        typer.echo(f"The previous Audio {previous_audio_id} is no longer used by the draft; delete it in Wagtail.")
    episode, contributors_ready = _ensure_contributors(run, episode)

    _finish_transcript(run, episode, audio_id, forced=transcript, ready=diarization_ready and contributors_ready)
    if run.unknown_speakers:
        # This run may have added the missing contributors.
        run.unknown_speakers = client.get_transcript(int(episode["id"]), audio_id=audio_id).unknown_speakers
    if run.unknown_speakers:
        run.steps.append(
            f"Assign the speakers {', '.join(run.unknown_speakers)} to people in the transcript of Audio {audio_id} "
            "(the site did not find them among the episode's contributors by name)."
        )
    typer.echo(f"Preview: {client.absolute_url(episode.get('preview_url'))}")
    typer.echo(f"Edit:    {client.absolute_url(episode.get('edit_url'))}")
    typer.echo("Nothing was published. Publish with `podcast cms-publish` after checking the preview.")
    _report_steps(run.steps)


def _write_episode(run: _DraftRun, existing: dict[str, Any] | None, audio_id: int) -> dict[str, Any]:
    """Create the draft or bring its text to the workspace copy; an unchanged one gets no new revision."""
    slug = run.plan.slug
    if existing is not None and CmsPart.text in run.keep:
        run.save(episode_id=int(existing["id"]), audio_attached=True)
        typer.echo(f"Left the text of draft episode {existing['id']} as it is on the site.")
        return existing
    payload = run.plan.episode_payload(audio_id)
    sent = fingerprint(payload)
    _revalidate_plan(run)
    if existing is None:
        episode = run.client.create_episode({"parent": {"id": run.state.parent_id}, **payload})
        action = "Created"
    elif (
        run.state.episode_sent == sent
        if _is_known(run.state, existing)
        # An earlier run may have stopped before the answer to its own write arrived.
        else not _edited_text(run, existing, audio_id)
    ):
        episode, action = existing, "Nothing to change in"
    else:
        episode = run.client.update_episode(
            int(existing["id"]), payload, base_revision_id=int(existing["latest_revision_id"])
        )
        action = "Updated"
    run.save(
        checkpoint=f"{action} episode {episode['id']}" if episode is not existing else None,
        episode_id=int(episode["id"]),
        audio_attached=True,
        episode_revision=int(episode["latest_revision_id"]),
        episode_sent=sent,
    )
    typer.echo(f"{action} draft episode {episode['id']} ({slug}).")
    return episode


def _is_known(state: CmsDraftState, episode: dict[str, Any]) -> bool:
    return (state.episode_id, state.episode_revision) == (episode["id"], episode["latest_revision_id"])


def _refuse_unknown_edits(
    run: _DraftRun,
    existing: dict[str, Any] | None,
    audio_id: int | None,
    audio: dict[str, Any] | None,
    *,
    regenerate: bool,
) -> None:
    """Stop before the first write when the site has something this workspace neither sent nor has."""
    other = run.other_recording(audio_id)
    if audio_id is not None and other is not None and CmsPart.audio not in run.keep:
        raise CmsApiError(
            f"Nothing was sent, because {other}: {run.audio_editor(audio_id)}\n"
            "Somebody may have changed the recording there, or an earlier run added a format and ended before the "
            "answer of the site arrived. The chapter marks and the transcript of this workspace may "
            "not fit that recording. `--new-audio` uploads the recording of this workspace with both as a new Audio. "
            "`--keep audio` leaves the Audio as it is and sends the rest without the transcript."
        )
    edits: dict[CmsPart, str] = {}
    if existing is not None:
        attached = audio_id is not None and _podcast_audio_id(existing) == audio_id
        edit_url = run.client.absolute_url(existing.get("edit_url"))
        if CmsPart.text in run.keep and not attached:
            which = "a new Audio" if audio_id is None else f"the uploaded Audio {audio_id}"
            raise CmsApiError(
                f"--keep text leaves the draft unchanged, but it does not use {which} yet. Choose the Audio in "
                f"{edit_url}, or run without --keep text."
            )
        if not _is_known(run.state, existing) and (fields := _edited_text(run, existing, audio_id)):
            edits[CmsPart.text] = (
                f"episode {existing['id']}, differs from the workspace in {', '.join(fields)}: {edit_url}"
            )
        if attached and _edited_transcript(run, int(existing["id"]), int(audio_id or 0), regenerate=regenerate):
            edits[CmsPart.transcript] = f"transcript of Audio {audio_id}, open it from {edit_url}"
    if audio_id is not None and audio is not None and _edited_audio(run, audio_id, audio):
        edits[CmsPart.audio] = (
            f"title, subtitle, chapter marks or speaker separation of Audio {audio_id}: {run.audio_editor(audio_id)}"
        )
        if run.unknown_recording:
            edits[CmsPart.audio] += (
                "\n    Nothing shows which recording this Audio has. Replace its chapter marks only if it is yours."
            )
    edits = {part: text for part, text in edits.items() if part not in run.overwrite | run.keep}
    if not edits:
        return
    lines = "\n".join(f"  {part}: {text}" for part, text in edits.items())
    raise CmsApiError(
        "Nothing was sent, because the site has something this workspace did not send:\n"
        f"{lines}\n"
        "Somebody may have edited it there, or an earlier run ended before the answer of the site arrived. Copy what "
        "you want to keep into the workspace, then replace the part on the site with `--overwrite "
        f"{next(iter(edits))}`. Or leave it as it is and send the rest with `--keep {next(iter(edits))}`."
    )


def _edited_text(run: _DraftRun, existing: dict[str, Any], audio_id: int | None) -> list[str]:
    """The fields of an unknown revision that differ from the workspace."""
    # --new-audio (no audio_id yet) replaces the Audio anyway.
    payload = run.plan.episode_payload(audio_id or _podcast_audio_id(existing) or "")
    fields = differing_fields(existing, payload)
    # Credits are only ever added, so somebody removed here by hand would come back.
    if "contributors" in existing:
        credited = _contributor_refs(existing["contributors"])
        slugs = {ref["slug"] for ref in credited}
        removed = bool(credited) or run.state.episode_id is not None
        if removed and any(ref.slug not in slugs for ref in run.plan.contributors):
            fields.append("contributors")
    return fields


def _edited_audio(run: _DraftRun, audio_id: int, audio: dict[str, Any]) -> bool:
    revision, state = _revision(audio, "metadata_revision"), run.state
    known = state.audio_id == audio_id
    if revision is None or (known and state.audio_revision == revision and not run.unknown_recording):
        return False
    sent = state.audio_sent if known and not run.unknown_recording else None
    ours = {audio_fingerprint(run.plan.audio.form_fields()), sent}
    same_mode = bool(audio.get("transcript_diarization_mode") == run.config.transcript_diarization)
    return audio_fingerprint(audio) not in ours or not same_mode


def _edited_transcript(run: _DraftRun, episode_id: int, audio_id: int, *, regenerate: bool) -> bool:
    """Whether the transcript to replace is one this workspace did not send."""
    finished = run.plan.transcript if run.transcript_problem is None else None
    if (finished is None and not regenerate) or CmsPart.transcript in run.keep:
        return False
    if "PUT" not in run.transcript_methods(episode_id):
        return False
    stored = run.client.get_transcript(episode_id, audio_id=audio_id)
    remote = stored.revision
    known = (run.state.transcript_revision if run.state.audio_id == audio_id else None) or ""
    if remote == known:
        run.unknown_speakers = stored.unknown_speakers
        return False
    if CmsPart.transcript in run.overwrite:
        run.transcript_base = remote
        return False
    if (
        finished is None
        or not remote
        or (known and run.state.transcript_sha256 == finished.sha256)
        or run.state.audio_files_revision is None
    ):
        return True
    # Maybe an own write whose answer was lost: the site confirms an identical file and refuses anything else.
    _revalidate_plan(run)
    try:
        stored, _ = _put_transcript(run, episode_id, audio_id=audio_id, base_revision=known)
    except CmsRevisionConflictError:
        return True
    except CmsGenerationActiveError:
        return False  # Reported when it is sent.
    _transcript_sent(run, stored, audio_id=audio_id)
    return False


def _revalidate_plan(run: _DraftRun) -> None:
    try:
        current = _load_plan(run.store, run.store.layout.root)
    except (typer.BadParameter, OSError, ValueError, WorkspaceStoreError) as exc:
        raise CmsApiError(
            "CMS inputs changed during setup; retry after checking local selections/config. "
            "Any uploaded Audio remains checkpointed in cms/draft.json."
        ) from exc
    if current != (run.config, run.plan):
        raise CmsApiError(
            "CMS inputs changed during setup; retry after checking local selections/config. "
            "Any uploaded Audio remains checkpointed in cms/draft.json."
        )


def _resolve_parent(client: DjangoCastClient, config: CmsConfig) -> int:
    parents = client.list_parents()
    podcasts = [parent for parent in parents if parent.get("type") == _PODCAST_TYPE]
    if config.parent_id is not None:
        if not any(parent.get("id") == config.parent_id for parent in podcasts):
            raise CmsApiError(
                f"cms.parent_id {config.parent_id} is not a podcast this token can add episodes to "
                f"({_describe_parents(podcasts)})."
            )
        return config.parent_id
    if config.parent_title is not None:
        podcasts = [parent for parent in podcasts if parent.get("title") == config.parent_title]
    if len(podcasts) != 1:
        raise CmsApiError(
            "Set cms.parent_id (or cms.parent_title) to the podcast page for new episodes; "
            f"GET {PARENTS_PATH} offers {_describe_parents(podcasts)}."
        )
    return int(podcasts[0]["id"])


def _describe_parents(parents: list[dict[str, Any]]) -> str:
    if not parents:
        return "no matching podcast"
    return ", ".join(f"{parent.get('id')}: {parent.get('title')}" for parent in parents)


def _find_existing_episode(
    client: DjangoCastClient, state: CmsDraftState, *, parent_id: int, slug: str
) -> dict[str, Any] | None:
    """The draft this workspace created (by stored id, which survives slug changes), else one with ``slug``."""
    if state.episode_id is not None:
        episode = client.get_episode(state.episode_id)
        if episode is not None and _parent_id(episode) == parent_id:
            return episode
        reason = "no longer exists on the site" if episode is None else "belongs to another podcast"
        raise CmsApiError(
            f"Episode {state.episode_id}, which this workspace created, {reason}. Nothing new was created. To start "
            "over with a new episode, explicitly reset by moving cms/draft.json to a backup after recording any "
            f"unattached Audio ID (stored Audio: {state.audio_id or 'none'})."
        )
    post = client.find_post(parent_id=parent_id, slug=slug)
    if post is None:
        return None
    if post.get("type") != _EPISODE_TYPE:
        raise CmsApiError(f"Slug {slug!r} is already used by a {post.get('type')} page ({post.get('edit_url')}).")
    episode = client.get_episode(int(post["id"]))
    if episode is None:
        raise CmsApiError(f"Episode {post['id']} with slug {slug!r} disappeared while it was read; re-run.")
    if episode["id"] != post["id"] or _parent_id(episode) != parent_id or episode.get("slug") != slug:
        raise CmsApiError("Slug lookup changed while reading episode details. Check the draft in Wagtail and re-run.")
    return episode


def _parent_id(episode: dict[str, Any]) -> int | None:
    parent = episode.get("parent")
    parent_id = parent.get("id") if isinstance(parent, dict) else None
    return parent_id if type(parent_id) is int and parent_id > 0 else None


def _refuse_live(episode: dict[str, Any]) -> None:
    if episode.get("live"):
        raise CmsApiError(
            f"Episode {episode.get('id')} ({episode.get('slug')}) is already published; cms-draft only changes "
            f"unpublished drafts. Edit it in Wagtail: {episode.get('edit_url')}"
        )
    if episode.get("status") == "scheduled":
        raise CmsApiError(
            f"Episode {episode.get('id')} ({episode.get('slug')}) is scheduled for publication; cms-draft only "
            f"changes unscheduled drafts. Edit it in Wagtail: {episode.get('edit_url')}"
        )


def _reusable_audio_id(state: CmsDraftState, existing: dict[str, Any] | None) -> int | None:
    # An Audio uploaded by a run whose episode request then failed wins over the one the draft still has.
    unattached = state.audio_id if not state.audio_attached else None
    return unattached or _podcast_audio_id(existing) or state.audio_id


def _revision(audio: dict[str, Any] | None, name: str) -> str | None:
    revision = audio.get(name) if audio is not None else None
    return revision if isinstance(revision, str) and revision else None


def _audio_for_draft(
    run: _DraftRun, audio_id: int | None, audio: dict[str, Any] | None
) -> tuple[int, dict[str, Any] | None]:
    """Return the Audio id for the draft and what the API reports about it (``None`` when it cannot be read)."""
    state = run.state
    if audio_id is not None:
        typer.echo(f"Reusing Audio {audio_id}. Its sound file stays as uploaded; --new-audio uploads the file again.")
        if audio is None:
            typer.echo(
                f"Audio {audio_id} is not in the editor audio list; its files and diarization mode are unknown."
            )
        edit_url = _audio_edit_url(run, audio)
        if state.audio_id == audio_id:
            if edit_url is not None and edit_url != state.audio_edit_url:
                run.save(audio_edit_url=edit_url)
        else:
            run.save(
                **_NO_AUDIO, audio_id=audio_id, audio_edit_url=edit_url, audio_attached=True, transcript_pending=False
            )
        return audio_id, audio

    if state.audio_id is not None and not state.audio_attached:
        typer.echo(
            f"Audio {state.audio_id} was uploaded earlier but never attached to the draft; delete it in Wagtail."
        )
    upload = run.plan.audio
    if upload.diarization_mode == "enabled" and not run.client.supports_upload_diarization_mode(
        "enabled", collection=upload.collection
    ):
        # Uploading with "enabled" fails today; upload with the site default and set the mode afterwards.
        upload = replace(upload, diarization_mode=None)
    sha256 = run.audio_file_sha256
    _revalidate_plan(run)  # the remote lookups took time: the file must still be the verified download
    typer.echo(f"Uploading {audio_file_label(upload.file)} to {AUDIOS_PATH} ...")
    try:
        audio = run.client.upload_audio(upload)
    except CmsOutcomeUnknownError as exc:
        raise CmsApiError(
            f"{exc}\nThe site may have stored the Audio although no usable answer arrived. A re-run uploads the file "
            "again, so an unused Audio can remain: delete it in the Audio list in Wagtail."
        ) from exc
    audio_id = int(audio["id"])
    run.read_revisions(audio)
    # Remember the Audio and its pending work before the episode request: if that fails, a re-run attaches this
    # Audio instead of uploading again, and still adds its formats and starts (or lists) its transcript.
    run.save(
        checkpoint=f"Upload of Audio {audio_id}",
        **{
            **_NO_AUDIO,
            "audio_id": audio_id,
            "audio_edit_url": _audio_edit_url(run, audio),
            "audio_attached": False,
            "transcript_pending": True,
            "audio_generation": run.plan.audio_generation,
            "audio_sha256": sha256,
            "audio_revision": run.audio_revision,
            "audio_files_revision": run.files_revision,
            "audio_sent": audio_fingerprint(run.plan.audio.form_fields()),
        },
    )
    typer.echo(f"Uploaded Audio {audio_id}.")
    return audio_id, audio


_NO_AUDIO: dict[str, Any] = dict.fromkeys(
    (
        "audio_generation",
        "audio_sha256",
        "audio_revision",
        "audio_files_revision",
        "audio_sent",
        "transcript_revision",
    )
)
"""What ``cms/draft.json`` knows about one Audio, forgotten when the draft gets another one."""


def _update_audio_metadata(run: _DraftRun, audio_id: int, audio: dict[str, Any] | None) -> dict[str, Any] | None:
    """Send a changed title, subtitle or chapter marks to the Audio the draft already uses."""
    fields = run.plan.audio.form_fields()
    wanted = audio_fingerprint(fields)
    if CmsPart.audio in run.keep:
        typer.echo(f"Left Audio {audio_id} as it is on the site.")
        return audio
    if audio is None or run.audio_revision is None:
        if run.state.audio_sent is None:
            typer.echo(
                f"The title, subtitle and chapter marks of Audio {audio_id} stay as uploaded: this site's editor API "
                "cannot change them safely."
            )
        elif run.state.audio_sent != wanted:
            run.steps.append(
                f"Unless you already did, enter the changed title, subtitle and chapter marks in "
                f"{run.audio_editor(audio_id)} (this site's editor API cannot change them safely): "
                f"{fields['title']!r}, {fields['subtitle']!r}, chapter marks {fields['chaptermarks']!r}"
            )
        return audio
    if run.state.audio_revision == run.audio_revision and run.state.audio_sent == wanted:
        return audio
    if audio_fingerprint(audio) == wanted:
        run.save(audio_revision=run.audio_revision, audio_sent=wanted)
        return audio
    _revalidate_plan(run)
    changed = {name: fields[name] for name in ("title", "subtitle", "chaptermarks")}
    audio = run.client.update_audio(
        audio_id, changed, base_revision=run.audio_revision, base_files_revision=run.files_revision
    )
    run.audio_changed(audio, audio_sent=wanted)
    typer.echo(f"Updated title, subtitle and chapter marks of Audio {audio_id}.")
    return audio


def _audio_edit_url(run: _DraftRun, audio: dict[str, Any] | None) -> str | None:
    return run.client.absolute_url(audio.get("edit_url")) if audio is not None else None


def _podcast_audio_id(episode: dict[str, Any] | None) -> int | None:
    if episode is None:
        return None
    audio = episode.get("podcast_audio")
    if isinstance(audio, dict) and isinstance(audio.get("id"), int):
        return int(audio["id"])
    return None


def _add_missing_formats(run: _DraftRun, audio_id: int, audio: dict[str, Any] | None) -> None:
    """Add the further formats the Audio confirmably lacks; list a check when its files cannot be read."""
    if CmsPart.audio in run.keep:
        return
    extra = run.plan.extra_audio_files
    generation = run.plan.audio_generation
    if generation is not None and (run.state.audio_id != audio_id or run.state.audio_generation != generation):
        # Formats of the current download must not join an MP3 from another (or an unknown) download,
        # and even without further formats the draft still plays the older MP3.
        run.steps.append(
            f"Audio {audio_id} was not uploaded from the current Auphonic download and MP3, so no further formats "
            "were added to it. Even a repeat download gets a new timestamp. Check the existing Audio in Wagtail "
            "first. If you need another Audio, run `podcast cms-draft --new-audio` to upload the current MP3 "
            "and its formats, "
            f"then follow that run's steps instead of the remaining steps for Audio {audio_id}."
        )
        return
    if extra and audio is not None and run.unknown_recording:
        if any(not audio.get(item.field) for item in extra):
            run.steps.append(
                f"No further formats were added to Audio {audio_id}, because nothing shows that it has the recording "
                "of this workspace. If you need them, run `podcast cms-draft --new-audio`."
            )
        return
    if not extra:
        return
    if audio is None:
        # Uploading blindly could replace files that are already there.
        files = "; ".join(f"{audio_file.field.upper()}: {audio_file.path}" for audio_file in extra)
        run.steps.append(
            f"Check that {run.audio_editor(audio_id)} has the further audio formats and add the missing ones, one "
            f"file per field (the editor API does not report the files of Audio {audio_id}): {files}"
        )
        return
    missing = tuple(item for item in extra if not audio.get(item.field))
    if not missing:
        return
    if run.audio_patch_supported(audio_id):
        for audio_file in missing:
            _revalidate_plan(run)
            typer.echo(f"Adding {audio_file_label(audio_file)} to Audio {audio_id} ...")
            run.audio_changed(
                run.client.add_audio_file(
                    audio_id, audio_file, base_revision=run.audio_revision, base_files_revision=run.files_revision
                )
            )
        return
    files = "; ".join(f"{audio_file.field.upper()}: {audio_file.path}" for audio_file in missing)
    run.steps.append(
        f"Add the further audio formats in {run.audio_editor(audio_id)}, one file per field, and save "
        f"(the editor API cannot add files to an Audio yet): {files}"
    )


def _ensure_diarization(run: _DraftRun, audio_id: int, audio: dict[str, Any] | None) -> bool:
    """Bring the Audio to the configured diarization mode; return whether it is confirmed ``enabled``."""
    wanted = run.plan.audio.diarization_mode or "enabled"
    reported = audio.get("transcript_diarization_mode") if audio is not None else None
    current = reported if isinstance(reported, str) else None
    label = _DIARIZATION_LABELS.get(wanted, wanted)
    if CmsPart.audio in run.keep:
        return current == "enabled"
    if current is None:
        run.steps.append(
            f'Check that "Transcript diarization mode" is {label} in {run.audio_editor(audio_id)} (the editor API '
            f"does not report the mode of Audio {audio_id})."
        )
        return False
    if current != wanted:
        if not run.audio_patch_supported(audio_id):
            run.steps.append(
                f'Set "Transcript diarization mode" to {label} in {run.audio_editor(audio_id)} and save (the '
                f"upload API does not accept {wanted!r} yet; the Audio has {current!r}, and with Inherit the "
                "site's Voxhelm settings decide, which can mean no speaker labels)."
            )
            return False
        updated = run.client.update_audio(
            audio_id,
            {"transcript_diarization_mode": wanted},
            base_revision=run.audio_revision,
            base_files_revision=run.files_revision,
        )
        run.audio_changed(updated)
        stored = updated.get("transcript_diarization_mode")
        if stored != wanted:
            run.steps.append(
                f'Set "Transcript diarization mode" to {label} in {run.audio_editor(audio_id)} and save (the editor '
                f"API did not store it; Audio {audio_id} reports {stored!r})."
            )
            return False
        current = wanted
        typer.echo(f"Set the transcript diarization mode of Audio {audio_id} to {wanted}.")
    return current == "enabled"


def _ensure_contributors(run: _DraftRun, episode: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Credit the episode's hosts as contributors; return the episode and whether that is confirmed complete.

    Credits already on the draft may have been added or changed in Wagtail, so they stay as they are.
    """
    plan = run.plan
    edit_url = run.client.absolute_url(episode.get("edit_url"))
    if not plan.hosts_listed:
        run.steps.append(
            f"Add the episode's speakers in the Contributors section of {edit_url} and save the draft (episode.yaml "
            "lists no hosts; list them under hosts and map them in cms.contributors to automate this)."
        )
        return episode, False
    complete = True
    if plan.unmapped_hosts:
        run.steps.append(
            f"Credit {', '.join(plan.unmapped_hosts)} in the Contributors section of {edit_url} (no "
            "cms.contributors entry maps them to a django-cast contributor; add one to automate this, without it a "
            "re-run cannot confirm the credit)."
        )
        complete = False
    wanted = plan.contributors_payload()
    if not wanted:
        return episode, complete
    if "contributors" not in episode:
        run.steps.append(
            f"Add the contributors in the Contributors section of {edit_url} and save the draft (the editor API "
            "cannot set contributors yet; the transcript uses them for the speakers): "
            f"{_describe_contributors(wanted)}"
        )
        return episode, False
    credited = _contributor_refs(episode["contributors"])
    missing = _missing_contributors(credited, wanted)
    if missing and CmsPart.text in run.keep:
        run.steps.append(
            f"Add {_describe_contributors(missing)} in the Contributors section of {edit_url} if they belong to the "
            "episode (--keep text leaves the draft as it is)."
        )
        return episode, False
    if missing:
        # The API replaces the whole list, so the existing credits have to be sent along.
        wanted = [*credited, *missing]
        for profile in plan.contributor_profiles:
            if not run.client.has_contributor(profile["slug"]):
                _revalidate_plan(run)
                run.client.create_contributor(profile)
                typer.echo(f"Confirmed contributor: {profile['slug']}.")
        _revalidate_plan(run)
        episode = run.client.update_episode(
            int(episode["id"]),
            {"contributors": wanted},
            base_revision_id=int(episode["latest_revision_id"]),
        )
        run.save(
            checkpoint=f"Contributors of episode {episode['id']}", episode_revision=int(episode["latest_revision_id"])
        )
        stored = _contributor_refs(episode.get("contributors"))
        if stored != wanted:
            run.steps.append(
                f"Add the contributors in the Contributors section of {edit_url} and save the draft (the editor API "
                f"did not store them; it returned {_describe_contributors(stored) or 'none'}): "
                f"{_describe_contributors(wanted)}"
            )
            return episode, False
        typer.echo(f"Set contributors: {_describe_contributors(wanted)}.")
    return episode, complete


def _missing_contributors(credited: list[dict[str, str]], wanted: list[dict[str, str]]) -> list[dict[str, str]]:
    """The wanted people without any credit; a different role on the draft is kept and reported."""
    credited_slugs = {ref["slug"] for ref in credited}
    for ref in wanted:
        if ref["slug"] in credited_slugs and ref not in credited:
            typer.echo(
                f"Kept the role of {ref['slug']} from the draft, not {ref['role']}; change it in Wagtail if needed."
            )
    return [ref for ref in wanted if ref["slug"] not in credited_slugs]


def _contributor_refs(value: object) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        contributor = item.get("contributor")
        slug = contributor.get("slug") if isinstance(contributor, dict) else item.get("slug")
        refs.append({"slug": str(slug), "role": str(item.get("role"))})
    return refs


def _describe_contributors(refs: list[dict[str, str]]) -> str:
    return ", ".join(f"{ref['slug']} ({ref['role']})" for ref in refs)


def _transcript_problem(run: _DraftRun, audio_id: int | None) -> tuple[str, str] | None:
    """Why the times of the finished transcript are not known to fit the Audio (None: to be uploaded now)."""
    finished, state = run.plan.transcript, run.state
    if finished is None:
        return None
    audio_file = run.plan.audio.file.path
    if state.audio_sha256 is not None:
        same_file = state.audio_sha256 == run.audio_file_sha256
    else:
        same_file = state.audio_generation is not None and state.audio_generation == run.plan.audio_generation
    if run.unknown_recording:
        same_file = False  # Uploaded before the site reported its files: they may have been replaced since.
    other = run.other_recording(audio_id)
    problem = finished.mismatch or length_problem(finished, audio_file)
    if (
        not finished.same_download
        and state.transcript_sha256 == finished.sha256
        and state.transcript_audio_sha256 != run.audio_file_sha256
    ):
        problem = f"it was already sent for another audio file and has not changed since, unlike {audio_file.name}"
    if audio_id is not None and (other is not None or not (state.audio_id == audio_id and same_file)):
        origin = other or f"nothing shows that Audio {audio_id} was uploaded from {audio_file.name}"
        upload = f"`podcast cms-draft --new-audio` to upload {audio_file.name}"
        if problem is not None:
            remedy = (
                f"Name a transcript made from {audio_file.name} in cms.transcript_file, then run {upload} with it."
            )
            return f"{origin}, and {problem}", remedy
        remedy = f"Run {upload} with its transcript."
        if state.audio_id != audio_id or state.audio_sha256 is None:
            remedy += f" Or, if Audio {audio_id} is that file, upload {finished.path.name} by hand for it in Wagtail."
        return origin, remedy
    if problem is None:
        return None
    return problem, (
        f"Name a transcript made from {audio_file.name} in cms.transcript_file and re-run, or have the site generate "
        "one with --transcript."
    )


def _put_transcript(
    run: _DraftRun, episode_id: int, *, audio_id: int, base_revision: str
) -> tuple[SiteTranscript, bool]:
    """Send the finished transcript for the files this workspace uploaded, never for the ones read just now."""
    finished, files = run.plan.transcript, run.state.audio_files_revision
    assert finished is not None and files is not None
    return run.client.put_transcript(
        episode_id, finished, audio_id=audio_id, base_files_revision=files, base_revision=base_revision
    )


def _transcript_sent(run: _DraftRun, stored: SiteTranscript, *, audio_id: int) -> None:
    finished = run.plan.transcript
    assert finished is not None
    run.transcript_base = None
    run.save(
        checkpoint=f"Transcript of Audio {audio_id}",
        transcript_revision=stored.revision,
        transcript_sha256=finished.sha256,
        transcript_audio_sha256=run.audio_file_sha256,
        transcript_pending=False,
    )
    run.unknown_speakers = stored.unknown_speakers


def _finish_transcript(run: _DraftRun, episode: dict[str, Any], audio_id: int, *, forced: bool, ready: bool) -> None:
    """Send the finished transcript where the site takes one, else have the site generate it."""
    episode_id, finished = int(episode["id"]), run.plan.transcript
    if CmsPart.transcript in run.keep:
        run.save(transcript_pending=False)
        typer.echo("Left the transcript as it is on the site.")
        return
    if finished is None:
        _start_transcript(run, episode, audio_id, forced=forced, ready=ready)
        return
    if "PUT" not in run.transcript_methods(episode_id):
        advice = (
            f"To use it, upload it by hand for Audio {audio_id} in Wagtail."
            if run.transcript_problem is None
            else f"Upload it by hand only if you know that it fits Audio {audio_id}: {run.transcript_problem[0]}."
        )
        typer.echo(
            f"The editor API of this site takes no finished transcripts, so {finished.path.name} was not sent. "
            f"{advice}"
        )
        _start_transcript(run, episode, audio_id, forced=forced, ready=ready)
        return
    if run.transcript_problem is None and run.state.audio_files_revision is None:
        run.transcript_problem = (
            f"the site did not report which files Audio {audio_id} got (files_revision)",
            f"Upload {finished.path.name} by hand for Audio {audio_id} in Wagtail if it fits that recording.",
        )
    if run.transcript_problem is not None:
        problem, remedy = run.transcript_problem
        typer.echo(f"The finished transcript {finished.path.name} was not sent: {problem}.")
        if forced:
            _start_transcript(run, episode, audio_id, forced=forced, ready=ready)
            return
        run.steps.append(remedy)
        return
    if forced:
        typer.echo("--transcript is not needed: the finished transcript is used instead of generating one.")
    if (
        run.transcript_base is None
        and run.state.transcript_revision is not None
        and run.state.transcript_sha256 == finished.sha256
    ):
        typer.echo("Transcript: unchanged.")
        return
    base = run.transcript_base if run.transcript_base is not None else run.state.transcript_revision or ""
    _revalidate_plan(run)
    try:
        stored, changed = _put_transcript(run, episode_id, audio_id=audio_id, base_revision=base)
    except CmsGenerationActiveError:
        run.steps.append(
            f"Re-run `podcast cms-draft` later: the site is generating a transcript for Audio {audio_id} and takes "
            f"{finished.path.name} only after that. Then --overwrite transcript replaces the generated one."
        )
        return
    _transcript_sent(run, stored, audio_id=audio_id)
    names = "" if finished.has_speakers else " It has no speaker names."
    typer.echo(f"{'Sent' if changed else 'The site already has'} the transcript {finished.path.name}.{names}")


def _start_transcript(run: _DraftRun, episode: dict[str, Any], audio_id: int, *, forced: bool, ready: bool) -> None:
    """Start the transcript of a new Audio (or on --transcript) once speaker labels are ensured."""
    if not (forced or run.state.transcript_pending):
        typer.echo("Transcript: not requested (the Audio was reused); pass --transcript to start it.")
        return
    episode_id = int(episode["id"])
    edit_url = run.client.absolute_url(episode.get("edit_url"))
    if not forced and "PUT" in run.transcript_methods(episode_id):
        if run.client.get_transcript(episode_id, audio_id=audio_id).revision:
            run.save(transcript_pending=False)
            typer.echo("Transcript: the site already has one.")
            return
    supported = "POST" in run.transcript_methods(episode_id)
    if ready and supported:
        if not run.state.transcript_pending:
            run.save(transcript_pending=True, transcript_revision=None)
        receipt = run.client.start_transcript_generation(episode_id)
        run.save(checkpoint=f"Transcript generation for episode {episode_id}", transcript_pending=False)
        run.unknown_speakers = ()  # Those of the transcript that is being replaced.
        if receipt["enqueued"]:
            typer.echo("Transcript generation enqueued (Voxhelm).")
        else:
            typer.echo("Transcript generation already active (Voxhelm).")
        return
    if ready:
        run.steps.append(
            f'Click "Generate transcript" in {edit_url} (the editor API cannot start transcript generation yet).'
        )
        run.save(transcript_pending=False)
        return
    reason = (
        "not started automatically: speaker labels need diarization mode Enabled on the Audio and the episode's "
        "contributors"
    )
    if supported:
        # Keep it pending: a re-run starts it once the steps above are done.
        run.steps.append(
            f'Then click "Generate transcript" in {edit_url} ({reason}). If you completed the workspace instead of '
            "the page, re-run `podcast cms-draft`."
        )
        run.save(transcript_pending=True)
        return
    run.steps.append(f'Then click "Generate transcript" in {edit_url} ({reason}).')
    run.save(transcript_pending=False)


def _report_steps(steps: list[str]) -> None:
    if not steps:
        typer.echo("No manual steps remain.")
        return
    typer.echo("Remaining manual steps in Wagtail, in this order:")
    for number, step in enumerate(steps, start=1):
        typer.echo(f"  {number}. {step}")


def _publish(
    client: DjangoCastClient,
    store: EpisodeWorkspaceStore,
    config: CmsConfig,
    *,
    slug: str,
    yes: bool,
) -> None:
    state = read_cms_draft_state(store, config)
    parent_id = _resolve_parent(client, config)
    _validate_parent_binding(client, state, parent_id)
    episode = _find_existing_episode(client, state, parent_id=parent_id, slug=slug)
    if episode is None:
        raise CmsApiError(f"No draft episode {slug!r} found; run `podcast cms-draft` first.")
    if episode.get("status") == "live":
        raise CmsApiError(f"Episode {episode['id']} ({episode.get('slug')}) is already live without a newer draft.")
    if _podcast_audio_id(episode) is None:
        raise CmsApiError(f"Episode {episode['id']} has no podcast audio; run `podcast cms-draft` first.")
    typer.echo(f"Episode {episode['id']}: {episode.get('title')}")
    typer.echo(f"  slug: {episode.get('slug')}, status: {episode.get('status')}, audio: {_podcast_audio_id(episode)}")
    typer.echo(f"  preview: {client.absolute_url(episode.get('preview_url'))}")
    if not yes and not typer.confirm("Publish this episode on the live site now?", default=False):
        typer.echo("Not published.")
        raise typer.Exit(code=1)
    published = client.publish_episode(int(episode["id"]), revision_id=int(episode["latest_revision_id"]))
    typer.echo(f"Published episode {published.get('id')}: {client.absolute_url(published.get('public_url'))}")


def _validate_parent_binding(client: DjangoCastClient, state: CmsDraftState, parent_id: int) -> None:
    if state.episode_id is None and state.audio_id is None:
        return
    if state.parent_id is not None:
        if state.parent_id == parent_id:
            return
    elif state.episode_id is not None:
        episode = client.get_episode(state.episode_id)
        if episode is not None and _parent_id(episode) == parent_id:
            return
    raise CmsApiError(
        "CMS recovery state does not identify this podcast; explicitly reset by moving cms/draft.json to a backup "
        "after checking the old episode/Audio in Wagtail and recording any unattached Audio ID. "
        "A reset deliberately abandons automatic reuse. Legacy upload-only state requires a verified parent_id "
        "before reuse."
    )


class CmsDraftInProgressError(CmsApiError):
    """Another ``cms-draft`` or ``cms-publish`` run holds the workspace's CMS lock."""


def _cms_lock(store: EpisodeWorkspaceStore) -> AbstractContextManager[None]:
    busy = CmsDraftInProgressError(f"Another CMS draft run is already active for {store.layout.root}")
    return exclusive_lock(store.layout.cms_dir / ".cms.lock", busy=busy)
