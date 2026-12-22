"""Scripted Creator and Reviewer runners for the demo review loop and for tests."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from podcast_pipeline.agent_runners import extract_creator_payload
from podcast_pipeline.domain.models import Candidate, ReviewIteration
from podcast_pipeline.review_loop_engine import CreatorInput, CreatorOutput, ReviewerInput
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout

_FAKE_UUID_NAMESPACE = UUID("00000000-0000-0000-0000-000000000000")
_DEFAULT_CREATED_AT = "2000-01-01T00:00:00+00:00"

ScriptedReplyValue = Mapping[str, Any] | str
ScriptedReplyInput = Sequence[ScriptedReplyValue] | Mapping[str, Sequence[ScriptedReplyValue]]


@dataclass(frozen=True)
class ScriptedJsonReply:
    json_data: dict[str, Any]
    mutate_files: dict[str, str]

    @classmethod
    def from_value(cls, value: Mapping[str, Any] | str) -> ScriptedJsonReply:
        if isinstance(value, str):
            parsed = json.loads(value)
            if not isinstance(parsed, dict):
                raise TypeError("Scripted JSON reply must decode to an object")
            data: dict[str, Any] = parsed
        else:
            data = dict(value)

        mutate_raw = data.pop("mutate_files", {})
        if mutate_raw is None:
            mutate_files: dict[str, str] = {}
        elif isinstance(mutate_raw, dict) and all(
            isinstance(key, str) and isinstance(file_value, str) for key, file_value in mutate_raw.items()
        ):
            mutate_files = dict(mutate_raw)
        else:
            raise TypeError("mutate_files must be a mapping of str->str")

        return cls(json_data=data, mutate_files=mutate_files)


def _write_mutations(*, root: Path, mutate_files: Mapping[str, str]) -> None:
    if not mutate_files:
        return

    root_resolved = root.resolve()
    for rel, content in sorted(mutate_files.items()):
        rel_path = Path(rel)
        if rel_path.is_absolute():
            raise ValueError(f"mutate_files path must be relative, got: {rel}")

        full = (root_resolved / rel_path).resolve()
        if not full.is_relative_to(root_resolved):
            raise ValueError(f"mutate_files path escapes root: {rel}")

        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(
            content if content.endswith("\n") else content + "\n",
            encoding="utf-8",
        )


def _parse_scripted_replies(
    replies: ScriptedReplyInput,
    *,
    label: str,
) -> tuple[list[ScriptedJsonReply] | None, dict[str, list[ScriptedJsonReply]] | None]:
    if isinstance(replies, Mapping):
        reply_map: dict[str, list[ScriptedJsonReply]] = {}
        for asset_id, asset_replies in replies.items():
            if isinstance(asset_replies, str) or not isinstance(asset_replies, Sequence):
                raise TypeError(f"{label} replies for asset '{asset_id}' must be a sequence")
            reply_map[asset_id] = [ScriptedJsonReply.from_value(v) for v in asset_replies]
        return None, reply_map

    if isinstance(replies, str) or not isinstance(replies, Sequence):
        raise TypeError(f"{label} replies must be a sequence of reply objects")
    return [ScriptedJsonReply.from_value(v) for v in replies], None


def _deterministic_uuid(*, prefix: str, parts: Sequence[str]) -> UUID:
    name = ":".join([prefix, *parts])
    return uuid5(_FAKE_UUID_NAMESPACE, name)


class _ScriptedReplies:
    """Hand out scripted replies in order, either one queue for all assets or one per asset."""

    def __init__(self, replies: ScriptedReplyInput, *, layout: EpisodeWorkspaceLayout, label: str) -> None:
        self._layout = layout
        self._label = label
        self._replies, self._replies_by_asset = _parse_scripted_replies(replies, label=label)
        self._pos = 0
        self._pos_by_asset = {asset_id: 0 for asset_id in self._replies_by_asset or {}}

    def consume(self, asset_id: str) -> dict[str, Any]:
        """Apply the next reply's file changes and return a copy of its JSON object."""
        reply = self._next_reply(asset_id)
        _write_mutations(root=self._layout.root, mutate_files=reply.mutate_files)
        return dict(reply.json_data)

    def _next_reply(self, asset_id: str) -> ScriptedJsonReply:
        if self._replies_by_asset is None:
            if self._replies is None or self._pos >= len(self._replies):
                total = 0 if self._replies is None else len(self._replies)
                raise IndexError(f"{self._label} exhausted: called {self._pos + 1} times, only {total}")
            reply = self._replies[self._pos]
            self._pos += 1
            return reply

        if asset_id not in self._replies_by_asset:
            raise KeyError(f"{self._label} has no scripted replies for asset_id '{asset_id}'")
        replies = self._replies_by_asset[asset_id]
        pos = self._pos_by_asset.get(asset_id, 0)
        if pos >= len(replies):
            raise IndexError(
                f"{self._label} exhausted for asset '{asset_id}': called {pos + 1} times, only {len(replies)}",
            )
        reply = replies[pos]
        self._pos_by_asset[asset_id] = pos + 1
        return reply


class FakeCreatorRunner:
    def __init__(
        self,
        *,
        layout: EpisodeWorkspaceLayout,
        replies: ScriptedReplyInput,
        default_created_at: str = _DEFAULT_CREATED_AT,
    ) -> None:
        self._replies = _ScriptedReplies(replies, layout=layout, label="FakeCreatorRunner")
        self._default_created_at = default_created_at
        self.calls: list[CreatorInput] = []

    def __call__(self, inp: CreatorInput) -> CreatorOutput:
        self.calls.append(inp)
        data = self._replies.consume(inp.asset_id)
        creator_data = extract_creator_payload(data)
        if "done" not in creator_data:
            raise ValueError("FakeCreatorRunner reply must include done")
        done = bool(creator_data["done"])

        if "candidate" in creator_data:
            candidate_raw = creator_data["candidate"]
            if not isinstance(candidate_raw, dict):
                raise TypeError("FakeCreatorRunner reply candidate must be an object")
            candidate_data: dict[str, Any] = dict(candidate_raw)
        else:
            candidate_data = {k: v for k, v in creator_data.items() if k not in {"done", "applied"}}

        candidate_data.setdefault("asset_id", inp.asset_id)
        if candidate_data.get("asset_id") != inp.asset_id:
            raise ValueError("FakeCreatorRunner candidate asset_id must match requested asset_id")
        if "content" not in candidate_data:
            raise ValueError("FakeCreatorRunner candidate must include content")
        candidate_data.setdefault(
            "candidate_id",
            str(
                _deterministic_uuid(
                    prefix="candidate",
                    parts=[inp.asset_id, str(inp.iteration)],
                ),
            ),
        )
        candidate_data.setdefault("created_at", self._default_created_at)

        candidate = Candidate.model_validate(candidate_data)
        return CreatorOutput(candidate=candidate, done=done)


class FakeReviewerRunner:
    def __init__(
        self,
        *,
        layout: EpisodeWorkspaceLayout,
        replies: ScriptedReplyInput,
        reviewer: str = "fake_reviewer",
        default_created_at: str = _DEFAULT_CREATED_AT,
    ) -> None:
        self._replies = _ScriptedReplies(replies, layout=layout, label="FakeReviewerRunner")
        self._reviewer = reviewer
        self._default_created_at = default_created_at
        self.calls: list[ReviewerInput] = []

    def __call__(self, inp: ReviewerInput) -> ReviewIteration:
        self.calls.append(inp)
        data = self._replies.consume(inp.asset_id)
        if "review" in data:
            review_raw = data["review"]
            if not isinstance(review_raw, dict):
                raise TypeError("FakeReviewerRunner reply review must be an object")
            review_data: dict[str, Any] = dict(review_raw)
        else:
            review_data = data

        if "verdict" not in review_data:
            raise ValueError("FakeReviewerRunner reply must include verdict")

        review_data.setdefault("iteration", inp.iteration)
        review_data.setdefault("reviewer", self._reviewer)
        review_data.setdefault("created_at", self._default_created_at)

        issues = review_data.get("issues")
        if isinstance(issues, list):
            fixed_issues: list[dict[str, Any]] = []
            for idx, issue in enumerate(issues):
                if not isinstance(issue, dict):
                    raise TypeError("FakeReviewerRunner issues must be objects")
                issue_data = dict(issue)
                issue_data.setdefault(
                    "issue_id",
                    str(
                        _deterministic_uuid(
                            prefix="review_issue",
                            parts=[inp.asset_id, str(inp.iteration), str(idx)],
                        ),
                    ),
                )
                fixed_issues.append(issue_data)
            review_data["issues"] = fixed_issues

        review = ReviewIteration.model_validate(review_data)
        if review.iteration != inp.iteration:
            review = review.model_copy(update={"iteration": inp.iteration})
        if review.reviewer is None:
            review = review.model_copy(update={"reviewer": self._reviewer})
        return review
