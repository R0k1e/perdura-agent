"""Native replies commit Context object rules and opaque secret facts."""

from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import FastAPI, Request
from helpers.communication_state import with_messages
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call
from helpers.context_stream_reads import ContextStreamReads
from helpers.conversation_state import validated_conversation_state
from helpers.historical_step_commands import RECORD_STEP_EXIT
from helpers.instance_with_entries import InstanceWithEntries
from helpers.long_context_history import LONG_CONTEXT_ID
from helpers.long_context_reads import call_context
from helpers.native_external_runs import native_external_runs
from helpers.native_run_communication import families, prepared_interaction
from helpers.python_values import python_value_ref
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox_policy import EscalationKind
from perdura.abi.execution.syscall import OperationState
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.channel import InteractionRequestLifecycleState
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ChoiceOption,
    ChooseManyRequest,
    ChooseManyResponse,
    ChooseOneRequest,
    ChooseOneResponse,
    CollectInputRequest,
    CollectInputResponse,
    CollectSecretRequest,
    CollectSecretResponse,
    ConfirmationResponse,
    InputAnswer,
    InputField,
    InteractionIntent,
    SecretField,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PluginBindingPermissionObject,
)
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.interactions import router as interactions_router
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.interaction_use_cases import (
    InteractionUseCases,
    SecretInteractionUseCases,
    interaction_request_lifecycle,
)
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.public.interaction.responses import (
    InteractionReply,
    PlaintextSecretAnswer,
    SecretInteractionReply,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.interaction_commands import (
    PERMISSIONS_CHANGED,
    RESOLVE_INTERACTION,
    ResolveInteraction,
    approval_still_applies,
)
from perdura.kernel.communication.messages import READ_CURSOR_ADVANCED
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.communication.queries import (
    interaction_response_for,
    message_by_id,
)
from perdura.kernel.communication.read_index import communication_index
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkState
from perdura.kernel.execution.models import (
    CancellationMode,
    ErrorCategory,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.commands import (
    CancelRun,
    RecordStepExit,
    RunContinue,
    RunFail,
    RunReturn,
)
from perdura.kernel.run.definitions import CANCEL_RUN
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.models import RunPhase
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
    MessageId,
    RunId,
    RuntimeComponentId,
)
from returns.result import Failure, Success

SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test.reply"),
)


def _http_boundary(runtime):
    app = FastAPI()
    app.include_router(interactions_router)

    class Services:
        interactions = InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        )

    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def operator(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    return app


class _InteractionRuntime(ContextStreamReads):
    def __init__(self, context):
        super().__init__()
        self.context = context
        self.coordinator = ContextAdmissionCoordinator()

    def hold(self):
        return self.coordinator.hold()

    async def snapshot(self, call_context, context_id):
        LocalOperatorContextReads.authorize_operator_call(call_context)
        assert context_id == self.context.context_id
        return self.context.state

    async def require_context_access_held(self, context_id):
        self.coordinator.require_held()
        assert context_id == self.context.context_id
        if self.context.state.record.lifecycle is not ContextLifecycle.OPEN:
            raise ContextAccessDenied("Context is closed to writes")

    async def submit(self, call_context, context_id, command):
        await self.snapshot(call_context.call, context_id)
        await self.require_context_access_held(context_id)
        return await self.context.submit(command)

    def command_time(self):
        return self.context.clock()


@asynccontextmanager
async def _requested(tmp_path, *, secret=False, permission=None, card=None):
    context, _, interactions = families(tmp_path)
    channel_id = operator_channel_id(context.context_id)
    if permission is not None:
        operation = InteractionOperation.REQUEST_APPROVAL
        arguments = {
            "channel_id": channel_id,
            "permissions": [permission.model_dump(mode="json")],
        }
    elif secret:
        operation = InteractionOperation.COLLECT_SECRET
        arguments = {
            "channel_id": channel_id,
            "title": "Credentials",
            "fields": ["username", "password"],
            "scope": "context",
        }
    else:
        operation = InteractionOperation.REQUEST_CONFIRMATION
        arguments = {"channel_id": channel_id, "title": "Confirm", "body": "Review"}
    if card is not None:
        posted = await interactions.post_request(card, channel_id, "typed-card")
    elif secret:
        posted = await interactions.post_request(
            CollectSecretRequest(
                intent=InteractionIntent.COLLECT_SECRET,
                title="Credentials",
                body="Provide credentials",
                fields=(
                    SecretField(key="username", label="Username"),
                    SecretField(key="password", label="Password"),
                ),
            ),
            channel_id,
            "secret-card",
        )
    else:
        posted = await prepared_interaction(interactions, operation, arguments)
    request_id = MessageId(posted["request_message_id"])
    context.commands.clear()
    context.messages.clear()
    runtime = _InteractionRuntime(context)
    try:
        yield runtime, context, request_id
    finally:
        await runtime.close()


def _answers(context) -> list[Command]:
    """The answers submitted; each is followed by its reader's read-cursor advance."""
    return [
        command for command in context.commands if command.name == RESOLVE_INTERACTION
    ]


def _answer_facts(context) -> list:
    """The committed facts of the answers, without their read-cursor advances."""
    return [
        message
        for message in context.messages
        if message.meta.name != READ_CURSOR_ADVANCED
    ]


def _confirmation(context, request_id):
    return InteractionReply(
        channel_id=operator_channel_id(context.context_id),
        reply_to_message_id=request_id,
        response=ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION, confirmed=True
        ),
    )


def _secrets(tmp_path):
    backend = SecretOperationBackend(LocalSecretBackend(tmp_path / "secrets.json"))
    config = build_test_config_service(tmp_path, secret_backend=backend)
    return SettingsUseCases(backend, config), backend


async def test_interaction_reply_uses_exact_request_message_identity(tmp_path):
    async with _requested(tmp_path) as (runtime, context, request_id):
        service = InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        )
        reply = _confirmation(context, request_id)
        result = await service.respond(
            context.context_id, reply, call_context=_call("answer")
        )
        assert isinstance(result, Success)
        assert (result.unwrap().context_id, result.unwrap().run_id) == (
            context.context_id,
            context.run_id,
        )
        (command,) = _answers(context)
        assert command.name == RESOLVE_INTERACTION
        assert command.data.request_message_id == request_id
        response = interaction_response_for(context.state.communication, request_id)
        assert response.message_id == result.unwrap().message_id
        assert response.reply_to == request_id
        cursor = communication_index(context.state.communication).read_cursor(
            reply.channel_id, response.sender_endpoint_id
        )
        assert cursor is not None and cursor.through_message_id == request_id
        before = context.state
        unknown = reply.model_copy(
            update={"reply_to_message_id": MessageId("another-request")}
        )
        failure = await service.respond(
            context.context_id, unknown, call_context=_call("unknown")
        )
        assert isinstance(failure, Failure)
        assert context.state == before
        assert len(_answers(context)) == 1


async def test_typed_permission_reply_commits_the_response_without_a_stored_rule(
    tmp_path,
):
    requirement = PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=InstanceId("local"),
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path="/srv/requested-reports",
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ_WRITE,
    )
    permission = PermissionRequest(
        requirements=(requirement,),
        reason="Write reports outside the sandbox",
    )
    async with _requested(tmp_path, permission=permission) as (
        runtime,
        context,
        request_id,
    ):
        instance = InstanceWithEntries()
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(instance),
        ).respond(
            context.context_id,
            InteractionReply(
                channel_id=operator_channel_id(context.context_id),
                reply_to_message_id=request_id,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.ALWAYS
                ),
            ),
            call_context=_call("file-approval"),
        )
        assert isinstance(result, Success)
        (command,) = _answers(context)
        assert isinstance(command.data, ResolveInteraction)
        assert command.name == RESOLVE_INTERACTION
        assert command.data.request_message_id == request_id
        facts = _answer_facts(context)
        response = next(
            message
            for message in facts
            if message.meta.id == command.data.response_message_id
        )
        assert response.meta.reply_to == request_id
        assert all(message.meta.name != PERMISSIONS_CHANGED for message in facts)
        assert context.state.record.declarations.permissions.rules == ()
        assert [(entry.kind, entry.target) for entry in instance.entries] == [
            (EscalationKind.WRITE_OUTSIDE, "/srv/requested-reports")
        ]


async def test_secret_reply_persists_context_bindings_and_only_opaque_references(
    tmp_path,
):
    settings, backend = _secrets(tmp_path)
    async with _requested(tmp_path, secret=True) as (runtime, context, request_id):
        reply = SecretInteractionReply(
            channel_id=operator_channel_id(context.context_id),
            reply_to_message_id=request_id,
            scope=OwnerScopeKind.CONTEXT,
            answers=(
                PlaintextSecretAnswer(field_key="password", value="plaintext-password"),
                PlaintextSecretAnswer(field_key="username", value="plaintext-username"),
            ),
        )
        result = await SecretInteractionUseCases(runtime, settings).respond(
            context.context_id, reply, call_context=_call("secret-reply")
        )
        assert isinstance(result, Success)
        (command,) = _answers(context)
        resolution = command.data
        assert isinstance(resolution, ResolveInteraction)
        assert resolution.context_id == context.context_id
        assert [str(binding.name) for binding in resolution.secret_bindings] == [
            "username",
            "password",
        ]
        response = resolution.response
        assert isinstance(response, CollectSecretResponse)
        assert response.scope is OwnerScopeKind.CONTEXT
        assert [answer.field_key for answer in response.answers] == [
            "username",
            "password",
        ]
        assert [answer.secret_revision for answer in response.answers] == [
            str(binding.revision) for binding in resolution.secret_bindings
        ]
        assert result.unwrap().run_id == context.run_id
        assert result.unwrap().name == "username"
        assert result.unwrap().count == 2
        assert len(_answer_facts(context)) == 3
        assert _answer_facts(context)[0].meta.id == result.unwrap().message_id
        for binding in resolution.secret_bindings:
            assert (
                backend.resolve(
                    SecretBindingKey(
                        owner_kind=SecretBindingOwnerKind.CONTEXT,
                        owner_id=str(context.context_id),
                        name=str(binding.name),
                    ),
                    binding.revision,
                )
                == f"plaintext-{binding.name}"
            )
            assert (
                backend.resolve(
                    SecretBindingKey(
                        owner_kind=SecretBindingOwnerKind.INSTANCE,
                        owner_id="local",
                        name=str(binding.name),
                    ),
                    binding.revision,
                )
                is None
            )
            assert (
                backend.resolve(
                    SecretBindingKey(
                        owner_kind=SecretBindingOwnerKind.CONTEXT,
                        owner_id="foreign",
                        name=str(binding.name),
                    ),
                    binding.revision,
                )
                is None
            )
        serialized = (
            "".join(command.model_dump_json() for command in context.commands)
            + "".join(message.model_dump_json() for message in context.messages)
            + result.unwrap().model_dump_json()
        )
        _value_to_redact_1 = "plaintext-username"
        assert _value_to_redact_1 not in serialized
        _value_to_redact_2 = "plaintext-password"
        assert _value_to_redact_2 not in serialized


async def test_secret_reply_rejects_without_persisting_plaintext(tmp_path):
    settings, backend = _secrets(tmp_path)
    async with _requested(tmp_path, secret=True) as (runtime, context, request_id):
        result = await SecretInteractionUseCases(runtime, settings).respond(
            context.context_id,
            SecretInteractionReply(
                channel_id=operator_channel_id(context.context_id),
                reply_to_message_id=request_id,
                answers=(),
                rejected=True,
            ),
            call_context=_call("reject"),
        )
        assert isinstance(result, Success)
        (command,) = _answers(context)
        assert isinstance(command.data, ResolveInteraction)
        response = command.data.response
        assert isinstance(response, CollectSecretResponse)
        assert response.rejected and response.answers == ()
        assert command.data.secret_bindings == ()
        assert len(_answer_facts(context)) == 1
        assert isinstance(
            context.state.communication.posted_message(
                result.unwrap().message_id
            ).content,
            InteractionResponseContent,
        )
        assert not (tmp_path / "secrets.json").exists()


async def test_secret_reply_validates_required_fields_before_backend_or_domain_writes(
    tmp_path,
):
    settings, backend = _secrets(tmp_path)
    async with _requested(tmp_path, secret=True) as (runtime, context, request_id):
        before = context.state
        result = await SecretInteractionUseCases(runtime, settings).respond(
            context.context_id,
            SecretInteractionReply(
                channel_id=operator_channel_id(context.context_id),
                reply_to_message_id=request_id,
                scope=OwnerScopeKind.CONTEXT,
                answers=(
                    PlaintextSecretAnswer(
                        field_key="username", value="plaintext-username"
                    ),
                ),
            ),
            call_context=_call("invalid"),
        )
        assert isinstance(result, Failure)
        assert result.failure().kind.value == "validation"
        assert context.state == before
        assert context.commands == []
        assert not (tmp_path / "secrets.json").exists()


@pytest.mark.parametrize(
    "phase", [RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED]
)
async def test_interaction_reply_survives_settlement_of_requesting_run(tmp_path, phase):
    async with _requested(tmp_path) as (runtime, context, request_id):
        command_id = CommandId("settle-request-owner")
        error = RunFailure(
            category=ErrorCategory.UNKNOWN,
            developer=DeveloperDiagnostic(summary="Failure"),
            agent_sentence="Failure",
            exit_code=1,
        )
        if phase is RunPhase.CANCELLED:
            name = CANCEL_RUN
            data = CancelRun(
                context_id=context.context_id,
                run_id=context.run_id,
                mode=CancellationMode.HARD,
                message_id=derive_message_id(command_id, 0),
                occurred_at=context.clock(),
                source=SOURCE,
            )
        else:
            # A return settles only with no WorkItem open; the long history's
            # plan is not this case's subject.
            context.state = context.state.model_copy(update={"work": WorkState()})
            name = RECORD_STEP_EXIT
            data = RecordStepExit(
                context_id=context.context_id,
                run_id=context.run_id,
                step_id=context.step_id,
                attempt=run_by_id(context.state, context.run_id).attempt,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(
                        value=python_value_ref("result")
                        if phase is RunPhase.SUCCEEDED
                        else None
                    ),
                    error=None,
                ),
                transition=RunReturn(value=python_value_ref("result"))
                if phase is RunPhase.SUCCEEDED
                else RunFail(error=error, origin=RunFailureClaimOrigin.AGENT_CLAIMED),
                message_id=derive_message_id(command_id, 0),
                occurred_at=context.clock(),
                source=SOURCE,
            )
        await context.submit(Command(command_id=command_id, name=name, data=data))
        assert run_by_id(context.state, context.run_id).phase is phase
        context.commands.clear()
        before = context.state
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            _confirmation(context, request_id),
            call_context=_call("settled"),
        )
        assert isinstance(result, Success), result
        assert run_by_id(context.state, context.run_id) == run_by_id(
            before, context.run_id
        )
        assert len(_answers(context)) == 1


async def test_interaction_reply_refuses_a_second_resolution(tmp_path):
    async with _requested(tmp_path) as (runtime, context, request_id):
        service = InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        )
        reply = _confirmation(context, request_id)
        first = await service.respond(
            context.context_id, reply, call_context=_call("first")
        )
        assert isinstance(first, Success)
        before = context.state
        duplicate = await service.respond(
            context.context_id, reply, call_context=_call("different-answer")
        )
        assert isinstance(duplicate, Failure)
        assert duplicate.failure().kind.value == "conflict"
        assert context.state == before
        assert len(_answers(context)) == 1


async def test_interaction_reply_refuses_unregistered_operator_membership(tmp_path):
    async with _requested(tmp_path) as (runtime, context, request_id):
        communication = context.state.communication
        context.state = context.state.model_copy(
            update={
                "communication": communication.model_copy(
                    update={
                        "memberships": tuple(
                            member
                            for member in communication.memberships
                            if member.endpoint_id
                            != dashboard_endpoint_id(context.context_id)
                        )
                    }
                )
            }
        )
        before = context.state
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            _confirmation(context, request_id),
            call_context=_call("unauthorized"),
        )
        assert isinstance(result, Failure)
        assert result.failure().kind.value == "forbidden"
        assert context.state == before
        assert context.commands == []


async def test_closed_context_interaction_reply_refuses_before_command_submission(
    tmp_path,
):
    async with _requested(tmp_path) as (runtime, context, request_id):
        context.state = context.state.model_copy(
            update={
                "record": context.state.record.model_copy(
                    update={"lifecycle": ContextLifecycle.CLOSED}
                )
            }
        )
        before = context.state
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            _confirmation(context, request_id),
            call_context=_call("closed"),
        )
        assert isinstance(result, Failure)
        assert result.failure().kind.value == "forbidden"
        assert context.state == before
        assert context.commands == []


@pytest.mark.parametrize("owner", ["foreign-context", "missing-run"])
async def test_interaction_reply_refuses_an_unavailable_exact_request_owner(
    tmp_path, owner
):
    async with _requested(tmp_path) as (runtime, context, request_id):
        communication = context.state.communication
        request = communication.posted_message(request_id)
        content = request.content.model_copy(
            update={
                "context_id": ContextId("foreign")
                if owner == "foreign-context"
                else context.context_id,
                "run_id": context.run_id
                if owner == "foreign-context"
                else RunId("absent"),
            }
        )
        changed = request.model_copy(update={"content": content})
        context.state = context.state.model_copy(
            update={
                "communication": with_messages(
                    communication,
                    tuple(
                        changed if item.message_id == request_id else item
                        for item in communication.all_messages()
                    ),
                )
            }
        )
        before = context.state
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            _confirmation(context, request_id),
            call_context=_call("unavailable-owner"),
        )
        assert isinstance(result, Failure)
        assert result.failure().kind.value == (
            "not_found" if owner == "foreign-context" else "conflict"
        )
        assert context.state == before
        assert context.commands == []


async def test_public_reply_survives_its_requesting_owner_cancelling(tmp_path):
    async with _requested(tmp_path) as (runtime, context, request_id):
        command_id = CommandId("cancel-owner")
        await context.submit(
            Command(
                command_id=command_id,
                name=CANCEL_RUN,
                data=CancelRun(
                    context_id=context.context_id,
                    run_id=context.run_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=context.clock(),
                    source=SOURCE,
                ),
            )
        )
        assert run_by_id(context.state, context.run_id).phase is RunPhase.CANCELLING
        before = context.state
        context.commands.clear()
        app = _http_boundary(runtime)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native.test"
        ) as client:
            response = await client.post(
                f"/api/v1/contexts/{context.context_id}/channels/messages/respond",
                headers={
                    "Idempotency-Key": "late-cancelled-answer",
                    "X-Request-ID": "cancelled-owner",
                },
                json=_confirmation(context, request_id).model_dump(mode="json"),
            )
        assert response.status_code == 200, response.text
        assert run_by_id(context.state, context.run_id) == run_by_id(
            before, context.run_id
        )
        assert len(_answers(context)) == 1


def _queued_owner(context):
    run = run_by_id(context.state, context.run_id).model_copy(
        update={
            "phase": RunPhase.QUEUED,
            "step_ids": (),
            "attempt": None,
            "started_at": None,
            "transition_message_id": None,
            "transitioned_at": None,
        }
    )
    context.state = validated_conversation_state(
        context.state,
        {
            "runs": (run,),
            "steps": (),
            "operations": OperationState(),
            "work": WorkState(),
        },
    )


async def test_a_queued_owner_keeps_the_durable_reply_contract(tmp_path):
    async with _requested(tmp_path) as (runtime, context, request_id):
        _queued_owner(context)
        before = context.state
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            _confirmation(context, request_id),
            call_context=_call("queued"),
        )
        assert isinstance(result, Success), result
        assert run_by_id(context.state, context.run_id) == run_by_id(
            before, context.run_id
        )
        assert len(_answers(context)) == 1


@pytest.mark.parametrize(
    "phase",
    [*RunPhase, None],
    ids=lambda phase: "absent" if phase is None else phase.value,
)
async def test_request_lifecycle_and_attention_share_native_answerability(
    tmp_path, phase
):
    async with _requested(tmp_path) as (_runtime, context, request_id):
        if phase is not None:
            context.state = context.state.model_copy(
                update={
                    "runs": (
                        run_by_id(context.state, context.run_id).model_copy(
                            update={"phase": phase}
                        ),
                    )
                }
            )
        lifecycle = interaction_request_lifecycle(
            communication=context.state.communication,
            delivery=context.state.delivery,
            request_message_id=request_id,
            owning_run_phase=phase,
        )
        assert lifecycle.state is (
            InteractionRequestLifecycleState.AWAITING_RESPONSE
            if phase is not None
            else InteractionRequestLifecycleState.UNANSWERABLE
        )
        if phase is not None:
            async with native_external_runs(tmp_path / "owners") as opened:
                requests = await opened.reads.pending_requests(
                    call_context(), context.state
                )
                assert request_id in tuple(item.message_id for item in requests)


@pytest.mark.parametrize(
    "phase",
    [
        RunPhase.QUEUED,
        RunPhase.CANCELLING,
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
        None,
    ],
)
async def test_an_already_recorded_answer_outranks_unanswerable_owner_phase(
    tmp_path, phase
):
    async with _requested(tmp_path) as (runtime, context, request_id):
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            _confirmation(context, request_id),
            call_context=_call("resolved"),
        )
        assert isinstance(result, Success)
        lifecycle = interaction_request_lifecycle(
            communication=context.state.communication,
            delivery=context.state.delivery,
            request_message_id=request_id,
            owning_run_phase=phase,
        )
        assert lifecycle.state is InteractionRequestLifecycleState.ANSWERED


@pytest.mark.parametrize("queued", [False, True])
async def test_secret_reply_keeps_opaque_binding_across_execution_phase(
    tmp_path, queued
):
    settings, backend = _secrets(tmp_path)
    async with _requested(tmp_path, secret=True) as (runtime, context, request_id):
        if queued:
            _queued_owner(context)
        else:
            command_id = CommandId("cancel-secret-owner")
            await context.submit(
                Command(
                    command_id=command_id,
                    name=CANCEL_RUN,
                    data=CancelRun(
                        context_id=context.context_id,
                        run_id=context.run_id,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=context.clock(),
                        source=SOURCE,
                    ),
                )
            )
            assert run_by_id(context.state, context.run_id).phase is RunPhase.CANCELLING
        before = context.state
        context.commands.clear()
        result = await SecretInteractionUseCases(runtime, settings).respond(
            context.context_id,
            SecretInteractionReply(
                channel_id=operator_channel_id(context.context_id),
                reply_to_message_id=request_id,
                scope=OwnerScopeKind.CONTEXT,
                answers=(
                    PlaintextSecretAnswer(field_key="username", value="private-user"),
                    PlaintextSecretAnswer(
                        field_key="password", value="private-password"
                    ),
                ),
            ),
            call_context=_call("unanswerable-secrets"),
        )
        assert isinstance(result, Success), result
        assert run_by_id(context.state, context.run_id) == run_by_id(
            before, context.run_id
        )
        assert len(_answers(context)) == 1


@pytest.mark.parametrize(
    "confirmed,decision", [(True, "confirmed"), (False, "cancelled")]
)
async def test_public_confirmation_reply_retains_its_committed_decision_summary(
    tmp_path, confirmed, decision
):
    async with _requested(tmp_path) as (runtime, context, request_id):
        app = _http_boundary(runtime)

        reply = _confirmation(context, request_id).model_copy(
            update={
                "response": ConfirmationResponse(
                    intent=InteractionIntent.CONFIRMATION,
                    confirmed=confirmed,
                    comment="Operator decision",
                )
            }
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://native.test"
        ) as client:
            response = await client.post(
                f"/api/v1/contexts/{context.context_id}/channels/messages/respond",
                headers={
                    "Idempotency-Key": "confirmation",
                    "X-Request-ID": "confirmation",
                },
                json=reply.model_dump(mode="json"),
            )
        assert response.status_code == 200, response.text
        assert response.json()["decision"] == decision
        recorded = interaction_response_for(context.state.communication, request_id)
        assert recorded.content.response == reply.response
        assert response.json()["message_id"] == recorded.message_id


@pytest.mark.parametrize("kind", ["approval", "input", "one", "many"])
async def test_public_reply_keeps_each_typed_summary_without_echoing_answer_body(
    tmp_path, kind
):
    options = (
        ChoiceOption(value="first", label="First"),
        ChoiceOption(value="second", label="Second"),
    )
    if kind == "approval":
        card = ApprovalRequest(
            intent=InteractionIntent.APPROVAL,
            title="Permission",
            permissions=(
                PermissionRequest(
                    requirements=(
                        PermissionRequirement(
                            object=PluginBindingPermissionObject(
                                instance_id=InstanceId("local"),
                                context_id=LONG_CONTEXT_ID,
                                package_name="email",
                            ),
                            level=PermissionLevel.READ_WRITE,
                        ),
                    ),
                    reason="Send report",
                ),
            ),
            goal_epoch=0,
        )
        answer = ApprovalResponse(
            intent=InteractionIntent.APPROVAL,
            decision=ApprovalDecision.APPROVE,
            comment="Private operator comment",
        )
        expected = {
            "name": None,
            "decision": "approve",
            "selected_value": None,
            "count": None,
        }
    elif kind == "input":
        card = CollectInputRequest(
            intent=InteractionIntent.COLLECT_INPUT,
            title="Input",
            body="Provide input",
            fields=(
                InputField(key="topic", label="Topic"),
                InputField(key="details", label="Details"),
            ),
        )
        answer = CollectInputResponse(
            intent=InteractionIntent.COLLECT_INPUT,
            answers=(
                InputAnswer(field_key="topic", value="Private operator answer"),
                InputAnswer(field_key="details", value="Details"),
            ),
            comment="Private operator comment",
        )
        expected = {
            "name": "topic",
            "decision": None,
            "selected_value": None,
            "count": 2,
        }
    elif kind == "one":
        card = ChooseOneRequest(
            intent=InteractionIntent.CHOOSE_ONE,
            title="One",
            body="Choose",
            question="Which?",
            options=options,
        )
        answer = ChooseOneResponse(
            intent=InteractionIntent.CHOOSE_ONE, selected_value="second"
        )
        expected = {
            "name": None,
            "decision": None,
            "selected_value": "second",
            "count": 1,
        }
    else:
        card = ChooseManyRequest(
            intent=InteractionIntent.CHOOSE_MANY,
            title="Many",
            body="Choose",
            question="Which?",
            options=options,
        )
        answer = ChooseManyResponse(
            intent=InteractionIntent.CHOOSE_MANY, selected_values=("second", "first")
        )
        expected = {
            "name": None,
            "decision": None,
            "selected_value": "second",
            "count": 2,
        }
    async with _requested(tmp_path, card=card) as (runtime, context, request_id):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_http_boundary(runtime)),
            base_url="http://native.test",
        ) as client:
            response = await client.post(
                f"/api/v1/contexts/{context.context_id}/channels/messages/respond",
                headers={"Idempotency-Key": "summary", "X-Request-ID": "summary"},
                json=InteractionReply(
                    channel_id=operator_channel_id(context.context_id),
                    reply_to_message_id=request_id,
                    response=answer,
                ).model_dump(mode="json"),
            )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert {key: payload[key] for key in expected} == expected
        assert payload["context_id"] == context.context_id
        recorded = interaction_response_for(context.state.communication, request_id)
        assert recorded.content.response == answer
        assert payload["message_id"] == recorded.message_id


async def test_reply_intent_mismatch_refuses_before_new_domain_facts(tmp_path):
    async with _requested(tmp_path) as (runtime, context, request_id):
        before = context.state
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            InteractionReply(
                channel_id=operator_channel_id(context.context_id),
                reply_to_message_id=request_id,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
                ),
            ),
            call_context=_call("intent-mismatch"),
        )
        assert isinstance(result, Failure)
        assert context.state == before
        assert context.commands == []


async def test_reply_consumes_a_validated_waiting_owner_snapshot(tmp_path):
    async with _requested(tmp_path) as (runtime, context, request_id):
        command_id = CommandId("park-request-owner")
        await context.submit(
            Command(
                command_id=command_id,
                name=RECORD_STEP_EXIT,
                data=RecordStepExit(
                    context_id=context.context_id,
                    run_id=context.run_id,
                    step_id=context.step_id,
                    attempt=run_by_id(context.state, context.run_id).attempt,
                    terminal=StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=StepOutput(value=None),
                        error=None,
                    ),
                    transition=RunContinue(),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=context.clock(),
                    source=SOURCE,
                ),
            )
        )
        # This unit case supplies a valid waiting read-model vector. Parking
        # admission and its durable waker evidence are tested separately.
        run = run_by_id(context.state, context.run_id).model_copy(
            update={"phase": RunPhase.WAITING}
        )
        context.state = ContextState.model_validate(
            {**context.state.model_dump(mode="python"), "runs": (run,)}
        )
        assert run_by_id(context.state, context.run_id).phase is RunPhase.WAITING
        context.commands.clear()
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            _confirmation(context, request_id),
            call_context=_call("waiting-answer"),
        )
        assert isinstance(result, Success)
        assert result.unwrap().decision == "confirmed"
        assert len(_answers(context)) == 1
        assert (
            interaction_response_for(context.state.communication, request_id).message_id
            == result.unwrap().message_id
        )


def _waiting_plugin_approval() -> ApprovalRequest:
    return ApprovalRequest(
        intent=InteractionIntent.APPROVAL,
        title="Install or enable a plugin",
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(
                        object=PluginBindingPermissionObject(
                            instance_id=InstanceId("local"),
                            context_id=LONG_CONTEXT_ID,
                            package_name="hn-top10",
                        ),
                        level=PermissionLevel.READ_WRITE,
                    ),
                ),
                reason="installing or enabling a plugin",
            ),
        ),
        goal_epoch=0,
    )


@pytest.mark.parametrize(
    ("phase", "epoch", "applies"),
    [
        (RunPhase.RUNNING, 0, True),
        (RunPhase.WAITING, 0, True),
        (RunPhase.RUNNING, 1, False),
        (RunPhase.SUCCEEDED, 0, False),
        (RunPhase.FAILED, 0, False),
        (RunPhase.CANCELLED, 0, False),
    ],
)
async def test_a_waiting_approval_no_answer_can_allow_leaves_every_pending_read(
    tmp_path, phase, epoch, applies
):
    async with _requested(tmp_path, card=_waiting_plugin_approval()) as (
        runtime,
        context,
        request_id,
    ):
        context.state = context.state.model_copy(
            update={
                "record": context.state.record.model_copy(
                    update={"permission_goal_epoch": epoch}
                ),
                "runs": (
                    run_by_id(context.state, context.run_id).model_copy(
                        update={"phase": phase, "permission_goal_epoch": epoch}
                    ),
                ),
            }
        )
        posted = message_by_id(context.state.communication, request_id)
        assert (
            approval_still_applies(context.state, posted.content, request_id) is applies
        )
        async with native_external_runs(tmp_path / "owners") as opened:
            pending = await opened.reads.pending_requests(call_context(), context.state)
        assert (request_id in {item.message_id for item in pending}) is applies
        result = await InteractionUseCases(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=AlwaysAllowSettings(runtime),
        ).respond(
            context.context_id,
            InteractionReply(
                channel_id=operator_channel_id(context.context_id),
                reply_to_message_id=request_id,
                response=ApprovalResponse(
                    intent=InteractionIntent.APPROVAL,
                    decision=ApprovalDecision.TASK,
                ),
            ),
            call_context=_call(f"plugin-{phase.value}-{epoch}"),
        )
        # What the reads offer is what the writer accepts.
        assert isinstance(result, Success) is applies, result
