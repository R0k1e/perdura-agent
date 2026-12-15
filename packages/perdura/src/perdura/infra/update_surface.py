from __future__ import annotations

import json
import time
from collections.abc import Callable
from http.client import HTTPResponse, HTTPSConnection
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from importlib.resources import files as resource_files
from pathlib import Path
from urllib.parse import urlparse

import anyio
import anyio.to_thread
from packaging.version import InvalidVersion, Version
from perdura.app.update_models import (
    GuidedUpgradePlan,
    ProductUpdateSummary,
)
from perdura.contracts.update_surface import (
    ProductSurfaceKind,
    ProductUpdateStatus,
)
from pydantic import BaseModel, ConfigDict, Field


def _public_distribution_repository() -> str:
    packaged_config = resource_files("perdura").joinpath(
        "assets/public-distribution.json"
    )
    source_config_path = (
        Path(__file__).resolve().parents[5] / "release/public-distribution.json"
    )
    try:
        config_text = packaged_config.read_text(encoding="utf-8")
        config_location = str(packaged_config)
    except (FileNotFoundError, OSError):
        try:
            config_text = source_config_path.read_text(encoding="utf-8")
            config_location = str(source_config_path)
        except OSError as exc:
            raise RuntimeError(
                f"Unable to load public distribution config from {source_config_path}: {exc}"
            ) from exc
    try:
        payload = json.loads(config_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Unable to decode public distribution config from {config_location}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(
            f"Public distribution config at {config_location} must be a JSON object."
        )
    repository = payload.get("repository")
    if not isinstance(repository, str) or repository.count("/") != 1:
        raise RuntimeError(
            f"Public distribution config at {config_location} has invalid repository={repository!r}."
        )
    return repository


_PERDURA_REPOSITORY = _public_distribution_repository()
PERDURA_GUIDED_UPGRADE_DOCS_URL = (
    f"https://github.com/{_PERDURA_REPOSITORY}/blob/main/QUICKSTART.md"
)
PERDURA_RELEASES_PAGE_URL = f"https://github.com/{_PERDURA_REPOSITORY}/releases/latest"
PERDURA_DESKTOP_QUARANTINE_COMMAND = (
    'xattr -dr com.apple.quarantine "/Applications/Perdura Dashboard.app"'
)
PERDURA_RELEASES_API_URL = (
    f"https://api.github.com/repos/{_PERDURA_REPOSITORY}/releases?per_page=100"
)
RELEASE_LOOKUP_REUSE_SECONDS = 6 * 60 * 60
FAILED_RELEASE_LOOKUP_HOLD_SECONDS = 15 * 60
_REQUEST_TIMEOUT_SECONDS = 10
_MAX_RELEASE_QUERY_ATTEMPTS = 3
_RELEASE_QUERY_BACKOFF_SECONDS = (1.0, 3.0)
_FIRST_SERVER_ERROR_STATUS = 500
_NOT_FOUND_STATUS = 404
_UNPUBLISHED_DETAIL = "No published GitHub Release was found."


class ReleaseLookup(BaseModel):
    """One answer from the published GitHub Releases."""

    model_config = ConfigDict(frozen=True)

    succeeded: bool
    latest_product_version: str | None
    detail: str
    retry_after_seconds: int = Field(default=0, ge=0)


class _RemoteReleaseEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    tag_name: str
    draft: bool
    prerelease: bool


class _RemoteReleaseList(BaseModel):
    model_config = ConfigDict(frozen=True)
    root: tuple[_RemoteReleaseEntry, ...]

    @classmethod
    def model_validate_json_bytes(cls, payload: bytes) -> _RemoteReleaseList:
        parsed_entries = tuple(
            _RemoteReleaseEntry.model_validate(item) for item in cls._decode(payload)
        )
        return cls(root=parsed_entries)

    @staticmethod
    def _decode(payload: bytes) -> tuple[dict[str, object], ...]:
        decoded = json.loads(payload.decode("utf-8"))
        if not isinstance(decoded, list):
            raise ValueError("GitHub Releases API payload must be a JSON list.")
        entries: list[dict[str, object]] = []
        for item in decoded:
            if not isinstance(item, dict):
                raise ValueError("GitHub Releases API entries must be JSON objects.")
            tag_name = item.get("tag_name")
            draft = item.get("draft")
            prerelease = item.get("prerelease")
            if (
                not isinstance(tag_name, str)
                or not isinstance(draft, bool)
                or not isinstance(prerelease, bool)
            ):
                raise ValueError(
                    "GitHub Releases API entries must contain tag_name, draft, and prerelease."
                )
            entries.append(
                {"tag_name": tag_name, "draft": draft, "prerelease": prerelease}
            )
        return tuple(entries)


def resolve_product_version() -> str:
    try:
        return package_version("perdura")
    except PackageNotFoundError:
        return "unknown"


def _normalize_release_tag(tag: str) -> str | None:
    normalized_tag = tag.removeprefix("v").strip()
    if normalized_tag == "":
        return None
    try:
        Version(normalized_tag)
    except InvalidVersion:
        return None
    return normalized_tag


def _failed_lookup(detail: str) -> ReleaseLookup:
    return ReleaseLookup(succeeded=False, latest_product_version=None, detail=detail)


def _unpublished_lookup() -> ReleaseLookup:
    return ReleaseLookup(
        succeeded=True,
        latest_product_version=None,
        detail=_UNPUBLISHED_DETAIL,
    )


def _nonnegative_header_int(response: HTTPResponse, name: str) -> int | None:
    text = (response.getheader(name) or "").strip()
    if not text.isascii() or not text.isdecimal():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _describes_secondary_rate_limit(body: bytes) -> bool:
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    message = payload.get("message") if isinstance(payload, dict) else None
    return isinstance(message, str) and "secondary rate limit" in message.casefold()


def _rate_limit_lookup(response: HTTPResponse, body: bytes) -> ReleaseLookup | None:
    if response.status not in (403, 429):
        return None
    retry_after = _nonnegative_header_int(response, "Retry-After")
    quota_exhausted = response.getheader("X-RateLimit-Remaining") == "0"
    if (
        response.status == 403
        and retry_after is None
        and not quota_exhausted
        and not _describes_secondary_rate_limit(body)
    ):
        return None

    reset = (
        _nonnegative_header_int(response, "X-RateLimit-Reset")
        if quota_exhausted
        else None
    )
    hold = max(
        FAILED_RELEASE_LOOKUP_HOLD_SECONDS,
        retry_after or 0,
        0 if reset is None else reset - int(time.time()),
    )
    return ReleaseLookup(
        succeeded=False,
        latest_product_version=None,
        detail=f"GitHub Releases rate limit (HTTP {response.status}). Wait at least {hold} seconds before checking again.",
        retry_after_seconds=hold,
    )


def lookup_latest_release() -> ReleaseLookup:
    """Ask GitHub once for the latest published semantic-version release.

    HTTP 404 or a list with no published semantic-version tag is unpublished.
    A network error or 5xx answer is attempted again; any other 4xx answer,
    including a rate-limit refusal, ends the lookup as a failure.
    """
    parsed_api_url = urlparse(PERDURA_RELEASES_API_URL)
    if parsed_api_url.scheme != "https" or parsed_api_url.netloc == "":
        return _failed_lookup(
            "The configured published Releases endpoint must be an HTTPS URL."
        )
    request_path = parsed_api_url.path
    if parsed_api_url.query != "":
        request_path = f"{request_path}?{parsed_api_url.query}"
    payload: bytes | None = None
    failure_detail = ""
    for attempt in range(_MAX_RELEASE_QUERY_ATTEMPTS):
        connection = HTTPSConnection(
            parsed_api_url.netloc,
            timeout=_REQUEST_TIMEOUT_SECONDS,
        )
        repeatable = True
        try:
            connection.request(
                "GET",
                request_path,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "perdura-update-surface",
                },
            )
            response = connection.getresponse()
            body = response.read()
            if response.status == _NOT_FOUND_STATUS:
                return _unpublished_lookup()
            if response.status >= 400:
                rate_limit = _rate_limit_lookup(response, body)
                if rate_limit is not None:
                    return rate_limit
                failure_detail = f"HTTP {response.status}"
                repeatable = response.status >= _FIRST_SERVER_ERROR_STATUS
            else:
                payload = body
        except TimeoutError:
            failure_detail = "request timed out"
        except OSError as exc:
            failure_detail = str(exc)
        finally:
            connection.close()
        if payload is not None or not repeatable:
            break
        if attempt < len(_RELEASE_QUERY_BACKOFF_SECONDS):
            time.sleep(_RELEASE_QUERY_BACKOFF_SECONDS[attempt])
    if payload is None:
        return _failed_lookup(
            f"Failed to query published GitHub Releases: {failure_detail}."
        )
    try:
        remote_releases = _RemoteReleaseList.model_validate_json_bytes(payload)
    except ValueError as exc:
        return _failed_lookup(f"Failed to decode published Releases: {exc}")

    latest_version: Version | None = None
    latest_text: str | None = None
    for release in remote_releases.root:
        if release.draft or release.prerelease:
            continue
        normalized_tag = _normalize_release_tag(release.tag_name)
        if normalized_tag is None:
            continue
        candidate_version = Version(normalized_tag)
        if latest_version is None or candidate_version > latest_version:
            latest_version = candidate_version
            latest_text = normalized_tag
    if latest_text is None:
        return _unpublished_lookup()
    return ReleaseLookup(
        succeeded=True,
        latest_product_version=latest_text,
        detail="Latest version resolved from published GitHub Releases.",
    )


def _build_guided_upgrade_plan(
    surface_kind: ProductSurfaceKind,
) -> GuidedUpgradePlan:
    if surface_kind == ProductSurfaceKind.DESKTOP_APP:
        return GuidedUpgradePlan(
            title="Download the new desktop app",
            summary=(
                "The desktop app does not update itself. Each version is a new "
                "download from the project's GitHub Release."
            ),
            steps=(
                "Download the new .dmg from the latest GitHub Release and check its "
                "SHA-256 against the release notes.",
                "Quit Perdura Dashboard.",
                "Drag the new app into /Applications, replacing the old one.",
                "Clear the download's quarantine attribute, then open the app.",
            ),
            primary_command=PERDURA_DESKTOP_QUARANTINE_COMMAND,
            primary_url=PERDURA_RELEASES_PAGE_URL,
        )
    if surface_kind == ProductSurfaceKind.CLI:
        return GuidedUpgradePlan(
            title="Use a host-local upgrade path",
            summary=(
                "The CLI can only execute known local upgrade paths. When no supported "
                "path is detected, follow the documented reinstall flow."
            ),
            steps=(
                "Run `perdura update --check` to inspect the latest available release.",
                "Run `perdura update --yes` to execute the detected local upgrade path.",
                "If no path is detected, follow the reinstall guide for the target host.",
            ),
            primary_command="perdura update --check",
            primary_url=PERDURA_GUIDED_UPGRADE_DOCS_URL,
        )
    if surface_kind == ProductSurfaceKind.DEMO_STANDALONE:
        return GuidedUpgradePlan(
            title="Upgrade the deployed demo build",
            summary=(
                "Demo mode is a frontend-only surface. Upgrade the deployed frontend "
                "bundle and the backing Perdura host separately instead of attempting a "
                "local in-place install from the browser."
            ),
            steps=(
                "Upgrade the Perdura host on the target machine first.",
                "Rebuild and redeploy the dashboard frontend bundle for the demo environment.",
                "Use the documented install path when the target host is not operator-managed yet.",
            ),
            primary_command="perdura update --check",
            primary_url=PERDURA_GUIDED_UPGRADE_DOCS_URL,
        )
    return GuidedUpgradePlan(
        title="Upgrade on the host machine",
        summary=(
            "This runtime can inspect update state, but it cannot replace the local "
            "Perdura installation or desktop bundle in place."
        ),
        steps=(
            "Open a shell on the machine that hosts the Perdura backend.",
            "Run `perdura update --check` to inspect the latest available release.",
            "Run `perdura update --yes` to execute the supported local upgrade path when available.",
            "If the CLI cannot execute locally, follow the documented reinstall path.",
        ),
        primary_command="perdura update --check",
        primary_url=PERDURA_GUIDED_UPGRADE_DOCS_URL,
    )


def _compare_versions(current_version: str, latest_version: str) -> ProductUpdateStatus:
    normalized_current = _normalize_release_tag(current_version)
    if normalized_current is None:
        return ProductUpdateStatus.UNKNOWN
    current = Version(normalized_current)
    latest = Version(latest_version)
    if latest > current:
        return ProductUpdateStatus.AVAILABLE
    return ProductUpdateStatus.UP_TO_DATE


def summarize_product_update(
    surface_kind: ProductSurfaceKind,
    *,
    current_backend_version: str | None,
    release: ReleaseLookup,
) -> ProductUpdateSummary:
    current_product_version = resolve_product_version()
    latest_product_version = release.latest_product_version
    guided_upgrade = _build_guided_upgrade_plan(surface_kind)
    if not release.succeeded:
        status = ProductUpdateStatus.UNKNOWN
        detail = release.detail
    elif latest_product_version is None:
        status = ProductUpdateStatus.UNPUBLISHED
        detail = release.detail
    else:
        status = _compare_versions(current_product_version, latest_product_version)
        if status is ProductUpdateStatus.AVAILABLE:
            detail = (
                f"Perdura {latest_product_version} is available. Use the guided "
                "upgrade steps."
            )
        elif status is ProductUpdateStatus.UP_TO_DATE:
            detail = f"Perdura {current_product_version} is up to date."
        else:
            detail = release.detail
    return ProductUpdateSummary(
        current_product_version=current_product_version,
        current_backend_version=current_backend_version,
        latest_product_version=latest_product_version,
        status=status,
        detail=detail,
        guided_upgrade=guided_upgrade,
    )


def build_product_update_summary(
    surface_kind: ProductSurfaceKind,
    *,
    current_backend_version: str | None,
) -> ProductUpdateSummary:
    """Summarize from a lookup made now, for an explicit one-off check."""
    return summarize_product_update(
        surface_kind,
        current_backend_version=current_backend_version,
        release=lookup_latest_release(),
    )


class RecentReleaseLookup:
    """The Runtime's update-summary provider, answering from a recent lookup.

    A successful lookup is reused for `RELEASE_LOOKUP_REUSE_SECONDS` and a
    failed one for at least `FAILED_RELEASE_LOOKUP_HOLD_SECONDS`. A query that finds
    the held result expired performs the next lookup; queries arriving while
    it runs wait for it and share its result.
    """

    def __init__(
        self,
        lookup: Callable[[], ReleaseLookup] = lookup_latest_release,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lookup = lookup
        self._clock = clock
        self._lock = anyio.Lock()
        self._held: ReleaseLookup | None = None
        self._held_at = 0.0

    async def __call__(
        self,
        surface_kind: ProductSurfaceKind,
        *,
        current_backend_version: str | None,
    ) -> ProductUpdateSummary:
        return summarize_product_update(
            surface_kind,
            current_backend_version=current_backend_version,
            release=await self._current_release(),
        )

    async def _current_release(self) -> ReleaseLookup:
        async with self._lock:
            held = self._held
            if held is not None and self._clock() - self._held_at < (
                RELEASE_LOOKUP_REUSE_SECONDS
                if held.succeeded
                else max(FAILED_RELEASE_LOOKUP_HOLD_SECONDS, held.retry_after_seconds)
            ):
                return held
            looked_up = await anyio.to_thread.run_sync(self._lookup)
            self._held = looked_up
            self._held_at = self._clock()
            return looked_up
