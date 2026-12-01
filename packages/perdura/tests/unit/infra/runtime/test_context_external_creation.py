"""Operator Context creation through actual provisioning and command owners."""

import pytest
from helpers.native_external_runs import native_external_runs
from helpers.python_values import encoded_python_value
from perdura.abi.execution.context_creation import (
    ContextCreationIMProfile,
    ContextCreationInput,
)
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, PrincipalId, RequestId


def _request(**updates):
    return ContextCreateRequest(
        goal="Complete the goal",
        args={"topic": "native", "options": {"depth": 2}},
        spec=ContextCreateSpec(
            model_id="model",
            mcp_servers=(),
            name="Research context",
            user_timezone="Asia/Shanghai",
            **updates,
        ),
    )


def _assert_context_object_is_not_a_leaving(lineage, target, goal_epoch):
    """A non-filesystem object is not a leaving.

    evidence change: a permission-rule draft is not a creation declaration,
    and a stored rule does not allow or deny.
    """

    read = PermissionRequirement(object=target, level=PermissionLevel.READ)
    write = PermissionRequirement(object=target, level=PermissionLevel.READ_WRITE)
    for requirement in (read, write):
        decision = resolve_context_permissions(
            lineage, (requirement,), goal_epoch=goal_epoch
        )
        assert not decision.missing and not decision.denied


@pytest.mark.anyio
@pytest.mark.parametrize("extra", ["returns", "return_schema", "context_id"])
async def test_public_creation_refuses_a_caller_contract_or_existing_target(
    tmp_path, extra
):
    async with native_external_runs(tmp_path) as opened:
        before = opened.instance.state.contexts
        request = {**_request().model_dump(mode="json"), extra: {}}
        refused = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "closed-creation"},
            json=request,
        )
        assert refused.status_code == 422, refused.text
        assert opened.instance.state.contexts == before


@pytest.mark.anyio
async def test_external_creation_keeps_bootstrap_fields_and_object_rule_after_recovery(
    tmp_path,
):
    target = ContextPermissionObject(
        instance_id=LOCAL_INSTANCE_ID, context_id=ContextId("personal")
    )
    # A permission-rule draft is not a creation declaration.
    request = _request()
    async with native_external_runs(tmp_path) as opened:
        parent = await opened.contexts.snapshot(ContextId("personal"))
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "bootstrap"},
            json=request.model_dump(mode="json"),
        )
        assert response.status_code == 200, response.text
        context_id = ContextId(response.json()["context_id"])
        committed = await opened.contexts.snapshot(context_id)
        record = committed.record
        assert record.title == request.spec.name
        assert record.goal == request.goal
        assert record.parent_context_id == ContextId("personal")
        assert record.creation_message_id is not None
        assert record.declarations.settings.default_model_id == request.spec.model_id
        assert record.declarations.settings.user_timezone == request.spec.user_timezone
        assert record.goal_signature.arguments is not None
        values = FilesystemPythonValueRepository(
            context_store_root(tmp_path, context_id)
        )
        assert values.read(record.goal_signature.arguments) == encoded_python_value(
            request.args
        )
        async with opened.coordinator.hold():
            lineage = await opened.configurations.lineage_for_held(committed)
        _assert_context_object_is_not_a_leaving(
            lineage, target, record.permission_goal_epoch
        )
        entry = opened.instance.state.contexts.entry(context_id)
        assert entry is not None
        prep = entry.intent.creation_preparation
        assert prep is not None
        retained = ContextCreationInput.model_validate_json(
            values.read_text(prep.input)
        )
        assert retained.declarations.model_dump(mode="json") == request.spec.model_dump(
            mode="json", exclude={"folder", "layer"}
        )
        retry = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "bootstrap"},
            json=request.model_dump(mode="json"),
        )
        assert retry.status_code == 200, retry.text
        assert retry.json() == response.json()
        changed = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "bootstrap"},
            json=request.model_copy(update={"goal": "Another goal"}).model_dump(
                mode="json"
            ),
        )
        assert changed.status_code == 409, changed.text
        assert await opened.contexts.snapshot(context_id) == committed
        assert await opened.contexts.snapshot(ContextId("personal")) == parent
    async with native_external_runs(tmp_path, recover=True) as recovered:
        assert await recovered.contexts.snapshot(context_id) == committed
        async with recovered.coordinator.hold():
            lineage = await recovered.configurations.lineage_for_held(committed)
        _assert_context_object_is_not_a_leaving(
            lineage, target, committed.record.permission_goal_epoch
        )
        retry = await recovered.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "bootstrap"},
            json=request.model_dump(mode="json"),
        )
        assert retry.status_code == 200, retry.text
        assert retry.json() == response.json()


@pytest.mark.anyio
async def test_full_access_creation_does_not_require_a_capability(
    tmp_path,
):
    """full-access does not require a capability, does not select non-interactive,
    and does not install an all-object grant.
    """

    request = _request(sandbox=SandboxMode.FULL_ACCESS)
    async with native_external_runs(tmp_path) as opened:
        created = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "full-access"},
            json=request.model_dump(mode="json"),
        )
        assert created.status_code == 200, created.text
        state = await opened.contexts.snapshot(ContextId(created.json()["context_id"]))
        settings = state.record.declarations.settings
        assert settings.sandbox is SandboxMode.FULL_ACCESS
        assert settings.approval is None
        assert settings.interaction_mode is RunInteractionMode.INTERACTIVE
        assert state.record.declarations.permissions.rules == ()
        async with opened.coordinator.hold():
            lineage = await opened.configurations.lineage_for_held(state)
        required = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=ContextId("another-context")
            ),
            level=PermissionLevel.READ_WRITE,
        )
        decision = resolve_context_permissions(
            lineage, (required,), goal_epoch=state.record.permission_goal_epoch
        )
        # A non-filesystem object is not a leaving. full-access installed no grant.
        assert not decision.missing and not decision.denied


@pytest.mark.anyio
async def test_local_profile_credentials_are_retained_only_by_the_secret_authority(
    tmp_path,
):
    credential = "creation-private-token"
    async with native_external_runs(tmp_path) as opened:
        call = MutationCallContext(
            call=BoundaryCallContext(
                request_id=RequestId("profile-create"),
                principal_id=PrincipalId("operator"),
                capabilities=frozenset(),
                source_plane=BoundarySourcePlane.LOCAL_CLI,
                trace_context=BoundaryTraceContext(),
            ),
            idempotency_key=IdempotencyKey("profile-create"),
        )
        await opened.services.context_creation.create(
            call,
            _request(),
            im_profile=ContextCreationIMProfile(
                platform="telegram", fields={"token": credential}
            ),
        )
        (child,) = [
            entry
            for entry in opened.instance.state.contexts.entries
            if entry.intent.creation_preparation is not None
        ]
        preparation = child.intent.creation_preparation
        assert preparation is not None
        profile = preparation.profile
        assert profile is not None
        plaintext = opened.secret_backend.resolve(
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.INSTANCE,
                owner_id=str(LOCAL_INSTANCE_ID),
                name=profile.secret_name,
            ),
            profile.revision,
        )
        assert plaintext is not None
        assert (
            ContextCreationIMProfile.model_validate_json(plaintext).fields["token"]
            == credential
        )
        root = context_store_root(tmp_path, child.intent.context_id)
        credential_leaks = [
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and credential.encode() in path.read_bytes()
        ]
        assert credential_leaks == []
