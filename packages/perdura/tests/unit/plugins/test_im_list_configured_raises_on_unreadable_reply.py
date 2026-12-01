"""EMPTY-DISTINGUISHABLE-002: comms.list_configured raises on a reply or row it
cannot read; a capability flag reports the value the reply carried rather than
substituting False for a field it could not read.

This is the known incident this repository records: an Agent that read an
empty list from a swallowed failure concluded no mailbox transport existed,
and repeated that conclusion for the rest of the run while
comms.email.setup.begin was registered and callable the whole time. The remedy
is at the boundary that produced the empty answer, not in the guide that was
asked to carry information the return shape had already destroyed.

Every readable row here is built by ``IMConfiguredProfileRow``, the contract
the provider builds its rows with, so a row this file calls readable is one
the provider can state.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.abi.json import JsonObject
from perdura.abi.plugin.gateway import (
    IMConfiguredProfileRow,
    IMIngressMechanism,
    IMProfileStatus,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.tool.handle import BaseHandle
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle, ListConfiguredTool
from perdura.primitive.identities import ContextId

_CAPABILITY_FLAGS = (
    "inbound_supported",
    "outbound_supported",
    "attachment_supported",
    "reply_addressable",
    "requires_user_first_message",
)


def _readable_row() -> JsonObject:
    return IMConfiguredProfileRow(
        platform="feishu",
        name="primary",
        scope=OwnerScopeKind.INSTANCE,
        status=IMProfileStatus.READY,
        generation_id="generation-1",
        failure_stage="",
        last_error_type="",
        last_error="",
        guide="",
        ingress_mechanisms=(IMIngressMechanism.LONG_LIVED_STREAM,),
        inbound_supported=True,
        outbound_supported=True,
        attachment_supported=False,
        reply_addressable=True,
        requires_user_first_message=False,
    ).model_dump(mode="json")


def _tool(reply: object) -> ListConfiguredTool:
    ctx = MagicMock()
    ctx.context_id = ContextId("context-1")
    ctx.sys_call = AsyncMock(return_value=reply)
    tool = ListConfiguredTool()
    tool.setup(ctx)
    return tool


@pytest.mark.asyncio
async def test_raises_on_a_reply_it_cannot_read_instead_of_reporting_none_configured() -> (
    None
):
    with pytest.raises(ValueError):
        await _tool(None)()


@pytest.mark.asyncio
async def test_raises_on_an_unreadable_row_instead_of_dropping_it_silently() -> None:
    with pytest.raises(ValueError):
        await _tool([_readable_row(), "not-a-dict"])()


@pytest.mark.asyncio
async def test_returns_configured_profiles_when_every_row_is_readable() -> None:
    profiles = await _tool([_readable_row()])()

    assert [
        (
            profile.platform,
            profile.name,
            profile.scope,
            profile.runtime_status,
            profile.generation_id,
            profile.ingress_mechanisms,
            profile.inbound_supported,
            profile.attachment_supported,
            profile.requires_user_first_message,
        )
        for profile in profiles
    ] == [
        (
            "feishu",
            "primary",
            "instance",
            IMProfileStatus.READY,
            "generation-1",
            ("long_lived_stream",),
            True,
            False,
            False,
        )
    ]


def test_every_field_the_profile_handle_carries_is_stated_by_a_row() -> None:
    """IM-ROW-004: the handle declares nothing a listing cannot produce."""

    carried = (
        set(IMConfiguredProfileHandle.model_fields)
        - set(BaseHandle.model_fields)
        - {"owner_context_id"}
    )
    stated = (set(IMConfiguredProfileRow.model_fields) - {"status"}) | {
        "runtime_status"
    }

    assert carried == stated


@pytest.mark.asyncio
async def test_returns_an_empty_list_only_when_the_reply_really_was_empty() -> None:
    assert await _tool([])() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", _CAPABILITY_FLAGS)
async def test_raises_on_a_missing_flag_instead_of_reporting_false(flag: str) -> None:
    row = _readable_row()
    del row[flag]

    with pytest.raises(ValueError):
        await _tool([row])()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", _CAPABILITY_FLAGS)
async def test_raises_on_a_non_boolean_flag_instead_of_coercing_it(flag: str) -> None:
    row = _readable_row()
    row[flag] = "true"

    with pytest.raises(ValueError):
        await _tool([row])()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_value_1", "case_value_2"),
    [
        pytest.param(
            "running", "status", id="raises_on_a_status_outside_the_profile_vocabulary"
        ),
        pytest.param(
            "im:feishu:primary",
            "profile_id",
            id="raises_on_a_field_the_row_contract_does_not_declare",
        ),
    ],
)
async def test_raises_on_a_status_outside_the_profile_vocabulary(
    case_value_1: str, case_value_2: str
) -> None:
    row = _readable_row()
    row[case_value_2] = case_value_1
    with pytest.raises(ValueError):
        await _tool([row])()
