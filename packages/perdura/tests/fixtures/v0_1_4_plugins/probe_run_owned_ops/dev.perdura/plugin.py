"""Immutable v0.1.4 fixture probing all 29 working RunOwnedOperationPort methods.

Written for and verified against tag v0.1.4. Do not modify to fit later hosts.
Every probe reaches the runtime solely via require_run_owned_operations(context).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declarations import (
    PluginToolSurfaceDeclaration,
    kernel_registrar_document,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailDeliveryRoute,
    EmailExecutionOwner,
    EmailOutboundIntent,
)
from perdura.abi.plugin.file_shown import FileShowDetection
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.ownership import (
    INSTANCE_OWNER_ID,
    IMProfileOwner,
    OwnerScopeKind,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import OpaqueSecretRef, SecretBindingMetadata
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithResult,
    HandleOperationSubmission,
    McpCallIdentity,
)
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.primitive.identities import (
    OperationId,
    SecretBindingId,
    SecretName,
)
from perdura.primitive.secret_input import SecretInput
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class _ProbeInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    probe: str
    payload: dict[str, object]


class _LocalFakeEgressFactory(HostConfiguredEgressFactory):
    """Local fake egress factory; never opens an outside network connection."""

    @asynccontextmanager
    async def open_httpx_client(self, **kwargs: Any):  # type: ignore[override]
        del kwargs
        raise RuntimeError("Local fake egress must never open an outside connection")
        yield  # pragma: no cover


def _parse_account(
    context: StepKernelCtx, raw: Mapping[str, object] | None
) -> MessagingAccountPermissionObject:
    if raw:
        owner_raw = raw.get("owner")
        if isinstance(owner_raw, Mapping):
            owner = IMProfileOwner(
                scope=OwnerScopeKind(str(owner_raw["scope"])),
                owner_id=str(owner_raw["owner_id"]),
            )
        else:
            owner = IMProfileOwner(
                scope=OwnerScopeKind.INSTANCE,
                owner_id=INSTANCE_OWNER_ID,
            )
        return MessagingAccountPermissionObject(
            instance_id=context.instance_id,
            platform=str(raw["platform"]),
            profile_name=str(raw["profile_name"]),
            owner=owner,
            account_identity=str(raw["account_identity"]),
            service_identity=str(raw["service_identity"]),
        )
    return MessagingAccountPermissionObject(
        instance_id=context.instance_id,
        platform="telegram",
        profile_name="main",
        owner=IMProfileOwner(
            scope=OwnerScopeKind.INSTANCE,
            owner_id=INSTANCE_OWNER_ID,
        ),
        account_identity="bot:probe-1",
        service_identity="https://api.telegram.org",
    )


class ProbeRunOwnedOpsTool(Tool):
    contract = tool_contract(
        name="probe_run_owned_ops",
        description="Probe one of the 29 v0.1.4 RunOwnedOperationPort methods.",
        signature="await probe_run_owned_ops(probe: str, payload: dict[str, object] | None = None) -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"probe_run_owned_ops.probe"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
        secret_parameters=("secret_text",),
        secret_inputs=(SecretInput(path="secret_ref", sink="web.request.headers"),),
    )

    async def __call__(
        self, probe: str, payload: dict[str, object] | None = None
    ) -> JsonObject:
        args: dict[str, object] = {"probe": probe, "payload": payload or {}}
        return _JSON_OBJECT.validate_python(
            await get_sandbox_ctx().sys_call("probe_run_owned_ops.probe", args)
        )


class ProbeDriver:
    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "probe_run_owned_ops.probe",
                cls._probe,
                prepare=KernelPreparationBinding(cls._prepare, cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(op.bind_to(self) for op in self.operation_declarations())

    async def shutdown(self) -> None:
        return None

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        del context
        probe = str(arguments.get("probe") or "")
        raw_payload = arguments.get("payload")
        payload: dict[str, object] = (
            dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        )
        return PreparedEffect(
            provider_input=_ProbeInput(probe=probe, payload=payload),
            _execute=self._execute,
            requirements=(),
        )

    async def _execute(
        self, prepared: _ProbeInput, context: StepKernelCtx
    ) -> JsonObject:
        return await self._probe(
            {"probe": prepared.probe, "payload": prepared.payload}, context
        )

    async def _probe(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> JsonObject:
        probe = str(arguments.get("probe") or "")
        raw_payload = arguments.get("payload")
        payload: dict[str, object] = (
            dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        )
        ops = require_run_owned_operations(context)

        if probe == "require_permissions":
            own_ctx_read = PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=context.instance_id,
                    context_id=context.context_id,
                ),
                level=PermissionLevel.READ,
            )
            granted = await ops.require_permissions(
                (own_ctx_read,),
                reason="Probe owned context read",
                ownership=(own_ctx_read,),
            )
            return {
                "method": probe,
                "granted_type": type(granted).__name__,
                "object_kind": granted.requirements[0].object.kind.value,
            }

        if probe == "publish_file_shown":
            content = b"hello shown from probe package"
            sha = hashlib.sha256(content).hexdigest()
            result = await ops.publish_file_shown(
                FileShowDetection(
                    path="/workspace/probe_shown.txt",
                    filename="probe_shown.txt",
                    media_type="text/plain",
                    sha256=sha,
                    page=1,
                    page_count=1,
                    text=content.decode("utf-8"),
                    offset=0,
                    limit=100,
                    total=len(content),
                ),
                content,
            )
            return {"method": probe, "result_is_none": result is None}

        if probe == "publish_observation_shown":
            text = "observation from probe package"
            result = await ops.publish_observation_shown(
                ObservationShownFact(
                    source_name="probe",
                    text=text,
                    offset=0,
                    limit=100,
                    total=len(text),
                )
            )
            return {"method": probe, "result_is_none": result is None}

        if probe == "submit_handle_operation":
            op_id = OperationId(str(payload.get("operation_id", "probe-handle-1")))
            call_id = str(payload.get("call_id", "call-1"))
            op_name = str(payload.get("operation", "probe_run_owned_ops.deferred"))
            defer_start = bool(payload.get("defer_start", True))
            result = await ops.submit_handle_operation(
                HandleOperationSubmission(
                    operation_id=op_id,
                    identity=McpCallIdentity(
                        call_id=call_id,
                        session_id="sess-1",
                        server_name="probe-srv",
                        tool_name="probe-tool",
                    ),
                    operation=op_name,
                    timeout_seconds=30.0,
                    defer_start=defer_start,
                )
            )
            return {
                "method": probe,
                "result_is_none": result is None,
                "operation_id": str(op_id),
                "defer_start": defer_start,
            }

        if probe == "record_handle_operation_started":
            op_id = OperationId(str(payload.get("operation_id", "probe-handle-1")))
            result = await ops.record_handle_operation_started(op_id)
            return {
                "method": probe,
                "result_is_none": result is None,
                "operation_id": str(op_id),
            }

        if probe == "complete_handle_operation":
            op_id = OperationId(str(payload.get("operation_id", "probe-handle-1")))
            call_id = str(payload.get("call_id", "call-1"))
            op_name = str(payload.get("operation", "probe_run_owned_ops.deferred"))
            result = await ops.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=op_id,
                    identity=McpCallIdentity(
                        call_id=call_id,
                        session_id="sess-1",
                        server_name="probe-srv",
                        tool_name="probe-tool",
                    ),
                    operation=op_name,
                    result=SyscallResult(value={"done": 1}),
                )
            )
            return {
                "method": probe,
                "result_is_none": result is None,
                "operation_id": str(op_id),
            }

        if probe == "complete_context_handle_operation":
            op_id = OperationId(str(payload.get("operation_id", "probe-handle-2")))
            call_id = str(payload.get("call_id", "call-2"))
            op_name = str(payload.get("operation", "probe_run_owned_ops.deferred2"))
            result = await ops.complete_context_handle_operation(
                HandleCompletionWithResult(
                    operation_id=op_id,
                    identity=McpCallIdentity(
                        call_id=call_id,
                        session_id="sess-1",
                        server_name="probe-srv",
                        tool_name="probe-tool",
                    ),
                    operation=op_name,
                    result=SyscallResult(value={"done": 2}),
                )
            )
            return {
                "method": probe,
                "result_is_none": result is None,
                "operation_id": str(op_id),
            }

        if probe == "handle_operation_record":
            op_id = OperationId(str(payload.get("operation_id", "probe-handle-1")))
            rec = ops.handle_operation_record(op_id)
            missing = ops.handle_operation_record(OperationId("probe-missing-op"))
            return {
                "method": probe,
                "found": rec is not None,
                "operation_id": None if rec is None else str(rec.operation_id),
                "phase": None if rec is None else rec.phase.value,
                "outcome": (
                    None
                    if rec is None or rec.outcome is None
                    else rec.outcome.value
                ),
                "missing_is_none": missing is None,
            }

        if probe == "handle_operation_records":
            recs = ops.handle_operation_records()
            return {
                "method": probe,
                "is_tuple": isinstance(recs, tuple),
                "ids": sorted(str(r.operation_id) for r in recs),
            }

        if probe == "stage_attachments":
            empty = await ops.stage_attachments(())
            assert context.workdir is not None
            sample = Path(context.workdir) / "probe_attachment.txt"
            sample.write_text("probe attachment payload", encoding="utf-8")
            staged = await ops.stage_attachments(("probe_attachment.txt",))
            return {
                "method": probe,
                "empty_count": len(empty),
                "staged_count": len(staged),
                "staged_name": staged[0].name,
                "has_resource_id": bool(staged[0].resource_id),
            }

        if probe == "post_owned_message":
            account = _parse_account(
                context,
                payload.get("account")
                if isinstance(payload.get("account"), Mapping)
                else None,
            )
            sent = await ops.post_owned_message(
                channel_id=str(payload["channel_id"]),
                identity=str(payload.get("identity", "probe-owned-1")),
                text=str(payload.get("text", "hello from probe")),
                account=account,
            )
            return {
                "method": probe,
                "state": sent.state.value,
                "has_message_id": bool(sent.message_id),
            }

        if probe == "submit_outbound_email":
            account = _parse_account(
                context,
                payload.get("account")
                if isinstance(payload.get("account"), Mapping)
                else None,
            )
            receipt = await ops.submit_outbound_email(
                EmailOutboundIntent(
                    account=account,
                    credential_selection=SecretMaterializationRequest(
                        bindings=(), account=account
                    ),
                    route=EmailDeliveryRoute(
                        owner=account.owner,
                        name=account.profile_name,
                        execution=EmailExecutionOwner(
                            context_id=context.context_id,
                            run_id=context.run_id,
                        ),
                    ),
                    sender=EmailAddress(address="probe-sender@example.invalid"),
                    to=(EmailAddress(address="probe-recipient@example.invalid"),),
                    subject="Probe outbound email",
                    text="Local fake outbound email body",
                )
            )
            return {
                "method": probe,
                "status": receipt.status.value,
                "has_message_id": bool(receipt.message_id),
                "has_delivery_id": bool(receipt.delivery_id),
            }

        if probe == "require_callable_availability":
            result = await ops.require_callable_availability(
                "probe_run_owned_ops.probe",
                provider_owner="probe-run-owned-ops",
            )
            return {"method": probe, "result_is_none": result is None}

        if probe == "permission_revision":
            r1 = ops.permission_revision()
            r2 = ops.permission_revision()
            return {
                "method": probe,
                "not_none": r1 is not None,
                "stable": r1 == r2,
            }

        if probe == "read_web_search_service":
            provider = WebSearchProvider(str(payload.get("provider", "tavily")))
            service = await ops.read_web_search_service(provider)
            return {
                "method": probe,
                "provider": service.provider.value,
                "service_identity": service.target.service_identity,
                "endpoint_identity": service.target.endpoint_identity,
                "credential_name": str(service.credential.name),
            }

        if probe == "prepare_search_service":
            provider = WebSearchProvider(str(payload.get("provider", "tavily")))
            admission = await ops.prepare_search_service(provider)
            return {
                "method": probe,
                "provider": admission.provider.value,
                "service_identity": admission.service.service_identity,
                "endpoint_identity": admission.service.endpoint_identity,
                "binding_names": sorted(str(b.name) for b in admission.bindings),
            }

        if probe == "prepare_provider_search":
            selected = context.active_model_metadata
            assert selected is not None
            port = await ops.prepare_provider_search(
                selected, _LocalFakeEgressFactory()
            )
            return {
                "method": probe,
                "service_identity": port.target.service_identity,
                "has_admission": port.host_admission is not None,
            }

        if probe == "read_messaging_secret_bindings":
            account = _parse_account(
                context,
                payload.get("account")
                if isinstance(payload.get("account"), Mapping)
                else None,
            )
            bindings = await ops.read_messaging_secret_bindings(account)
            return {
                "method": probe,
                "binding_names": sorted(bindings.keys()),
            }

        if probe == "materialize_secrets":
            empty_resolver = await ops.materialize_secrets(
                SecretMaterializationRequest(bindings=())
            )
            plain_res = empty_resolver.resolve_allowed(
                "plain-text", sink="web.request.headers"
            )
            out: dict[str, object] = {
                "method": probe,
                "empty_plain": plain_res.value,
            }
            if payload.get("from_web_search"):
                svc = await ops.read_web_search_service(WebSearchProvider.TAVILY)
                resolver = await ops.materialize_secrets(
                    SecretMaterializationRequest(bindings=(svc.credential,))
                )
                out["resolved_value"] = resolver.resolve(str(svc.credential.name))
            elif isinstance(payload.get("binding"), Mapping):
                raw_b = payload["binding"]
                binding = SecretBindingMetadata(
                    name=SecretName(str(raw_b["name"])),
                    owner=IMProfileOwner(
                        scope=OwnerScopeKind(str(raw_b["owner_scope"])),
                        owner_id=str(raw_b["owner_id"]),
                    ),
                    binding_identity=SecretBindingId(str(raw_b["binding_identity"])),
                )
                resolver = await ops.materialize_secrets(
                    SecretMaterializationRequest(bindings=(binding,))
                )
                out["resolved_value"] = resolver.resolve(str(binding.name))
            return out

        if probe == "resolve_secret_inputs":
            plain = await ops.resolve_secret_inputs(
                "probe_run_owned_ops", {"plain": "value"}
            )
            out_r: dict[str, object] = {
                "method": probe,
                "plain_is_none": plain is None,
            }
            secret_name = payload.get("secret_name")
            if isinstance(secret_name, str) and secret_name:
                filled = await ops.resolve_secret_inputs(
                    "probe_run_owned_ops",
                    {
                        "secret_ref": OpaqueSecretRef(name=secret_name).model_dump(
                            mode="json"
                        )
                    },
                )
                out_r["filled_not_none"] = filled is not None
                out_r["filled_value"] = (
                    None if filled is None else filled.arguments.get("secret_ref")
                )
            return out_r

        if probe == "secret_replacements":
            # In v0.1.4 secret_replacements is synchronous and returns tuple[tuple[str, str], ...].
            pairs = ops.secret_replacements(
                {
                    "secret_args": {"token": "probe-inline-secret"},
                    "secret_text": "probe-param-secret",  # pragma: allowlist secret
                }
            )
            return {
                "method": probe,
                "is_tuple": isinstance(pairs, tuple),
                "pairs": [[k, v] for k, v in pairs],
            }

        if probe == "python_value_fingerprint":
            pid = payload.get("python_value_id")
            if isinstance(pid, str) and pid:
                fp = await ops.python_value_fingerprint(
                    PythonValueRef(python_value_id=PythonValueId(pid))
                )
                return {
                    "method": probe,
                    "is_str": isinstance(fp, str),
                    "length": len(fp),
                    "is_hex": all(c in "0123456789abcdef" for c in fp),
                }
            try:
                await ops.python_value_fingerprint(
                    PythonValueRef(python_value_id=PythonValueId("missing-value-id"))
                )
            except FileNotFoundError:
                return {"method": probe, "missing_raised": "FileNotFoundError"}
            raise AssertionError("Expected FileNotFoundError for missing PythonValueRef")

        if probe == "tool_call_operations":
            key = context.request.invocation_key or ""
            recs = ops.tool_call_operations(key)
            return {
                "method": probe,
                "is_tuple": isinstance(recs, tuple),
                "count": len(recs),
                "includes_current": any(
                    r.operation_id == context.operation_id for r in recs
                ),
            }

        if probe == "context_secret_revisions":
            revs = ops.context_secret_revisions()
            return {
                "method": probe,
                "keys": sorted(str(k) for k in revs.keys()),
                "all_nonempty": all(bool(v) for v in revs.values()),
            }

        if probe == "im_session_binding":
            binding = ops.im_session_binding(
                platform=str(payload.get("platform", "feishu")),
                name=str(payload.get("name", "work")),
                chat_id=str(payload.get("chat_id", "chat-1")),
            )
            return {
                "method": probe,
                "status": binding.status.value,
                "channel_id": (
                    None if binding.channel_id is None else str(binding.channel_id)
                ),
            }

        if probe == "im_session_of_channel":
            session = ops.im_session_of_channel(str(payload["channel_id"]))
            return {
                "method": probe,
                "session": None if session is None else str(session),
            }

        if probe == "owned_message_delivery":
            delivery = ops.owned_message_delivery(
                channel_id=str(payload["channel_id"]),
                identity=str(payload.get("identity", "probe-owned-1")),
            )
            return {
                "method": probe,
                "found": delivery is not None,
                "state": None if delivery is None else delivery.state.value,
            }

        if probe == "setup_conversations":
            account = _parse_account(
                context,
                payload.get("account")
                if isinstance(payload.get("account"), Mapping)
                else None,
            )
            conversations = ops.setup_conversations(account)
            return {
                "method": probe,
                "is_tuple": isinstance(conversations, tuple),
                "sessions": sorted(c.session_id for c in conversations),
            }

        if probe == "setup_person_for_conversation":
            account = _parse_account(
                context,
                payload.get("account")
                if isinstance(payload.get("account"), Mapping)
                else None,
            )
            person = ops.setup_person_for_conversation(
                account, str(payload.get("chat_id", "chat-1"))
            )
            return {
                "method": probe,
                "person": person,
            }

        raise ValueError(f"Unknown probe: {probe!r}")


def build_driver(ctx: PluginRuntimeContext) -> ProbeDriver:
    del ctx
    return ProbeDriver()


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(ProbeRunOwnedOpsTool,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_driver"
                    ),
                    ProbeDriver.operation_declarations(),
                ),
            ),
        )
    )
