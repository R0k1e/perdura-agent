"""The catalog names each Handle type's methods and prints the ones it declares signed."""

from __future__ import annotations

import pytest
from perdura.abi.notice.agent_context import (
    AgentCapabilityMember,
    AgentCapabilityMemberKind,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.catalog import (
    project_callable_capabilities,
    render_capability_catalog,
    static_catalog_named_handle_methods,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleSpec,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from perdura.plugins.tool.docs import render_info


def _method(name: str, signature: str, description: str = "Do it.") -> HandleMethodSpec:
    return handle_method_contract(
        name,
        description=description,
        signature=signature,
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )


_ASK = _method(
    "ask",
    "async def ask(title: str, fields: list[{key: str}], *, scope: "
    "Literal['job', 'task'] = 'task') -> dict[str, object]",
)
_READ = _method("read", "async def read(*, limit: int = 50) -> list[str]")
_READ_ELSEWHERE = _method(
    "read",
    "async def read(*, limit: int = 50) -> list[str]",
    description="Read it from the other place.",
)
_SEND = _method("send", "async def send(text: str) -> dict[str, object]")
_REPLY = _method("reply", "async def reply(text: str) -> dict[str, object]")


def _handle(
    handle_type: str,
    methods: tuple[HandleMethodSpec, ...],
    *,
    catalog_signed_methods: tuple[str, ...] = (),
    contract_shared_with: str | None = None,
) -> HandleSpec:
    return HandleSpec(
        handle_type=handle_type,
        tier=HandleDisclosureTier.RESIDENT,
        description=f"{handle_type} fixture.",
        visible_prefix="fixture",
        resource_type="fixture",
        identity_fields=(),
        custom_methods=methods,
        catalog_signed_methods=catalog_signed_methods,
        contract_shared_with=contract_shared_with,
    )


def _capabilities(*handles: HandleSpec) -> dict[str, AgentCapabilityMember]:
    snapshot = ToolDocsSnapshot(handle_specs=handles)
    return {
        member.name: member
        for capability in project_callable_capabilities(snapshot)
        for member in capability.members
        if member.kind is AgentCapabilityMemberKind.HANDLE
    }


def _methods(capability: AgentCapabilityMember) -> dict[str, AgentCapabilityMember]:
    return {
        member.name: member
        for member in capability.members
        if member.kind is AgentCapabilityMemberKind.METHOD
    }


@pytest.mark.parametrize("signed", [("missing",), ("state",), ("ask", "ask")])
def test_a_signed_method_must_name_one_declared_method_once(
    signed: tuple[str, ...],
) -> None:
    with pytest.raises(ValueError, match="catalog_signed_methods"):
        _handle("FixtureHandle", (_ASK,), catalog_signed_methods=signed)


def test_every_method_keeps_its_signature_and_only_unsigned_ones_are_names() -> None:
    handle = _handle("FixtureHandle", (_ASK, _READ))
    snapshot = ToolDocsSnapshot(handle_specs=(handle,))
    methods = _methods(_capabilities(handle)["FixtureHandle"])
    assert {name: method.signature for name, method in methods.items()} == {
        method.name: method.signature for method in handle.methods
    }
    assert static_catalog_named_handle_methods(snapshot) == {
        "FixtureHandle": {method.name for method in handle.methods}
    }
    rendered = "\n".join(
        render_capability_catalog(project_callable_capabilities(snapshot))
    )
    assert any("FixtureHandle:" in line for line in rendered.splitlines())
    assert _ASK.signature not in rendered
    names_line = next(
        line.partition(":")[2]
        for line in rendered.splitlines()
        if line.strip().startswith("FixtureHandle:")
    )
    assert {name.strip() for name in names_line.split(",")} == {
        method.name for method in handle.methods
    } - {"state"}
    for method in handle.methods:
        page = render_info(f"FixtureHandle.{method.name}", tool_docs_snapshot=snapshot)
        assert page.text.splitlines()[0] == method.signature


def test_a_signed_method_is_printed_with_its_description_instead_of_its_name() -> None:
    handle = _handle("FixtureHandle", (_ASK, _READ), catalog_signed_methods=("ask",))
    snapshot = ToolDocsSnapshot(handle_specs=(handle,))
    rows = list(render_capability_catalog(project_callable_capabilities(snapshot)))

    assert static_catalog_named_handle_methods(snapshot) == {
        "FixtureHandle": {method.name for method in handle.methods}
    }
    assert any("FixtureHandle:" in line for line in rows)
    signature = rows.index(f"    {_ASK.signature}")
    assert rows[signature + 1].startswith("      ")
    assert rows[signature + 1].strip()


def test_a_signature_already_printed_is_not_printed_again() -> None:
    target = _handle("TargetHandle", (_READ, _SEND), catalog_signed_methods=("send",))
    alike = _handle(
        "AlikeHandle",
        (_READ, _SEND, _REPLY),
        catalog_signed_methods=("send", "reply"),
        contract_shared_with="TargetHandle",
    )
    rows = render_capability_catalog(
        project_callable_capabilities(ToolDocsSnapshot(handle_specs=(target, alike)))
    )
    stripped = [row.strip() for row in rows]

    assert stripped.count(_SEND.signature) == 1
    assert stripped.count(_REPLY.signature) == 1


def test_sharing_types_are_siblings_under_their_module() -> None:
    target = _handle("TargetHandle", (_ASK, _READ, _SEND))
    sharer = _handle(
        "SharerHandle",
        (_ASK, _READ_ELSEWHERE, _REPLY),
        contract_shared_with="TargetHandle",
    )
    rows = render_capability_catalog(
        project_callable_capabilities(ToolDocsSnapshot(handle_specs=(target, sharer)))
    )
    names = [row.strip() for row in rows]
    assert sum(row.startswith("TargetHandle:") for row in names) == 1
    assert sum(row.startswith("SharerHandle:") for row in names) == 1
    sharer_line = next(
        index for index, row in enumerate(rows) if "SharerHandle:" in row
    )
    target_line = next(
        index for index, row in enumerate(rows) if "TargetHandle:" in row
    )
    assert sharer_line > target_line
    indent = len(rows[sharer_line]) - len(rows[sharer_line].lstrip())
    assert indent == len(rows[target_line]) - len(rows[target_line].lstrip())
    assert rows[0].startswith("module fixture")


def test_each_receiver_retains_its_available_signature_set() -> None:
    target = _handle("TargetHandle", (_ASK, _READ, _SEND))
    sharer = _handle(
        "SharerHandle",
        (_ASK, _READ_ELSEWHERE, _REPLY),
        contract_shared_with="TargetHandle",
    )
    capabilities = _capabilities(target, sharer)
    for handle in (target, sharer):
        methods = _methods(capabilities[handle.handle_type])
        assert {name: member.signature for name, member in methods.items()} == {
            method.name: method.signature for method in handle.methods
        }
