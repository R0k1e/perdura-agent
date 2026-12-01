"""One endpoint is one literal with one Task-facing reading of it.

The literal is what an owner dials; the reading is what a Task's authority
decides on. The reading places every endpoint in one of three classes: the
Task's own network environment, a class no Task addresses, or an external
endpoint one Network permission reaches.
"""

from __future__ import annotations

import ipaddress

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.network import TASK_LOCAL_HOST, NetworkDestinationRequirement

_PORT = st.integers(min_value=1, max_value=65535)
_OPTIONAL_PORT = st.none() | _PORT

_LOOPBACK_NAME = st.sampled_from(["localhost", "ip6-localhost", "ip6-loopback"])
_LOOPBACK_IPV4 = st.integers(min_value=0, max_value=(1 << 24) - 1).map(
    lambda suffix: str(ipaddress.IPv4Address((127 << 24) | suffix))
)
_LOOPBACK_IPV6 = st.sampled_from(
    ["::1", "0:0:0:0:0:0:0:1", "::ffff:127.0.0.1", "::1%lo"]
)
_LOOPBACK_SPELLING = _LOOPBACK_NAME | _LOOPBACK_IPV4 | _LOOPBACK_IPV6

_EXTERNAL_NAME = st.builds(
    lambda label, suffix: f"{label}{suffix}.example.com",
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8),
    st.integers(min_value=0, max_value=999),
)
_EXTERNAL_IPV4 = st.integers(min_value=1 << 24, max_value=(126 << 24) - 1).map(
    lambda value: str(ipaddress.IPv4Address(value))
)
_EXTERNAL_IPV6 = st.integers(min_value=1, max_value=(1 << 32) - 1).map(
    lambda suffix: str(ipaddress.IPv6Address((0x2001_0DB8 << 96) | suffix))
)
_EXTERNAL_SPELLING = _EXTERNAL_NAME | _EXTERNAL_IPV4 | _EXTERNAL_IPV6

_LINK_LOCAL_IPV4 = st.integers(min_value=0, max_value=(1 << 16) - 1).map(
    lambda suffix: str(ipaddress.IPv4Address((169 << 24) | (254 << 16) | suffix))
)
_LINK_LOCAL_IPV6 = st.integers(min_value=0xFE80, max_value=0xFEBF).map(
    lambda prefix: str(ipaddress.IPv6Address((prefix << 112) | 1))
)
_LINK_LOCAL_SPELLING = _LINK_LOCAL_IPV4 | _LINK_LOCAL_IPV6

_UNSPECIFIED_SPELLING = st.sampled_from(
    [str(ipaddress.IPv4Address(0)), str(ipaddress.IPv6Address(0))]
)

_SPELLING = _LOOPBACK_SPELLING | _EXTERNAL_SPELLING | _LINK_LOCAL_SPELLING


def _respell(spelling: str) -> st.SearchStrategy[str]:
    """The same host as a caller may write it: any case, trailing dots."""

    return st.builds(
        lambda casing, dots: "".join(
            character.upper() if upper else character
            for character, upper in zip(spelling, casing, strict=False)
        )
        + "." * dots,
        st.lists(st.booleans(), min_size=len(spelling), max_size=len(spelling)),
        st.integers(min_value=0, max_value=2),
    )


@given(
    spellings=st.lists(_LOOPBACK_SPELLING, min_size=2, max_size=6),
    port=_OPTIONAL_PORT,
)
def test_every_loopback_spelling_of_one_endpoint_has_one_matcher_candidate(
    spellings: list[str], port: int | None
) -> None:
    candidates = {
        NetworkDestinationRequirement(host=spelling, port=port).matcher_candidate
        for spelling in spellings
    }

    assert len(candidates) == 1


@given(spelling=_LOOPBACK_SPELLING, port=_OPTIONAL_PORT)
def test_the_task_reading_of_every_loopback_spelling_is_the_one_canonical_host(
    spelling: str, port: int | None
) -> None:
    destination = NetworkDestinationRequirement(host=spelling, port=port)
    wildcard = "*" if port is None else str(port)

    assert destination.matcher_candidate == f"{TASK_LOCAL_HOST}|{wildcard}"


@given(spelling=_LOOPBACK_SPELLING, port=_OPTIONAL_PORT)
def test_a_loopback_host_keeps_the_literal_it_was_written_as(
    spelling: str, port: int | None
) -> None:
    """The fold is a reading. Only a caller who wrote `localhost` stores it.

    An owner that dials this field must reach the address an operator wrote,
    which is the whole difference between a Host mailbox and the Task's own
    network environment.
    """

    destination = NetworkDestinationRequirement(host=spelling, port=port)

    assert (destination.host == TASK_LOCAL_HOST) == (spelling == TASK_LOCAL_HOST)


@given(spelling=_SPELLING, port=_OPTIONAL_PORT)
def test_normalization_is_idempotent(spelling: str, port: int | None) -> None:
    once = NetworkDestinationRequirement(host=spelling, port=port)
    twice = NetworkDestinationRequirement(host=once.host, port=port)

    assert twice.host == once.host
    assert twice.matcher_candidate == once.matcher_candidate


@given(spelling=_SPELLING, port=_OPTIONAL_PORT, data=st.data())
def test_case_and_trailing_dots_do_not_change_the_identity(
    spelling: str, port: int | None, data: st.DataObject
) -> None:
    written = data.draw(_respell(spelling))

    assert (
        NetworkDestinationRequirement(host=written, port=port).matcher_candidate
        == NetworkDestinationRequirement(host=spelling, port=port).matcher_candidate
    )


@given(spelling=_SPELLING | _UNSPECIFIED_SPELLING, port=_OPTIONAL_PORT)
def test_the_classifiers_are_total_and_never_both_true(
    spelling: str, port: int | None
) -> None:
    """Three exclusive classes: the Task's own environment, unaddressable, or
    an external endpoint one Network permission reaches."""

    destination = NetworkDestinationRequirement(host=spelling, port=port)

    assert isinstance(destination.names_task_network_environment, bool)
    assert isinstance(destination.unaddressable_from_a_task, bool)
    assert not (
        destination.names_task_network_environment
        and destination.unaddressable_from_a_task
    )


@given(spelling=_LOOPBACK_SPELLING, port=_OPTIONAL_PORT)
def test_a_loopback_spelling_names_the_task_network_environment(
    spelling: str, port: int | None
) -> None:
    destination = NetworkDestinationRequirement(host=spelling, port=port)

    assert destination.names_task_network_environment


@given(spelling=_EXTERNAL_SPELLING, port=_OPTIONAL_PORT)
def test_a_routable_endpoint_is_external(spelling: str, port: int | None) -> None:
    destination = NetworkDestinationRequirement(host=spelling, port=port)

    assert not destination.names_task_network_environment
    assert not destination.unaddressable_from_a_task


@given(spelling=_LINK_LOCAL_SPELLING, port=_OPTIONAL_PORT)
def test_link_local_is_neither_the_task_nor_an_external_endpoint(
    spelling: str, port: int | None
) -> None:
    """The class the cloud metadata service lives in reaches nothing."""

    destination = NetworkDestinationRequirement(host=spelling, port=port)

    assert destination.unaddressable_from_a_task
    assert not destination.names_task_network_environment


@given(spelling=_UNSPECIFIED_SPELLING, port=_OPTIONAL_PORT)
def test_the_unspecified_address_is_not_the_task(
    spelling: str, port: int | None
) -> None:
    """A deliberate boundary of the fold: it is an ordinary external endpoint."""

    destination = NetworkDestinationRequirement(host=spelling, port=port)

    assert not destination.names_task_network_environment
    assert not destination.unaddressable_from_a_task
    assert not destination.covers(TASK_LOCAL_HOST, port)


@given(loopback=_LOOPBACK_SPELLING, external=_EXTERNAL_SPELLING, port=_OPTIONAL_PORT)
def test_the_task_environment_and_an_external_endpoint_never_share_a_candidate(
    loopback: str, external: str, port: int | None
) -> None:
    inside = NetworkDestinationRequirement(host=loopback, port=port)
    outside = NetworkDestinationRequirement(host=external, port=port)

    assert inside.matcher_candidate != outside.matcher_candidate


@given(left=_LOOPBACK_SPELLING, right=_LOOPBACK_SPELLING, port=_PORT)
def test_one_grant_reaches_every_spelling_of_the_task_endpoint(
    left: str, right: str, port: int
) -> None:
    granted = NetworkDestinationRequirement(host=left, port=port)
    asked = NetworkDestinationRequirement(host=right, port=port)

    assert granted.covers(asked.host, asked.port)
