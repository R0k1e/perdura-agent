"""A Handle expresses the states of its capabilities, and no other state.

The property under test is reachability: for every declared Handle type, the
set of states it can express is exactly the union of the value sets owned by the
capabilities it declares. A state nobody can reach describes nobody, and a state
a Handle can express without declaring the owning capability is a lie the type
system would otherwise permit.
"""

from __future__ import annotations

import importlib
from enum import StrEnum

import pytest
from perdura.abi.tool.handle import (
    BaseHandle,
    ResultCapability,
    SessionHandle,
    handle_capabilities,
    handle_states,
    mark_result,
    require_declared_states,
    restore_handle_states,
)
from perdura.abi.tool.handle_status import (
    HandleCapability,
    HandleStates,
    ReferenceState,
    ResultState,
    SessionState,
)
from perdura.abi.tool.specification import HandleProtocolKind, HandleSpec

_HANDLE_MODULES = (
    "perdura.abi.tool.visible_handles",
    "perdura.plugins.builtin.browser.browser",
    "perdura.plugins.builtin.email.connect_handle",
    "perdura.plugins.builtin.email.tool",
    "perdura.plugins.builtin.events.events",
    "perdura.plugins.builtin.im.im",
    "perdura.plugins.builtin.im.session_handle",
    "perdura.abi.plugin.im_setup_handle",
    "perdura.plugins.builtin.mcp.handles",
    "perdura.plugins.builtin.primitives.package",
    "perdura.plugins.builtin.shell.driver",
    "perdura.abi.tool.agent_handle",
    "perdura.plugins.builtin.work.tools.work_handle",
    "perdura.plugins.builtin.web.driver",
)

_REFERENCE = frozenset({HandleCapability.REFERENCE})
_SESSION = frozenset({HandleCapability.REFERENCE, HandleCapability.SESSION})
_RESULT = frozenset({HandleCapability.REFERENCE, HandleCapability.RESULT})

# Which lifecycles each Handle declares. A Handle absent from this table is a
# Handle whose capabilities nobody decided, which is the decision this table
# exists to force.
_DECLARED_CAPABILITIES: dict[str, frozenset[HandleCapability]] = {
    "BrowserSession": _SESSION,
    "BrowserWaitHandle": _RESULT,
    "PageHandle": _SESSION,
    "ChannelReplyHandle": _REFERENCE,
    "ChannelHandle": _REFERENCE,
    "CommunicationMessageHandle": _REFERENCE,
    "EmailConnectHandle": _RESULT,
    "EmailHandle": _REFERENCE,
    "EmailMessageHandle": _REFERENCE,
    "EventSubscriptionHandle": _REFERENCE,
    "LocatorHandle": _REFERENCE,
    "KeyboardHandle": _REFERENCE,
    "MouseHandle": _REFERENCE,
    "TouchscreenHandle": _REFERENCE,
    "IMConfiguredProfileHandle": _REFERENCE,
    "IMSessionHandle": _REFERENCE,
    "IMActivationHandle": _RESULT,
    "IMSetupHandle": _RESULT,
    "ApprovalRequestHandle": _RESULT,
    "ChooseManyRequestHandle": _RESULT,
    "ChooseOneRequestHandle": _RESULT,
    "ConfirmationRequestHandle": _RESULT,
    "InputRequestHandle": _RESULT,
    "SecretRequestHandle": _RESULT,
    "MCPCallHandle": _RESULT,
    "MCPHandle": _SESSION,
    "PackageHandle": _RESULT,
    "PackagesHandle": _REFERENCE,
    "ShellInvocationHandle": _RESULT,
    "ShellSessionHandle": _SESSION,
    "AgentHandle": _RESULT,
    "WorkItemHandle": _REFERENCE,
    "UserChannelHandle": _REFERENCE,
    "UserChannelReplyHandle": _REFERENCE,
    "WebDownloadHandle": _RESULT,
    "WebSearchHandle": _RESULT,
    "WebRequestHandle": _RESULT,
}

_STATE_FIELD_BY_CAPABILITY: dict[HandleCapability, str] = {
    HandleCapability.REFERENCE: "reference",
    HandleCapability.SESSION: "session",
    HandleCapability.RESULT: "result",
}

_STATE_MEMBERS_BY_CAPABILITY: dict[HandleCapability, tuple[StrEnum, ...]] = {
    HandleCapability.REFERENCE: tuple(ReferenceState),
    HandleCapability.SESSION: tuple(SessionState),
    HandleCapability.RESULT: tuple(ResultState),
}

_PROTOCOL_CAPABILITY: dict[HandleProtocolKind, HandleCapability] = {
    HandleProtocolKind.SESSION: HandleCapability.SESSION,
    HandleProtocolKind.ASYNC_RESULT: HandleCapability.RESULT,
    HandleProtocolKind.CANCELLABLE: HandleCapability.RESULT,
}


def _declared_handle_classes() -> dict[str, type[BaseHandle]]:
    for module in _HANDLE_MODULES:
        importlib.import_module(module)

    def walk(root: type[BaseHandle]) -> list[type[BaseHandle]]:
        found: list[type[BaseHandle]] = []
        for subclass in root.__subclasses__():
            found.append(subclass)
            found.extend(walk(subclass))
        return found

    return {
        subclass.__name__: subclass
        for subclass in walk(BaseHandle)
        if "__perdura_builtin_handle__" in subclass.__dict__
    }


_HANDLE_CLASSES = _declared_handle_classes()
_HANDLE_NAMES = sorted(_HANDLE_CLASSES)


def test_every_declared_handle_has_a_decided_capability_set() -> None:
    assert set(_HANDLE_CLASSES) == set(_DECLARED_CAPABILITIES)


@pytest.mark.parametrize("handle_name", _HANDLE_NAMES)
def test_a_handle_declares_exactly_the_capabilities_it_composes(
    handle_name: str,
) -> None:
    handle_class = _HANDLE_CLASSES[handle_name]
    composed = {HandleCapability.REFERENCE}
    if issubclass(handle_class, SessionHandle):
        composed.add(HandleCapability.SESSION)
    if issubclass(handle_class, ResultCapability):
        composed.add(HandleCapability.RESULT)

    assert handle_capabilities(handle_class) == _DECLARED_CAPABILITIES[handle_name]
    assert frozenset(composed) == _DECLARED_CAPABILITIES[handle_name]


@pytest.mark.parametrize("handle_name", _HANDLE_NAMES)
def test_a_declared_protocol_brings_the_capability_that_owns_its_lifecycle(
    handle_name: str,
) -> None:
    handle_class = _HANDLE_CLASSES[handle_name]
    spec = handle_class.contract
    assert isinstance(spec, HandleSpec)
    required = {
        _PROTOCOL_CAPABILITY[protocol.kind]
        for protocol in spec.protocols
        if protocol.kind in _PROTOCOL_CAPABILITY
    }

    assert required <= handle_capabilities(handle_class)


@pytest.mark.parametrize("handle_name", _HANDLE_NAMES)
def test_expressible_states_are_exactly_the_declared_capabilities_values(
    handle_name: str,
) -> None:
    handle_class = _HANDLE_CLASSES[handle_name]
    capabilities = handle_capabilities(handle_class)
    expected_fields = {
        _STATE_FIELD_BY_CAPABILITY[capability] for capability in capabilities
    }
    expected_members = {
        member.value
        for capability in capabilities
        for member in _STATE_MEMBERS_BY_CAPABILITY[capability]
    }

    handle = handle_class.model_construct()
    reported = handle_states(handle).projection()
    assert set(reported) == expected_fields

    reachable: set[str] = set()
    for capability in capabilities:
        field = _STATE_FIELD_BY_CAPABILITY[capability]
        for member in _STATE_MEMBERS_BY_CAPABILITY[capability]:
            restore_handle_states(handle, HandleStates.model_validate({field: member}))
            observed = handle_states(handle).projection()
            assert observed[field] == member.value
            reachable.add(observed[field])
    assert reachable == expected_members


@pytest.mark.parametrize("handle_name", _HANDLE_NAMES)
def test_a_handle_cannot_be_restored_into_a_state_it_does_not_have(
    handle_name: str,
) -> None:
    handle_class = _HANDLE_CLASSES[handle_name]
    capabilities = handle_capabilities(handle_class)
    undeclared = [
        states
        for capability, states in (
            (HandleCapability.SESSION, HandleStates(session=SessionState.CRASHED)),
            (HandleCapability.RESULT, HandleStates(result=ResultState.COMPLETED)),
        )
        if capability not in capabilities
    ]

    for states in undeclared:
        with pytest.raises(ValueError, match="does not declare"):
            require_declared_states(handle_class, states, location="test")
        with pytest.raises(ValueError, match="does not declare"):
            restore_handle_states(handle_class.model_construct(), states)


def test_a_reference_only_handle_has_no_result_to_report() -> None:
    channel = _HANDLE_CLASSES["ChannelHandle"].model_construct()

    with pytest.raises(TypeError, match="declares no result capability"):
        mark_result(channel, ResultState.COMPLETED)

    assert handle_states(channel) == HandleStates(reference=ReferenceState.PRESENT)
