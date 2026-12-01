"""Where an IM platform's onboarding callables live, and how they are named.

Every IM platform exposes onboarding under the ``comms.<platform>.setup``
module. That path is one knowledge point with two directions of use: a renderer
turns a platform and a member into the callable's name, and a reader turns a
registered callable's name back into the platform it onboards. Both directions
live here so the module a plugin registers under, a tool contract's signature,
a profile recovery hint and a next-call guide cannot disagree about where
onboarding is reached.

Renderings differ by call site and stay there: a bare qualified name is what a
tool registry is keyed by, while an awaited expression is what a human-readable
recovery hint states. Only the path itself is shared.
"""

from __future__ import annotations

import enum

from perdura.abi.plugin.ownership import OwnerScopeKind

IM_MODULE_ROOT = "comms"
SETUP_MODULE_LEAF = "setup"


class GatewaySetupMember(enum.StrEnum):
    """The onboarding lifecycle members every IM platform exposes.

    There is no ``cancel`` member: a session is stopped through the Handle
    that owns it (``IMSetupHandle.cancel()``), which checks that the caller is
    the Task the session belongs to.
    """

    BEGIN = "begin"
    REFRESH = "refresh"


def gateway_module(platform: str) -> str:
    """Name the tool module that documents one IM platform."""

    return f"{IM_MODULE_ROOT}.{platform}"


def gateway_setup_module(platform: str) -> str:
    """Name the tool module one platform registers its onboarding tools under."""

    return f"{gateway_module(platform)}.{SETUP_MODULE_LEAF}"


def gateway_setup_tool(platform: str, member: GatewaySetupMember) -> str:
    """Name the registered onboarding callable for one platform and member."""

    return f"{gateway_setup_module(platform)}.{member.value}"


def gateway_setup_begin_expression(
    platform: str,
    name: str,
    *,
    scope: OwnerScopeKind,
) -> str:
    """Render the awaited call that creates one named IM profile."""

    begin = gateway_setup_tool(platform, GatewaySetupMember.BEGIN)
    return f"await {begin}(name={name!r}, scope={scope.value!r}, **fields)"


def gateway_setup_platform(qualified_name: str) -> str | None:
    """Read back the platform a registered onboarding callable onboards.

    Returns ``None`` for any name that is not an IM setup callable, so a
    caller scanning a mixed tool registry needs no second shape check.
    """

    segments = qualified_name.split(".")
    if len(segments) != 4:
        return None
    root, platform, leaf, member = segments
    if root != IM_MODULE_ROOT or leaf != SETUP_MODULE_LEAF:
        return None
    if member not in frozenset(item.value for item in GatewaySetupMember):
        return None
    return platform


__all__ = [
    "IM_MODULE_ROOT",
    "SETUP_MODULE_LEAF",
    "GatewaySetupMember",
    "gateway_module",
    "gateway_setup_begin_expression",
    "gateway_setup_module",
    "gateway_setup_platform",
    "gateway_setup_tool",
]
