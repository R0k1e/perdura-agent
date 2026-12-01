"""Plugin snapshots and outputs use real held descriptors and current policy."""

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.plugin_acquisition_context import context
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.plugin_operations import (
    PluginAppTemplate,
    PluginNewRequest,
    PluginPathRequest,
    validate_plugin_request,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.permission import PermissionDeniedError
from perdura.app.plugin.package import PluginArchiveFile, PluginArchiveWrite
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_scaffold import PluginScaffoldRequest, render_plugin_scaffold
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.kernel.context.file_permissions import CurrentFilePolicy


def archive():
    return CanonicalPluginArchiveAdapter(process_scratch_for_tests())


def draft(adapter, root):
    result = adapter.initialize(
        private_root=root / "private",
        scaffold=render_plugin_scaffold(
            PluginScaffoldRequest(name="weather", version="1.0.0")
        ),
    )
    assert isinstance(result["path"], str)
    return Path(result["path"])


def never_home_policy(ctx, source, home: Path):
    @asynccontextmanager
    async def policy():
        lineage = await source.lineage(ctx.context_id)
        yield CurrentFilePolicy(
            instance_id=ctx.instance_id,
            context_id=ctx.context_id,
            goal_epoch=source.record.permission_goal_epoch,
            lineage=lineage.model_copy(update={"approval": ApprovalPolicy.NEVER}),
            home=home,
        )

    return policy


def output(root):
    return PluginArchiveWrite(
        destination=str(root / "private" / "plugins" / "weather"),
        directory=True,
        name="weather",
        version="1.0.0",
        files=(PluginArchiveFile(path="nested/value.txt", content=b"frozen output"),),
    )


@pytest.mark.asyncio
async def test_captured_package_bytes_survive_source_mutation(tmp_path):
    async with context(tmp_path / "native") as (ctx, _):
        adapter = archive()
        path = draft(adapter, ctx.workdir)
        before = adapter.build(path)
        captured = await adapter.capture_agent_source(ctx=ctx, path=str(path))
        manifest = path / "plugin.json"
        changed = json.loads(manifest.read_text(encoding="utf-8"))
        changed["description"] = "Changed after capture"
        manifest.write_text(json.dumps(changed), encoding="utf-8")
        assert captured.package.content == before.content
        assert captured.package.content_digest == before.content_digest
        assert adapter.build(path).content_digest != captured.package.content_digest


@pytest.mark.asyncio
async def test_stored_none_does_not_block_capture_and_protected_read_is_denied(
    tmp_path,
):
    async with context(tmp_path / "native") as (ctx, source):
        adapter = archive()
        path = draft(adapter, ctx.workdir)
        before = adapter.build(path)
        target = ctx.prepare_filesystem_target(str(path / "plugin.json"))
        try:
            source.refuse(target.identity)
        finally:
            target.close()
        captured = await adapter.capture_agent_source(ctx=ctx, path=str(path))
        assert captured.package.content == before.content
        key = ctx.workdir / ".ssh" / "id_ed25519"
        key.parent.mkdir()
        key.write_text("fixture\n")
        probe = ctx.prepare_filesystem_target(str(key))
        try:
            logical = Path(probe.identity.path)
        finally:
            probe.close()
        assert logical.parent.name == ".ssh"
        denied = replace(
            ctx,
            file_policy_resolver=never_home_policy(ctx, source, logical.parent.parent),
        )
        with pytest.raises(PermissionDeniedError):
            await adapter.capture_agent_source(ctx=denied, path=str(key))


@pytest.mark.asyncio
async def test_stored_alias_none_does_not_refuse_an_in_sandbox_capture(
    tmp_path,
):
    async with context(tmp_path / "native") as (ctx, source):
        adapter = archive()
        path = draft(adapter, ctx.workdir)
        alias = path / "alias.json"
        alias.symlink_to("plugin.json")
        captured = await adapter.capture_agent_source(ctx=ctx, path=str(path))
        await ctx.require_permissions(
            captured.requirements,
            ownership=ctx.filesystem_ownership,
            refusal_aliases=captured.refusal_aliases,
        )
        target = ctx.prepare_filesystem_target(str(alias))
        try:
            source.refuse(target.observe_route().requested_identity)
        finally:
            target.close()
        await ctx.require_permissions(
            captured.requirements,
            ownership=ctx.filesystem_ownership,
            refusal_aliases=captured.refusal_aliases,
        )
        assert captured.package.content


@pytest.mark.asyncio
async def test_preparation_leaves_future_directories_absent_and_effect_writes_frozen_bytes(
    tmp_path,
):
    async with context(tmp_path / "native") as (ctx, _):
        intent = output(ctx.workdir)
        prepared = await archive().prepare_agent_write(ctx=ctx, intent=intent)
        try:
            assert not Path(intent.destination).exists()
            result = await prepared.invoke(ctx)
            assert isinstance(result, dict)
            assert result["path"] == intent.destination
            assert (
                Path(intent.destination) / "nested/value.txt"
            ).read_bytes() == b"frozen output"
        finally:
            prepared.close()


@pytest.mark.asyncio
async def test_stored_none_does_not_prevent_an_in_sandbox_archive_write(tmp_path):
    async with context(tmp_path / "native") as (ctx, source):
        intent = output(ctx.workdir)
        prepared = await archive().prepare_agent_write(ctx=ctx, intent=intent)
        target = ctx.prepare_filesystem_creation(
            str(Path(intent.destination) / "nested/value.txt")
        )
        try:
            source.refuse(target.identity)
        finally:
            target.close()
        try:
            result = await prepared.invoke(ctx)
            assert isinstance(result, dict)
            assert result["path"] == intent.destination
            assert (
                Path(intent.destination) / "nested/value.txt"
            ).read_bytes() == b"frozen output"
        finally:
            prepared.close()


@pytest.mark.asyncio
async def test_prepared_output_refuses_a_replaced_original_parent(tmp_path):
    async with context(tmp_path / "native") as (ctx, _):
        intent = output(ctx.workdir)
        prepared = await archive().prepare_agent_write(ctx=ctx, intent=intent)
        private = ctx.workdir / "private"
        private.rename(ctx.workdir / "original-private")
        private.mkdir()
        try:
            with pytest.raises(PermissionError):
                await prepared.invoke(ctx)
            assert not (private / "plugins").exists()
            assert not (ctx.workdir / "original-private/plugins").exists()
        finally:
            prepared.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("template", [None, *PluginAppTemplate])
async def test_new_pack_and_install_preview_roundtrip_the_same_portable_bytes(
    tmp_path, template: PluginAppTemplate | None
):
    async with context(tmp_path / "native", workspace=True) as (ctx, source):
        adapter = archive()
        use_cases = PluginUseCases(
            PluginRegistry(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            MagicMock(),
            adapter,
            SignedPluginAssetGrantAuthority.create(),
            EnvironmentPluginDependencyValidator(),
        )
        request = validate_plugin_request(
            PluginOperation.NEW,
            {"name": "weather", "version": "1.0.0", "template": template},
        )
        assert isinstance(request, PluginNewRequest)
        new = await use_cases.prepare_agent_plugin_authoring(
            MagicMock(),
            operation=PluginOperation.NEW,
            request=request,
            role=source.record.layer,
            filesystem_projection=ctx.filesystem_projection,
            ctx=ctx,
        )
        try:
            assert not (ctx.private_root / "plugins").exists()
            created = await new.invoke(ctx)
            assert isinstance(created, dict)
            assert isinstance(created["path"], str)
            draft_path = created["path"]
        finally:
            new.close()
        preview = await use_cases.capture_agent_plugin_source(ctx=ctx, path=draft_path)
        packed = await use_cases.prepare_agent_plugin_authoring(
            MagicMock(),
            operation=PluginOperation.PACK,
            request=PluginPathRequest(path=draft_path),
            role=source.record.layer,
            filesystem_projection=ctx.filesystem_projection,
            ctx=ctx,
        )
        try:
            assert not (ctx.private_root / "packages").exists()
            result = await packed.invoke(ctx)
            assert isinstance(result, dict)
            assert isinstance(result["path"], str)
            package_path = result["path"]
        finally:
            packed.close()
        installed_source = await use_cases.capture_agent_plugin_source(
            ctx=ctx, path=package_path
        )
        assert installed_source.package == preview.package
        assert Path(package_path).read_bytes() == preview.package.content
