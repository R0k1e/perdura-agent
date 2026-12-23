"""The Builtins that are Host code rather than packages a Context admits.

Work, events, Context (me, agents, workspace and communication), the primitives
and file are what every Agent is. Their declarations ship with the installed
code, a Context retains no definition pin for them, and nothing disables them.
"""

from __future__ import annotations

from perdura.primitive.identities import PluginName

CORE_PLUGINS: frozenset[PluginName] = frozenset(
    PluginName(name)
    for name in (
        "primitives",
        "tool-context",
        "tool-events",
        "tool-file",
        "tool-work",
    )
)
