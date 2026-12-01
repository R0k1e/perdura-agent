from __future__ import annotations

from functools import cache

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.catalog import handle_state_definition_lines
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.projection_shape import handle_state_shape_name
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    ShapeFieldDoc,
    inline_shape_text,
    shape_doc_from_model,
    signature_with_inline_shapes,
)
from perdura.abi.tool.specification import (
    HandleProjectionField,
    HandleVectorSummaryProjection,
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from pydantic import BaseModel, ConfigDict, ValidationError


class _OwnedResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str
    note: str | None = None


def test_owned_shape_inventory_follows_the_pydantic_model() -> None:
    shape = shape_doc_from_model(
        _OwnedResult,
        name="OwnedResult",
        summary="One owned result.",
        descriptions={"value": "The value.", "note": "An optional note."},
        type_text={"value": "str", "note": "str | None"},
    )

    assert tuple(field.name for field in shape.fields) == ("value", "note")
    assert tuple(field.required for field in shape.fields) == (True, False)
    assert inline_shape_text(shape) == '{"value": str, "note"?: str | None}'


@pytest.mark.parametrize("mapping", [{"value": "The value."}, {"value": "str"}])
def test_owned_shape_rejects_a_stale_or_incomplete_field_inventory(
    mapping: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="cover exactly"):
        shape_doc_from_model(
            _OwnedResult,
            name="OwnedResult",
            summary="One owned result.",
            descriptions=mapping,
            type_text=mapping,
        )


# STATE-SHAPE-001: a Handle's state is one Shape, derived from its projection.


@cache
def _snapshot() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry.build_tool_docs_snapshot()


def _projection_keys(fields: tuple[HandleProjectionField, ...]) -> list[str]:
    keys: list[str] = []
    for field in fields:
        keys.append(field.display_key)
        if isinstance(field, HandleVectorSummaryProjection):
            keys.append(field.count_key)
    return keys


def test_every_projection_declaring_handle_has_one_state_shape() -> None:
    snapshot = _snapshot()
    declaring = [
        handle for handle in snapshot.handle_specs if handle.state.projection.fields
    ]
    assert declaring

    for handle in declaring:
        shape = snapshot.shape_docs[handle_state_shape_name(handle.handle_type)]
        assert shape.handle_state_of == handle.handle_type
        assert [field.name for field in shape.fields] == _projection_keys(
            handle.state.projection.fields
        )
    state_shapes = [
        shape
        for shape in snapshot.shape_docs.values()
        if shape.handle_state_of and not shape.extends
    ]
    assert len(state_shapes) == len(declaring)


def test_a_different_shape_under_a_state_shape_name_is_refused() -> None:
    name = handle_state_shape_name("WorkItemHandle")
    impostor = ShapeDoc(
        name=name,
        fields=(ShapeFieldDoc(name="phase", type_text="str", description=""),),
    )

    with pytest.raises(ValidationError, match="collides"):
        ToolDocsSnapshot(
            shape_docs={name: impostor},
            handle_specs=(WorkItemHandle.contract,),
        )


def test_only_the_handles_own_methods_may_return_its_state_shape() -> None:
    name = handle_state_shape_name("WorkItemHandle")
    tool = ToolSpec(
        name="peek",
        module="work",
        description="Peek at a WorkItem.",
        tier=ToolTier.SIGNED,
        signature=f"await work.peek() -> {name}",
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )

    with pytest.raises(ValidationError, match="only WorkItemHandle"):
        ToolDocsSnapshot(
            tool_specs=(tool,),
            handle_specs=(WorkItemHandle.contract,),
        )


# STATE-DOCS-001: a state Shape a mutation returns documents every key it holds.

_MUTATIONS_RETURNING_THEIR_STATE = {
    "EmailMessageHandle": ("mark_read",),
}


@pytest.mark.parametrize("handle_type", sorted(_MUTATIONS_RETURNING_THEIR_STATE))
def test_a_returned_state_shape_describes_every_key_and_marks_the_constant_ones(
    handle_type: str,
) -> None:
    snapshot = _snapshot()
    spec = next(
        handle for handle in snapshot.handle_specs if handle.handle_type == handle_type
    )
    shape_name = handle_state_shape_name(handle_type)
    shape = snapshot.shape_docs[shape_name]

    assert spec.state.always_present
    for field in shape.fields:
        assert field.description.strip(), f"{shape_name}.{field.name}"
        assert field.required is (field.name in spec.state.always_present), (
            f"{shape_name}.{field.name}"
        )
    for method in spec.methods:
        if method.name in _MUTATIONS_RETURNING_THEIR_STATE[handle_type]:
            assert method.signature.endswith(f"-> {shape_name}"), method.signature


def test_a_state_shape_types_a_scalar_key_by_its_declared_type_text() -> None:
    """STATE-TYPE-001: a declared type is used; an undeclared scalar is str."""

    shape = _snapshot().shape_docs[handle_state_shape_name("WorkItemHandle")]
    types = {field.name: field.type_text for field in shape.fields}

    assert types["done_when"] == "list[str]"


def test_a_terminal_result_is_defined_once_as_an_extension_of_the_state() -> None:
    snapshot = _snapshot()
    state_name = handle_state_shape_name("WorkItemHandle")
    terminal_returns = {
        method.name: signature_with_inline_shapes(method.signature, snapshot.shape_docs)
        for method in WorkItemHandle.contract.methods
        if method.name in {"complete", "cancel"}
    }
    lines = handle_state_definition_lines(snapshot.shape_docs, "WorkItemHandle")

    returned = {text.rpartition("-> ")[2] for text in terminal_returns.values()}
    assert len(returned) == 1
    (terminal_name,) = returned
    assert terminal_name.isidentifier()
    definitions = [line for line in lines if line.startswith(f"{terminal_name} = ")]
    assert len(definitions) == 1
    assert definitions[0].startswith(f"{terminal_name} = {{**{state_name}, ")
    assert sum(line.startswith(f"{state_name} = ") for line in lines) == 1
