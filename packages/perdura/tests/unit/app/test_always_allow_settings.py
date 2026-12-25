"""An answer that is not recorded takes back what it added, and only that."""

from __future__ import annotations

import pytest
from helpers.instance_with_entries import InstanceWithEntries
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    CommandSelector,
    EscalationKind,
    GrantExtent,
)
from perdura.app.always_allow_settings import (
    AlwaysAllowSettings,
    complete_always_allow,
    saved_before_the_answer,
)
from perdura.app.config.scoped_settings_document import ScopedSettingsPatchRejected

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_BEFORE, _ADDED = (
    AlwaysAllowEntry(kind=EscalationKind.NETWORK, target=f"{name}.example.test:443")
    for name in ("before", "added")
)


async def _answer(
    instance: InstanceWithEntries, *, fails: bool, recorded: bool
) -> None:
    async def read() -> bool:
        return recorded

    async with saved_before_the_answer(
        AlwaysAllowSettings(instance), (_BEFORE, _ADDED), seed="card", recorded=read
    ):
        assert instance.entries == (_BEFORE, _ADDED)
        if fails:
            raise RuntimeError("The answer failed")


@pytest.mark.parametrize("recorded", [False, True], ids=["lost", "recorded"])
async def test_a_failed_answer_keeps_its_entry_only_if_it_was_recorded(
    recorded: bool,
) -> None:
    instance = InstanceWithEntries(_BEFORE)
    with pytest.raises(RuntimeError, match="The answer failed"):
        await _answer(instance, fails=True, recorded=recorded)
    assert instance.entries == ((_BEFORE, _ADDED) if recorded else (_BEFORE,))
    await _answer(instance, fails=False, recorded=True)
    assert instance.entries == (_BEFORE, _ADDED)


async def test_an_entry_removed_since_can_be_saved_again() -> None:
    instance = InstanceWithEntries(_BEFORE)
    settings = AlwaysAllowSettings(instance)
    assert await settings.save((_ADDED,), seed="card") == (_ADDED,)
    instance.entries = (_BEFORE,)
    assert await settings.save((_ADDED,), seed="card") == (_ADDED,)
    assert instance.entries == (_BEFORE, _ADDED)


_IN_ONE, _IN_TWO = (
    AlwaysAllowEntry(
        kind=EscalationKind.SHELL_EXTERNAL,
        target="make build",
        extent=GrantExtent.CONTAINING,
        command=CommandSelector(argv=("make", "build"), cwd=directory),
    )
    for directory in ("/one", "/two")
)
_BY_NAME = AlwaysAllowEntry(kind=EscalationKind.SHELL_EXTERNAL, target="make build")
_EXACTLY_THE_TEXT = AlwaysAllowEntry(
    kind=EscalationKind.SHELL_EXTERNAL,
    target="make build",
    extent=GrantExtent.EXACT,
    command=None,
)


@pytest.mark.parametrize(
    ("named", "kept"),
    [
        ((_BY_NAME, _BEFORE), (_IN_ONE, _BEFORE)),
        ((_EXACTLY_THE_TEXT,), (_EXACTLY_THE_TEXT,)),
        ((_ADDED,), (_ADDED,)),
        ((), ()),
    ],
    ids=["by-kind-and-target", "stated-whole", "new", "none"],
)
async def test_a_named_entry_keeps_what_the_list_leaves_out(
    named: tuple[AlwaysAllowEntry, ...], kept: tuple[AlwaysAllowEntry, ...]
) -> None:
    assert complete_always_allow(named, (_BEFORE, _IN_ONE)) == kept


async def test_a_name_that_several_entries_share_must_say_which() -> None:
    stored = (_IN_ONE, _IN_TWO)
    with pytest.raises(ScopedSettingsPatchRejected, match="command and extent"):
        complete_always_allow((_BY_NAME,), stored)
    assert complete_always_allow((_BY_NAME, _BY_NAME), stored) == stored
    assert complete_always_allow((_IN_ONE,), stored) == (_IN_ONE,)
