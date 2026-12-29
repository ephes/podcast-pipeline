from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from podcast_pipeline.agent_cli_config import (
    AgentCliBundle,
    AgentCliConfig,
    missing_cli_message,
    resolve_agent_timeout,
)
from podcast_pipeline.cli_process import CLI_INPUT_LIMIT, AgentRunnerError, encode_cli_input, run_cli_process
from podcast_pipeline.control_json import load_control_json
from podcast_pipeline.domain.models import Candidate, ProvenanceRef, ReviewIteration
from podcast_pipeline.file_inputs import read_regular_utf8
from podcast_pipeline.prompting import (
    FewShotExample,
    GlossaryEntry,
    PromptRenderer,
    PromptRenderResult,
    PromptStore,
    default_prompt_registry,
    render_creator_prompt,
    render_reviewer_prompt,
)
from podcast_pipeline.review_loop_engine import CreatorInput, CreatorOutput, ReviewerInput
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout, EpisodeWorkspaceStore

GlossaryInput = Mapping[str, str] | Sequence[GlossaryEntry | Mapping[str, Any] | Sequence[str]] | None
FewShotInput = Sequence[FewShotExample | Mapping[str, Any]] | None


def run_agent_cli(
    *,
    config: AgentCliConfig,
    prompt_text: str,
    cwd: str | None,
    timeout_seconds: float,
    label: str,
) -> str:
    """Pipe *prompt_text* to the configured agent CLI and return its stdout.

    Raises :class:`AgentRunnerError` on a non-zero exit, empty output, or when the
    call exceeds *timeout_seconds* (the CLI's process group is killed first).
    """
    command = [config.command, *config.args]
    try:
        result = run_cli_process(command, input=prompt_text, cwd=cwd, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        cleanup = (
            ". Cleanup uncertain; check owned processes before retrying." if getattr(exc, "__notes__", []) else ""
        )
        raise AgentRunnerError(f"{label} CLI timed out after {timeout_seconds:g} s{cleanup}") from None
    except OSError:
        message = missing_cli_message(config) or (
            f"{label} CLI could not start; check command configuration before retrying"
        )
        raise AgentRunnerError(message) from None
    if result.returncode != 0:
        raise AgentRunnerError(
            f"{label} CLI failed with exit code {result.returncode}; check agent configuration before retrying"
        )
    if not (result.stdout or "").strip():
        raise AgentRunnerError(f"{label} CLI returned empty output")
    return result.stdout or ""


def _append_provenance(items: Sequence[ProvenanceRef], extra: ProvenanceRef) -> list[ProvenanceRef]:
    for item in items:
        if item.kind == extra.kind and item.ref == extra.ref:
            return list(items)
    return [*items, extra]


def describe_answer_error(exc: ValidationError) -> str:
    """Say which fields of an agent's answer are unusable, without repeating the answer."""
    problems = []
    for error in exc.errors(include_url=False, include_context=False, include_input=False):
        location = [str(part) for part in error["loc"]]
        if error["type"] == "extra_forbidden":
            location[-1:] = ["unexpected field"]  # The agent chose this name.
        problems.append(f"{'.'.join(location) or 'answer'}: {error['msg']}")
    return f"The agent's answer does not match the expected format ({'; '.join(problems)}). Retry the command."


def extract_json_payload(raw: str, *, label: str) -> dict[str, Any]:
    """Read exactly one JSON object, optionally in a complete json code fence."""
    stripped = raw.strip()
    if not stripped:
        raise AgentRunnerError(f"{label} CLI output was empty")
    if stripped.startswith("```json\n") and stripped.endswith("\n```"):
        stripped = stripped[len("```json\n") : -len("\n```")]
    try:
        parsed = load_control_json(stripped)
    except ValueError:
        raise AgentRunnerError(f"{label} CLI returned invalid or excessive JSON") from None
    if not isinstance(parsed, dict):
        raise AgentRunnerError(f"{label} CLI JSON must be an object")
    return parsed


def _load_prompt_text(*, prompt_path: Path | None, prompt_text: str | None) -> str:
    if prompt_text is not None:
        encode_cli_input(prompt_text)
        return prompt_text
    if prompt_path is None:
        raise ValueError("prompt_path or prompt_text is required")
    try:
        return read_regular_utf8(prompt_path, max_bytes=CLI_INPUT_LIMIT)
    except (OSError, ValueError):
        raise AgentRunnerError(
            "CLI prompt must be a coherent regular UTF-8 file within the 1 MiB input limit"
        ) from None


def _extract_review_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    if "review" in payload:
        review_raw = payload["review"]
        if not isinstance(review_raw, Mapping):
            raise AgentRunnerError("Reviewer JSON 'review' field must be an object")
        return dict(review_raw)
    return dict(payload)


def extract_creator_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    if "creator" in payload:
        creator_raw = payload["creator"]
        if not isinstance(creator_raw, Mapping):
            raise AgentRunnerError("Creator JSON 'creator' field must be an object")
        return dict(creator_raw)
    return dict(payload)


def _require_bool(payload: Mapping[str, Any], *, key: str, label: str) -> bool:
    if key not in payload:
        raise AgentRunnerError(f"{label} JSON '{key}' field is required")
    value = payload[key]
    if not isinstance(value, bool):
        raise AgentRunnerError(f"{label} JSON '{key}' field must be a boolean")
    return value


def _parse_creator_candidate(payload: Mapping[str, Any], *, asset_id: str) -> Candidate:
    if "candidate" in payload:
        candidate_raw = payload["candidate"]
        if not isinstance(candidate_raw, Mapping):
            raise AgentRunnerError("Creator JSON 'candidate' field must be an object")
        candidate_data: dict[str, Any] = dict(candidate_raw)
    else:
        candidate_data = {k: v for k, v in payload.items() if k not in {"applied", "done"}}

    candidate_data.setdefault("asset_id", asset_id)
    if "content" not in candidate_data:
        raise AgentRunnerError("Creator JSON candidate must include content")
    if candidate_data.get("asset_id") != asset_id:
        raise AgentRunnerError("Creator candidate asset_id must match requested asset_id")
    return Candidate.model_validate(candidate_data)


class CodexCliCreatorRunner:
    def __init__(
        self,
        *,
        layout: EpisodeWorkspaceLayout,
        config: AgentCliConfig,
        timeout_seconds: float | None = None,
        persist_evidence: bool = True,
    ) -> None:
        self._layout = layout
        self._persist_evidence = persist_evidence
        self._config = config
        self._timeout_seconds = resolve_agent_timeout(timeout_seconds, config)

    def run_prompt(
        self,
        *,
        prompt_path: Path | None = None,
        prompt_text: str | None = None,
        prompt_provenance: ProvenanceRef | None = None,
        asset_id: str,
        iteration: int,
    ) -> CreatorOutput:
        prompt_text = _load_prompt_text(prompt_path=prompt_path, prompt_text=prompt_text)
        raw = self._run_cli(prompt_text)
        payload = extract_json_payload(raw, label="Creator")
        creator_data = extract_creator_payload(payload)
        applied = _require_bool(creator_data, key="applied", label="Creator")
        done = _require_bool(creator_data, key="done", label="Creator")
        candidate = _parse_creator_candidate(creator_data, asset_id=asset_id)
        if prompt_provenance is not None:
            candidate = candidate.model_copy(
                update={"provenance": _append_provenance(candidate.provenance, prompt_provenance)},
            )
        if self._persist_evidence:
            store = EpisodeWorkspaceStore(self._layout.root)
            store.write_candidate(candidate)
            store.write_creator_iteration(iteration=iteration, applied=applied, done=done, candidate=candidate)
            return CreatorOutput(candidate=candidate, done=done)
        return CreatorOutput(candidate=candidate, done=done, applied=applied)

    def run_with_prompt(
        self,
        *,
        prompt: PromptRenderResult,
        asset_id: str,
        iteration: int,
    ) -> CreatorOutput:
        store = EpisodeWorkspaceStore(self._layout.root)
        prompt_provenance = PromptStore(store).write(prompt)
        return self.run_prompt(
            prompt_text=prompt.text,
            prompt_provenance=prompt_provenance,
            asset_id=asset_id,
            iteration=iteration,
        )

    def _run_cli(self, prompt_text: str) -> str:
        return run_agent_cli(
            config=self._config,
            prompt_text=prompt_text,
            cwd=str(self._layout.root),
            timeout_seconds=self._timeout_seconds,
            label="Creator",
        )


class ClaudeCodeReviewerRunner:
    def __init__(
        self,
        *,
        layout: EpisodeWorkspaceLayout,
        config: AgentCliConfig,
        reviewer: str | None = None,
        timeout_seconds: float | None = None,
        persist_evidence: bool = True,
    ) -> None:
        self._layout = layout
        self._persist_evidence = persist_evidence
        self._config = config
        self._reviewer = reviewer or config.role
        self._timeout_seconds = resolve_agent_timeout(timeout_seconds, config)

    def run_prompt(
        self,
        *,
        prompt_path: Path | None = None,
        prompt_text: str | None = None,
        prompt_provenance: ProvenanceRef | None = None,
        asset_id: str,
        iteration: int,
    ) -> ReviewIteration:
        prompt_text = _load_prompt_text(prompt_path=prompt_path, prompt_text=prompt_text)
        raw = self._run_cli(prompt_text)
        payload = extract_json_payload(raw, label="Reviewer")
        review_data = _extract_review_payload(payload)
        review_data.setdefault("iteration", iteration)
        review_data.setdefault("reviewer", self._reviewer)
        review = ReviewIteration.model_validate(review_data)
        if review.iteration != iteration:
            review = review.model_copy(update={"iteration": iteration})
        if review.reviewer is None:
            review = review.model_copy(update={"reviewer": self._reviewer})
        if prompt_provenance is not None:
            review = review.model_copy(
                update={"provenance": _append_provenance(review.provenance, prompt_provenance)},
            )
        if self._persist_evidence:
            EpisodeWorkspaceStore(self._layout.root).write_review(asset_id, review)
        return review

    def run_with_prompt(
        self,
        *,
        prompt: PromptRenderResult,
        asset_id: str,
        iteration: int,
    ) -> ReviewIteration:
        store = EpisodeWorkspaceStore(self._layout.root)
        prompt_provenance = PromptStore(store).write(prompt)
        return self.run_prompt(
            prompt_text=prompt.text,
            prompt_provenance=prompt_provenance,
            asset_id=asset_id,
            iteration=iteration,
        )

    def _run_cli(self, prompt_text: str) -> str:
        return run_agent_cli(
            config=self._config,
            prompt_text=prompt_text,
            cwd=str(self._layout.root),
            timeout_seconds=self._timeout_seconds,
            label="Reviewer",
        )


def build_local_cli_runners(
    *,
    layout: EpisodeWorkspaceLayout,
    bundle: AgentCliBundle,
    renderer: PromptRenderer | None = None,
    glossary: GlossaryInput = None,
    few_shots: FewShotInput = None,
    episode_context: str | None = None,
    timeout_seconds: float | None = None,
) -> tuple[Callable[[CreatorInput], CreatorOutput], Callable[[ReviewerInput], ReviewIteration]]:
    """Build review callbacks whose round evidence is published by the orchestrator."""
    if renderer is None:
        renderer = PromptRenderer(default_prompt_registry())

    creator_runner = CodexCliCreatorRunner(
        layout=layout,
        config=bundle.creator,
        timeout_seconds=timeout_seconds,
        persist_evidence=False,
    )
    reviewer_runner = ClaudeCodeReviewerRunner(
        layout=layout,
        config=bundle.reviewer,
        reviewer=bundle.reviewer.role,
        timeout_seconds=timeout_seconds,
        persist_evidence=False,
    )

    def creator(inp: CreatorInput) -> CreatorOutput:
        prompt = render_creator_prompt(
            renderer=renderer,
            inp=inp,
            glossary=glossary,
            few_shots=few_shots,
            episode_context=episode_context,
        )
        return creator_runner.run_with_prompt(
            prompt=prompt,
            asset_id=inp.asset_id,
            iteration=inp.iteration,
        )

    def reviewer(inp: ReviewerInput) -> ReviewIteration:
        prompt = render_reviewer_prompt(
            renderer=renderer,
            inp=inp,
            glossary=glossary,
            few_shots=few_shots,
            episode_context=episode_context,
        )
        return reviewer_runner.run_with_prompt(
            prompt=prompt,
            asset_id=inp.asset_id,
            iteration=inp.iteration,
        )

    return creator, reviewer
