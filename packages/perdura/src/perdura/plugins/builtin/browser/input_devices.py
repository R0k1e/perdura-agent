"""Local logical views of the input devices of one authorized browser page."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import ClassVar

from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.handle import BaseHandle, require_selected_handle_attribute
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    HandleAttributeSpec,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleSpec,
)
from perdura.plugins.builtin.browser.browser_results import OperationReport
from perdura.plugins.builtin.browser.locator_handle import (
    ChainCarrier,
    ChainScope,
    RefusedMembers,
    call_members,
    method_contracts,
    refusals_of,
)
from perdura.plugins.builtin.browser.locator_members import (
    LocatorMember,
    LocatorMemberKind,
)
from perdura.plugins.builtin.browser.locator_surface_generated import (
    KEYBOARD_MEMBERS,
    MOUSE_MEMBERS,
    TOUCHSCREEN_MEMBERS,
)
from pydantic import Field, PrivateAttr


def _contract(name: str, members: tuple[LocatorMember, ...]) -> HandleSpec:
    module = next(member.module for member in members if member.crosses_the_kernel)
    return HandleSpec(
        availability=WORKERS_ONLY,
        handle_type=name,
        tier=HandleDisclosureTier.CHAIN,
        description="A page-bound input device. Durations are Playwright milliseconds. Uncertain input closes only its owning page.",
        visible_prefix=module,
        resource_type="browser_page",
        identity_fields=("browser_id", "page_id"),
        lifecycle_kind=HandleLifecycleKind.LOGICAL_VIEW,
        custom_methods=method_contracts(members),
    )


class InputDeviceHandle(RefusedMembers, ChainCarrier, BaseHandle):
    browser_id: str = Field(default="", frozen=True)
    page_id: str = Field(default="", frozen=True)
    _owner: ChainCarrier | None = PrivateAttr(default=None)

    def scope(self) -> ChainScope:
        return ChainScope(
            browser_id=self.browser_id, page_id=self.page_id, owner=self._owner
        )

    def note_report(self, report: OperationReport) -> None:
        if self._owner is not None:
            self._owner.note_report(report)


@builtin_handle
@call_members(KEYBOARD_MEMBERS)
class KeyboardHandle(InputDeviceHandle):
    contract: ClassVar[HandleSpec] = _contract("KeyboardHandle", KEYBOARD_MEMBERS)
    refusals: ClassVar[Mapping[str, str]] = refusals_of(KEYBOARD_MEMBERS, {})


@builtin_handle
@call_members(MOUSE_MEMBERS)
class MouseHandle(InputDeviceHandle):
    contract: ClassVar[HandleSpec] = _contract("MouseHandle", MOUSE_MEMBERS)
    refusals: ClassVar[Mapping[str, str]] = refusals_of(MOUSE_MEMBERS, {})


@builtin_handle
@call_members(TOUCHSCREEN_MEMBERS)
class TouchscreenHandle(InputDeviceHandle):
    contract: ClassVar[HandleSpec] = _contract("TouchscreenHandle", TOUCHSCREEN_MEMBERS)
    refusals: ClassVar[Mapping[str, str]] = refusals_of(TOUCHSCREEN_MEMBERS, {})


INPUT_HANDLE_CLASSES = (KeyboardHandle, MouseHandle, TouchscreenHandle)


def attribute_contracts(
    members: tuple[LocatorMember, ...],
) -> tuple[HandleAttributeSpec, ...]:
    return tuple(
        HandleAttributeSpec(
            name=member.name,
            description=member.description,
            return_handle_type=member.returns,
        )
        for member in members
        if member.kind is LocatorMemberKind.HANDLE_ATTRIBUTE
    )


def _attribute(member: LocatorMember) -> property:
    target = next(
        cls
        for cls in INPUT_HANDLE_CLASSES
        if cls.contract.handle_type == member.returns
    )

    def read(self: ChainCarrier) -> InputDeviceHandle:
        if not isinstance(self, BaseHandle):
            raise TypeError("an input property requires a Handle receiver")
        require_selected_handle_attribute(self, member.name)
        scope = self.scope()
        handle = target(browser_id=scope.browser_id, page_id=scope.page_id)
        handle._owner = scope.owner
        return handle

    return property(read, doc=member.description)


def input_attributes[CarrierT: ChainCarrier](
    members: tuple[LocatorMember, ...],
) -> Callable[[type[CarrierT]], type[CarrierT]]:
    def install(carrier: type[CarrierT]) -> type[CarrierT]:
        for member in members:
            if member.kind is LocatorMemberKind.HANDLE_ATTRIBUTE:
                setattr(carrier, member.name, _attribute(member))
        return carrier

    return install
