"""The notation each rendered section declares beside its content."""

from perdura.abi.notice.agent_context import AgentDataPlaneSection

_SECTION_NOTATION = {
    "context": "Read-only me bindings; directory values use symbolic paths.",
    "instructions": "Standing instructions, each introduced by its source.",
    "subscriptions": "Active subscriptions and their next firing, when scheduled.",
    "memory_index": "Memory documents available to read through wiki.",
    "code_history": "Earlier Step code and an index of compacted Steps.",
    "compacted_transcript": "Your summary of earlier Steps.",
    "functions": "Python function declarations for names you can call.",
    "handles": "Python type annotations followed by each Handle's current state.",
    "variables": "Python names, types and bounded value excerpts.",
    "running_code": "CodeRuns running now: id, title, running time and the names each writes.",
    "namespace_recovery": "Names and changes that could not be restored.",
    "definition_change": "Changes to the earlier definition; these supersede it.",
    "goal_state": "The current goal outcome.",
    "model_change": "The model change for this Step.",
}


def section_notation(section: AgentDataPlaneSection) -> str:
    """Describe actual sections, including contributions declared by plugins."""
    return _SECTION_NOTATION.get(
        str(section.kind), "Content declared for this Context."
    )


_ME_BINDINGS = {
    "me.goal": "your current goal",
    "me.context.args": "the arguments fixed when this Context was created",
    "me.context.returns": "the return shape fixed when this Context was created",
    "me.workspace": "shared workspace and cwd",
    "me.agentdir": "your own scratch directory",
    "me.userdir": "the user's Personal directory",
    "me.settings.user_timezone": "timezone used in displayed times",
}


def me_binding(name: str, value: str) -> str:
    """Describe precisely the binding whose value the renderer emits."""
    return f"{name} = {value}  # {_ME_BINDINGS[name]}"
