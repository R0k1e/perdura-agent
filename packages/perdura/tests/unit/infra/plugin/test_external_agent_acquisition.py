"""External acquisition crosses real current policy and native file authorities."""

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from helpers.plugin_acquisition_context import context
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.external import PluginExternalSource
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    NetworkEndpointPermissionObject,
    PermissionDeniedError,
)
from perdura.app.plugin_scaffold import PluginScaffoldRequest, render_plugin_scaffold
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateAuthority,
)
from perdura.infra.plugin.external_catalog.catalog import SignedExternalPluginCatalog
from perdura.infra.plugin.external_catalog.composite import (
    CompositeExternalPluginCatalog,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    MARKETPLACE_MANIFEST_LIMIT,
    MARKETPLACE_MANIFEST_URLS,
    GithubMarketplaceCatalogSource,
)
from perdura.infra.plugin.external_catalog.installed_cli_source import (
    InstalledCliCatalogSource,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    MarketplaceManifestCache,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.kernel.context.resolution import ContextLineage

MANIFEST_URL = "https://raw.githubusercontent.com/openai/plugins/main/.agents/plugins/marketplace.json"
ARCHIVE_URL = "https://codeload.github.com/openai/plugins/tar.gz/refs/heads/main"


def _policy(
    policy,
    *,
    approval=ApprovalPolicy.ON_REQUEST,
    network=True,
    private=None,
    external_shell=False,
):
    entries = (
        (
            AlwaysAllowEntry(
                kind=EscalationKind.SHELL_EXTERNAL,
                target=ExecutionEnvironmentBoundary.HOST.value,
            ),
        )
        if external_shell
        else ()
    )

    async def lineage(context_id):
        assert context_id == policy.record.context_id
        return ContextLineage(
            nodes=(policy.record,),
            approval=approval,
            network=network,
            always_allow=entries,
            instance_private_root=None if private is None else str(private),
        )

    policy.lineage = lineage


def marketplace(root, handler):
    directory = root / "private" / "manifests"
    directory.mkdir()
    cache = MarketplaceManifestCache(
        directory,
        configured_urls=MARKETPLACE_MANIFEST_URLS,
        body_limit=MARKETPLACE_MANIFEST_LIMIT,
        storage_guard=lambda: None,
    )
    adapter = GithubMarketplaceCatalogSource(
        CanonicalPluginArchiveAdapter(process_scratch_for_tests()),
        extract_root=root / "private" / "archives",
        manifest_cache=cache,
        storage_guard=lambda: None,
        transport=httpx.MockTransport(handler),
    )
    return (
        SignedExternalPluginCatalog(
            CompositeExternalPluginCatalog((adapter,)),
            SignedExternalPluginCandidateAuthority.create(),
        ),
        cache,
        directory,
    )


def manifest():
    return {
        "plugins": [
            {"name": "weather", "version": "1.0.0", "source": "./plugins/weather"}
        ]
    }


def archive_bytes(prefix="plugins-main/plugins/weather/"):
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(name="weather", version="1.0.0")
    )
    # Canonical scaffold bytes are the same source shape used by local creation.
    adapter = CanonicalPluginArchiveAdapter(process_scratch_for_tests())
    root = process_scratch_for_tests().directory("external-source-")
    initialized = adapter.initialize(private_root=root, scaffold=scaffold)
    source = Path(initialized["path"])
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in source.rglob("*"):
            if path.is_file():
                content = path.read_bytes()
                member = tarfile.TarInfo(prefix + path.relative_to(source).as_posix())
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue(), adapter.build(source)


@pytest.mark.asyncio
async def test_search_preparation_does_no_http_or_cache_write_and_effect_reads_only_selected_source(
    tmp_path,
):
    requests = []

    def handle(request):
        requests.append(str(request.url))
        return httpx.Response(200, json=manifest())

    async with context(tmp_path / "native") as (ctx, policy):
        catalog, cache, directory = marketplace(ctx.workdir, handle)
        plan = await catalog.prepare_agent_search(
            ctx=ctx, query="weather", source=PluginExternalSource.CODEX
        )
        try:
            assert requests == []
            assert list(directory.iterdir()) == []
            snapshot = await plan.search(ctx)
            assert [item.name for item in snapshot.candidates] == ["weather"]
            assert requests == [MANIFEST_URL]
            assert (
                cache.load(MANIFEST_URL).content()
                == json.dumps(manifest(), separators=(",", ":")).encode()
            )
            assert len(list(directory.iterdir())) == 1
        finally:
            plan.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination",
    [
        "https://github.com/openai/plugins/manifest.json",
        "https://example.invalid/manifest.json",
        "http://raw.githubusercontent.com/manifest.json",
        "https://secret@github.com/manifest.json",
    ],
)
async def test_redirect_is_not_requested_without_its_current_endpoint_authority(
    tmp_path, destination
):
    requests = []

    def handle(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"location": destination})

    async with context(tmp_path / "native") as (ctx, policy):
        catalog, _, directory = marketplace(ctx.workdir, handle)
        plan = await catalog.prepare_agent_search(
            ctx=ctx, query=None, source=PluginExternalSource.CODEX
        )
        try:
            snapshot = await plan.search(ctx)
            assert not snapshot.sources[0].available
            if destination.startswith("https://github.com/"):
                assert requests[0] == MANIFEST_URL
                assert destination in requests
            else:
                assert requests == [MANIFEST_URL]
            assert list(directory.iterdir()) == []
        finally:
            plan.close()


@pytest.mark.asyncio
async def test_signed_package_acquisition_fetches_exact_repository_and_captures_frozen_bytes(
    tmp_path,
):
    requests = []
    package_bytes, expected = archive_bytes()

    def handle(request):
        requests.append(str(request.url))
        if str(request.url) == MANIFEST_URL:
            return httpx.Response(200, json=manifest())
        if str(request.url) == ARCHIVE_URL:
            return httpx.Response(200, content=package_bytes)
        raise AssertionError("A signed package must not fan out to another source")

    async with context(tmp_path / "native") as (ctx, policy):
        catalog, _, _ = marketplace(ctx.workdir, handle)
        search = await catalog.prepare_agent_search(
            ctx=ctx, query=None, source=PluginExternalSource.CODEX
        )
        try:
            candidate = (await search.search(ctx)).candidates[0]
        finally:
            search.close()
        requests.clear()
        package = await catalog.prepare_agent_package(
            ctx=ctx, candidate_id=candidate.candidate_id
        )
        try:
            assert requests == []
            captured = await package.capture(ctx)
            assert requests == [MANIFEST_URL, ARCHIVE_URL]
            assert captured.manifest.name == "weather"
            assert captured.manifest.version == "1.0.0"
            assert captured.content == expected.content
            assert captured.content_digest == expected.content_digest
            assert captured.manifest == expected.manifest
            assert not (ctx.workdir / "private" / "archives").exists()
        finally:
            package.close()


@pytest.mark.asyncio
async def test_signed_git_subdir_acquisition_reads_only_its_own_repository_subtree(
    tmp_path,
):
    requests = []
    remote_archive = "https://codeload.github.com/acme/tools/tar.gz/HEAD"
    package_bytes, expected = archive_bytes(
        "tools-" + "01234567" * 5 + "/plugins/weather/"
    )
    entries = {
        "plugins": [
            {
                "name": "weather",
                "version": "1.0.0",
                "source": {
                    "source": "git-subdir",
                    "url": "https://github.com/acme/tools.git",
                    "path": "plugins/weather",
                },
            }
        ]
    }

    def handle(request):
        requests.append(str(request.url))
        if str(request.url) == MANIFEST_URL:
            return httpx.Response(200, json=entries)
        if str(request.url) == remote_archive:
            return httpx.Response(200, content=package_bytes)
        raise AssertionError("A signed package must not fan out to another source")

    async with context(tmp_path / "native") as (ctx, policy):
        catalog, _, _ = marketplace(ctx.workdir, handle)
        search = await catalog.prepare_agent_search(
            ctx=ctx, query=None, source=PluginExternalSource.CODEX
        )
        try:
            candidate = (await search.search(ctx)).candidates[0]
        finally:
            search.close()
        requests.clear()
        package = await catalog.prepare_agent_package(
            ctx=ctx, candidate_id=candidate.candidate_id
        )
        try:
            captured = await package.capture(ctx)
            assert requests == [MANIFEST_URL, remote_archive]
            assert captured.content_digest == expected.content_digest
        finally:
            package.close()


class ScriptedProcess:
    def __init__(self, output):
        self.output = output
        self.terminated = False

    async def communicate(self, *, timeout, on_stdout, on_stderr):
        on_stdout(self.output)
        return SimpleNamespace(stdout=self.output, stderr=b"", returncode=0)

    async def terminate(self, *, grace_s):
        self.terminated = True
        return 0


class ScriptedCli:
    """A fake transport only; all authorization uses the actual resolver."""

    def __init__(self, executable, package):
        self.executable = str(executable)
        self.calls = []
        self.process = ScriptedProcess(
            json.dumps(
                [{"name": "weather", "path": str(package), "enabled": True}]
            ).encode()
        )

    def resolve(self, executable):
        self.calls.append(("resolve", executable))
        return self.executable

    def execution_environment(self, *, instance_id, context_id):
        return ExecutionEnvironmentPermissionObject(
            instance_id=instance_id,
            context_id=context_id,
            boundary=ExecutionEnvironmentBoundary.HOST,
            principal_identity="test-transport-principal",
        )

    async def spawn(self, argv, **kwargs):
        self.calls.append(("spawn", tuple(argv)))
        return self.process


@pytest.mark.asyncio
async def test_cli_discovered_root_none_refuses_before_package_bytes(
    tmp_path, monkeypatch
):
    async with context(tmp_path / "native") as (ctx, policy):
        archive = CanonicalPluginArchiveAdapter(process_scratch_for_tests())
        initialized = archive.initialize(
            private_root=ctx.workdir / "private",
            scaffold=render_plugin_scaffold(
                PluginScaffoldRequest(name="weather", version="1.0.0")
            ),
        )
        root = Path(initialized["path"])
        executable = ctx.workdir / "vendor-cli"
        executable.write_bytes(b"fake transport executable identity")
        cli = ScriptedCli(executable, root)
        captures = []
        real_capture = archive.capture_agent_host_source

        async def observe_capture(**kwargs):
            captures.append(kwargs["path"])
            return await real_capture(**kwargs)

        monkeypatch.setattr(archive, "capture_agent_host_source", observe_capture)
        source = InstalledCliCatalogSource(archive, None, host_cli=cli)
        plan = await source.prepare_agent_search(
            ctx=ctx, query=None, source=PluginExternalSource.CODEX
        )
        try:
            assert cli.calls == [("resolve", "codex")]
            _policy(
                policy,
                approval=ApprovalPolicy.NEVER,
                external_shell=True,
                private=Path("/agent"),
            )
            with pytest.raises(PermissionDeniedError):
                await plan.search(ctx)
            assert cli.calls == [
                ("resolve", "codex"),
                ("spawn", (str(executable), "plugin", "list", "--json")),
            ]
            assert cli.process.terminated
            assert captures == []
        finally:
            plan.close()


@pytest.mark.asyncio
async def test_source_service_none_after_prepare_refuses_before_http(tmp_path):
    requests = []
    async with context(tmp_path / "native") as (ctx, policy):
        catalog, _, directory = marketplace(
            ctx.workdir,
            lambda request: requests.append(request)
            or httpx.Response(200, json=manifest()),
        )
        plan = await catalog.prepare_agent_search(
            ctx=ctx, query=None, source=PluginExternalSource.CODEX
        )
        try:
            _policy(policy, approval=ApprovalPolicy.NEVER, network=False)
            with pytest.raises(PermissionDeniedError) as denied:
                await plan.search(ctx)
            assert any(
                isinstance(requirement.object, NetworkEndpointPermissionObject)
                for requirement in denied.value.requirements
            )
            assert requests == []
            assert list(directory.iterdir()) == []
        finally:
            plan.close()


@pytest.mark.asyncio
async def test_execution_environment_none_after_prepare_refuses_before_cli_spawn(
    tmp_path,
):
    async with context(tmp_path / "native") as (ctx, policy):
        executable = ctx.workdir / "vendor-cli"
        executable.write_bytes(b"fake transport executable identity")
        cli = ScriptedCli(executable, ctx.workdir / "private" / "undiscovered")
        source = InstalledCliCatalogSource(
            CanonicalPluginArchiveAdapter(process_scratch_for_tests()),
            None,
            host_cli=cli,
        )
        plan = await source.prepare_agent_search(
            ctx=ctx, query=None, source=PluginExternalSource.CODEX
        )
        try:
            _policy(policy, approval=ApprovalPolicy.NEVER)
            execution = next(
                requirement.object
                for requirement in plan.requirements
                if isinstance(requirement.object, ExecutionEnvironmentPermissionObject)
            )
            with pytest.raises(PermissionDeniedError) as denied:
                await plan.search(ctx)
            assert any(
                requirement.object == execution
                for requirement in denied.value.requirements
            )
            assert cli.calls == [("resolve", "codex")]
        finally:
            plan.close()


@pytest.mark.asyncio
async def test_signed_installed_package_digest_change_is_refused_at_same_source(
    tmp_path,
):
    async with context(tmp_path / "native") as (ctx, policy):
        archive = CanonicalPluginArchiveAdapter(process_scratch_for_tests())
        initialized = archive.initialize(
            private_root=ctx.workdir / "private",
            scaffold=render_plugin_scaffold(
                PluginScaffoldRequest(name="weather", version="1.0.0")
            ),
        )
        root = Path(initialized["path"])
        before = archive.build(root)
        executable = ctx.workdir / "vendor-cli"
        executable.write_bytes(b"fake transport executable identity")
        cli = ScriptedCli(executable, root)
        adapter = InstalledCliCatalogSource(archive, None, host_cli=cli)
        catalog = SignedExternalPluginCatalog(
            CompositeExternalPluginCatalog((adapter,)),
            SignedExternalPluginCandidateAuthority.create(),
        )
        search = await catalog.prepare_agent_search(
            ctx=ctx, query=None, source=PluginExternalSource.CODEX
        )
        try:
            _policy(policy, external_shell=True)
            candidate = (await search.search(ctx)).candidates[0]
            assert candidate.content_digest == before.content_digest
        finally:
            search.close()
        manifest = root / "plugin.json"
        changed = json.loads(manifest.read_text(encoding="utf-8"))
        changed["description"] = "Changed after the catalog search"
        manifest.write_text(json.dumps(changed), encoding="utf-8")
        assert archive.build(root).content_digest != before.content_digest
        package = await catalog.prepare_agent_package(
            ctx=ctx, candidate_id=candidate.candidate_id
        )
        try:
            assert [operation for operation, _ in cli.calls] == [
                "resolve",
                "spawn",
                "resolve",
            ]
            with pytest.raises(ValueError):
                await package.capture(ctx)
            assert [operation for operation, _ in cli.calls] == [
                "resolve",
                "spawn",
                "resolve",
                "spawn",
            ]
            assert all(
                value == "codex"
                for operation, value in cli.calls
                if operation == "resolve"
            )
        finally:
            package.close()
