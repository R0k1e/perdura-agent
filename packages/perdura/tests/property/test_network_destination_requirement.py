from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.network import NetworkDestinationRequirement
from pydantic import ValidationError


def _is_round_trip_stable_host(candidate: str) -> bool:
    """Keep only strings the public constructor accepts unchanged.

    Filtering through the real boundary, rather than duplicating its regex
    here, keeps this strategy honest as the validator evolves and excludes
    the rare draws (leading/trailing separator, doubled dot) that the
    validator legitimately rejects.
    """

    try:
        accepted = NetworkDestinationRequirement(host=candidate, port=1).host
    except ValidationError:
        return False
    return accepted == candidate


_HOST = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-", min_size=1, max_size=10
).filter(_is_round_trip_stable_host)
_PORT = st.integers(min_value=1, max_value=65535)


@given(host=_HOST, other_host=_HOST, port=_PORT, other_port=_PORT)
def test_unrestricted_port_covers_every_port_on_its_own_host_only(
    host: str, other_host: str, port: int, other_port: int
) -> None:
    requirement = NetworkDestinationRequirement(host=host, port=None)
    assert requirement.covers(host, port)
    assert requirement.covers(host, other_port)
    if other_host != host:
        assert not requirement.covers(other_host, port)


@given(host=_HOST, other_host=_HOST, port=_PORT, other_port=_PORT)
def test_exact_port_covers_only_its_own_host_and_port(
    host: str, other_host: str, port: int, other_port: int
) -> None:
    requirement = NetworkDestinationRequirement(host=host, port=port)
    assert requirement.covers(host, port)
    if other_port != port:
        assert not requirement.covers(host, other_port)
    if other_host != host:
        assert not requirement.covers(other_host, port)


@given(host=_HOST, port=_PORT)
def test_covering_an_all_ports_ask_requires_an_equally_unrestricted_destination(
    host: str, port: int
) -> None:
    unrestricted = NetworkDestinationRequirement(host=host, port=None)
    exact = NetworkDestinationRequirement(host=host, port=port)
    assert unrestricted.covers(host, None)
    assert not exact.covers(host, None)


@given(host=_HOST, port=_PORT)
def test_the_matcher_candidate_separates_its_two_parts_unambiguously(
    host: str, port: int
) -> None:
    """The pipe cannot occur inside a normalized host, so parts never merge."""

    candidate = NetworkDestinationRequirement(host=host, port=port).matcher_candidate

    assert candidate.count("|") == 1
    assert candidate.endswith(f"|{port}")


@given(host=_HOST, port=_PORT, other_port=_PORT)
def test_two_destinations_share_a_candidate_only_when_they_are_the_same(
    host: str, port: int, other_port: int
) -> None:
    left = NetworkDestinationRequirement(host=host, port=port)
    right = NetworkDestinationRequirement(host=host, port=other_port)

    assert (left.matcher_candidate == right.matcher_candidate) == (port == other_port)


@given(host=_HOST)
def test_an_all_ports_destination_states_its_wildcard_in_the_candidate(
    host: str,
) -> None:
    candidate = NetworkDestinationRequirement(host=host, port=None).matcher_candidate

    assert candidate.count("|") == 1
    assert candidate.endswith("|*")


def test_transport_is_not_a_network_permission_field() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        NetworkDestinationRequirement.model_validate(
            {"transport": "tcp", "host": "api.example.test", "port": 443}
        )


def test_an_underscore_bearing_sandbox_hostname_is_a_valid_dns_name() -> None:
    """Terrarium-assigned sandbox hostnames may carry an underscore,

    e.g. from a capability name like ``sentinel_server``. The host pattern's
    character class must accept it rather than raising ``expected a DNS name
    or IP address``.
    """

    requirement = NetworkDestinationRequirement(
        host="terrarium-65aa7c40c470-sentinel_server-default"
    )

    assert requirement.host == "terrarium-65aa7c40c470-sentinel_server-default"
