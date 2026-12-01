"""Every registered handle names its methods under the module it lives in.

The prefix and the module were authored independently and eleven builtin
handles disagreed. Startup validation is where both are known for every
declaration a handle has, so that is where the rule holds; these tests state it
over the registered set rather than over a list a twelfth handle would not be
added to.
"""

from __future__ import annotations

from typing import ClassVar

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleSpec,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from perdura.app.plugin_host.registry import PluginRegistry
from pydantic import Field


def _spec(handle_type: str, visible_prefix: str) -> HandleSpec:
    return HandleSpec(
        handle_type=handle_type,
        tier=HandleDisclosureTier.CHAIN,
        description="A handle used to state where handles live.",
        visible_prefix=visible_prefix,
        resource_type="shell",
        identity_fields=("identity",),
        custom_methods=(
            handle_method_contract(
                "close",
                description="Close it.",
                signature="def close() -> None",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.NONE,
                gist=ToolGist.VALUE,
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )


class _ModuleRootedHandle(BaseHandle):
    identity: str = Field(default="one", frozen=True)
    contract: ClassVar[HandleSpec] = _spec("_ModuleRootedHandle", "shell.session")

    class close(dict[str, object]):
        pass


class _NounHandle(BaseHandle):
    identity: str = Field(default="one", frozen=True)
    contract: ClassVar[HandleSpec] = _spec("_NounHandle", "shell_session")

    class close(dict[str, object]):
        pass


class _DottedTopLevelHandle(BaseHandle):
    identity: str = Field(default="one", frozen=True)
    contract: ClassVar[HandleSpec] = _spec("_DottedTopLevelHandle", "shell.session")

    class close(dict[str, object]):
        pass


@pytest.mark.parametrize(
    ("case_value_1",),
    [
        pytest.param("shell.session", id="a_handle_may_state_its_module_exactly"),
        pytest.param("shell", id="a_handle_may_extend_its_module_with_its_own_concept"),
    ],
)
def test_a_handle_may_state_its_module_exactly(case_value_1: str) -> None:
    registry = PluginRegistry()
    registry.register_tool_module(
        case_value_1, tools=(), handles=(_ModuleRootedHandle,)
    )
    registry.validate_contract_references()


def test_a_handle_that_states_a_noun_instead_of_its_module_is_refused() -> None:
    registry = PluginRegistry()

    with pytest.raises(ValueError) as refusal:
        registry.register_tool_module("shell", tools=(), handles=(_NounHandle,))
        registry.validate_contract_references()

    message = str(refusal.value)
    assert "_NounHandle" in message
    assert "shell_session" in message
    assert "shell" in message


def test_a_handle_under_a_sibling_module_is_refused() -> None:
    registry = PluginRegistry()

    with pytest.raises(ValueError) as refusal:
        registry.register_tool_module(
            "shelling", tools=(), handles=(_ModuleRootedHandle,)
        )
        registry.validate_contract_references()

    assert "shelling" in str(refusal.value)


def test_a_handle_declared_by_several_modules_lives_in_one_of_them() -> None:
    """A descendant module may declare a handle so its docs reach it."""

    registry = PluginRegistry()

    registry.register_tool_module("shell", tools=(), handles=(_ModuleRootedHandle,))
    registry.register_tool_module(
        "shell.remote", tools=(), handles=(_ModuleRootedHandle,)
    )
    registry.validate_contract_references()


def test_a_top_level_handle_states_one_root_segment() -> None:
    registry = PluginRegistry()

    with pytest.raises(ValueError) as refusal:
        registry.register_top_level_tools(tools=(), handles=(_DottedTopLevelHandle,))
        registry.validate_contract_references()

    assert "one root segment" in str(refusal.value)


@given(
    module=st.sampled_from(
        ("shell", "im", "comms.email", "task", "work", "events", "memory")
    ),
    concept=st.sampled_from(("session", "invocation", "message", "item", "entry")),
)
def test_a_module_rooted_prefix_is_accepted_for_any_module(
    module: str, concept: str
) -> None:
    """The rule is about the relationship, not about a list of known modules."""

    registry = PluginRegistry()
    handle_type = f"_Generated_{module.replace('.', '_')}_{concept}"
    generated = type(
        handle_type,
        (BaseHandle,),
        {
            "__module__": __name__,
            "__qualname__": handle_type,
            "__annotations__": {"identity": str},
            "identity": Field(default="one", frozen=True),
            "contract": _spec(handle_type, f"{module}.{concept}"),
            "close": type(
                "close",
                (dict,),
                {"__module__": __name__, "__qualname__": f"{handle_type}.close"},
            ),
        },
    )

    registry.register_tool_module(module, tools=(), handles=(generated,))
    registry.validate_contract_references()
