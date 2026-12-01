"""First reachability at Step exit and its Agent-facing guide."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.notice.message_transform import (
    AgentViewContext,
)
from perdura.abi.tool.catalog import (
    static_catalog_named_handle_methods,
)
from perdura.abi.tool.documentation_snapshot import render_next_calls_guide
from perdura.kernel.run.commands import RecordStepExit

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState


def first_reachable_handle_types(
    command: RecordStepExit,
    state: ContextState,
) -> tuple[str, ...]:
    execution = command.execution
    if execution is None or execution.namespace_observation is None:
        return ()
    top_level = tuple(
        handle.handle_type for handle in execution.namespace_observation.handles
    )
    nested_only = tuple(sorted(set(command.namespace_handle_types) - set(top_level)))
    known = set(state.run(command.run_id).observed_handle_types)
    return tuple(
        name for name in dict.fromkeys((*top_level, *nested_only)) if name not in known
    )


# Every `HandleSpec.methods` tuple carries this method regardless of which
# Handle declares it (`HandleSpec.methods`, `specification.py`): it is the
# universal state contract every Handle answers the same way, never a fact
# specific to this Handle type first becoming reachable, so first-reach never
# repeats it.
_UNIVERSAL_STATE_METHOD = "state"


def handle_type_contract_guides(
    handle_type: str,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """The same rendering, over the Handle type name alone.

    A `step.report` names every Handle type that became reachable in its Step
    (`handles_now_reachable`), so the report's guide calls this once per
    entry rather than restating the lookup.

    The line carries every declared method's signature from the live
    tool-docs snapshot, except the universal ``state`` contract. It is
    omitted when the static catalog already names every one of those
    methods, whose signatures ``man()`` reads. That fact is read from the
    catalog projection, not from a list of Handle types and not from the
    disclosure tier.
    """

    snapshot = context.tool_docs_snapshot
    if snapshot is None:
        return ()
    handle_spec = next(
        (
            handle
            for handle in snapshot.handle_specs
            if handle.handle_type == handle_type
        ),
        None,
    )
    if handle_spec is None:
        return ()
    teachable = tuple(
        method
        for method in handle_spec.methods
        if method.name != _UNIVERSAL_STATE_METHOD
    )
    if not teachable:
        return ()
    named = static_catalog_named_handle_methods(snapshot).get(handle_type, frozenset())
    if {method.name for method in teachable} <= named:
        return ()
    # The reason names what happened. The signatures beside it are the live
    # snapshot's, including methods the catalog already names, so one arrival
    # is the whole type rather than the unsigned remainder.
    reason = (
        f"{handle_type} is now available to your code for the "
        "first time; these are the methods it declares."
    )
    targets = tuple(f"{handle_type}.{method.name}" for method in teachable)
    return render_next_calls_guide(
        snapshot,
        reason,
        targets,
        disclose_resident_signatures=True,
    )


__all__ = ["first_reachable_handle_types", "handle_type_contract_guides"]
