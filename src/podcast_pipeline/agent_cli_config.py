from __future__ import annotations

import math
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


class AgentCliConfigError(RuntimeError):
    pass


DEFAULT_AGENT_TIMEOUT_SECONDS = 15 * 60
"""Per-call timeout for agent CLI subprocesses when nothing else is configured."""

AGENT_TIMEOUT_ENV = "PODCAST_PIPELINE_AGENT_TIMEOUT"


@dataclass(frozen=True)
class AgentCliConfig:
    role: str
    command: str
    args: tuple[str, ...] = ()
    kind: str | None = None
    install_hint: str | None = None
    check_command: str | None = None
    source: str | None = None
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class AgentCliBundle:
    creator: AgentCliConfig
    reviewer: AgentCliConfig
    drafter: AgentCliConfig


@dataclass(frozen=True)
class AgentCliIssue:
    role: str
    command: str
    message: str


_DEFAULT_HINTS: dict[str, tuple[str, str]] = {
    "codex": ("https://github.com/openai/codex#install", "codex --version"),
    "claude": ("https://github.com/anthropics/claude-code#install", "claude --version"),
}

# Bare `codex` needs a terminal. `codex exec -` reads the prompt from stdin and prints only the final message
# to stdout; episode workspaces are usually not Git repositories.
_DEFAULT_CREATOR = AgentCliConfig(
    role="creator",
    command="codex",
    args=("exec", "--skip-git-repo-check", "--sandbox", "read-only", "-"),
    kind="codex",
)
_DEFAULT_REVIEWER = AgentCliConfig(role="reviewer", command="claude", kind="claude")
_DEFAULT_DRAFTER = AgentCliConfig(role="drafter", command="claude", kind="claude")


def global_config_path() -> Path:
    override = os.environ.get("PODCAST_PIPELINE_CONFIG")
    if override:
        return Path(override).expanduser()
    root = os.environ.get("XDG_CONFIG_HOME")
    if root:
        base = Path(root)
    else:
        base = Path.home() / ".config"
    return base / "podcast-pipeline" / "config.yaml"


def load_agent_cli_bundle(*, workspace: Path | None) -> AgentCliBundle:
    global_path = global_config_path()
    global_data = _load_yaml_mapping(global_path)
    episode_data: dict[str, Any] = {}

    episode_path: Path | None = None
    if workspace is not None:
        episode_path = workspace / "episode.yaml"
        if episode_path.exists():
            episode_data = _load_yaml_mapping(episode_path)

    global_agents = _extract_agents_section(global_data, source=global_path)
    episode_agents = _extract_agents_section(episode_data, source=episode_path or "episode.yaml")

    creator_raw, creator_source = _merge_agent_role(
        role="creator",
        global_role=global_agents.get("creator"),
        episode_role=episode_agents.get("creator"),
        global_source=str(global_path),
        episode_source=str(episode_path) if episode_path is not None else "episode.yaml",
    )
    reviewer_raw, reviewer_source = _merge_agent_role(
        role="reviewer",
        global_role=global_agents.get("reviewer"),
        episode_role=episode_agents.get("reviewer"),
        global_source=str(global_path),
        episode_source=str(episode_path) if episode_path is not None else "episode.yaml",
    )
    drafter_raw, drafter_source = _merge_agent_role(
        role="drafter",
        global_role=global_agents.get("drafter"),
        episode_role=episode_agents.get("drafter"),
        global_source=str(global_path),
        episode_source=str(episode_path) if episode_path is not None else "episode.yaml",
    )

    creator = _parse_agent_cli_config(
        role="creator",
        raw=creator_raw,
        fallback=_DEFAULT_CREATOR,
        source=creator_source,
    )
    reviewer = _parse_agent_cli_config(
        role="reviewer",
        raw=reviewer_raw,
        fallback=_DEFAULT_REVIEWER,
        source=reviewer_source,
    )
    drafter = _parse_agent_cli_config(
        role="drafter",
        raw=drafter_raw,
        fallback=_DEFAULT_DRAFTER,
        source=drafter_source,
    )
    return AgentCliBundle(creator=creator, reviewer=reviewer, drafter=drafter)


def collect_agent_cli_issues(
    *,
    workspace: Path | None,
    roles: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    try:
        bundle = load_agent_cli_bundle(workspace=workspace)
    except AgentCliConfigError as exc:
        return (str(exc),)
    issues = _find_missing_cli_issues(bundle, roles=roles)
    return tuple(issue.message for issue in issues)


def missing_cli_message(config: AgentCliConfig) -> str | None:
    """Explain how to install or replace the CLI of *config*, or return None when it is installed."""
    if _resolve_executable(config.command) is not None:
        return None
    return _format_missing_cli_message(config)


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise AgentCliConfigError(f"Cannot read UTF-8 configuration at {path}: {type(exc).__name__}") from exc
    try:
        loaded = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: for example the date 2026-99-99
        raise AgentCliConfigError(f"Invalid YAML at {path}: {exc}") from exc

    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise AgentCliConfigError(f"Expected mapping YAML at {path}")
    return dict(loaded)


def _extract_agents_section(data: Mapping[str, Any], *, source: Path | str) -> dict[str, Mapping[str, Any]]:
    raw = data.get("agents")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise AgentCliConfigError(f"Expected mapping for agents in {source}")
    return {str(key): value for key, value in raw.items() if isinstance(key, str)}


def _merge_agent_role(
    *,
    role: str,
    global_role: Mapping[str, Any] | None,
    episode_role: Mapping[str, Any] | None,
    global_source: str,
    episode_source: str,
) -> tuple[Mapping[str, Any] | None, str]:
    merged: dict[str, Any] = {}
    source = "defaults"
    if global_role is not None:
        if not isinstance(global_role, Mapping):
            raise AgentCliConfigError(f"Expected mapping for agents.{role} in {global_source}")
        merged.update(dict(global_role))
        source = global_source
    if episode_role is not None:
        if not isinstance(episode_role, Mapping):
            raise AgentCliConfigError(f"Expected mapping for agents.{role} in {episode_source}")
        merged.update(dict(episode_role))
        source = episode_source
    return (merged if merged else None), source


def _parse_agent_cli_config(
    *,
    role: str,
    raw: Mapping[str, Any] | None,
    fallback: AgentCliConfig,
    source: str,
) -> AgentCliConfig:
    if raw is None:
        return fallback

    command = raw.get("command", fallback.command)
    if not isinstance(command, str) or not command.strip():
        raise AgentCliConfigError(f"agents.{role}.command must be a non-empty string in {source}")
    if any(ch.isspace() for ch in command):
        raise AgentCliConfigError(
            f"agents.{role}.command must not contain whitespace; use agents.{role}.args in {source}",
        )

    # The default args belong to the default command, not to another configured one.
    fallback_args = fallback.args if command == fallback.command else ()
    args = _parse_args(raw.get("args"), fallback=fallback_args, source=source, role=role)
    kind = _parse_optional_str(raw.get("kind"), fallback.kind, source=source, key=f"agents.{role}.kind")
    install_hint = _parse_optional_str(
        raw.get("install_hint"),
        fallback.install_hint,
        source=source,
        key=f"agents.{role}.install_hint",
    )
    check_command = _parse_optional_str(
        raw.get("check_command"),
        fallback.check_command,
        source=source,
        key=f"agents.{role}.check_command",
    )
    timeout_seconds = _parse_timeout_seconds(
        raw.get("timeout_seconds"),
        fallback.timeout_seconds,
        source=source,
        key=f"agents.{role}.timeout_seconds",
    )
    return AgentCliConfig(
        role=role,
        command=command,
        args=args,
        kind=kind,
        install_hint=install_hint,
        check_command=check_command,
        source=source,
        timeout_seconds=timeout_seconds,
    )


def _parse_timeout_seconds(
    value: object,
    fallback: float | None,
    *,
    source: str,
    key: str,
) -> float | None:
    if value is None:
        return fallback
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise AgentCliConfigError(f"{key} must be a finite positive number of seconds in {source}")
    return float(value)


def resolve_agent_timeout(explicit: float | None, config: AgentCliConfig | None = None) -> float:
    """Return the per-call agent CLI timeout in seconds.

    Precedence: an explicit finite positive value (for example ``draft --timeout``), then the
    ``PODCAST_PIPELINE_AGENT_TIMEOUT`` environment variable, then
    ``agents.<role>.timeout_seconds`` from the agent config, then
    :data:`DEFAULT_AGENT_TIMEOUT_SECONDS`.
    """
    if explicit is not None:
        validated = _parse_timeout_seconds(explicit, None, source="explicit timeout argument", key="--timeout")
        assert validated is not None
        return validated
    raw_env = os.environ.get(AGENT_TIMEOUT_ENV, "").strip()
    if raw_env:
        try:
            env_value = float(raw_env)
        except ValueError:
            env_value = math.nan
        validated = _parse_timeout_seconds(env_value, None, source="environment", key=AGENT_TIMEOUT_ENV)
        assert validated is not None
        return validated
    if config is not None and config.timeout_seconds is not None:
        return config.timeout_seconds
    return float(DEFAULT_AGENT_TIMEOUT_SECONDS)


def _parse_optional_str(
    value: object,
    fallback: str | None,
    *,
    source: str,
    key: str,
) -> str | None:
    if value is None:
        return fallback
    if not isinstance(value, str) or not value.strip():
        raise AgentCliConfigError(f"{key} must be a non-empty string in {source}")
    return value


def _parse_args(
    value: object,
    *,
    fallback: tuple[str, ...],
    source: str,
    role: str,
) -> tuple[str, ...]:
    if value is None:
        return fallback
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        if not all(isinstance(item, str) and item for item in value):
            raise AgentCliConfigError(f"agents.{role}.args must be a list of strings in {source}")
        return tuple(value)
    raise AgentCliConfigError(f"agents.{role}.args must be a list of strings in {source}")


def _find_missing_cli_issues(
    bundle: AgentCliBundle,
    *,
    roles: tuple[str, ...] | None = None,
) -> tuple[AgentCliIssue, ...]:
    all_configs = (bundle.creator, bundle.reviewer, bundle.drafter)
    issues: list[AgentCliIssue] = []
    for config in all_configs:
        if roles is not None and config.role not in roles:
            continue
        message = missing_cli_message(config)
        if message is not None:
            issues.append(AgentCliIssue(role=config.role, command=config.command, message=message))
    return tuple(issues)


def _resolve_executable(command: str) -> Path | None:
    path = Path(command).expanduser()
    if path.parent != Path(".") or path.is_absolute():
        if path.is_file() and os.access(path, os.X_OK):
            return path
        return None

    resolved = shutil.which(command)
    if resolved is None:
        return None
    return Path(resolved)


def _format_missing_cli_message(config: AgentCliConfig) -> str:
    install_hint, check_hint = _resolve_hints(config)
    source_note = f"Configured in {config.source}." if config.source else "Configured in defaults."
    global_path = global_config_path()
    update_note = f"Update agents.{config.role}.command in episode.yaml or {global_path}."
    lines = [
        f"Missing {config.role} CLI: `{config.command}`.",
        source_note,
        f"Install: {install_hint}",
        f"Check: {check_hint}",
        update_note,
    ]
    return "\n".join(lines)


def _resolve_hints(config: AgentCliConfig) -> tuple[str, str]:
    install_hint = config.install_hint
    check_hint = config.check_command
    if (install_hint is None or check_hint is None) and config.kind:
        defaults = _DEFAULT_HINTS.get(config.kind)
        if defaults:
            install_hint = install_hint or defaults[0]
            check_hint = check_hint or defaults[1]

    install_hint = install_hint or f"Ensure `{config.command}` is installed and on PATH."
    check_hint = check_hint or f"{config.command} --version"
    return install_hint, check_hint
