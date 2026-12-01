"""The gateway's own contracts, stated without a namespace to hold them.

The end-to-end behaviour lives in
``tests/integration/runtime/test_task_network_gateway.py``. What is stated here
is what that run cannot show from outside: the exact shape of the redirect, the
answers the private resolver gives, which invocation a refusal belongs to, and
what the sandbox renderer does once a namespace has already been entered.
"""

from __future__ import annotations

import socket
import struct
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.plugin.host_egress import NetworkEgressDenied
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PendingObjectApproval,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.permission_refusal import PendingPermissionRefusal
from perdura.infra.runtime.sandbox.isolation import build_bwrap_cmd
from perdura.infra.runtime.sandbox.network_gateway import TaskEgressDenialLedger
from perdura.infra.runtime.sandbox.network_gateway_server import (
    build_dns_answer,
    decode_dns_question,
    original_datagram_destination,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    GATEWAY_ADDRESS,
    GATEWAY_DIAL_ADDRESS,
    NFT_TABLE,
    render_ruleset,
)
from perdura.primitive.identities import InstanceId, MessageId

_LABEL = st.text(
    alphabet=st.characters(min_codepoint=97, max_codepoint=122),
    min_size=1,
    max_size=12,
)


def _query(name: str, query_type: int) -> bytes:
    encoded = b"".join(
        bytes((len(label),)) + label.encode("ascii") for label in name.split(".")
    )
    return (
        struct.pack("!HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0)
        + encoded
        + b"\x00"
        + struct.pack("!HH", query_type, 1)
    )


def _refusal(
    host: str, port: int, card: str = "retained-card"
) -> PendingPermissionRefusal:
    requirement = PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=InstanceId("gateway-instance"),
            namespace=NetworkNamespace.TASK,
            host=host,
            port=port,
        ),
        level=PermissionLevel.READ_WRITE,
    )
    return PendingPermissionRefusal(
        pending_approvals=(
            PendingObjectApproval(
                requirement=requirement, request_message_id=MessageId(card)
            ),
        )
    )


class TestRedirectShape:
    def test_tcp_to_loopback_is_redirected_except_the_gateways_own_traffic(
        self,
    ) -> None:
        """Loopback TCP reaches the gateway so it can choose Task or Host.

        Only the gateway's own listener (an explicit proxy client) and the
        connections the gateway dials from its reserved address return first.
        Link-local still returns, and UDP to loopback stays in the namespace.
        """

        rendered = render_ruleset(gateway_port=41234)
        lines = [line.strip() for line in rendered.splitlines() if line.strip()]
        redirect = lines.index("meta l4proto tcp redirect to :41234")
        output_chain = lines[lines.index("chain output {") : redirect]

        assert f"ip saddr {GATEWAY_DIAL_ADDRESS} return" in output_chain
        assert f"ip daddr {GATEWAY_ADDRESS} tcp dport 41234 return" in output_chain
        assert "ip daddr 169.254.0.0/16 return" in output_chain
        assert "ip daddr 127.0.0.0/8 return" not in output_chain
        assert f"table ip {NFT_TABLE} {{" in lines
        intercept = lines[lines.index("chain intercept {") :]
        assert "ip daddr 127.0.0.0/8 return" in intercept

    def test_tcp_and_udp_are_redirected_to_the_same_endpoint_gateway(self) -> None:
        lines = [line.strip() for line in render_ruleset(gateway_port=1).splitlines()]

        assert "type filter hook output priority 0; policy accept;" in lines
        assert lines[-2] == "}"
        assert "meta l4proto tcp redirect to :1" in lines
        assert "type filter hook prerouting priority -150; policy accept;" in lines
        assert "meta l4proto udp tproxy to :1 accept" in lines
        assert "meta l4proto { tcp, udp } accept" in lines
        assert "reject" in lines

    def test_a_gateway_without_a_concrete_port_is_refused(self) -> None:
        with pytest.raises(ValueError, match="concrete port"):
            render_ruleset(gateway_port=0)

    @pytest.mark.parametrize(
        "candidates",
        [
            [],
            [bytes(7)],
            [bytes(8)],
            [bytes(15)],
            [bytes(16)],
            [bytes(17)],
            [bytes(16), bytes(16)],
        ],
    )
    def test_missing_truncated_or_ambiguous_ancillary_endpoints_fail_closed(
        self, candidates: list[bytes]
    ) -> None:
        with pytest.raises(OSError, match="one IP_RECVORIGDSTADDR"):
            original_datagram_destination(
                [(socket.SOL_IP, 20, item) for item in candidates]
            )

    def test_a_redirected_datagram_retains_its_original_endpoint(self) -> None:
        sockaddr = (
            struct.pack("=H", socket.AF_INET)
            + struct.pack("!H", 443)
            + socket.inet_aton("203.0.113.7")
            + bytes(8)
        )

        assert original_datagram_destination([(socket.SOL_IP, 20, sockaddr)]) == (
            "203.0.113.7",
            443,
        )


class TestPrivateResolver:
    @given(
        labels=st.lists(_LABEL, min_size=1, max_size=4),
    )
    def test_a_query_round_trips_through_its_own_answer(
        self,
        labels: list[str],
    ) -> None:
        """The answer repeats the question, so a client matches it to its query."""

        name = ".".join(labels)
        query = _query(name, 1)

        decoded, query_type, end = decode_dns_question(query)
        answer = build_dns_answer(query, address="100.64.0.9")

        assert decoded == name
        assert query_type == 1
        assert answer[:2] == query[:2]
        assert answer[12:end] == query[12:end]
        assert socket.inet_ntoa(answer[-4:]) == "100.64.0.9"

    def test_an_address_query_carries_exactly_one_answer(self) -> None:
        answer = build_dns_answer(
            _query("origin.example.test", 1), address="100.64.1.1"
        )

        assert struct.unpack_from("!H", answer, 6)[0] == 1

    def test_an_ipv6_query_is_answered_with_nothing(self) -> None:
        """Only IPv4 is redirected, so a AAAA answer would name an unreachable
        address rather than send the client back to the gateway."""

        answer = build_dns_answer(_query("origin.example.test", 28), address=None)

        assert struct.unpack_from("!H", answer, 6)[0] == 0

    def test_a_truncated_query_is_refused_rather_than_guessed(self) -> None:
        with pytest.raises(ValueError, match="truncated"):
            decode_dns_question(struct.pack("!HHHHHH", 1, 0, 1, 0, 0, 0) + b"\x05ab")


class TestDenialLedger:
    def test_a_refusal_belongs_to_every_invocation_it_happened_during(self) -> None:
        ledger = TaskEgressDenialLedger()
        ledger.open_invocation("op-1")
        ledger.record(
            NetworkEgressDenied(
                "denied",
                refusal=_refusal("mail.example.test", 993),
            )
        )

        assert [
            refusal.requirements[0].object.host
            for refusal in ledger.close_invocation("op-1")
        ] == ["mail.example.test"]

    def test_the_same_refusal_and_card_repeated_is_one_observation(self) -> None:
        ledger = TaskEgressDenialLedger()
        ledger.open_invocation("op-1")
        for _attempt in range(3):
            ledger.record(
                NetworkEgressDenied(
                    "denied",
                    refusal=_refusal("api.example.test", 443),
                )
            )

        assert len(ledger.close_invocation("op-1")) == 1

    def test_distinct_cards_for_one_endpoint_are_retained(self) -> None:
        ledger = TaskEgressDenialLedger()
        ledger.open_invocation("op-1")
        for card in ("first-card", "second-card"):
            ledger.record(
                NetworkEgressDenied(
                    "denied", refusal=_refusal("api.example.test", 443, card)
                )
            )
        observed = ledger.close_invocation("op-1")
        assert [item.pending_approvals[0].request_message_id for item in observed] == [
            "first-card",
            "second-card",
        ]

    def test_a_terminal_result_may_be_read_more_than_once(self) -> None:
        ledger = TaskEgressDenialLedger()
        ledger.open_invocation("op-1")
        ledger.record(
            NetworkEgressDenied(
                "denied",
                refusal=_refusal("api.example.test", 443),
            )
        )

        first = ledger.close_invocation("op-1")

        assert ledger.close_invocation("op-1") == first

    def test_a_refusal_outside_every_invocation_names_none_of_them(self) -> None:
        ledger = TaskEgressDenialLedger()
        ledger.record(
            NetworkEgressDenied(
                "denied",
                refusal=_refusal("api.example.test", 443),
            )
        )
        ledger.open_invocation("op-1")

        assert ledger.close_invocation("op-1") == ()


class TestSandboxRendering:
    @pytest.mark.parametrize(
        ("network", "joined", "empty_namespace"),
        [
            (False, False, True),
            (False, True, False),
            (True, False, False),
            (True, True, False),
        ],
    )
    def test_network_off_keeps_a_controlled_gateway_but_not_the_host_network(
        self,
        tmp_path: Path,
        network: bool,
        joined: bool,
        empty_namespace: bool,
    ) -> None:
        rendered = build_bwrap_cmd(
            ["bash"],
            tmp_path,
            sandbox_profile=SandboxProfile(profile_id="p", network=network),
            joined_network_namespace=joined,
        )

        assert ("--unshare-net" in rendered) is empty_namespace

    def test_the_ephemeral_resolver_lands_where_the_link_leads(
        self,
        tmp_path: Path,
    ) -> None:
        """``/etc/resolv.conf`` is often a symlink, so the target is the mount
        point and its parent is created before the bind."""

        resolver = tmp_path / "resolv.conf"
        resolver.write_text("nameserver 127.0.0.1\n", encoding="utf-8")
        destination = str(Path("/etc/resolv.conf").resolve())

        rendered = build_bwrap_cmd(
            ["bash"],
            tmp_path,
            sandbox_profile=SandboxProfile(profile_id="p"),
            joined_network_namespace=True,
            resolver_file=resolver,
        )

        start = rendered.index(str(resolver)) - 3

        assert rendered[start : start + 5] == [
            "--dir",
            str(Path(destination).parent),
            "--ro-bind",
            str(resolver),
            destination,
        ]
