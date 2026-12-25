"""The Run-owned operation port a test substitutes when no Command may leave.

`BoundVfsSyscallExecutor` reads two things off this port on every recorded
syscall: the secret replacements to redact with, and the Messages the syscall
committed. A bare `MagicMock` answers neither -- `isinstance` against a
runtime-checkable Protocol resolves members statically, so a mock's dynamic
attributes do not satisfy the port at all -- and a per-file hand-written double
would state the same port once per test file. This is that double, stated once.

Every operation raises: a test wiring this in is asserting that its subject
issues no Run-owned operation, so a call reaching here is the failure, and the
message names the operation and its arguments so the test says which one.
"""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    InteractionOperation,
    OperationOperation,
    PluginOperation,
    RunOperation,
    SkillOperation,
    WorkOperation,
)
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.email import EmailOutboundIntent, EmailOutboundQueuedReceipt
from perdura.abi.plugin.file_shown import FileShowDetection
from perdura.abi.plugin.gateway import IMDiscoveredSession
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionRequirement,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.handle_ready import HandleCompletion, HandleOperationSubmission
from perdura.primitive.identities import MessageId, OperationId


class UnexpectedRunOwnedOperations:
    """A Run-owned operation port that commits nothing and expects no call."""

    def permission_revision(self) -> object:
        """No Context state is read here, so no two revisions are ever equal."""
        return object()

    async def require_callable_availability(
        self, name: str, *, provider_owner: str
    ) -> None:
        raise AssertionError(
            f"unexpected registered effect preparation: {provider_owner!r} {name!r}"
        )

    async def resolve_secret_inputs(self, tool_name: str, arguments: JsonObject):
        raise AssertionError(
            f"unexpected secret input resolution: {tool_name!r} {arguments!r}"
        )

    def tool_call_operations(self, invocation_key: str) -> tuple[OperationRecord, ...]:
        """This substitute records no operation, so a call has none."""

        del invocation_key
        return ()

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display=None,
    ) -> None:
        raise AssertionError(f"unexpected object permission request: {requirements!r}")

    @property
    def committed_message_ids(self) -> tuple[MessageId, ...]:
        """This substitute posts nothing, so it committed no Message."""

        return ()

    async def secret_replacements(
        self,
        arguments: JsonObject,
    ) -> tuple[tuple[str, str], ...]:
        del arguments
        return ()

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        del operation_id
        return None

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return ()

    async def operation(
        self, operation: OperationOperation, arguments: JsonObject
    ) -> JsonValue:
        raise AssertionError(
            f"unexpected Operation operation: {operation!r} {arguments!r}"
        )

    async def run(self, operation: RunOperation, arguments: JsonObject) -> JsonValue:
        raise AssertionError(f"unexpected Run operation: {operation!r} {arguments!r}")

    async def work(self, operation: WorkOperation, arguments: JsonObject) -> JsonValue:
        raise AssertionError(f"unexpected Work operation: {operation!r} {arguments!r}")

    async def event(
        self, operation: EventOperation, arguments: JsonObject
    ) -> JsonValue:
        raise AssertionError(f"unexpected Event operation: {operation!r} {arguments!r}")

    async def interaction(
        self, operation: InteractionOperation, arguments: JsonObject
    ) -> JsonValue:
        raise AssertionError(
            f"unexpected Interaction operation: {operation!r} {arguments!r}"
        )

    async def channel(self, operation: str, arguments: JsonObject) -> JsonValue:
        raise AssertionError(
            f"unexpected Channel operation: {operation!r} {arguments!r}"
        )

    async def attach_im_session_for_activation(
        self, arguments: JsonObject, *, session: IMDiscoveredSession
    ) -> JsonValue:
        raise AssertionError(
            f"unexpected IM activation attachment: {arguments!r} {session!r}"
        )

    async def plugin(
        self, operation: PluginOperation, arguments: JsonObject
    ) -> JsonValue:
        raise AssertionError(
            f"unexpected Plugin operation: {operation!r} {arguments!r}"
        )

    async def skill(
        self, operation: SkillOperation, arguments: JsonObject
    ) -> JsonValue:
        raise AssertionError(f"unexpected Skill operation: {operation!r} {arguments!r}")

    async def stage_attachments(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment, ...]:
        raise AssertionError(f"unexpected message attachment registration: {files!r}")

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        raise AssertionError(f"unexpected outbound email: {intent!r}")

    async def publish_file_shown(self, fact: FileShowDetection, content: bytes) -> None:
        del content
        raise AssertionError(f"unexpected file-shown publish: {fact!r}")

    async def publish_observation_shown(self, fact: ObservationShownFact) -> None:
        raise AssertionError(f"unexpected observation-shown publish: {fact!r}")

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        raise AssertionError(f"unexpected handle operation: {submission!r}")

    async def record_handle_operation_started(self, operation_id: OperationId) -> None:
        raise AssertionError(f"unexpected handle start: {operation_id!r}")

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        raise AssertionError(f"unexpected handle completion: {completion!r}")


__all__ = ["UnexpectedRunOwnedOperations"]
