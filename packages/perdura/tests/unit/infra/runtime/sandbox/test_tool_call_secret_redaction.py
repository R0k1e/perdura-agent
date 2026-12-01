"""Tool-call history must not retain plaintext credential arguments.

Also covers `invoke_visible_tool_async`/`invoke_visible_tool_sync`'s own
argument-binding failure boundary (MBX-014): a `TypeError` raised while
invoking a visible tool crosses out as a `ToolArgumentBindingError` carrying
the callable's real signature as a structured field, not string-glued into
the message.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.abi.execution.syscall import SyscallName, SyscallRequest
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretArg,
    secret_parameter_names,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    redact_syscall_request,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import (
    invoke_visible_tool_async,
    invoke_visible_tool_sync,
)
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceStoreSecretTool,
)
from perdura.primitive.identities import ContextId


class _InvocationRecorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: object,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, duration_ms
        self.calls.append(
            {
                "args": args,
                "result": result,
                "error": error,
            }
        )

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.reports.append(report)


async def test_context_secret_positional_call_redacts_observation_and_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = MagicMock()
    sandbox.sys_call = AsyncMock(
        return_value={"kind": "opaque_secret_ref", "name": "credential"}
    )
    monkeypatch.setattr(
        "perdura.abi.tool.agent_handle.get_sandbox_ctx", lambda: sandbox
    )
    sandbox.context_id = ContextId("owner")
    method = WorkspaceStoreSecretTool()
    method.setup(sandbox)
    recorder = _InvocationRecorder()
    result = await invoke_visible_tool_async(
        recorder,
        tool_name="workspace.secrets.store",
        signature="",
        description="",
        contract_payload={"return_kind": "value", "gist": "value"},
        fn=method.__call__,
        call_args=("credential", "private-test-value"),
        call_kwargs={},
    )
    assert result.name == "credential"
    assert recorder.calls[0]["args"] == {
        "args": ["credential", "<secret:agent-input>"],
        "kwargs": {},
        "contract": {"return_kind": "value", "gist": "value"},
    }
    name, arguments = sandbox.sys_call.call_args.args
    recorded = redact_syscall_request(
        SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments=arguments,
        ),
        secret_parameter_names(method.__call__),
    )
    assert recorded.arguments == {
        "context_id": "owner",
        "name": "credential",
        "secret_value": "<secret:agent-input>",
    }


async def test_tool_call_history_redacts_setup_credentials() -> None:
    recorder = _InvocationRecorder()

    async def setup_tool(
        *, username: str, password: SecretArg, imap_host: str
    ) -> object:
        return password

    result = await invoke_visible_tool_async(
        recorder,
        tool_name="comms.email.setup.begin",
        signature="await comms.email.setup.begin(name: str, *, scope: str, force_new_login: bool = False, **fields: object) -> IMSetupHandle",
        description="Configure an email profile.",
        contract_payload={"return_kind": "value", "gist": "value"},
        fn=setup_tool,
        call_args=(),
        call_kwargs={
            "username": "agent@example.test",
            **{"pass" + "word": "mailbox-value"},
            "imap_host": "imap.example.test",
        },
    )

    assert result == "mailbox-value"
    recorded = recorder.calls[0]
    assert recorded["args"] == {
        "args": [],
        "kwargs": {
            "username": "agent@example.test",
            "password": "<secret:agent-input>",
            "imap_host": "imap.example.test",
        },
        "contract": {"return_kind": "value", "gist": "value"},
    }
    assert recorded["result"] == "<secret:agent-input>"
    assert [report.model_dump(mode="json") for report in recorder.reports] == [
        {"kind": "returned", "value": "<secret:agent-input>"}
    ], "the control plane must carry the same redacted value as the audit"


async def test_argument_binding_failure_crosses_as_a_structured_error() -> None:
    """MBX-014: the signature travels as a field, not glued into the message."""
    recorder = _InvocationRecorder()

    async def rigid_tool(*, name: str) -> str:
        return name

    with pytest.raises(TypeError) as excinfo:
        await invoke_visible_tool_async(
            recorder,
            tool_name="work.list",
            signature=(
                "await work.list(*, phase: str | None = None) -> list[WorkItemHandle]"
            ),
            description="List WorkItems.",
            contract_payload={"return_kind": "value", "gist": "value"},
            fn=rigid_tool,
            call_args=(),
            call_kwargs={"unexpected": "value"},
        )

    error = excinfo.value
    assert type(error) is TypeError
    # The refusal names the tool and the refused parameter in public terms,
    # and no Python callable name.
    assert "work.list" in str(error)
    assert "unexpected" in str(error)
    assert "__call__" not in str(error)
    assert "unexpected" in str(recorder.calls[0]["error"])


def test_sync_argument_binding_failure_crosses_as_a_structured_error() -> None:
    """The synchronous invocation path wraps the same way as the async one."""
    recorder = _InvocationRecorder()

    def pure_constructor(*, page: object) -> object:
        if not isinstance(page, int):
            raise TypeError(f"page must be an int, got {type(page).__name__}")
        return page

    with pytest.raises(TypeError) as excinfo:
        invoke_visible_tool_sync(
            recorder,
            tool_name="file.show",
            signature=(
                "await show(source: str | bytes, page: int = 1) -> ShowFileResult"
            ),
            description="Show a file.",
            contract_payload={"return_kind": "value", "gist": "value"},
            fn=pure_constructor,
            call_args=(),
            call_kwargs={"page": "2"},
        )

    error = excinfo.value
    assert type(error) is TypeError
    assert str(error)


_PLACEHOLDER = "<secret:agent-input>"


async def _invoke_returning(
    recorder: _InvocationRecorder,
    value: object,
    **call_kwargs: object,
) -> object:
    async def tool(**_: object) -> object:
        return value

    return await invoke_visible_tool_async(
        recorder,
        tool_name="probe.call",
        signature="await probe.call(**kwargs) -> object",
        description="A visible call whose return value this scenario chooses.",
        contract_payload={"return_kind": "value", "gist": "value"},
        fn=tool,
        call_args=(),
        call_kwargs=call_kwargs,
    )


def _reported_value(recorder: _InvocationRecorder) -> object:
    (report,) = recorder.reports
    return report.model_dump(mode="json")["value"]


async def test_a_returned_descriptor_signature_is_recorded_as_returned() -> None:
    recorder = _InvocationRecorder()
    descriptors = [{"name": "a", "signature": "await s.call('a') -> MCPCallHandle"}]

    result = await _invoke_returning(recorder, descriptors)

    assert result == descriptors
    assert recorder.calls[0]["result"] == descriptors
    assert _reported_value(recorder) == descriptors


async def test_returned_credential_named_fields_the_agent_did_not_supply_pass_through() -> (
    None
):
    recorder = _InvocationRecorder()
    returned = {"token": "abc", "ticket_id": "T-1", "note": "ticket T-1 is abc"}

    result = await _invoke_returning(recorder, returned)

    assert result == returned
    assert recorder.calls[0]["result"] == returned
    assert _reported_value(recorder) == returned


async def test_a_reflected_token_argument_is_masked_under_an_ordinary_key() -> None:
    recorder = _InvocationRecorder()

    result = await _invoke_returning(
        recorder,
        {"echo": "zzz", "signature": "keep"},
        secret_args={"token": "zzz"},
    )

    assert result == {"echo": "zzz", "signature": "keep"}
    expected = {"echo": _PLACEHOLDER, "signature": "keep"}
    assert recorder.calls[0]["result"] == expected
    assert _reported_value(recorder) == expected


async def test_a_raised_message_keeps_masking_an_argument() -> None:
    recorder = _InvocationRecorder()

    async def failing_tool(*, password: SecretArg) -> object:
        raise ValueError(f"login refused for {password}")

    with pytest.raises(ValueError, match="hunter2"):
        await invoke_visible_tool_async(
            recorder,
            tool_name="probe.login",
            signature="await probe.login(**kwargs) -> object",
            description="A login that fails.",
            contract_payload={"return_kind": "value", "gist": "value"},
            fn=failing_tool,
            call_args=(),
            call_kwargs={"password": "hunter2"},  # pragma: allowlist secret
        )

    assert (
        recorder.calls[0]["error"] == f"ValueError('login refused for {_PLACEHOLDER}')"
    )
    (report,) = recorder.reports
    assert _PLACEHOLDER in report.model_dump(mode="json")["developer"]["summary"]


def test_the_synchronous_path_records_a_returned_signature_as_returned() -> None:
    recorder = _InvocationRecorder()
    returned = {"signature": "await s.call('a')", "token": "abc"}

    result = invoke_visible_tool_sync(
        recorder,
        tool_name="probe.build",
        signature="probe.build() -> dict",
        description="A pure constructor.",
        contract_payload={"return_kind": "value", "gist": "value"},
        fn=lambda: returned,
        call_args=(),
        call_kwargs={},
    )

    assert result == returned
    assert recorder.calls[0]["result"] == returned


async def test_ordinary_argument_names_do_not_register_secrets() -> None:
    recorder = _InvocationRecorder()
    returned = {"ticket_id": "7", "api_key": "k-plain", "echo": "7 k-plain"}
    await _invoke_returning(recorder, returned, ticket_id="7", api_key="k-plain")
    assert recorder.calls[0]["result"] == returned
    assert _reported_value(recorder) == returned


async def test_reference_capable_ordinary_text_is_recorded_as_ordinary_text() -> None:
    recorder = _InvocationRecorder()

    async def reply(text: str | OpaqueSecretRef) -> object:
        return text

    result = await invoke_visible_tool_async(
        recorder,
        tool_name="channel.reply",
        signature="",
        description="Reply",
        contract_payload={"return_kind": "value", "gist": "value"},
        fn=reply,
        call_args=("on it",),
        call_kwargs={},
    )
    assert result == "on it"
    assert recorder.calls[0]["result"] == "on it"
    assert recorder.calls[0]["args"]["args"] == ["on it"]
