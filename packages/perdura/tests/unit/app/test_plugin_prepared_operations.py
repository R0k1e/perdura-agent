"""Catalog observation and mutation share the Host prepared-effect authority."""

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_execution import bind_responsible, read_responsible
from helpers.plugin_acquisition_context import context as acquisition_context
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.plugin_operations import (
    PluginEmptyRequest,
    PluginExactPackageRequest,
    PluginExternalSearchRequest,
    PluginInstallRequest,
    PluginRemoteInstallRequest,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.plugin.external import PluginExternalSource
from perdura.abi.plugin.permission import (
    INSTANCE_PLUGIN_CHANGE_RESOURCE,
    ContextPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PluginCatalogPermissionObject,
    person_answered_object,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin.external import CapturedExternalPluginPackage
from perdura.app.plugin.library import PreparedPluginRemoval, install_facts
from perdura.app.plugin_agent_use_cases import PluginAgentUseCases
from perdura.app.plugin_scaffold import PluginScaffoldRequest, render_plugin_scaffold
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
)


@dataclass
class CurrentLineage:
    value: ContextLineage

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert self.value.nodes[-1].context_id == context_id
        return self.value


def fixture(tmp_path: Path, level: PermissionLevel | None):
    catalog = PluginCatalogPermissionObject(
        instance_id=InstanceId("isolated-instance"), catalog_identity="plugins"
    )
    owner = ContextId("owner")
    # The person's grant of removing this exact package.
    approved_removal = ObjectPermissionRule(
        id="approved-removal",
        object=person_answered_object(
            catalog.instance_id,
            owner,
            INSTANCE_PLUGIN_CHANGE_RESOURCE,
            "remove weather@1.0.0",
        ),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=owner,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    rules = (approved_removal,) + (
        ()
        if level is None
        else (
            ObjectPermissionRule(
                id="catalog",
                object=catalog,
                level=level,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=owner,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            ),
        )
    )
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=owner,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Owner",
                instructions="",
                declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(rules=rules)
                ),
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    caller = ContextCaller(
        context_id=owner, run_id=RunId("run"), operation_id=OperationId("plugin")
    )
    state = admit_run(
        state,
        RunInvocation(
            context_id=owner, run_id=caller.run_id, operation_id=OperationId("invoke")
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    source = CurrentLineage(lineage)
    live = ContextLivePermissions(owner, source)

    async def authorize(requirements, *, ownership=(), refusal_aliases=(), reason=""):
        decision = await live.resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied or decision.missing:
            raise PermissionError("Catalog authority refused")

    context = SimpleNamespace(
        instance_id=catalog.instance_id,
        context_id=owner,
        run_id=caller.run_id,
        operation_id=caller.operation_id,
        require_permissions=authorize,
        permission_source=source,
        filesystem_ownership=(),
    )
    contexts = MagicMock()
    contexts.resident_state.return_value = state
    configurations = MagicMock(require_context_access=AsyncMock())
    lower = MagicMock(
        agent_list=AsyncMock(return_value={"packages": []}),
        agent_search_external=AsyncMock(return_value={"sources": [], "candidates": []}),
        agent_remove_prepared=AsyncMock(return_value={"status": "removed"}),
        prepare_agent_external_search=AsyncMock(
            return_value=SimpleNamespace(
                requirements=(), refusal_aliases=(), close=lambda: None
            )
        ),
    )
    lower.prepare_plugin_removal.return_value = PreparedPluginRemoval(
        PluginName("weather"), PluginVersion("1.0.0"), PluginContentDigest("a" * 64)
    )
    app = PluginAgentUseCases(
        lower,
        MagicMock(),
        contexts=contexts,
        configurations=configurations,
        deadline_factory=actor_test_deadline,
        catalog=catalog,
    )
    roots = ContextFilesystemRoots(
        workspace_namespace=FilesystemNamespace.HOST,
        workspace=tmp_path / "workspace",
        shared=tmp_path / "shared",
    )
    projection = build_context_filesystem_projection(
        user_namespace=roots.workspace_namespace,
        user_owner_context_id=roots.workspace_owner_context_id,
        context_id=owner,
        run_id=caller.run_id,
        roots=roots,
        user_root=roots.workspace,
    )
    return app, lower, context, caller, projection


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [None, PermissionLevel.NONE])
@pytest.mark.parametrize(
    ("operation", "typed_request", "method"),
    [
        (PluginOperation.LIST, PluginEmptyRequest(), "agent_list"),
        (
            PluginOperation.SEARCH,
            PluginExternalSearchRequest(),
            "prepare_agent_external_search",
        ),
        (
            PluginOperation.REMOVE,
            PluginExactPackageRequest(name="weather", version="1.0.0"),
            "prepare_plugin_removal",
        ),
    ],
)
async def test_catalog_read_is_required_before_target_metadata(
    tmp_path, level, operation, typed_request, method
):
    app, lower, context, caller, projection = fixture(tmp_path, level)
    prepared = await app.prepare(
        operation=operation,
        request=typed_request,
        caller=caller,
        ctx=context,
        filesystem_projection=projection,
    )
    try:
        if operation is PluginOperation.LIST:
            assert await prepared.invoke(context) == {"packages": []}
        elif operation is PluginOperation.REMOVE:
            await context.require_permissions(
                prepared.requirements, ownership=prepared.ownership
            )
            assert await prepared.invoke(context) == {"status": "removed"}
        else:
            await context.require_permissions(
                prepared.requirements, ownership=prepared.ownership
            )
    finally:
        prepared.close()
    getattr(lower, method).assert_called()


@pytest.mark.asyncio
async def test_catalog_read_does_not_stop_removal_of_a_frozen_package(tmp_path):
    app, lower, context, caller, projection = fixture(tmp_path, PermissionLevel.READ)
    prepared = await app.prepare(
        operation=PluginOperation.REMOVE,
        request=PluginExactPackageRequest(name="weather", version="1.0.0"),
        caller=caller,
        ctx=context,
        filesystem_projection=projection,
    )
    try:
        await context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        assert await prepared.invoke(context) == {"status": "removed"}
    finally:
        prepared.close()
    lower.agent_remove_prepared.assert_awaited()


@pytest.mark.asyncio
async def test_listing_executes_its_captured_projection_without_catalog_reread(
    tmp_path,
):
    app, lower, context, caller, projection = fixture(tmp_path, None)
    prepared = await app.prepare(
        operation=PluginOperation.LIST,
        request=PluginEmptyRequest(),
        caller=caller,
        ctx=context,
        filesystem_projection=projection,
    )
    lower.agent_list.return_value = {"unexpected": "changed after preparation"}
    await context.require_permissions(
        prepared.requirements, ownership=prepared.ownership
    )
    assert await prepared.invoke(context) == {"packages": []}
    lower.agent_list.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [PluginOperation.LIST, PluginOperation.REMOVE])
async def test_current_catalog_none_refuses_an_already_prepared_effect(
    tmp_path, operation
):
    app, lower, context, caller, projection = fixture(
        tmp_path, PermissionLevel.READ_WRITE
    )
    request = (
        PluginEmptyRequest()
        if operation is PluginOperation.LIST
        else PluginExactPackageRequest(name="weather", version="1.0.0")
    )
    prepared = await app.prepare(
        operation=operation,
        request=request,
        caller=caller,
        ctx=context,
        filesystem_projection=projection,
    )
    before = context.permission_source.value.nodes[-1]
    rules = before.declarations.permissions.rules
    context.permission_source.value = ContextLineage(
        nodes=(
            before.model_copy(
                update={
                    "declarations": before.declarations.model_copy(
                        update={
                            "permissions": PermissionConfiguration(
                                rules=tuple(
                                    rule.model_copy(
                                        update={"level": PermissionLevel.NONE}
                                    )
                                    if isinstance(
                                        rule.object, PluginCatalogPermissionObject
                                    )
                                    else rule
                                    for rule in rules
                                )
                            ),
                        }
                    ),
                }
            ),
        )
    )
    if operation is PluginOperation.LIST:
        assert await prepared.invoke(context) == {"packages": []}
    else:
        assert await prepared.invoke(context) == {"status": "removed"}
        lower.agent_remove_prepared.assert_awaited()


@pytest.mark.asyncio
async def test_remote_install_rejects_changed_captured_bytes_before_catalog_mutation(
    tmp_path,
):
    app, lower, context, caller, projection = fixture(
        tmp_path, PermissionLevel.READ_WRITE
    )
    endpoint = PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=context.instance_id,
            namespace=NetworkNamespace.HOST,
            host="source.example",
            port=443,
        ),
        level=PermissionLevel.READ,
    )
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(name="weather", version="1.0.0")
    )
    package = CanonicalPluginArchiveAdapter(
        process_scratch_for_tests()
    ).capture_agent_members(
        root=tmp_path / "source-location",
        members={
            file.relative_path: file.content.encode("utf-8") for file in scaffold.files
        },
    )
    captured = CapturedExternalPluginPackage(
        candidate_id="signed-source",
        source=PluginExternalSource.CODEX,
        manifest=package.manifest,
        content=package.content,
        content_digest=package.content_digest,
        admission_warnings=package.admission_warnings,
    )
    plan = SimpleNamespace(
        requirements=(endpoint,),
        refusal_aliases=(),
        capture=AsyncMock(return_value=captured),
        close=MagicMock(),
    )
    lower.prepare_agent_external_package = AsyncMock(return_value=plan)
    lower.agent_install_remote_prepared = AsyncMock()
    with pytest.raises(ValueError, match="frozen approval proof"):
        await app.prepare(
            operation=PluginOperation.INSTALL_REMOTE,
            request=PluginRemoteInstallRequest(
                candidate_id=captured.candidate_id,
                name="weather",
                version="1.0.0",
                content_digest="0" * 64,
            ),
            caller=caller,
            ctx=context,
            filesystem_projection=projection,
        )
    plan.capture.assert_awaited_once()
    lower.agent_install_remote_prepared.assert_not_awaited()
    plan.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("before_preparation", (True, False))
async def test_current_context_none_overrides_owned_metadata(
    tmp_path, before_preparation
):
    app, lower, context, caller, projection = fixture(tmp_path, PermissionLevel.READ)
    prepared = None
    if not before_preparation:
        prepared = await app.prepare(
            operation=PluginOperation.LIST,
            request=PluginEmptyRequest(),
            caller=caller,
            ctx=context,
            filesystem_projection=projection,
        )
    before = context.permission_source.value.nodes[-1]
    prohibition = ObjectPermissionRule(
        id="context-none",
        object=ContextPermissionObject(
            instance_id=context.instance_id,
            context_id=caller.context_id,
        ),
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=caller.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    context.permission_source.value = ContextLineage(
        nodes=(
            before.model_copy(
                update={
                    "declarations": before.declarations.model_copy(
                        update={
                            "permissions": PermissionConfiguration(
                                rules=(
                                    *before.declarations.permissions.rules,
                                    prohibition,
                                )
                            ),
                        }
                    ),
                }
            ),
        )
    )
    if before_preparation:
        prepared = await app.prepare(
            operation=PluginOperation.LIST,
            request=PluginEmptyRequest(),
            caller=caller,
            ctx=context,
            filesystem_projection=projection,
        )
    assert prepared is not None
    assert await prepared.invoke(context) == {"packages": []}
    lower.agent_list.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "binding_case", ("absent", "none", "foreign", "revoke", "allow")
)
async def test_local_install_uses_the_captured_package_binding_before_mutation(
    tmp_path, binding_case
):
    async with acquisition_context(tmp_path / "native") as (context, policy):
        source = context.workdir / "weather"
        scaffold = render_plugin_scaffold(
            PluginScaffoldRequest(name="weather", version="1.0.0")
        )
        for file in scaffold.files:
            target = source / file.relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(file.content)
        archive = CanonicalPluginArchiveAdapter(process_scratch_for_tests())
        captured = await archive.capture_agent_source(ctx=context, path=str(source))
        catalog = PluginCatalogPermissionObject(
            instance_id=context.instance_id, catalog_identity="plugins"
        )
        allowed = (
            (AlwaysAllowEntry(kind=EscalationKind.PLUGIN_CHANGE, target="weather"),)
            if binding_case in {"revoke", "allow"}
            else ()
        )

        async def read_lineage(context_id):
            assert context_id == policy.record.context_id
            return ContextLineage(
                nodes=(policy.record,),
                approval=ApprovalPolicy.NEVER,
                always_allow=allowed,
            )

        policy.lineage = read_lineage

        async def capture(*, ctx, path):
            return await archive.capture_agent_source(ctx=ctx, path=path)

        lower = MagicMock(
            capture_agent_plugin_source=AsyncMock(side_effect=capture),
            agent_install_captured=AsyncMock(return_value={"status": "installed"}),
        )
        state = bind_responsible(
            ContextState(
                record=policy.record,
            )
        )
        policy.record = state.record
        resolved = await policy.lineage(context.context_id)
        state = admit_run(
            state,
            RunInvocation(
                context_id=context.context_id,
                run_id=context.run_id,
                operation_id=OperationId("native-package-invocation"),
            ),
            resolved,
            configuration=resolve_context(resolved),
            responsible=read_responsible(state),
            system_recovery_ceiling=3,
        )

        class AdmittedContext:
            def resident_state(self, context_id):
                if context_id != state.record.context_id:
                    raise ValueError("The fixture owns another Context")
                return state.model_copy(update={"record": policy.record})

        app = PluginAgentUseCases(
            lower,
            MagicMock(),
            contexts=AdmittedContext(),
            configurations=MagicMock(require_context_access=AsyncMock()),
            deadline_factory=actor_test_deadline,
            catalog=catalog,
        )
        caller = ContextCaller(
            context_id=context.context_id,
            run_id=context.run_id,
            operation_id=context.operation_id,
        )
        request = PluginInstallRequest(
            path=str(source),
            context_id=context.context_id,
            name=captured.package.manifest.name,
            version=captured.package.manifest.version,
            content_digest=captured.package.content_digest,
            facts=install_facts(captured.package),
        )
        prepared = await app.prepare(
            operation=PluginOperation.INSTALL,
            request=request,
            caller=caller,
            ctx=context,
            filesystem_projection=context.filesystem_projection,
        )
        try:
            if binding_case == "revoke":
                allowed = ()
            if binding_case == "allow":
                (source / "plugin.json").write_text("changed after immutable capture")
                assert await prepared.invoke(context) == {"status": "installed"}
                lower.agent_install_captured.assert_awaited_once()
                assert (
                    lower.agent_install_captured.call_args.kwargs["package"]
                    == captured.package
                )
            else:
                with pytest.raises(PermissionError):
                    await prepared.invoke(context)
                lower.agent_install_captured.assert_not_awaited()
        finally:
            prepared.close()
