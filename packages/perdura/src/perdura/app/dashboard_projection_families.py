"""The one table from a recorded Message name to the Dashboard query families it changes.

A Message name is the log's own statement of what happened, so the families a
change names follow from the names it appended and never from interpreting
content. A name this table does not list changes every Context family: an
unclassified record is refreshed in full rather than missed.
"""

from collections.abc import Iterable

from perdura.contracts.dashboard.projection import DashboardQueryFamily

_F = DashboardQueryFamily

# Every family a Context's own log can change; Host administration is announced
# separately and is never a Context record.
CONTEXT_FAMILIES = frozenset(family for family in _F if family is not _F.BACKEND)

_CONVERSATION = frozenset({_F.CONVERSATION, _F.ATTENTION, _F.CONTEXTS})
_EXECUTION = frozenset({_F.INFERENCES, _F.INFERENCE_DETAIL, _F.CODE_RUNS, _F.PROGRESS})
_LIFECYCLE = frozenset({_F.CONTEXTS, _F.CONTEXT_DETAIL, _F.INFERENCES, _F.PROGRESS})
_SETTINGS = frozenset({_F.SETTINGS, _F.CONTEXT_DETAIL})

# Exact names win over the namespace prefixes below.
_BY_NAME: dict[str, frozenset[_F]] = {
    "step.started": _EXECUTION | {_F.CONTEXT_DETAIL},
    "step.report": _EXECUTION,
    "step.check_receipt": _EXECUTION,
    "step.write_receipt": _EXECUTION | {_F.FILES},
    # A Step ending can settle a Run, park it on an answer or end the goal.
    # A Step that continues the Run changes only execution evidence.
    "step.exit_recorded.continued": _EXECUTION | {_F.CONTEXT_DETAIL},
    "step.exit_recorded": _EXECUTION
    | {
        _F.CONTEXTS,
        _F.CONTEXT_DETAIL,
        _F.ATTENTION,
        _F.CONVERSATION,
        _F.RESULTS,
        _F.FILES,
    },
    "syscall.authorization_noted": _EXECUTION | {_F.ATTENTION},
    "syscall.queued": _EXECUTION | {_F.CONTEXTS},
    "syscall.execution_started": _EXECUTION | {_F.CONTEXTS},
    "syscall.succeeded": _EXECUTION | {_F.CONTEXTS},
    "syscall.failed": _EXECUTION | {_F.CONTEXTS},
    "syscall.timed_out": _EXECUTION | {_F.CONTEXTS},
    "syscall.cancelled": _EXECUTION | {_F.CONTEXTS},
    "syscall.outcome_unknown": _EXECUTION | {_F.CONTEXTS},
    "context.message_received": _CONVERSATION,
    "context.conversation_input_assigned": _CONVERSATION,
    "inference.admitted": _EXECUTION | _LIFECYCLE | _CONVERSATION,
    "inference.terminated": _EXECUTION | _LIFECYCLE | _CONVERSATION | {_F.RESULTS},
    "context.opened": _LIFECYCLE,
    "context.reopened": _LIFECYCLE,
    "context.controlled": _LIFECYCLE | {_F.ATTENTION},
    "context.close_requested": _LIFECYCLE,
    "context.closed": _LIFECYCLE | {_F.APPLICATIONS},
    "context.creation_activated": _LIFECYCLE,
    "context.metadata_changed": frozenset({_F.CONTEXTS, _F.CONTEXT_DETAIL}),
    "context.settings_changed": _SETTINGS,
    "context.permissions_changed": _SETTINGS,
    "context.secret_changed": _SETTINGS,
    "context.resource_grants_changed": _SETTINGS,
    "context.plugin_bound": _SETTINGS | {_F.PLUGINS},
    "context.plugin_configured": _SETTINGS | {_F.PLUGINS},
    "context.plugin_disabled": _SETTINGS | {_F.PLUGINS},
    "context.plugin_released": _SETTINGS | {_F.PLUGINS},
    "context.resource_exported": frozenset({_F.RESULTS, _F.CONTEXT_DETAIL}),
    "context.reference_attached": frozenset({_F.RESULTS, _F.CONTEXT_DETAIL}),
    "context.reference_unlinked": frozenset({_F.RESULTS, _F.CONTEXT_DETAIL}),
}

# A namespace shared by every record of one kind of fact.
_BY_PREFIX: tuple[tuple[str, frozenset[_F]], ...] = (
    (
        "run.",
        _EXECUTION
        | {
            _F.CONTEXTS,
            _F.ATTENTION,
            _F.CONVERSATION,
            _F.CONTEXT_DETAIL,
            _F.RESULTS,
        },
    ),
    (
        "code_run.",
        _EXECUTION
        | {
            _F.CONTEXTS,
            _F.CONTEXT_DETAIL,
            _F.ATTENTION,
            _F.CONVERSATION,
            _F.RESULTS,
            _F.FILES,
        },
    ),
    ("inference.", _EXECUTION | {_F.CONTEXTS, _F.CONVERSATION}),
    ("syscall.", _EXECUTION),
    ("plugin.", _EXECUTION),
    ("communication.", _CONVERSATION),
    ("work.", frozenset({_F.PROGRESS, _F.RESULTS, _F.CONTEXT_DETAIL})),
    ("event.", frozenset({_F.CONTEXT_DETAIL, _F.PROGRESS})),
    ("schedule.", frozenset({_F.CONTEXT_DETAIL, _F.PROGRESS})),
)


def families_for_message_names(
    names: Iterable[str],
) -> tuple[DashboardQueryFamily, ...]:
    """The families the named Messages can change, in declaration order."""

    changed: set[DashboardQueryFamily] = set()
    for name in names:
        listed = _BY_NAME.get(name)
        if listed is None:
            listed = next(
                (
                    families
                    for prefix, families in _BY_PREFIX
                    if name.startswith(prefix)
                ),
                CONTEXT_FAMILIES,
            )
        changed |= listed
        if changed >= CONTEXT_FAMILIES:
            break
    if not changed:
        changed = set(CONTEXT_FAMILIES)
    return tuple(family for family in DashboardQueryFamily if family in changed)


__all__ = ["CONTEXT_FAMILIES", "families_for_message_names"]
