"""Public traversal of marketplace entries that name a GitHub repository.

A marketplace entry may be a repository subdirectory (`git-subdir`), a
repository (`url`) or a `github` repository. Every observation goes through
`PluginUseCases`' public Dashboard operations composed with the real signed
catalog and `GithubMarketplaceCatalogSource`; GitHub is replaced by a local
`httpx.MockTransport` that serves GitHub-shaped archives.
"""

from __future__ import annotations

import io
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from helpers.external_marketplace_harness import (
    CatalogRuntime,
    boundary_context,
    mutation_context,
    use_cases_for,
)
from helpers.github_plugin_repositories import (
    DEFAULT_COMMIT,
    claude_plugin_members,
    github_archive,
    github_marketplace_transport,
)
from perdura.abi.plugin.catalog import PluginAdmissionStatus
from perdura.abi.plugin.external import (
    PluginExternalCandidateReason,
    PluginExternalCandidateStatus,
    PluginExternalComponentKind,
    PluginExternalDroppedKind,
    PluginExternalSource,
)
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.contracts.dashboard.plugins import PluginExternalCandidateView
from returns.result import Failure

_SUBDIR_ARCHIVE = "https://codeload.github.com/acme/claude-plugins/tar.gz/main"
_WHOLE_ARCHIVE = "https://codeload.github.com/acme/solo-plugin/tar.gz/HEAD"


def _subdir_entry(
    name: str = "review-tools", path: str = "plugins/review-tools"
) -> dict[str, object]:
    return {
        "name": name,
        "description": "Review helpers",
        "author": {"name": "Acme Tools", "email": "tools@example.test"},
        "category": "productivity",
        "source": {
            "source": "git-subdir",
            "url": "https://github.com/acme/claude-plugins.git",
            "path": path,
            "ref": "main",
        },
    }


def _url_entry(name: str = "solo-plugin") -> dict[str, object]:
    return {
        "name": name,
        "description": "A whole-repository plugin",
        "source": {"source": "url", "url": "https://github.com/acme/solo-plugin.git"},
    }


def _repository_archives(
    *, subdir_name: str = "review-tools", foreign: bool = False
) -> dict[str, bytes]:
    return {
        _SUBDIR_ARCHIVE: github_archive(
            "acme/claude-plugins",
            {
                **claude_plugin_members(
                    name=subdir_name,
                    prefix="plugins/review-tools/",
                    foreign_components=foreign,
                ),
                **claude_plugin_members(
                    name="other-tools", prefix="plugins/other-tools/"
                ),
                "README.md": b"# marketplace\n",
            },
        ),
        _WHOLE_ARCHIVE: github_archive(
            "acme/solo-plugin", claude_plugin_members(name="solo-plugin")
        ),
    }


async def _candidates(
    use_cases: PluginUseCases, runtime: CatalogRuntime
) -> dict[str, PluginExternalCandidateView]:
    view = (
        await use_cases.dashboard_external_candidates(
            boundary_context(),
            runtime,
            query=None,
            source=PluginExternalSource.CLAUDE_CODE,
        )
    ).unwrap()
    return {candidate.name: candidate for candidate in view.candidates}


@pytest.mark.anyio
async def test_git_subdir_and_url_entries_import_inactive_and_unbound(
    tmp_path: Path,
) -> None:
    requested: list[str] = []
    use_cases = use_cases_for(
        github_marketplace_transport(
            [_subdir_entry(), _url_entry()],
            _repository_archives(),
            requested=requested,
        )
    )
    runtime = CatalogRuntime(tmp_path / "resources")

    candidates = await _candidates(use_cases, runtime)
    subdir = candidates["review-tools"]
    whole = candidates["solo-plugin"]
    assert subdir.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
    assert whole.status is PluginExternalCandidateStatus.CHECKED_AT_IMPORT
    assert subdir.reason is None
    assert subdir.author == "Acme Tools"
    assert subdir.category == "productivity"
    assert subdir.repository == "https://github.com/acme/claude-plugins"
    assert subdir.source_path == "plugins/review-tools"
    assert whole.repository == "https://github.com/acme/solo-plugin"
    assert whole.source_path is None
    # Search reads manifests only.
    assert not any("codeload" in url for url in requested)

    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-remote"),
        runtime,
        candidate_ids=(subdir.candidate_id, whole.candidate_id),
    )
    receipts = [item.receipt for item in imported.unwrap().results]
    assert all(
        receipt is not None and receipt.status is PluginAdmissionStatus.INSTALLED
        for receipt in receipts
    )
    catalog = await use_cases.catalog(runtime)
    assert {family.name for family in catalog.packages} == {
        "review-tools",
        "solo-plugin",
    }
    assert catalog.bindings.instance == ()
    assert [package.admitted_for for package in runtime.state.plugins.packages] == [
        None,
        None,
    ]


@pytest.mark.anyio
async def test_each_unsupported_source_form_states_its_reason_and_is_never_fetched(
    tmp_path: Path,
) -> None:
    requested: list[str] = []
    entries: list[dict[str, object]] = [
        {"name": "from-npm", "source": {"source": "npm", "package": "x"}},
        {
            "name": "from-gitlab",
            "source": {"source": "url", "url": "https://gitlab.com/acme/x.git"},
        },
        {
            "name": "from-ssh",
            "source": {"source": "url", "url": "git@github.com:acme/x.git"},
        },
        {
            "name": "from-credentials",
            "source": {
                "source": "url",
                "url": "https://" + "user" + ":" + "pw" + "@" + "github.com/acme/x.git",
            },
        },
        {
            "name": "escaping-subdir",
            "source": {
                "source": "git-subdir",
                "url": "https://github.com/acme/x.git",
                "path": "../../etc",
            },
        },
        {
            "name": "escaping-local",
            "source": {"source": "local", "path": "../outside"},
        },
        {
            "name": "no-url",
            "source": {"source": "git-subdir", "path": "plugins/x"},
        },
    ]
    use_cases = use_cases_for(
        github_marketplace_transport(entries, {}, requested=requested)
    )
    runtime = CatalogRuntime(tmp_path / "resources")

    candidates = await _candidates(use_cases, runtime)

    reasons = {name: candidate.reason for name, candidate in candidates.items()}
    assert reasons == {
        "from-npm": PluginExternalCandidateReason.UNSUPPORTED_SOURCE_KIND,
        "from-gitlab": PluginExternalCandidateReason.UNSUPPORTED_SOURCE_HOST,
        "from-ssh": PluginExternalCandidateReason.UNSUPPORTED_SOURCE_HOST,
        "from-credentials": PluginExternalCandidateReason.UNSUPPORTED_SOURCE_HOST,
        "escaping-subdir": PluginExternalCandidateReason.UNSAFE_SOURCE_PATH,
        "escaping-local": PluginExternalCandidateReason.UNSAFE_SOURCE_PATH,
        "no-url": PluginExternalCandidateReason.INVALID_SOURCE,
    }
    assert all(
        candidate.status is PluginExternalCandidateStatus.UNSUPPORTED
        for candidate in candidates.values()
    )
    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-unsupported"),
        runtime,
        candidate_ids=(candidates["from-gitlab"].candidate_id,),
    )
    refusal = imported.unwrap().results[0]
    assert refusal.receipt is None
    assert refusal.error is not None
    assert not any("codeload" in url for url in requested)


@pytest.mark.anyio
async def test_a_package_named_differently_from_its_entry_is_refused(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(
        github_marketplace_transport(
            [_subdir_entry()], _repository_archives(subdir_name="impostor")
        )
    )
    runtime = CatalogRuntime(tmp_path / "resources")
    candidates = await _candidates(use_cases, runtime)

    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-impostor"),
        runtime,
        candidate_ids=(candidates["review-tools"].candidate_id,),
    )

    assert isinstance(imported, Failure)
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_an_archive_member_that_escapes_its_directory_is_refused(
    tmp_path: Path,
) -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        data = b"escaped"
        info = tarfile.TarInfo(
            name="claude-plugins-main/plugins/review-tools/../../evil"
        )
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    use_cases = use_cases_for(
        github_marketplace_transport(
            [_subdir_entry()], {_SUBDIR_ARCHIVE: buffer.getvalue()}
        )
    )
    runtime = CatalogRuntime(tmp_path / "resources")
    candidates = await _candidates(use_cases, runtime)

    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-escape"),
        runtime,
        candidate_ids=(candidates["review-tools"].candidate_id,),
    )

    assert isinstance(imported, Failure)
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_an_entry_that_pins_a_commit_imports_only_that_commit(
    tmp_path: Path,
) -> None:
    pinned = "f" * 40
    entry = _subdir_entry()
    source = entry["source"]
    assert isinstance(source, dict)
    source["sha"] = pinned
    pinned_url = f"https://codeload.github.com/acme/claude-plugins/tar.gz/{pinned}"
    members = claude_plugin_members(name="review-tools", prefix="plugins/review-tools/")

    matching = use_cases_for(
        github_marketplace_transport(
            [entry],
            {pinned_url: github_archive("acme/claude-plugins", members, commit=pinned)},
        )
    )
    runtime = CatalogRuntime(tmp_path / "match")
    candidate = (await _candidates(matching, runtime))["review-tools"]
    accepted = await matching.dashboard_import_external_plugins(
        mutation_context("import-pinned"),
        runtime,
        candidate_ids=(candidate.candidate_id,),
    )
    assert accepted.unwrap().results[0].receipt is not None

    other = use_cases_for(
        github_marketplace_transport(
            [entry],
            {
                pinned_url: github_archive(
                    "acme/claude-plugins", members, commit=DEFAULT_COMMIT
                )
            },
        )
    )
    other_runtime = CatalogRuntime(tmp_path / "other")
    other_candidate = (await _candidates(other, other_runtime))["review-tools"]
    refused = await other.dashboard_import_external_plugins(
        mutation_context("import-other-commit"),
        other_runtime,
        candidate_ids=(other_candidate.candidate_id,),
    )
    assert isinstance(refused, Failure)
    assert other_runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_an_oversized_archive_is_refused_while_streaming(
    tmp_path: Path,
) -> None:
    async def endless() -> AsyncIterator[bytes]:
        chunk = b"\0" * (1024 * 1024)
        for _ in range(200):
            yield chunk

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("claude-code/main/.claude-plugin/marketplace.json"):
            return httpx.Response(200, json={"plugins": [_subdir_entry()]})
        if url.endswith("openai/plugins/main/.agents/plugins/marketplace.json"):
            return httpx.Response(200, json={"plugins": []})
        return httpx.Response(200, content=endless())

    use_cases = use_cases_for(httpx.MockTransport(handle))
    runtime = CatalogRuntime(tmp_path / "resources")
    candidates = await _candidates(use_cases, runtime)

    imported = await use_cases.dashboard_import_external_plugins(
        mutation_context("import-oversized"),
        runtime,
        candidate_ids=(candidates["review-tools"].candidate_id,),
    )

    assert isinstance(imported, Failure)
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_checking_contents_lists_kept_and_dropped_parts_without_importing(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(
        github_marketplace_transport(
            [_subdir_entry()], _repository_archives(foreign=True)
        )
    )
    runtime = CatalogRuntime(tmp_path / "resources")
    candidates = await _candidates(use_cases, runtime)

    contents = (
        await use_cases.dashboard_inspect_external_plugin(
            boundary_context(),
            runtime,
            candidate_id=candidates["review-tools"].candidate_id,
        )
    ).unwrap()

    kept = {(component.kind, component.name) for component in contents.kept}
    assert kept == {
        (PluginExternalComponentKind.SKILL, "lint"),
        (PluginExternalComponentKind.COMMAND, "review-changes"),
        (PluginExternalComponentKind.MCP_SERVER, "docs"),
    }
    assert {component.kind for component in contents.dropped} == {
        PluginExternalDroppedKind.AGENTS,
        PluginExternalDroppedKind.HOOKS,
    }
    assert runtime.state.plugins.packages == ()


@pytest.mark.anyio
async def test_checking_contents_of_an_unsupported_candidate_is_refused(
    tmp_path: Path,
) -> None:
    use_cases = use_cases_for(
        github_marketplace_transport(
            [{"name": "from-npm", "source": {"source": "npm", "package": "x"}}], {}
        )
    )
    runtime = CatalogRuntime(tmp_path / "resources")
    candidates = await _candidates(use_cases, runtime)

    contents = await use_cases.dashboard_inspect_external_plugin(
        boundary_context(), runtime, candidate_id=candidates["from-npm"].candidate_id
    )

    assert isinstance(contents, Failure)


pytestmark = pytest.mark.contract_family("runtime.plugins")
