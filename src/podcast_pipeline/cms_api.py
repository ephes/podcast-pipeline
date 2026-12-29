"""Client for django-cast's editor API (``/api/editor/``), token-authenticated.

The token is only ever sent to the configured https base URL: every request URL
is built from it, and redirects are never followed (a redirect is an error), so
the ``Authorization`` header cannot leak to another host.

Audio updates, transcript generation and finished transcripts are detected with OPTIONS.
A file-less upload probes diarization support. When an episode exposes
contributors, resolve their exact slugs before attaching the credits.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from podcast_pipeline.cms_draft import AudioFile, AudioUpload, validate_base_url
from podcast_pipeline.cms_transcript import FinishedTranscript
from podcast_pipeline.control_json import load_control_json

CONTRIBUTORS_PATH = "api/editor/contributors/"
PARENTS_PATH = "api/editor/parents/"
POST_LOOKUP_PATH = "api/editor/posts/"
EPISODES_PATH = "api/editor/episodes/"
EPISODE_DETAIL_PATH = "api/editor/episodes/{id}/"
EPISODE_PUBLISH_PATH = "api/editor/episodes/{id}/publish/"
AUDIOS_PATH = "api/editor/media/audios/"
AUDIO_DETAIL_PATH = "api/editor/media/audios/{id}/"
EPISODE_TRANSCRIPT_PATH = "api/editor/episodes/{id}/transcript/"

_AUDIO_CONTENT_TYPES = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "oga": "audio/ogg", "opus": "audio/ogg"}
_AUDIO_PAGE_SIZE = 200
_MAX_CONTROL_BYTES = 8 * 1024 * 1024
_ERROR_CODES = frozenset(
    {
        "validation_error",
        "not_found",
        "permission_denied",
        "not_authenticated",
        "authentication_failed",
        "page_locked",
        "published_post",
        "scheduled_post",
        "revision_conflict",
        "audio_changed",
        "generation_active",
        "invalid",
        "required",
        "duplicate",
        "unsupported",
        "conflict",
    }
)
_ERROR_FIELDS = frozenset(
    {
        "id",
        "parent",
        "title",
        "slug",
        "seo_title",
        "search_description",
        "tags",
        "keywords",
        "explicit",
        "podcast_audio",
        "overview",
        "detail",
        "contributors",
        "display_name",
        "default_role",
        "link",
        "base_revision_id",
        "require_unpublished",
        "subtitle",
        "chaptermarks",
        "collection",
        "mp3",
        "m4a",
        "oga",
        "opus",
        "transcript_diarization_mode",
        "transcript",
        "base_revision",
        "base_metadata_revision",
        "audio",
        "base_files_revision",
        "non_field_errors",
    }
)


class CmsApiError(RuntimeError):
    pass


class CmsRevisionConflictError(CmsApiError):
    """The draft, its Audio or its transcript changed (for example in Wagtail) since its revision was read."""


class CmsAudioChangedError(CmsApiError):
    """The draft has another Audio or its Audio other files than those the request was made for."""


class CmsGenerationActiveError(CmsApiError):
    """The site is generating a transcript for this Audio, so it takes no finished one now."""


class CmsOutcomeUnknownError(CmsApiError):
    """No usable answer arrived: the site may or may not have carried out the request."""


@dataclass(frozen=True)
class SiteTranscript:
    """The transcript the site has for an Audio."""

    revision: str = ""
    """Empty without a transcript."""
    unknown_speakers: tuple[str, ...] = ()
    """Speakers the site could not assign to a contributor of the episode by name."""


def load_cms_token(env_name: str) -> str:
    token = (os.environ.get(env_name) or "").strip()
    if not token:
        raise CmsApiError(
            f"Missing django-cast API token: set {env_name} to a token of a user with Wagtail admin access "
            "(cms.token_env names the variable)."
        )
    return token


class DjangoCastClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout_seconds: float = 60.0,
        upload_timeout_seconds: float = 1800.0,
        response_timeout_seconds: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not math.isfinite(response_timeout_seconds) or response_timeout_seconds <= 0:
            raise CmsApiError("response_timeout_seconds must be finite and positive")
        self._response_timeout = response_timeout_seconds
        validate_base_url(base_url)
        self.base_url = base_url.rstrip("/") + "/"
        self._upload_timeout = upload_timeout_seconds
        self._transport = transport
        self._timeout = timeout_seconds
        self._headers = {
            "Authorization": f"Token {token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }

    def close(self) -> None:
        """Connections are owned and closed by each bounded request."""

    def __enter__(self) -> DjangoCastClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def absolute_url(self, path: str | None) -> str | None:
        """Turn a site-relative URL from a response (``/cms/pages/1/edit/``) into one on the base URL."""
        if not path:
            return None
        if path.startswith(("http://", "https://")):
            return path
        return self.base_url + path.lstrip("/")

    def list_parents(self) -> list[dict[str, Any]]:
        data = self._json("GET", PARENTS_PATH)
        if not isinstance(data, list):
            raise CmsApiError(f"GET {PARENTS_PATH} returned {type(data).__name__}, expected a list")
        return [_identity(item, "GET", PARENTS_PATH) for item in data]

    def find_post(self, *, parent_id: int, slug: str) -> dict[str, Any] | None:
        """The page under ``parent_id`` whose latest draft has ``slug``, or ``None``."""
        return self._json_or_none("GET", POST_LOOKUP_PATH, params={"parent": str(parent_id), "slug": slug})

    def get_episode(self, episode_id: int) -> dict[str, Any] | None:
        return self._json_or_none(
            "GET", EPISODE_DETAIL_PATH.format(id=episode_id), revision=True, expected_episode_id=episode_id
        )

    def upload_audio(self, upload: AudioUpload) -> dict[str, Any]:
        """Create an Audio from one file (django-cast accepts exactly one file per upload)."""
        return self._upload("POST", AUDIOS_PATH, upload.file, data=upload.form_fields())

    def find_audio(self, audio_id: int, *, max_pages: int = 50) -> dict[str, Any] | None:
        """Audio ``audio_id`` from the editor audio list, newest first (there is no audio detail endpoint).

        Pages are requested by number on the configured base URL; the ``next`` links in responses are never
        followed, so the token stays on the configured site.
        """
        prefix = f"GET {AUDIOS_PATH}: incomplete audio inventory"
        for page in range(1, max_pages + 1):
            data = self._json("GET", AUDIOS_PATH, params={"page": str(page), "pageSize": str(_AUDIO_PAGE_SIZE)})
            if not isinstance(data, dict) or not isinstance(data.get("results"), list) or "next" not in data:
                raise CmsApiError(f"{prefix}, invalid page {page}")
            next_page = data["next"]
            if next_page is not None and (not isinstance(next_page, str) or not next_page.strip()):
                raise CmsApiError(f"{prefix}, invalid page {page} continuation")

            match = None
            for item in data["results"]:
                item_id = item.get("id") if isinstance(item, dict) else None
                if type(item_id) is not int or item_id < 1:
                    raise CmsApiError(f"{prefix}, invalid audio ID on page {page}")
                if item_id == audio_id and match is None:
                    match = item
            if match is not None or next_page is None:
                return match
        raise CmsApiError(f"{prefix}, page limit ({max_pages}) reached")

    def has_contributor(self, slug: str) -> bool:
        """The exact slug filter can return at most one result. Never infer absence from a partial list."""
        page = _expect_dict(self._json("GET", CONTRIBUTORS_PATH, params={"slug": slug}), "GET", CONTRIBUTORS_PATH)
        results = page.get("results")
        if isinstance(results, list) and page.get("next", False) is None and page.get("count") == len(results):
            if not results:
                return False
            if len(results) == 1 and _identity(results[0], "GET", CONTRIBUTORS_PATH).get("slug") == slug:
                return True
        raise CmsApiError(f"GET {CONTRIBUTORS_PATH} returned an invalid exact-slug result")

    def create_contributor(self, profile: Mapping[str, str]) -> None:
        result = self._dict("POST", CONTRIBUTORS_PATH, json=dict(profile))
        if result.get("slug") != profile["slug"]:
            raise CmsApiError(f"POST {CONTRIBUTORS_PATH} returned a mismatched slug")

    def create_episode(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._dict("POST", EPISODES_PATH, revision=True, json=dict(payload))

    def update_episode(self, episode_id: int, payload: Mapping[str, Any], *, base_revision_id: int) -> dict[str, Any]:
        """PATCH the draft; refused when it changed since ``base_revision_id`` or went live."""
        body = {**payload, "base_revision_id": base_revision_id, "require_unpublished": True}
        return self._dict(
            "PATCH",
            EPISODE_DETAIL_PATH.format(id=episode_id),
            revision=True,
            expected_episode_id=episode_id,
            json=body,
        )

    def publish_episode(self, episode_id: int, *, revision_id: int) -> dict[str, Any]:
        return self._dict(
            "POST",
            EPISODE_PUBLISH_PATH.format(id=episode_id),
            expected_episode_id=episode_id,
            headers={"If-Match": f'"{revision_id}"'},
        )

    def supports(self, method: str, path: str) -> bool:
        return method.upper() in self.allowed_methods(path)

    def allowed_methods(self, path: str) -> frozenset[str]:
        """The methods the site serves on ``path``, from an ``OPTIONS`` request's ``Allow`` header."""
        response = self._send("OPTIONS", path)
        if response.status_code in {404, 405, 501}:
            return frozenset()
        if response.status_code >= 400:
            raise _error(response, "OPTIONS", path)
        return frozenset(item.strip().upper() for item in response.headers.get("Allow", "").split(","))

    def supports_adding_audio_files(self, audio_id: int) -> bool:
        return self.supports("PATCH", AUDIO_DETAIL_PATH.format(id=audio_id))

    def add_audio_file(
        self,
        audio_id: int,
        audio_file: AudioFile,
        *,
        base_revision: str | None = None,
        base_files_revision: str | None = None,
    ) -> dict[str, Any]:
        condition = _audio_condition(base_revision, base_files_revision)
        return self._upload("PATCH", AUDIO_DETAIL_PATH.format(id=audio_id), audio_file, data=condition)

    def supports_upload_diarization_mode(self, mode: str, *, collection: int | None) -> bool:
        """Whether an audio upload accepts ``transcript_diarization_mode=mode``, probed without a file.

        django-cast checks the diarization mode before it requires a file. A missing-file diagnostic
        confirms support, a mode rejection confirms lack of support, and other validation is inconclusive.
        """
        data = {"transcript_diarization_mode": mode}
        if collection is not None:
            data["collection"] = str(collection)
        response = self._send("POST", AUDIOS_PATH, data=data)
        if response.status_code < 400:
            raise CmsApiError(
                f"POST {AUDIOS_PATH} without a file was accepted (HTTP {response.status_code}); "
                "check the site's audio list for an empty Audio."
            )
        if response.status_code != 400:
            raise _error(response, "POST", AUDIOS_PATH)
        try:
            body = load_control_json(response.content)
        except ValueError:
            raise CmsApiError(f"POST {AUDIOS_PATH} failed with HTTP {response.status_code}") from None
        errors = body.get("errors") if isinstance(body, dict) and body.get("code") == "validation_error" else None
        if isinstance(errors, dict) and len(errors) == 1:
            match errors:
                case {"non_field_errors": [{"code": "required", "message": "Submit one audio file."}]}:
                    return True
                case {"transcript_diarization_mode": [{"code": "unsupported" | "invalid_choice"}]}:
                    return False
        raise CmsApiError(
            f"POST {AUDIOS_PATH} failed with HTTP 400: upload diarization support is indeterminate. "
            "Check the editor API and audio collection configuration."
        )

    def update_audio(
        self,
        audio_id: int,
        fields: Mapping[str, str],
        *,
        base_revision: str | None = None,
        base_files_revision: str | None = None,
    ) -> dict[str, Any]:
        """PATCH an Audio's metadata; the revisions (only for sites that report them) refuse newer edits and files."""
        path = AUDIO_DETAIL_PATH.format(id=audio_id)
        return self._dict("PATCH", path, data={**fields, **_audio_condition(base_revision, base_files_revision)})

    def transcript_methods(self, episode_id: int) -> frozenset[str]:
        """``POST`` generates a transcript on the site, ``PUT`` takes a finished one."""
        return self.allowed_methods(EPISODE_TRANSCRIPT_PATH.format(id=episode_id))

    def get_transcript(self, episode_id: int, *, audio_id: int) -> SiteTranscript:
        """What the site has for the draft's Audio now."""
        path = EPISODE_TRANSCRIPT_PATH.format(id=episode_id)
        return _site_transcript(self._json("GET", path), "GET", path, episode_id=episode_id, audio_id=audio_id)

    def put_transcript(
        self,
        episode_id: int,
        transcript: FinishedTranscript,
        *,
        audio_id: int,
        base_files_revision: str,
        base_revision: str,
    ) -> tuple[SiteTranscript, bool]:
        """Send a finished transcript; return what the site has now and whether that changed anything.

        The site refuses the file when it has another transcript than ``base_revision`` (empty: none), or when the
        draft has another recording than ``audio_id`` with the files of ``base_files_revision``.
        """
        path = EPISODE_TRANSCRIPT_PATH.format(id=episode_id)
        files = {"transcript": (transcript.path.name, transcript.content, transcript.content_type)}
        fields = {"audio": str(audio_id), "base_files_revision": base_files_revision, "base_revision": base_revision}
        data = self._json("PUT", path, data=fields, files=files, timeout=self._upload_timeout)
        stored = _site_transcript(data, "PUT", path, episode_id=episode_id, audio_id=audio_id)
        if not stored.revision or type(data.get("changed")) is not bool:
            raise CmsOutcomeUnknownError(
                f"PUT {path} returned an invalid transcript receipt; a re-run checks what the site has."
            )
        return stored, data["changed"]

    def start_transcript_generation(self, episode_id: int) -> dict[str, Any]:
        path = EPISODE_TRANSCRIPT_PATH.format(id=episode_id)
        data: object = self._json("POST", path)
        match data:
            case {
                "episode": dict() as episode,
                "enqueued": True | False,
                "generation": {"active": True, "status": "queued" | "running"},
            } if isinstance(data, dict):
                _identity(episode, "POST", path, expected_episode_id=episode_id)
                return data
        raise CmsApiError(
            f"POST {path} returned an invalid transcript generation receipt; "
            "check Wagtail for the remote outcome before retrying."
        )

    def _upload(self, method: str, path: str, audio_file: AudioFile, *, data: Mapping[str, str]) -> dict[str, Any]:
        content_type = _AUDIO_CONTENT_TYPES.get(audio_file.field, "application/octet-stream")
        try:
            with audio_file.path.open("rb") as handle:
                files = {audio_file.field: (audio_file.path.name, handle, content_type)}
                response = self._send(method, path, data=dict(data), files=files, timeout=self._upload_timeout)
        except OSError as exc:
            raise CmsApiError(f"Could not read {audio_file.path}: {exc}") from exc
        return _identity(_checked(response, method, path), method, path)

    def _dict(
        self, method: str, path: str, *, revision: bool = False, expected_episode_id: int | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        return _identity(
            self._json(method, path, **kwargs),
            method,
            path,
            revision=revision,
            expected_episode_id=expected_episode_id,
        )

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        return _checked(self._send(method, path, **kwargs), method, path)

    def _json_or_none(
        self, method: str, path: str, *, revision: bool = False, expected_episode_id: int | None = None, **kwargs: Any
    ) -> dict[str, Any] | None:
        response = self._send(method, path, **kwargs)
        if response.status_code == 404:
            return None
        return _identity(
            _checked(response, method, path), method, path, revision=revision, expected_episode_id=expected_episode_id
        )

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise CmsApiError(
                "DjangoCastClient cannot make synchronous requests from a running event loop. "
                "Call the synchronous operation with asyncio.to_thread."
            )
        return asyncio.run(self._send_async(method, path, **kwargs))

    async def _send_async(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = self.base_url + path
        # The upload can have a longer request budget; the response body always has
        # its own control-payload deadline. asyncio cancellation also interrupts a stalled read.
        request_timeout = kwargs.pop("timeout", self._timeout)
        try:
            async with (
                httpx.AsyncClient(
                    timeout=request_timeout, follow_redirects=False, transport=self._transport, headers=self._headers
                ) as client,
            ):
                async with client.stream(method, url, **kwargs) as response:
                    if response.is_redirect:
                        location = _redirect_origin(response.headers.get("Location", ""))
                        raise CmsApiError(
                            f"{method} {path} was redirected to {location}; redirects are not followed "
                            "so the API token stays on the configured site. "
                            "Check cms.base_url (scheme, host, trailing path)."
                        )
                    async with asyncio.timeout(self._response_timeout):
                        deadline = time.monotonic() + self._response_timeout
                        payload = bytearray()
                        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                            raise CmsApiError(f"{method} {path}: unsupported Content-Encoding")
                        async for chunk in response.aiter_bytes():
                            if time.monotonic() >= deadline:
                                raise CmsApiError(f"{method} {path}: response deadline exceeded")
                            if len(payload) + len(chunk) > _MAX_CONTROL_BYTES:
                                raise CmsApiError(f"{method} {path}: response byte limit exceeded")
                            payload.extend(chunk)
                        if time.monotonic() >= deadline:
                            raise CmsApiError(f"{method} {path}: response deadline exceeded")
                        return httpx.Response(
                            response.status_code,
                            headers=response.headers,
                            content=bytes(payload),
                            request=response.request,
                        )
        except TimeoutError as exc:
            raise CmsOutcomeUnknownError(f"{method} {path}: response deadline exceeded") from exc
        except httpx.HTTPError as exc:
            raise CmsOutcomeUnknownError(f"{method} {path} failed: transport error") from exc


def _checked(response: httpx.Response, method: str, path: str) -> Any:
    if response.status_code >= 400:
        raise _error(response, method, path)
    if not response.content:
        return None
    try:
        return load_control_json(response.content)
    except ValueError:
        message = f"{method} {path} returned invalid JSON (HTTP {response.status_code})"
        if method in {"POST", "PATCH", "PUT"}:
            message += "; check Wagtail for the remote outcome before retrying."
        raise CmsOutcomeUnknownError(message) from None


def _expect_dict(data: Any, method: str, path: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise CmsApiError(f"{method} {path} returned {type(data).__name__}, expected an object")
    return data


def _identity(
    data: Any, method: str, path: str, *, revision: bool = False, expected_episode_id: int | None = None
) -> dict[str, Any]:
    result = _expect_dict(data, method, path)
    for field in ("id", "latest_revision_id") if revision else ("id",):
        if type(result.get(field)) is not int or result[field] < 1:
            raise CmsApiError(
                f"{method} {path} returned an invalid {field}; expected a positive integer. "
                "Do not retry writes blindly: check Wagtail for the remote outcome first."
            )
    if expected_episode_id is not None and result["id"] != expected_episode_id:
        message = f"{method} {path} returned a mismatched episode id"
        if method in {"POST", "PATCH"}:
            message += "; check Wagtail for the remote outcome before retrying."
        raise CmsApiError(message)
    return result


def _audio_condition(base_revision: str | None, base_files_revision: str | None) -> dict[str, str]:
    condition = {"base_metadata_revision": base_revision, "base_files_revision": base_files_revision}
    return {name: value for name, value in condition.items() if value is not None}


def _site_transcript(data: Any, method: str, path: str, *, episode_id: int, audio_id: int) -> SiteTranscript:
    match data:
        case {"episode": {"id": int(episode)}, "audio": {"id": int(audio)}, "transcript": transcript} if (
            episode == episode_id
        ):
            if audio != audio_id:
                raise CmsApiError(f"{method} {path}: the draft now uses Audio {audio}, not {audio_id}; re-run.")
            if transcript is None:
                return SiteTranscript()
            if isinstance(transcript, dict) and isinstance(transcript.get("revision"), str):
                mappings = transcript.get("speaker_mappings")
                unknown = tuple(
                    str(item.get("speaker_label"))
                    for item in (mappings if isinstance(mappings, list) else [])
                    if isinstance(item, dict) and item.get("contributor") is None and not item.get("display_name")
                )
                return SiteTranscript(transcript["revision"], unknown)
    raise CmsOutcomeUnknownError(f"{method} {path} returned invalid transcript details")


def _redirect_origin(location: str) -> str:
    try:
        parsed = urlsplit(location)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return "<relative or invalid destination>"
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme}://{host}{port}"[:300]
    except ValueError:
        return "<invalid destination>"


def _explained_error(code: object, prefix: str) -> CmsApiError | None:
    if code == "revision_conflict":
        return CmsRevisionConflictError(
            f"{prefix}: the draft changed since it was read, so this request changed nothing. "
            "Check the edit in Wagtail; a re-run names the changed part."
        )
    if code == "audio_changed":
        return CmsAudioChangedError(
            f"{prefix}: the draft got another Audio or its sound file was changed during this run, so this request "
            "changed nothing. Check the Audio in Wagtail; a re-run names the ways on."
        )
    if code == "generation_active":
        return CmsGenerationActiveError(f"{prefix}: the site is generating a transcript for this episode")
    if code == "rate_limited":
        return CmsApiError(
            f"{prefix}: the site is still taking another upload of this user, so this request changed nothing. "
            "Run the command again after that upload, without --new-audio if this run already uploaded an Audio."
        )
    return None


def _error(response: httpx.Response, method: str, path: str) -> CmsApiError:
    try:
        body = load_control_json(response.content)
    except ValueError:
        body = None
    prefix = f"{method} {path} failed with HTTP {response.status_code}"
    if not isinstance(body, dict):
        return CmsOutcomeUnknownError(prefix) if response.status_code >= 500 else CmsApiError(prefix)
    code = body.get("code")
    if (known := _explained_error(code, prefix)) is not None:
        return known
    message = f"{prefix}: {code}" if isinstance(code, str) and code in _ERROR_CODES else prefix
    errors = body.get("errors")
    if isinstance(errors, Mapping):
        for field in sorted(_ERROR_FIELDS.intersection(errors)):
            items = errors[field]
            categories = set()
            for item in items if isinstance(items, list) else [items]:
                category = item.get("code") if isinstance(item, Mapping) else None
                if isinstance(category, str) and category in _ERROR_CODES:
                    categories.add(category)
            message += f"\n  {field}: {', '.join(sorted(categories)) or 'invalid'}"
    return CmsOutcomeUnknownError(message) if response.status_code >= 500 else CmsApiError(message)


def audio_file_label(audio_file: AudioFile) -> str:
    return f"{audio_file.field} ({audio_file.path.name})"
