"""Behavior coverage for the configured official GitHub marketplace source.

Every test drives the real `GithubMarketplaceCatalogSource` against an
`httpx.MockTransport`, never a fake standing in for the class under test. No
test performs a live network call. Search is observed through the requests it
sends and the candidates it returns; import-time reading through `materialize`.
"""

from __future__ import annotations

import io
import json
import tarfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from helpers.instance_cache import instance_cache_for_tests
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.external import (
    PluginExternalCandidateKind,
    PluginExternalCandidateStatus,
    PluginExternalSource,
)
from perdura.app.plugin.external import ExternalPluginCandidate
from perdura.infra.plugin.external_catalog import (
    github_marketplace_source as marketplace,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    GithubMarketplaceCatalogSource,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    MarketplaceManifestCache,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.runtime.process_scratch import PROCESS_SCRATCH_AREA

_CODEX_REPOSITORY = SimpleNamespace(
    source=PluginExternalSource.CODEX,
    manifest_url="https://raw.githubusercontent.com/openai/plugins/main/.agents/plugins/marketplace.json",
    archive_url="https://codeload.github.com/openai/plugins/tar.gz/refs/heads/main",
    archive_root="plugins-main",
)
_CLAUDE_REPOSITORY = SimpleNamespace(
    source=PluginExternalSource.CLAUDE_CODE,
    manifest_url="https://raw.githubusercontent.com/anthropics/claude-code/main/.claude-plugin/marketplace.json",
    archive_url="https://codeload.github.com/anthropics/claude-code/tar.gz/refs/heads/main",
    archive_root="claude-code-main",
)


def _deadline(*, seconds: float = 10.0) -> LocalDeadline:
    return LocalDeadline(monotonic_at=time.monotonic() + seconds)


def _plugin_json_bytes(*, name: str, version: str, description: str) -> bytes:
    return json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": version,
            "description": description,
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                }
            },
        },
        sort_keys=True,
    ).encode("utf-8")


def _tar_gz(archive_root: str, members: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for relative_path, data in members.items():
            info = tarfile.TarInfo(name=f"{archive_root}/{relative_path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _package_archive_bytes(
    plugin_relpath: str, *, name: str, version: str, description: str
) -> dict[str, bytes]:
    return {
        f"{plugin_relpath}/plugin.json": _plugin_json_bytes(
            name=name, version=version, description=description
        ),
        f"{plugin_relpath}/dev.perdura/plugin.py": (
            b"def register(ctx):\n    return None\n"
        ),
    }


def _empty_manifest_response() -> httpx.Response:
    return httpx.Response(200, content=json.dumps({"plugins": []}).encode())


def _handler(
    responses: Mapping[str, Callable[[httpx.Request], httpx.Response]],
) -> Callable[[httpx.Request], httpx.Response]:
    manifest_urls = {
        repository.manifest_url
        for repository in (_CODEX_REPOSITORY, _CLAUDE_REPOSITORY)
    }

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in responses:
            return responses[url](request)
        if url in manifest_urls:
            return _empty_manifest_response()
        return httpx.Response(404, content=b"not found")

    return handle


def _manifest_cache(directory: Path | None = None) -> MarketplaceManifestCache:
    return MarketplaceManifestCache(
        directory
        if directory is not None
        else process_scratch_for_tests().directory("marketplace-manifests-"),
        configured_urls=marketplace.MARKETPLACE_MANIFEST_URLS,
        body_limit=marketplace.MARKETPLACE_MANIFEST_LIMIT,
        storage_guard=_storage_guard,
    )


def _storage_guard() -> None:
    instance_cache_for_tests().area(PROCESS_SCRATCH_AREA).require_available()


def _source_with(
    handle: Callable[[httpx.Request], httpx.Response],
    *,
    manifest_cache: MarketplaceManifestCache | None = None,
) -> GithubMarketplaceCatalogSource:
    return GithubMarketplaceCatalogSource(
        CanonicalPluginArchiveAdapter(process_scratch_for_tests()),
        transport=httpx.MockTransport(handle),
        storage_guard=_storage_guard,
        manifest_cache=manifest_cache
        if manifest_cache is not None
        else _manifest_cache(),
        extract_root=process_scratch_for_tests().directory("github-marketplace-"),
    )


def _source(
    responses: Mapping[str, Callable[[httpx.Request], httpx.Response]],
) -> GithubMarketplaceCatalogSource:
    return _source_with(_handler(responses))


def _sample_manifest(**entry_fields: object) -> dict[str, object]:
    return {
        "plugins": [
            {
                "name": "sample-tool",
                "description": "A downloadable Codex marketplace package",
                "source": {"source": "local", "path": "./plugins/sample-tool"},
                "category": "Productivity",
                **entry_fields,
            }
        ]
    }


def _sample_archive(*, name: str = "sample-tool", version: str = "1.2.3") -> bytes:
    return _tar_gz(
        _CODEX_REPOSITORY.archive_root,
        _package_archive_bytes(
            "plugins/sample-tool",
            name=name,
            version=version,
            description="A downloadable Codex marketplace package",
        ),
    )


def _codex_candidate(
    candidates: tuple[ExternalPluginCandidate, ...],
) -> ExternalPluginCandidate:
    (candidate,) = (
        candidate
        for candidate in candidates
        if candidate.source is PluginExternalSource.CODEX
    )
    return candidate


def test_owned_sources_are_exactly_the_two_configured_marketplaces() -> None:
    source = _source({})

    assert source.owned_sources == {
        PluginExternalSource.CODEX,
        PluginExternalSource.CLAUDE_CODE,
    }


@pytest.mark.anyio
async def test_search_reads_only_manifests_and_checks_local_entries_at_import() -> None:
    requested: list[str] = []
    manifest = json.dumps(_sample_manifest()).encode()

    def handle(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if str(request.url) == _CODEX_REPOSITORY.manifest_url:
            return httpx.Response(200, content=manifest)
        return _handler({})(request)

    source = _source_with(handle)

    snapshot = await source.search(query=None, deadline=_deadline())

    assert set(requested) == marketplace.MARKETPLACE_MANIFEST_URLS
    candidate = _codex_candidate(snapshot.candidates)
    assert candidate.name == "sample-tool"
    assert candidate.version is None
    assert candidate.content_digest is None
    assert candidate.root is None
    assert candidate.description == "A downloadable Codex marketplace package"
    assert candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
    assert candidate.kind is PluginExternalCandidateKind.MARKETPLACE_PACKAGE
    assert candidate.search_terms == ("Productivity",)
    health_by_source = {status.source: status for status in snapshot.sources}
    assert health_by_source[PluginExternalSource.CODEX].available is True
    assert health_by_source[PluginExternalSource.CODEX].installed_count == 1


@pytest.mark.anyio
async def test_a_declared_entry_version_is_the_candidate_version() -> None:
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200, content=json.dumps(_sample_manifest(version="1.2.3")).encode()
            ),
        }
    )

    snapshot = await source.search(query=None, deadline=_deadline())

    assert _codex_candidate(snapshot.candidates).version == "1.2.3"


@pytest.mark.anyio
async def test_materialize_reads_the_archive_package_into_a_ready_candidate() -> None:
    archive = _sample_archive()
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200, content=json.dumps(_sample_manifest()).encode()
            ),
            _CODEX_REPOSITORY.archive_url: lambda _r: httpx.Response(
                200, content=archive
            ),
        }
    )
    snapshot = await source.search(query=None, deadline=_deadline())

    ready = await source.materialize(_codex_candidate(snapshot.candidates))

    assert ready.status is PluginExternalCandidateStatus.READY
    assert ready.name == "sample-tool"
    assert ready.version == "1.2.3"
    assert ready.root is not None
    built = CanonicalPluginArchiveAdapter(process_scratch_for_tests()).build(ready.root)
    assert ready.content_digest == built.content_digest
    assert ready.revision == _codex_candidate(snapshot.candidates).revision


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("entry_fields", "package_name", "package_version"),
    [
        pytest.param({}, "other-tool", "1.2.3", id="package-name-differs"),
        pytest.param(
            {"version": "9.9.9"}, "sample-tool", "1.2.3", id="declared-version-differs"
        ),
    ],
)
async def test_materialize_refuses_a_package_that_does_not_match_its_entry(
    entry_fields: dict[str, object],
    package_name: str,
    package_version: str,
) -> None:
    archive = _sample_archive(name=package_name, version=package_version)
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200, content=json.dumps(_sample_manifest(**entry_fields)).encode()
            ),
            _CODEX_REPOSITORY.archive_url: lambda _r: httpx.Response(
                200, content=archive
            ),
        }
    )
    snapshot = await source.search(query=None, deadline=_deadline())

    with pytest.raises(ValueError):
        await source.materialize(_codex_candidate(snapshot.candidates))


@pytest.mark.anyio
async def test_materialize_refuses_an_unsupported_candidate_before_any_fetch() -> None:
    requested: list[str] = []
    manifest = {
        "plugins": [
            {
                "name": "remote-tool",
                "source": {"source": "git", "url": "https://example.test/r.git"},
            }
        ]
    }

    def handle(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if str(request.url) == _CODEX_REPOSITORY.manifest_url:
            return httpx.Response(200, content=json.dumps(manifest).encode())
        return _handler({})(request)

    source = _source_with(handle)
    snapshot = await source.search(query=None, deadline=_deadline())
    requested.clear()

    with pytest.raises(ValueError):
        await source.materialize(_codex_candidate(snapshot.candidates))
    assert requested == []


@pytest.mark.anyio
async def test_a_non_local_entry_is_visible_as_unsupported_not_dropped() -> None:
    manifest = {
        "plugins": [
            {
                "name": "remote-tool",
                "description": "Hosted outside the pinned repository",
                "source": {"source": "git", "url": "https://example.test/repo.git"},
                "category": "Other",
            }
        ]
    }
    responses = {
        _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
            200, content=json.dumps(manifest).encode()
        ),
    }
    source = _source(responses)

    snapshot = await source.search(query=None, deadline=_deadline())

    codex_candidates = [
        candidate
        for candidate in snapshot.candidates
        if candidate.source is PluginExternalSource.CODEX
    ]
    assert len(codex_candidates) == 1
    candidate = codex_candidates[0]
    assert candidate.name == "remote-tool"
    assert candidate.description == "Hosted outside the pinned repository"
    assert candidate.status is PluginExternalCandidateStatus.UNSUPPORTED
    assert candidate.kind is PluginExternalCandidateKind.MARKETPLACE_PACKAGE
    assert candidate.enabled is False


@pytest.mark.anyio
async def test_a_path_escaping_entry_is_visible_as_unsupported_not_dropped() -> None:
    manifest = {
        "plugins": [
            {
                "name": "escape-tool",
                "description": "Declares a path outside the repository root",
                "source": {"source": "local", "path": "../outside"},
            }
        ]
    }
    responses = {
        _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
            200, content=json.dumps(manifest).encode()
        ),
    }
    source = _source(responses)

    snapshot = await source.search(query=None, deadline=_deadline())

    codex_candidates = [
        candidate
        for candidate in snapshot.candidates
        if candidate.source is PluginExternalSource.CODEX
    ]
    assert len(codex_candidates) == 1
    assert codex_candidates[0].status is PluginExternalCandidateStatus.UNSUPPORTED


@pytest.mark.anyio
async def test_an_entry_with_no_usable_name_is_dropped() -> None:
    manifest = {
        "plugins": [
            {"description": "no name at all", "source": "./plugins/nameless"},
            {"name": "   ", "source": "./plugins/blank-name"},
            "not-even-an-object",
        ]
    }
    responses = {
        _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
            200, content=json.dumps(manifest).encode()
        ),
    }
    source = _source(responses)

    snapshot = await source.search(query=None, deadline=_deadline())

    assert snapshot.candidates == ()


@pytest.mark.anyio
async def test_a_redirect_outside_configured_github_hosts_is_refused() -> None:
    evil_url = "https://evil.example.test/marketplace.json"

    def _redirect(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": evil_url})

    def _evil_manifest(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"plugins": []}).encode())

    responses = {
        _CODEX_REPOSITORY.manifest_url: _redirect,
        evil_url: _evil_manifest,
    }
    source = _source(responses)

    snapshot = await source.search(query=None, deadline=_deadline())

    health_by_source = {status.source: status for status in snapshot.sources}
    codex_health = health_by_source[PluginExternalSource.CODEX]
    assert codex_health.available is False
    assert "outside GitHub" in (codex_health.message or "")
    assert snapshot.candidates == ()


@pytest.mark.anyio
async def test_an_oversized_manifest_is_refused() -> None:
    oversized = b"0" * (marketplace.MARKETPLACE_MANIFEST_LIMIT + 1)
    responses = {
        _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
            200, content=oversized
        ),
    }
    source = _source(responses)

    snapshot = await source.search(query=None, deadline=_deadline())

    health_by_source = {status.source: status for status in snapshot.sources}
    assert health_by_source[PluginExternalSource.CODEX].available is False
    assert "size limit" in (health_by_source[PluginExternalSource.CODEX].message or "")


@pytest.mark.anyio
async def test_materialize_refuses_an_oversized_archive() -> None:
    oversized = b"0" * (81 * 1024 * 1024)
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200, content=json.dumps(_sample_manifest()).encode()
            ),
            _CODEX_REPOSITORY.archive_url: lambda _r: httpx.Response(
                200, content=oversized
            ),
        }
    )
    snapshot = await source.search(query=None, deadline=_deadline())

    with pytest.raises(ValueError):
        await source.materialize(_codex_candidate(snapshot.candidates))


@pytest.mark.anyio
async def test_materialize_refuses_an_oversized_archive_member() -> None:
    members = _package_archive_bytes(
        "plugins/sample-tool",
        name="sample-tool",
        version="1.0.0",
        description="fixture",
    )
    members["plugins/sample-tool/oversized.bin"] = b"0" * (9 * 1024 * 1024)
    archive = _tar_gz(_CODEX_REPOSITORY.archive_root, members)
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200, content=json.dumps(_sample_manifest()).encode()
            ),
            _CODEX_REPOSITORY.archive_url: lambda _r: httpx.Response(
                200, content=archive
            ),
        }
    )
    snapshot = await source.search(query=None, deadline=_deadline())

    with pytest.raises(ValueError):
        await source.materialize(_codex_candidate(snapshot.candidates))


@pytest.mark.anyio
async def test_a_second_materialize_revalidates_the_archive_and_reuses_its_extraction() -> (
    None
):
    archive = _sample_archive()
    archive_statuses: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == _CODEX_REPOSITORY.manifest_url:
            return httpx.Response(200, content=json.dumps(_sample_manifest()).encode())
        if url == _CODEX_REPOSITORY.archive_url:
            response = (
                httpx.Response(304)
                if request.headers.get("if-none-match") == '"archive-etag"'
                else httpx.Response(
                    200, content=archive, headers={"ETag": '"archive-etag"'}
                )
            )
            archive_statuses.append(response.status_code)
            return response
        return _handler({})(request)

    source = _source_with(handle)
    snapshot = await source.search(query=None, deadline=_deadline())
    candidate = _codex_candidate(snapshot.candidates)

    first = await source.materialize(candidate)
    second = await source.materialize(candidate)

    assert archive_statuses == [200, 304]
    assert (second.root, second.content_digest) == (first.root, first.content_digest)


@pytest.mark.anyio
async def test_a_changed_archive_is_refetched_and_read_again() -> None:
    served = iter([("1.0.0", '"archive-v1"'), ("2.0.0", '"archive-v2"')])

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == _CODEX_REPOSITORY.manifest_url:
            return httpx.Response(200, content=json.dumps(_sample_manifest()).encode())
        if url == _CODEX_REPOSITORY.archive_url:
            # A real upstream change: GitHub serves the new body and a new
            # ETag regardless of any `If-None-Match` this adapter sent.
            version, etag = next(served)
            return httpx.Response(
                200, content=_sample_archive(version=version), headers={"ETag": etag}
            )
        return _handler({})(request)

    source = _source_with(handle)
    snapshot = await source.search(query=None, deadline=_deadline())
    candidate = _codex_candidate(snapshot.candidates)

    first = await source.materialize(candidate)
    second = await source.materialize(candidate)

    assert (first.version, second.version) == ("1.0.0", "2.0.0")
    assert first.root != second.root


@pytest.mark.anyio
async def test_a_new_source_revalidates_the_stored_manifest_and_reuses_it_on_304() -> (
    None
):
    cache_directory = process_scratch_for_tests().directory("marketplace-manifests-")
    manifest = json.dumps(_sample_manifest()).encode()
    conditional_headers: list[str | None] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) != _CODEX_REPOSITORY.manifest_url:
            return _handler({})(request)
        conditional_headers.append(request.headers.get("if-none-match"))
        if request.headers.get("if-none-match") == '"manifest-etag"':
            return httpx.Response(304)
        return httpx.Response(
            200, content=manifest, headers={"ETag": '"manifest-etag"'}
        )

    first = await _source_with(
        handle, manifest_cache=_manifest_cache(cache_directory)
    ).search(query=None, deadline=_deadline())
    # A restarted Host composes a new source over the same cache directory.
    second = await _source_with(
        handle, manifest_cache=_manifest_cache(cache_directory)
    ).search(query=None, deadline=_deadline())

    assert conditional_headers == [None, '"manifest-etag"']
    assert (
        _codex_candidate(second.candidates).revision
        == _codex_candidate(first.candidates).revision
    )


@pytest.mark.anyio
async def test_two_configured_repositories_are_probed_concurrently() -> None:
    codex_manifest = {"plugins": []}
    claude_manifest = {"plugins": []}
    responses = {
        _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
            200, content=json.dumps(codex_manifest).encode()
        ),
        _CLAUDE_REPOSITORY.manifest_url: lambda _r: httpx.Response(
            200, content=json.dumps(claude_manifest).encode()
        ),
    }
    source = _source(responses)

    snapshot = await source.search(query=None, deadline=_deadline())

    assert {status.source for status in snapshot.sources} == {
        PluginExternalSource.CODEX,
        PluginExternalSource.CLAUDE_CODE,
    }
    assert all(status.available for status in snapshot.sources)


@pytest.mark.anyio
async def test_a_hanging_repository_does_not_block_the_other_repository() -> None:
    async def _hang(_request: httpx.Request) -> httpx.Response:
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    claude_manifest = {"plugins": []}
    responses = {
        _CODEX_REPOSITORY.manifest_url: _hang,
        _CLAUDE_REPOSITORY.manifest_url: lambda _r: httpx.Response(
            200, content=json.dumps(claude_manifest).encode()
        ),
    }
    source = _source(responses)

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        snapshot = await source.search(query=None, deadline=_deadline(seconds=0.1))

    health_by_source = {status.source: status for status in snapshot.sources}
    assert health_by_source[PluginExternalSource.CLAUDE_CODE].available is True
    assert health_by_source[PluginExternalSource.CODEX].available is False
    assert "deadline" in (health_by_source[PluginExternalSource.CODEX].message or "")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "source_value",
    ["./plugins/linear", {"source": "local", "path": "./plugins/linear"}],
)
async def test_a_repository_local_entry_is_discoverable(source_value: object) -> None:
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200,
                json={
                    "plugins": [
                        {
                            "name": "linear",
                            "source": source_value,
                            "description": "Linear",
                        }
                    ]
                },
            )
        }
    )
    snapshot = await source.search(query=None, deadline=_deadline())
    candidate = _codex_candidate(snapshot.candidates)
    assert candidate.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT


@pytest.mark.anyio
@pytest.mark.parametrize(
    "source_value",
    [
        {"source": "local", "path": "/etc/passwd"},
        {"source": "local", "path": "../outside"},
        {"source": "git", "path": "./plugins/x"},
    ],
)
async def test_an_escaping_or_nonlocal_entry_is_unsupported(
    source_value: object,
) -> None:
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200, json={"plugins": [{"name": "linear", "source": source_value}]}
            )
        }
    )
    snapshot = await source.search(query=None, deadline=_deadline())
    assert (
        _codex_candidate(snapshot.candidates).status
        is PluginExternalCandidateStatus.UNSUPPORTED
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload", [{"plugins": {"name": "not-a-list"}}, ["not", "an", "object"]]
)
async def test_a_malformed_manifest_reports_an_unavailable_source(
    payload: object,
) -> None:
    source = _source(
        {_CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(200, json=payload)}
    )
    snapshot = await source.search(query=None, deadline=_deadline())
    assert not next(
        item for item in snapshot.sources if item.source is PluginExternalSource.CODEX
    ).available
    assert snapshot.candidates == ()


@pytest.mark.anyio
async def test_concurrent_materializations_of_one_repository_share_one_extraction() -> (
    None
):
    archive = _sample_archive()
    first_archive_request = anyio.Event()
    release_archive = anyio.Event()
    archive_statuses: list[int] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == _CODEX_REPOSITORY.manifest_url:
            return httpx.Response(200, content=json.dumps(_sample_manifest()).encode())
        if url == _CODEX_REPOSITORY.archive_url:
            if request.headers.get("if-none-match") == '"archive-etag"':
                archive_statuses.append(304)
                return httpx.Response(304)
            first_archive_request.set()
            await release_archive.wait()
            archive_statuses.append(200)
            return httpx.Response(
                200, content=archive, headers={"ETag": '"archive-etag"'}
            )
        return _handler({})(request)

    source = GithubMarketplaceCatalogSource(
        CanonicalPluginArchiveAdapter(process_scratch_for_tests()),
        transport=httpx.MockTransport(handle),
        storage_guard=_storage_guard,
        manifest_cache=_manifest_cache(),
        extract_root=process_scratch_for_tests().directory("github-marketplace-"),
    )
    snapshot = await source.search(query=None, deadline=_deadline())
    candidate = _codex_candidate(snapshot.candidates)
    results: list[ExternalPluginCandidate] = []

    async def materialize() -> None:
        results.append(await source.materialize(candidate))

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(materialize)
            await first_archive_request.wait()
            tasks.start_soon(materialize)
            release_archive.set()

    # The second caller waited for the first extraction and revalidated it.
    assert archive_statuses == [200, 304]
    assert len({(result.root, result.content_digest) for result in results}) == 1


@pytest.mark.anyio
async def test_a_package_that_does_not_build_is_refused_naming_its_entry_only() -> None:
    members = _package_archive_bytes(
        "plugins/sample-tool", name="sample-tool", version="1.0.0", description="d"
    )
    members["plugins/sample-tool/plugin.json"] = b"{not json"
    archive = _tar_gz(_CODEX_REPOSITORY.archive_root, members)
    source = _source(
        {
            _CODEX_REPOSITORY.manifest_url: lambda _r: httpx.Response(
                200, content=json.dumps(_sample_manifest()).encode()
            ),
            _CODEX_REPOSITORY.archive_url: lambda _r: httpx.Response(
                200, content=archive
            ),
        }
    )
    snapshot = await source.search(query=None, deadline=_deadline())

    with pytest.raises(ValueError) as refusal:
        await source.materialize(_codex_candidate(snapshot.candidates))

    # The archive is unpacked under the process scratch lease; the refusal a
    # caller reads names the entry, never that Host location.
    host_scratch_root = str(process_scratch_for_tests().root)
    assert host_scratch_root not in str(refusal.value)
    assert "sample-tool" in str(refusal.value)
