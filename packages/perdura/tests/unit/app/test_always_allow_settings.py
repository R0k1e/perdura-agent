"""An answer that is not recorded takes back what it added, and only that."""

from __future__ import annotations

import pytest
from helpers.instance_state import (
    build_empty_instance_settings,
    build_empty_instance_state,
)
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
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings import decide_always_allow_change
from perdura.kernel.instance.settings_models import (
    ChangeAlwaysAllow,
    InstanceSettingsState,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import CommandId, LogPosition, MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_BEFORE, _ADDED = (
    AlwaysAllowEntry(kind=EscalationKind.NETWORK, target=f"{name}.example.test:443")
    for name in ("before", "added")
)


class _Instance:
    """Keeps the entries, and applies a Command identity once as a store does."""

    def __init__(self) -> None:
        self.entries: tuple[AlwaysAllowEntry, ...] = (_BEFORE,)
        self._times = iter(range(1, 100))
        self._stored: set[CommandId] = set()

    @property
    def state(self) -> InstanceState:
        settings = build_empty_instance_settings().model_copy(
            update={"always_allow": self.entries}
        )
        return build_empty_instance_state().model_copy(update={"settings": settings})

    def command_time(self) -> OccurredAt:
        return OccurredAt(float(next(self._times)))

    async def submit_instance(self, command: Command) -> AppendReceipt:
        if command.command_id not in self._stored:
            self._stored.add(command.command_id)
            change = ChangeAlwaysAllow.model_validate(command.data)
            decided = decide_always_allow_change(
                change, InstanceSettingsState(always_allow=self.entries)
            )
            assert decided.patch.always_allow is not None
            self.entries = decided.patch.always_allow
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId("changed"),),
        )


async def _answer(instance: _Instance, *, fails: bool, recorded: bool) -> None:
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
    instance = _Instance()
    with pytest.raises(RuntimeError, match="The answer failed"):
        await _answer(instance, fails=True, recorded=recorded)
    assert instance.entries == ((_BEFORE, _ADDED) if recorded else (_BEFORE,))
    await _answer(instance, fails=False, recorded=True)
    assert instance.entries == (_BEFORE, _ADDED)


async def test_an_entry_removed_since_can_be_saved_again() -> None:
    instance = _Instance()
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
