"""Shared `mcp_eager_activation` default-inference rule.

Both the `run`/`session` CLI subcommands (`perdura.cli.commands.run`) and the
NDJSON session protocol adapter (`perdura.cli.session_adapter`) let a caller
name an exact `mcp_servers` set without also stating
`ContextCreateSpec.mcp_eager_activation`
(`packages/perdura/src/perdura/contracts/public/context_creation.py`). Left
alone, `mcp_eager_activation` defaults to `False`, so a configured server's
tools only become visible to the Agent after it spends a turn manually
calling `mcp.connect()` then `MCPHandle.list()`.
That default silently defeats the overwhelmingly common case: a one-shot
`run`/`session` invocation that names a server set expects that server's
tools to already be usable on the Agent's first turn.

This module states the one inference rule both surfaces apply, so `run` and
`session` stay aligned by construction rather than by two hand-kept copies.
"""

from __future__ import annotations


def resolve_mcp_eager_activation(
    *,
    mcp_servers: object | None,
    mcp_eager_activation: bool | None,
) -> bool | None:
    """Infer `mcp_eager_activation` from `mcp_servers` presence, unless overridden.

    `mcp_servers` and `mcp_eager_activation` are each `None` exactly when the
    caller did not state them (a CLI flag left unset, or a session `spec` key
    left absent/null) -- never as a way to spell an explicit falsy choice.

    - An explicit `mcp_eager_activation` (`True` or `False`) always wins,
      independent of whether `mcp_servers` was stated.
    - Otherwise, a stated `mcp_servers` infers `True`.
    - With neither stated, returns `None` so the caller leaves the
      existing/default/persisted value untouched rather than forcing one.
    """

    if mcp_eager_activation is not None:
        return mcp_eager_activation
    if mcp_servers is not None:
        return True
    return None


__all__ = ("resolve_mcp_eager_activation",)
